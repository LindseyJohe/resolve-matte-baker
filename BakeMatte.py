# -*- coding: utf-8 -*-
"""Bake the active clip's Color Alpha Output to a source-aligned external matte.
Uses the sibling DepthBatch module, but never creates a new mask or touches a node.
"""
import fcntl
import importlib.util
import re
import subprocess
import uuid
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple


def load_helpers():
    # Resolve's embedded interpreter does not always set __file__ or sys.path.
    folder = Path.home() / "Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility"
    local = globals().get("__file__")
    if local and Path(local).name == "BakeMatte.py":
        folder = Path(local).resolve().parent
    spec = importlib.util.spec_from_file_location("_depth_helpers", folder / "DepthBatch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


db = load_helpers()
require = db.require


class Shot(NamedTuple):
    uid: str
    source: Path
    spec: db.Spec
    key: str
    first: int
    length: int
    left: int
    right: int
    width: int
    height: int


def tc_frame(tc, rate):
    require(re.fullmatch(r"\d\d:\d\d:\d\d[:;]\d\d", tc or ""), "无法读取渲染时间码")
    h, m, s, f = map(int, re.split("[:;]", tc))
    nominal = round(rate)
    require(h < 24 and m < 60 and s < 60 and f < nominal, "时间码超出范围")
    frame = ((h * 60 + m) * 60 + s) * nominal + f
    if ";" in tc:
        require(rate in (Fraction(30000, 1001), Fraction(60000, 1001)), "未知的丢帧时间码")
        minutes = h * 60 + m
        drop = nominal // 15
        require(not (m % 10 and s == 0 and f < drop), "无效的丢帧时间码")
        frame -= drop * (minutes - minutes // 10)
    return frame


def inspect_shot(tl, item):
    require(item and item.GetClipEnabled(), "请将播放头放在要烘焙的启用视频片段上")
    clip = item.GetMediaPoolItem()
    require(clip, "当前片段没有原始媒体")
    path, spec, key = db.source(clip)
    w, h = (int(tl.GetSetting("timelineResolution" + x)) for x in ("Width", "Height"))
    require(db.fps(tl.GetSetting("timelineFrameRate")) == spec.fps, "时间线与原片帧率不同")
    require(w * spec.height == h * spec.width and not spec.width % 2, "画幅比例不匹配或宽度为奇数")
    first, length = item.GetStart(), item.GetDuration()
    left, right = item.GetLeftOffset(), item.GetRightOffset()
    require(all(isinstance(v, int) and v >= 0 for v in (first, length, left, right))
            and length > 0 and length + left + right == spec.frames
            and item.GetEnd() == first + length, "源帧范围不一致，不支持变速或混合帧率")
    require(item.GetUniqueId(), "无法识别当前片段")
    props = item.GetProperty() or {}
    for field, normal in {"Pan": 0, "Tilt": 0, "ZoomX": 1, "ZoomY": 1, "RotationAngle": 0,
                          "FlipX": 0, "FlipY": 0, "Pitch": 0, "Yaw": 0, "CropTop": 0,
                          "CropLeft": 0, "CropBottom": 0, "CropRight": 0, "Opacity": 100,
                          "CompositeMode": 0}.items():
        if field in props:
            require(abs(float(props[field]) - normal) < 1e-6, "请先确认无变换、裁切或混合效果 " + field)
    # Single Clip export includes every enabled track, including the background.
    matches = 0
    for track in range(1, tl.GetTrackCount("video") + 1):
        enabled = tl.GetIsTrackEnabled("video", track)
        require(isinstance(enabled, bool), "视频轨道状态未知")
        if enabled:
            for other in db.values(tl.GetItemListInTrack("video", track)):
                if other.GetStart() < first + length and other.GetEnd() > first and other.GetClipEnabled():
                    require(other.GetUniqueId() == item.GetUniqueId(),
                            "有叠画或下层视频，请先手动独显目标轨道")
                    matches += 1
    require(matches == 1, "未找到唯一的可见片段")
    return Shot(item.GetUniqueId(), path, spec, key, first, length, left, right, w, h)


def codec4444(project):
    for suffix in ("prores4444", "prores4444xq"):
        for label, code in (project.GetRenderCodecs("mov") or {}).items():
            if any(re.sub("[^a-z0-9]", "", s.lower()).endswith(suffix) for s in (label, code)):
                return code
    raise db.Abort("未找到支持 Alpha 的 ProRes 4444")


def extract(render, dest, shot):
    """Only the alpha plane becomes the matte. Never substitute RGB luminance."""
    s = db.probe(render)
    spec = shot.spec
    require(s.get("codec_name") == "prores" and s.get("pix_fmt", "").startswith("yuva444"),
            "没有读到 ProRes 4444 的 Alpha，请检查调色页 Alpha Output")
    require((s["width"], s["height"], int(s.get("nb_frames", 0)), Fraction(s["avg_frame_rate"]))
            == (shot.width, shot.height, shot.length, spec.fps), "渲染尺寸、时长或帧率不匹配")
    require(tc_frame(s.get("tags", {}).get("timecode"), spec.fps) == shot.first,
            "渲染起点与时间线片段不一致")
    # Check the active interval, not the black padding. A subject may enter late.
    # Reduce every frame before looking at it. No full-resolution buffers in Python.
    raw = media(render, "-vf", "alphaextract,scale=48:27:in_range=full:out_range=full,format=gray",
                "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1")
    require(len(raw) == shot.length * 48 * 27, "Alpha 实际解码帧数不一致")
    def spread(index):
        pixels = raw[index*1296:(index+1)*1296]
        return max(pixels) - min(pixels)

    peak = max(range(shot.length), key=spread)
    require(spread(peak) >= 6, "全段 Alpha 无空间变化，检查连线、跟踪或被下层视频填满的透明区")
    reference = raw[peak*1296:(peak+1)*1296]
    del raw
    chain = ("alphaextract,scale=%d:%d:in_range=full:out_range=tv,format=yuv422p10le,"
             "tpad=start=%d:stop=%d:color=black,setsar=1" %
             (spec.width, spec.height, shot.left, shot.right))
    media(render, "-vf", chain, "-c:v", "prores_ks", "-profile:v", "1", "-color_range", "tv",
          "-map_metadata", "-1", "-timecode", spec.tc, "-n", str(dest))
    out = db.probe(dest)
    require(out.get("codec_name") == "prores" and out.get("pix_fmt") == "yuv422p10le"
            and (out["width"], out["height"], Fraction(out["avg_frame_rate"]),
                 int(out.get("nb_frames", 0)), out.get("tags", {}).get("timecode")) == spec,
            "外部遮罩的尺寸、帧率、长度或时间码不匹配")
    # Compare the most informative frame at its final source position. The
    # first / middle / last source frames may all be outside the tracked shot.
    sample = db.command("ffmpeg", "-ss", "%.9f" % ((shot.left + peak) / spec.fps),
                        "-i", dest, "-frames:v", "1", "-vf",
                        "scale=48:27:in_range=tv:out_range=full,format=gray",
                        "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1")
    require(len(sample) == len(reference) and
            sum(abs(x-y) for x, y in zip(sample, reference)) / len(reference) < 5,
            "回读的遮罩与输入 Alpha 差异过大，未挂载")


def media(path, *args):
    result = subprocess.run([db.executable("ffmpeg"), "-nostdin", "-v", "error", "-xerror",
                             "-i", str(path), "-map", "0:v:0", "-an", *args],
                            capture_output=True, timeout=24 * 3600)
    require(not result.returncode, "遮罩提取失败 " + result.stderr.decode(errors="replace")[-500:])
    return result.stdout


def prompt(shot):
    message = ("%s  ·  %d 帧\n\n请先把目标节点的蓝色键输出接到 Alpha Output。"
               "Magic Mask 请先跟踪完整片段。\n\n只处理播放头所在片段。原片前后各补 %d、%d 帧黑，"
               "生成 %d 帧遮罩。\n\n输入用途，例如 MagicMask_人物 或 Depth_远景。"
               % (shot.source.name, shot.length, shot.left, shot.right, shot.spec.frames))
    result = subprocess.run(["/usr/bin/osascript", "-e", "on run argv",
        "-e", 'set answer to display dialog (item 1 of argv) with title "Bake Matte" default answer "Matte" buttons {"取消", "烘焙并挂载"} default button 2 cancel button 1',
        "-e", "return text returned of answer", "-e", "end run", "--", message],
        text=True, capture_output=True)
    require(result.returncode == 0, "已取消或无法显示确认窗口")
    label = re.sub(r"[^\w.-]", "_", result.stdout.strip())[:48].strip("._")
    require(label, "请填写遮罩名称")
    return label


class Bake:
    def __init__(self, app, log):
        self.app, self.log = app, log
        self.manager = app.GetProjectManager()
        self.project = self.manager.GetCurrentProject()
        require(self.project, "请打开测试工程")
        self.tl = self.project.GetCurrentTimeline()
        require(self.tl, "请打开时间线")
        self.pid, self.tid = self.project.GetUniqueId(), self.tl.GetUniqueId()
        require(self.pid and self.tid, "无法识别工程或时间线")
        self.pool = self.project.GetMediaPool()
        self.page = app.GetCurrentPage()

    def check(self):
        p = self.manager.GetCurrentProject()
        if not p or p.GetUniqueId() != self.pid:
            raise db.Abort("当前工程已切换")
        tl = p.GetCurrentTimeline()
        if not tl or tl.GetUniqueId() != self.tid:
            raise db.Abort("当前时间线已切换")

    def render(self, shot, folder):
        p = self.project
        codec = codec4444(p)
        job, saved = None, False
        token = "BakeMatte_" + uuid.uuid4().hex[:12]
        try:
            require(self.app.OpenPage("deliver"), "无法进入交付页")
            self.check()
            saved = p.SaveAsNewRenderPreset(token)
            require(saved, "无法备份交付设置")
            require(p.SetCurrentRenderMode(1) and p.SetCurrentRenderFormatAndCodec("mov", codec),
                    "无法启用单片段 ProRes 4444 交付")
            require(p.SetRenderSettings({
                "SelectAllFrames": False, "MarkIn": shot.first, "MarkOut": shot.first + shot.length - 1,
                "TargetDir": str(folder), "CustomName": token, "ExportAlpha": True, "AlphaMode": 0,
                "FormatWidth": shot.width, "FormatHeight": shot.height, "ExportVideo": True,
                "ExportAudio": False, "ExportSubtitle": False, "ReplaceExistingFilesInPlace": False,
            }), "无法设置 Alpha 交付范围")
            self.check()
            job = p.AddRenderJob()
            require(isinstance(job, str) and job, "无法添加本次渲染任务")
            db.wait_for_job(p, job, self.check)
        finally:
            self.check()
            if p.IsRenderingInProgress() is not False:
                raise db.Abort("渲染状态不明，请保留临时项 " + token)
            cleaned = not isinstance(job, str) or not job or p.DeleteRenderJob(job)
            restored = not saved or (p.LoadRenderPreset(token) and p.DeleteRenderPreset(token))
            if self.page:
                self.app.OpenPage(self.page)
            require(cleaned and restored, "请检查本次渲染任务和临时交付预设 " + token)
        outputs = [v for v in folder.iterdir() if v.is_file() and not v.is_symlink()
                   and v.suffix.lower() == ".mov" and v.stem == token]
        require(len(outputs) == 1, "缺少本次独立的 Alpha 渲染，请检查交付命名和位置")
        return outputs[0]

    def run(self):
        require(self.page in ("color", "edit"), "请从调色页或剪辑页运行")
        require(self.project.IsRenderingInProgress() is False, "已有渲染正在运行")
        item = self.tl.GetCurrentVideoItem()
        shot = inspect_shot(self.tl, item)
        clip = item.GetMediaPoolItem()
        before = db.mattes(self.pool, clip)
        label = prompt(shot)
        self.check()
        require(inspect_shot(self.tl, self.tl.GetCurrentVideoItem()) == shot
                and self.project.IsRenderingInProgress() is False, "片段或渲染状态发生变化")
        tag = datetime.now().strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:6]
        folder = db.ROOT / "bakes" / shot.key / tag
        folder.mkdir(parents=True, exist_ok=False)
        name = re.sub(r"[^\w.-]", "_", shot.source.stem)[:40]
        dest = folder / ("%s_%s_%s.mov" % (name, label, tag))
        self.log("目标 %s，源片第 %d 至 %d 帧（从 0 起）" % (dest, shot.left, shot.left + shot.length - 1))
        render = self.render(shot, folder)
        try:
            extract(render, dest, shot)
        finally:
            # Only our exact, job-scoped intermediate. Never remove a user's file.
            render.unlink()
        self.check()
        require(inspect_shot(self.tl, item) == shot and db.mattes(self.pool, clip) == before,
                "片段或已有遮罩发生变化，保留文件，未挂载")
        require(self.app.GetMediaStorage().AddClipMattesToMediaPool(clip, [str(dest)]),
                "挂载失败，已保留文件")
        require(db.canonical(dest) in db.mattes(self.pool, clip), "挂载后未能回读，请手动核对")
        return "已挂载 " + dest.name + "。请用 Add Matte 接回，核对后再停用原遮罩。"


def main():
    logs = db.ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / datetime.now().strftime("BakeMatte-%Y%m%d-%H%M%S-%f.txt")
    with path.open("x", encoding="utf-8") as file, (db.ROOT / ".lock").open("a") as lock:
        def log(text):
            print(text, flush=True)
            print(datetime.now().strftime("%H:%M:%S"), text, file=file, flush=True)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for tool in db.TOOLS:
                db.executable(tool)
            app = globals().get("resolve")
            if not app:
                app = globals()["bmd"].scriptapp("Resolve") if globals().get("bmd") else db.resolve_app()
            require(app, "请从 Resolve Studio 的脚本菜单运行")
            message = Bake(app, log).run()
        except BlockingIOError:
            message = "已有遮罩任务在运行"
        except Exception as exc:
            message = "已停止  " + str(exc)
        log(message)
    print("日志 " + str(path), flush=True)
    subprocess.run(["/usr/bin/osascript", "-e", "on run argv",
                    "-e", 'display notification (item 1 of argv) with title "Bake Matte"',
                    "-e", "end run", message[:200]], check=False)


if __name__ == "__main__" or "resolve" in globals():
    main()
