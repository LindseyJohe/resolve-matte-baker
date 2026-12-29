"""No Resolve process, project, SDK or personal footage is accessed by these tests."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import DepthBatch as db


class Offline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.samples = Path(tmp.name)
        for kind, src, n, tc in [
            ("gray", "testsrc2,format=gray", 12, "01:02:03:04"),
            ("color", "testsrc2", 12, "01:02:03:04"),
            ("blank", "color=black", 12, "01:02:03:04"),
            ("short", "testsrc2,format=gray", 11, "01:02:03:04"),
            ("offset", "testsrc2,format=gray", 12, "01:02:03:05"),
        ]:
            db.command("ffmpeg", "-f", "lavfi", "-i", src, "-frames:v", n,
                       "-c:v", "prores_ks", "-profile:v", 1, "-pix_fmt", "yuv422p10le",
                       "-timecode", tc, cls.samples / (kind + ".mov"))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        setting = patch.object(db, "ROOT", self.root / "深度 输出")
        setting.start()
        self.addCleanup(setting.stop)
        self.app = a = Mock()
        self.project = p = a.GetProjectManager.return_value.GetCurrentProject.return_value
        self.pool = pool = p.GetMediaPool.return_value
        self.storage = a.GetMediaStorage.return_value
        a.GetCurrentPage.return_value = "media"
        p.GetUniqueId.return_value = "offline-project"
        p.GetRenderCodecs.return_value = {"Apple ProRes 422 LT": "ProRes422LT"}
        p.IsRenderingInProgress.return_value = False
        p.GetRenderJobStatus.return_value = {"JobStatus": "Complete"}
        p.AddRenderJob.return_value = "new-job"
        self.old = self.active = Mock()
        self.old.GetUniqueId.return_value = "original"
        p.GetCurrentTimeline.side_effect = lambda: self.active
        p.SetCurrentTimeline.side_effect = self.activate
        pool.CreateEmptyTimeline.side_effect = self.create
        pool.AppendToTimeline.side_effect = self.append
        self.maps = {}
        pool.GetClipMatteList.side_effect = lambda item: self.maps[item].copy()
        self.storage.AddClipMattesToMediaPool.side_effect = self.attach
        self.clips = [self.clip("A"), self.clip("B")]
        pool.GetSelectedClips.return_value = self.clips
        self.timelines = []
        self.sample = "gray"
        p.StartRendering.side_effect = self.render
        self.log = []
        self.batch = db.Batch(a, self.log.append)

    def clip(self, uid):
        item = Mock()
        path = self.root / uid / "同名 测试.mov"
        path.parent.mkdir()
        shutil.copyfile(self.samples / "color.mov", path)
        item.GetUniqueId.return_value = uid
        item.GetName.return_value = path.name
        item.GetClipProperty.return_value = {
            "File Path": str(path), "Frames": "12", "Resolution": "320 x 240",
            "Start TC": "01:02:03:04", "FPS": "25.000",
        }
        self.maps[item] = []
        return item

    def activate(self, tl):
        self.active = tl
        return True

    def create(self, name):
        tl = Mock()
        self.timelines.append(tl)
        tl.GetUniqueId.return_value = tl.GetName.return_value = name
        settings = {"timelineFrameRate": "24", "timelineResolutionWidth": "1920",
                    "timelineResolutionHeight": "1080"}
        tl.GetSetting.side_effect = settings.get
        tl.SetSetting.side_effect = settings.__setitem__
        tl.SetStartTimecode.side_effect = lambda tc: setattr(tl.GetStartTimecode, "return_value", tc)
        return tl

    def append(self, clips):
        item = Mock()
        item.GetMediaPoolItem.return_value = clips[0]
        item.GetDuration.return_value = 12
        item.GetLeftOffset.return_value = item.GetRightOffset.return_value = 0
        comp = item.AddFusionComp.return_value
        comp.GetToolList.return_value = {}
        tools = {}
        def add(kind, x, y):
            tool = tools[kind] = Mock()
            tool.Name = kind + "1"
            port = tool.FindMainInput.return_value
            port.ConnectTo.side_effect = lambda out: setattr(port.GetConnectedOutput, "return_value", out)
            tool.FindMainOutput.return_value.GetTool.return_value = tool
            tool.GetInputList.return_value = {}
            return tool
        comp.AddTool.side_effect = add
        self.active.graph = tools
        self.active.GetItemListInTrack.return_value = [item]
        return [item]

    def render(self, jobs, interactive):
        self.assertEqual(jobs, ["new-job"])
        self.assertFalse(interactive)
        self.assertIsNot(self.active, self.old)
        self.assertEqual(set(self.active.graph), {"MediaIn", "MediaOut", "DepthMap"})
        opts = self.project.SetRenderSettings.call_args.args[0]
        path = Path(opts["TargetDir"]) / (opts["CustomName"] + ".mov")
        shutil.copyfile(self.samples / (self.sample + ".mov"), path)
        return True

    def attach(self, clip, paths):
        self.maps[clip].extend(paths)
        return True

    def test_batch_duplicate_names_rerun_and_preserve_unrelated_matte(self):
        self.maps[self.clips[0]].append("/unrelated.mov")
        self.assertIn("已挂载 2", self.batch.run(), self.log)
        self.assertEqual(self.maps[self.clips[0]][0], "/unrelated.mov")
        self.assertNotEqual(self.maps[self.clips[0]][-1], self.maps[self.clips[1]][0])
        self.assertIn("跳过 2", self.batch.run())
        self.assertEqual(self.project.StartRendering.call_count, 2)
        self.assertIs(self.active, self.old)
        self.assertEqual([c.args[0] for c in self.project.DeleteRenderJob.call_args_list],
                         ["new-job", "new-job"])
        self.assertEqual([c.args[0][0] for c in self.pool.DeleteTimelines.call_args_list], self.timelines)
        self.project.DeleteAllRenderJobs.assert_not_called()
        self.project.SetSetting.assert_not_called()
        self.project.StopRendering.assert_not_called()
        self.pool.DeleteClipMattes.assert_not_called()
        self.app.OpenPage.assert_called_with("media")

    def test_real_bad_outputs_rejected(self):
        self.pool.GetSelectedClips.return_value = self.clips[:1]
        for self.sample, reason in (("color", "灰度"), ("short", "不匹配"),
                                    ("offset", "不匹配"), ("blank", "纯色")):
            with self.subTest(sample=self.sample):
                self.assertIn("未完成 1", self.batch.run())
                self.assertIn(reason, self.log[-1])
                self.storage.AddClipMattesToMediaPool.assert_not_called()

    def test_user_cancel_stops_batch(self):
        self.project.GetRenderJobStatus.return_value = {"JobStatus": "Cancelled"}
        with self.assertRaisesRegex(db.Abort, "Cancelled"):
            self.batch.run()
        self.project.StartRendering.assert_called_once()
        self.storage.AddClipMattesToMediaPool.assert_not_called()
        self.assertIs(self.active, self.old)

    def test_empty_and_busy(self):
        self.pool.GetSelectedClips.return_value = []
        with self.assertRaisesRegex(RuntimeError, "媒体池"):
            self.batch.run()
        self.pool.GetSelectedClips.return_value = self.clips
        self.project.IsRenderingInProgress.return_value = True
        with self.assertRaisesRegex(db.Abort, "队列"):
            self.batch.run()
        self.pool.CreateEmptyTimeline.assert_not_called()

    def test_failed_backup_does_not_change_delivery_settings(self):
        self.project.SaveAsNewRenderPreset.return_value = False
        self.assertIn("未完成 2", self.batch.run())
        self.project.SetRenderSettings.assert_not_called()
        self.assertIs(self.active, self.old)

    def test_source_change_blocks_attachment(self):
        self.pool.GetSelectedClips.return_value = self.clips[:1]
        def replace(*args):
            path = Path(self.clips[0].GetClipProperty()["File Path"])
            path.write_bytes(b"changed offline")
            return self.render(*args)
        self.project.StartRendering.side_effect = replace
        self.assertIn("未完成 1", self.batch.run())
        self.assertIn("原片信息发生变化", self.log[-1])
        self.storage.AddClipMattesToMediaPool.assert_not_called()

    def test_readback_mandatory(self):
        self.storage.AddClipMattesToMediaPool.side_effect = lambda *args: True
        with self.assertRaisesRegex(db.Abort, "回读"):
            self.batch.run()
        self.storage.AddClipMattesToMediaPool.assert_called_once()

    def test_project_switched(self):
        self.project.GetUniqueId.return_value = "different-project"
        with self.assertRaisesRegex(db.Abort, "工程已切换"):
            self.batch.run()
        self.pool.CreateEmptyTimeline.assert_not_called()

    def test_fractional_rates_and_mismatch(self):
        self.assertEqual(str(db.fps("23.976")), "24000/1001")
        self.assertEqual(str(db.fps("29.97 DF")), "30000/1001")
        spec = db.source(self.clips[0])[1]
        for other in [spec._replace(width=222), spec._replace(fps=db.fps("24"))]:
            with self.assertRaisesRegex(RuntimeError, "不匹配"):
                db.verify(self.samples / "gray.mov", other)

    def test_real_fractional_video_and_drop_frame(self):
        for rate, tc in (("24000/1001", "01:02:03:04"), ("30000/1001", "01:02:03;04")):
            video = self.root / (rate[:5] + ".mov")
            db.command("ffmpeg", "-f", "lavfi", "-i", "testsrc2=rate=" + rate + ",format=gray",
                       "-frames:v", 14, "-c:v", "prores_ks", "-profile:v", 1, "-pix_fmt",
                       "yuv422p10le", "-timecode", tc, video)
            db.verify(video, db.Spec(320, 240, db.Fraction(rate), 14, tc))

    def test_no_delete_when_renderer_still_busy(self):
        def stuck(*args):
            self.project.IsRenderingInProgress.return_value = True
            return True
        self.project.StartRendering.side_effect = stuck
        self.project.GetRenderJobStatus.return_value = {"JobStatus": "Failed"}
        with self.assertRaisesRegex(db.Abort, "仍在进行"):
            self.batch.run()
        self.project.DeleteRenderJob.assert_not_called()
        self.pool.DeleteTimelines.assert_not_called()
        self.storage.AddClipMattesToMediaPool.assert_not_called()

    def test_offline_installer_idempotent_and_no_overwrite(self):
        folder = Path(__file__).resolve().parent
        home = self.root / "模拟用户"
        def install():
            return subprocess.run([str(folder / "Install.command")], capture_output=True,
                                  env=dict(os.environ, HOME=str(home))).returncode
        self.assertEqual(install(), 0)
        target, = home.rglob("DepthBatch.py")
        self.assertEqual(target.read_bytes(), (folder / "DepthBatch.py").read_bytes())
        bake = target.with_name("BakeMatte.py")
        self.assertEqual(bake.read_bytes(), (folder / "BakeMatte.py").read_bytes())
        self.assertEqual(install(), 0)
        target.write_text("# previous version")
        self.assertNotEqual(install(), 0)
        self.assertEqual(target.read_text(), "# previous version")
        target.unlink()
        bake.write_text("# previous bake version")
        self.assertNotEqual(install(), 0)
        self.assertFalse(target.exists())
        self.assertEqual(bake.read_text(), "# previous bake version")


if __name__ == "__main__":
    unittest.main()
