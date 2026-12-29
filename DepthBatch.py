# -*- coding: utf-8 -*-
"""Resolve Studio 20.2+ / macOS. Run through Workspace > Scripts > DepthBatch."""
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import uuid
from collections import Counter, namedtuple
from datetime import datetime
from fractions import Fraction
from pathlib import Path

ROOT = Path.home() / "Movies" / "Resolve Depth"
MODULES = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules"
Spec = namedtuple("Spec", "width height fps frames tc")
TOOLS = ("ffprobe", "ffmpeg")


class Abort(RuntimeError):
    """Stop the entire batch, including after user cancellation."""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def executable(name):
    for folder in (Path.home() / ".local/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        path = folder / name
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    result = shutil.which(name)
    require(result, "找不到 " + name)
    return result


def command(name, *args):
    result = subprocess.run([executable(name), "-v", "error", *map(str, args)],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
    require(result.returncode == 0, name + " 失败 " + result.stderr.decode(errors="replace")[-400:])
    return result.stdout


def fps(value):
    rate = float(str(value).split()[0])
    for n in (24, 30, 48, 60, 120):
        standard = Fraction(n * 1000, 1001)
        if abs(rate - float(standard)) < 0.005:
            return standard
    require(rate > 0 and rate.is_integer(), "不支持的帧率 " + str(value))
    return Fraction(int(rate))


def source(clip):
    info = clip.GetClipProperty()
    path = Path(info.get("File Path") or "")
    require(path.is_absolute() and path.is_file(), "仅支持在线的本地文件")
    match = re.fullmatch(r"(\d+)\s*[xX×]\s*(\d+)", str(info.get("Resolution", "")).strip())
    require(match and str(info.get("Frames", "")).isdigit(), "需要视频尺寸和总帧数")
    tc = info.get("Start TC") or ""
    require(re.fullmatch(r"\d{2}:\d{2}:\d{2}[:;]\d{2}", tc), "缺少有效起始时间码")
    spec = Spec(*map(int, match.groups()), fps(info["FPS"]), int(info["Frames"]), tc)
    require(spec.frames > 1 and min(spec.width, spec.height) > 0, "跳过静帧或空素材")
    uid = clip.GetUniqueId()
    require(uid, "媒体池素材没有唯一 ID")
    st = path.stat()
    identity = [uid, str(path), st.st_size, st.st_mtime_ns, *spec]
    key = hashlib.sha256(json.dumps(identity, default=str).encode()).hexdigest()[:20]
    return path, spec, key


def probe(path):
    data = json.loads(command("ffprobe", "-show_streams", "-of", "json", path))
    videos = [s for s in data["streams"] if s["codec_type"] == "video"]
    require(len(videos) == 1, "要求单视频流")
    return videos[0]


def verify(path, spec):
    s = probe(path)
    require(s["codec_name"] == "prores", "不是预期的 ProRes 输出")
    actual = Spec(s["width"], s["height"], Fraction(s["avg_frame_rate"]),
                  int(s.get("nb_frames") or 0), s.get("tags", {}).get("timecode"))
    require(actual == spec, "输出不匹配 %s，预期 %s" % (actual, spec))
    # Detect a bypassed Fusion graph, blank output or a tinted render. This is
    # deliberately only a sanity check, not a measure of depth accuracy.
    contrast = 0
    for frame in sorted({0, spec.frames // 2, spec.frames - 1}):
        rgb = command("ffmpeg", "-ss", "%.9f" % (frame / spec.fps), "-i", path,
                      "-frames:v", "1", "-vf", "scale=64:36", "-pix_fmt", "rgb24",
                      "-f", "rawvideo", "pipe:1")
        require(len(rgb) == 64 * 36 * 3, "抽帧失败")
        colors = zip(rgb[::3], rgb[1::3], rgb[2::3])
        require(sum(max(c) - min(c) > 6 for c in colors) <= 12,
                "抽样不是灰度图，检查 Fusion 旁路、预览或色彩管理")
        contrast = max(contrast, max(rgb) - min(rgb))
    require(contrast >= 8, "抽样接近纯色，无法确认深度")


def values(items):
    return list(items.values()) if isinstance(items, dict) else list(items or [])


def depth_graph(item):
    comp = item.AddFusionComp()
    require(comp, "无法在临时片段中创建 Fusion 合成")
    comp.Lock()
    try:
        def endpoint(kind, x):
            existing = values(comp.GetToolList(False, kind))
            require(len(existing) <= 1, "临时合成有多个 " + kind)
            return existing[0] if existing else comp.AddTool(kind, x, 0)

        src, dst = endpoint("MediaIn", 0), endpoint("MediaOut", 5)
        depth = comp.AddTool("DepthMap", 2, 0)
        require(src and dst and depth, "缺少 MediaIn、MediaOut 或 Studio 的 DepthMap 节点")
        # Depth Map Preview is enabled by default (Resolve 20 manual p.2451).
        # Match the input ID or display name to override a saved user default.
        for inp in values(depth.GetInputList()):
            attrs = inp.GetAttrs()
            key = str(attrs.get("INPS_ID") or "")
            names = [re.sub(r"[^a-z]", "", x.lower())
                     for x in (key, str(attrs.get("INPS_Name", "")))]
            if key and "depthmappreview" in names:
                depth.SetInput(key, 1)
                require(depth.GetInput(key) == 1, "无法启用深度图预览")
        for a, b in ((src, depth), (depth, dst)):
            port = b.FindMainInput(1)
            port.ConnectTo(a.FindMainOutput(1))
            connected = port.GetConnectedOutput()
            require(connected and connected.GetTool().Name == a.Name, "Fusion 节点连线失败")
    finally:
        comp.Unlock()


def prepare(tl, pool, clip, spec):
    def settings():
        return (int(tl.GetSetting("timelineResolutionWidth")),
                int(tl.GetSetting("timelineResolutionHeight")), fps(tl.GetSetting("timelineFrameRate")))

    if settings() != spec[:3]:
        tl.SetSetting("useCustomSettings", "1")
        require(str(tl.GetSetting("useCustomSettings")).lower() in ("1", "true"),
                "本机无法启用自定义时间线，试用与素材同尺寸、同帧率的测试工程")
        for k, v in (("timelineFrameRate", "%g" % round(float(spec.fps), 3)),
                     ("timelineResolutionWidth", spec.width), ("timelineResolutionHeight", spec.height)):
            tl.SetSetting(k, str(v))
        require(settings() == spec[:3], "临时时间线尺寸或帧率未匹配")
    if tl.GetStartTimecode() != spec.tc:
        tl.SetStartTimecode(spec.tc)
    require(tl.GetStartTimecode() == spec.tc, "临时时间线起始时间码不匹配")
    pool.AppendToTimeline([clip])
    items = values(tl.GetItemListInTrack("video", 1))
    require(len(items) == 1, "未能追加一条视频")
    item = items[0]
    require(item.GetMediaPoolItem().GetUniqueId() == clip.GetUniqueId()
            and item.GetDuration() == spec.frames and item.GetLeftOffset() == 0
            and item.GetRightOffset() == 0, "片段不是完整原片，检查入出点或变速")
    depth_graph(item)


def prores(project):
    codecs = project.GetRenderCodecs("mov") or {}
    for preferred in ("prores422lt", "prores422", "prores422hq"):
        for label, code in codecs.items():
            if any(re.sub(r"[^a-z0-9]", "", s.lower()).endswith(preferred) for s in (label, code)):
                return code
    raise Abort("未找到 QuickTime ProRes 422 编码器")


def render_settings(project, folder, name, spec, codec):
    require(project.SetCurrentRenderMode(1), "无法切换为单片段交付")
    require(project.SetCurrentRenderFormatAndCodec("mov", codec), "无法选择 ProRes")
    require(project.SetRenderSettings({
        "SelectAllFrames": True, "CustomName": name, "TargetDir": str(folder),
        "FormatWidth": spec.width, "FormatHeight": spec.height,
        "ExportVideo": True, "ExportAudio": False, "ExportSubtitle": False,
        "ReplaceExistingFilesInPlace": False,
    }), "交付设置失败")


def wait_for_job(project, job, check):
    require(project.StartRendering([job], False), "未能启动本条渲染")
    start = time.monotonic()
    idle_since = None
    while True:
        check()
        status = (project.GetRenderJobStatus(job) or {}).get("JobStatus", "")
        busy = project.IsRenderingInProgress()
        if status in ("Cancelled", "Canceled", "Stopped", "Failed"):
            raise Abort("渲染已停止 " + status)
        if status in ("Complete", "Completed") and busy is False:
            return
        now = time.monotonic()
        idle_since = None if busy else (idle_since or now)
        if (idle_since and now - idle_since > 15) or now - start > 24 * 3600:
            raise Abort("未确认本条渲染完成，停止批次 " + str(status))
        time.sleep(0.5)


def canonical(path):
    return Path(unicodedata.normalize("NFC", str(Path(path).resolve())))


def mattes(pool, clip):
    paths = pool.GetClipMatteList(clip)
    require(isinstance(paths, (dict, list, tuple)), "无法读取原片的遮罩列表")
    return {canonical(p) for p in values(paths)}


class Batch:
    def __init__(self, app, log):
        self.app, self.log = app, log
        self.manager = app.GetProjectManager()
        self.project = self.manager.GetCurrentProject()
        require(self.project, "请先打开测试工程")
        self.pid = self.project.GetUniqueId()
        require(self.pid, "无法识别当前工程")
        self.pool = self.project.GetMediaPool()
        self.previous = self.project.GetCurrentTimeline()
        self.page = app.GetCurrentPage()
        self.storage = app.GetMediaStorage()
        self.codec = prores(self.project)

    def check(self, tl=None):
        current = self.manager.GetCurrentProject()
        if not current or current.GetUniqueId() != self.pid:
            raise Abort("当前工程已切换")
        if tl is not None:
            active = current.GetCurrentTimeline()
            if not active or active.GetUniqueId() != tl.GetUniqueId():
                raise Abort("当前时间线已切换")

    def generate(self, clip, folder, name, spec):
        project = self.project
        self.check()
        if project.IsRenderingInProgress() is not False:
            raise Abort("交付队列正在工作或状态不明")
        token = "DepthBatch_" + uuid.uuid4().hex[:12]
        tl = job = None
        saved = False
        try:
            require(self.app.OpenPage("edit"), "无法进入剪辑页")
            tl = self.pool.CreateEmptyTimeline(token)
            require(tl and tl.GetUniqueId() and tl.GetName() == token, "无法建立临时时间线")
            if self.previous and self.previous.GetUniqueId() == tl.GetUniqueId():
                tl = None
                raise Abort("临时时间线与原时间线 ID 冲突")
            require(project.SetCurrentTimeline(tl), "无法切换至临时时间线")
            self.check(tl)
            prepare(tl, self.pool, clip, spec)
            require(self.app.OpenPage("deliver"), "无法进入交付页")
            self.check(tl)
            saved = project.SaveAsNewRenderPreset(token)
            require(saved, "无法备份当前交付预设，已停止")
            render_settings(project, folder, name, spec, self.codec)
            self.check(tl)
            job = project.AddRenderJob()
            require(isinstance(job, str) and job, "创建渲染任务失败")
            wait_for_job(project, job, lambda: self.check(tl))
        finally:
            # Never delete by index or touch another render job, even on failure.
            self.check()
            if project.IsRenderingInProgress() is not False:
                raise Abort("渲染可能仍在进行，保留本次临时项 " + token)
            warnings = []
            if isinstance(job, str) and job and not project.DeleteRenderJob(job):
                warnings.append("未删除本次渲染任务")
            if saved:
                if not project.LoadRenderPreset(token):
                    warnings.append("请手动恢复交付预设 " + token)
                elif not project.DeleteRenderPreset(token):
                    warnings.append("保留了临时交付预设 " + token)
            if tl:
                if self.previous and not project.SetCurrentTimeline(self.previous):
                    warnings.append("未恢复原时间线")
                elif tl.GetName() != token or not self.pool.DeleteTimelines([tl]):
                    warnings.append("保留临时时间线 " + token)
            if warnings:
                raise Abort(" / ".join(warnings))
        outputs = [p for p in folder.iterdir()
                   if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".mov"]
        require(len(outputs) == 1, "未找到唯一的 MOV 输出")
        return outputs[0].resolve()

    def process(self, clip):
        path, spec, key = source(clip)
        base = ROOT / "clips" / key
        existing = mattes(self.pool, clip)
        for old in existing:
            if canonical(base) in old.parents:
                require(old.is_file(), "既有遮罩离线，请先重新链接 " + str(old))
                return "跳过", str(old)
        folder = base / uuid.uuid4().hex[:12]
        folder.mkdir(parents=True, exist_ok=False)
        name = re.sub(r"[^\w.-]", "_", path.stem, flags=re.UNICODE)[:50] + "_depth"
        movie = self.generate(clip, folder, name, spec)
        self.log("校验 " + str(movie))
        verify(movie, spec)
        self.check()
        require(source(clip) == (path, spec, key), "渲染期间原片信息发生变化")
        require(mattes(self.pool, clip) == existing, "渲染期间遮罩列表发生变化")
        require(self.storage.AddClipMattesToMediaPool(clip, [str(movie)]), "挂载失败，已保留文件")
        if canonical(movie) not in mattes(self.pool, clip):
            raise Abort("挂载后未能回读，请手动核对 " + str(movie))
        return "已挂载", str(movie)

    def run(self):
        selection = values(self.pool.GetSelectedClips())
        require(selection, "请在媒体池多选视频后再运行")
        totals = Counter()
        try:
            for i, clip in enumerate(selection, 1):
                self.check()
                self.log("[%d/%d] %s" % (i, len(selection), clip.GetName()))
                try:
                    result, detail = self.process(clip)
                except Abort:
                    raise
                except Exception as error:
                    result, detail = "未完成", str(error)
                totals[result] += 1
                self.log(result + "  " + detail)
        finally:
            self.check()
            if self.page and self.project.IsRenderingInProgress() is False:
                self.app.OpenPage(self.page)
        return "已挂载 %d，跳过 %d，未完成 %d" % (totals["已挂载"], totals["跳过"], totals["未完成"])


def resolve_app():
    if globals().get("resolve"):
        return globals()["resolve"]
    if globals().get("bmd"):
        return globals()["bmd"].scriptapp("Resolve")
    if MODULES not in sys.path:
        sys.path.append(MODULES)
    import DaVinciResolveScript
    return DaVinciResolveScript.scriptapp("Resolve")


def main():
    logs = ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".txt")
    with path.open("x", encoding="utf-8") as handle, (ROOT / ".lock").open("a") as lock:
        def log(message):
            print(message, flush=True)
            print(datetime.now().strftime("%H:%M:%S"), message, file=handle, flush=True)

        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Abort("已有一批正在运行")
            for name in TOOLS:
                executable(name)
            app = resolve_app()
            require(app, "请在达芬奇 Studio 的工作区脚本菜单中运行")
            summary = Batch(app, log).run()
        except Exception as error:
            summary = "已停止  " + str(error)
        log(summary)
    print("日志 " + str(path), flush=True)
    subprocess.run(["/usr/bin/osascript", "-e", "on run argv",
                    "-e", 'display notification (item 1 of argv) with title "深度图批处理"',
                    "-e", "end run", summary[:180]], check=False)


if __name__ == "__main__" or "resolve" in globals():
    main()
