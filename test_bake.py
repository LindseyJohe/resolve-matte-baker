"""Offline Resolve doubles. Synthetic colored RGB + independently moving alpha."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import BakeMatte as bm

db = bm.db


class BakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for context in (patch.object(db, "ROOT", self.root), patch.object(bm, "prompt", return_value="MagicMask_人物")):
            context.start()
            self.addCleanup(context.stop)
        self.src = self.root / "测试片.mov"
        self.src.write_bytes(b"offline placeholder")
        self.app = app = Mock()
        app.GetCurrentPage.return_value = "color"
        self.p = p = app.GetProjectManager.return_value.GetCurrentProject.return_value
        p.GetUniqueId.return_value = "p"
        p.IsRenderingInProgress.return_value = False
        p.GetRenderJobStatus.return_value = {"JobStatus": "Complete"}
        p.GetRenderCodecs.return_value = {"Apple ProRes 4444": "ProRes4444"}
        p.AddRenderJob.return_value = "only-bake"
        self.tl = tl = p.GetCurrentTimeline.return_value
        tl.GetUniqueId.return_value = "t"
        tl.GetSetting.side_effect = dict(timelineResolutionWidth="96", timelineResolutionHeight="54",
                                        timelineFrameRate="25").get
        tl.GetTrackCount.return_value = 1
        tl.GetIsTrackEnabled.return_value = True
        self.item = item = tl.GetCurrentVideoItem.return_value
        item.GetUniqueId.return_value = "i"
        item.GetClipEnabled.return_value = True
        item.GetStart.return_value = 90010
        item.GetEnd.return_value = 90018
        item.GetDuration.return_value = 8
        item.GetLeftOffset.return_value = 3
        item.GetRightOffset.return_value = 4
        item.GetProperty.return_value = {"ZoomX": 1, "FlipY": False, "Opacity": 100}
        tl.GetItemListInTrack.return_value = [item]
        self.clip = clip = item.GetMediaPoolItem.return_value
        clip.GetUniqueId.return_value = "source"
        clip.GetClipProperty.return_value = {"File Path": str(self.src), "Frames": "15",
            "Resolution": "96 x 54", "FPS": "25.000", "Start TC": "03:01:02:03"}
        self.attached = ["/previous.mov"]
        p.GetMediaPool.return_value.GetClipMatteList.side_effect = lambda clip: list(self.attached)
        self.attach = app.GetMediaStorage.return_value.AddClipMattesToMediaPool
        self.attach.side_effect = self.add
        self.alpha = "if(between(X,8+4*N,35+4*N),255,0)"
        self.tc = "01:00:00:10"
        self.frames = 8
        p.StartRendering.side_effect = self.make_render
        self.bake = bm.Bake(app, lambda x: None)

    def add(self, clip, files):
        self.assertIs(clip, self.clip)
        self.attached.extend(files)
        return True

    def make_render(self, jobs, ui):
        self.assertEqual(jobs, ["only-bake"])
        cfg = self.p.SetRenderSettings.call_args.args[0]
        self.assertEqual((cfg["MarkIn"], cfg["MarkOut"]), (90010, 90017))
        self.assertTrue(cfg["ExportAlpha"])
        path = Path(cfg["TargetDir"]) / (cfg["CustomName"] + ".mov")
        graph = "color=red:s=96x54:r=25,format=yuva444p,geq=lum=95:cb=80:cr=215:a='%s'" % (self.alpha or "255")
        db.command("ffmpeg", "-f", "lavfi", "-i", graph, "-frames:v", self.frames, "-c:v", "prores_ks",
                   "-profile:v", 4, "-pix_fmt", "yuva444p10le" if self.alpha else "yuv444p10le",
                   "-timecode", self.tc, path)
        return True

    def pixels(self):
        path = Path(self.attached[-1])
        raw = bm.media(path, "-vf", "format=gray", "-f", "rawvideo", "pipe:1")
        self.assertEqual(len(raw), 96*54*15)
        return [raw[t*96*54 + 20*96: t*96*54 + 21*96] for t in range(15)]

    def test_magic_mask_preserves_motion_alignment_and_versions(self):
        for i in range(2):
            self.assertIn("已挂载", self.bake.run())
        self.assertIn("MagicMask_人物", self.attached[1])
        self.assertEqual(self.attached[0], "/previous.mov")
        self.assertEqual(len(set(self.attached)), 3)
        rows = self.pixels()
        self.assertTrue(all(max(r) < 5 for r in rows[:3] + rows[-4:]))
        for n, row in enumerate(rows[3:11]):
            self.assertGreater(row[16 + 4*n], 248)
            self.assertLess(row[4 + 4*n], 5)
        self.assertEqual(len(list(self.root.rglob("BakeMatte_*.mov"))), 0)
        self.item.CreateMagicMask.assert_not_called()
        self.item.RegenerateMagicMask.assert_not_called()
        self.item.GetNodeGraph.assert_not_called()
        self.p.DeleteRenderJob.assert_called_with("only-bake")
        self.app.OpenPage.assert_called_with("color")

    def test_soft_inverted_depth_ramp(self):
        bm.prompt.return_value = "Depth_远景"
        self.alpha = "255-X*255/95"
        self.bake.run()
        row = self.pixels()[4]
        self.assertIn("Depth_远景", self.attached[-1])
        for x in (5, 25, 48, 70, 92):
            self.assertAlmostEqual(row[x], 255-x*255/95, delta=5)

    def test_late_entry_with_initially_empty_frames(self):
        self.alpha = "if(gt(N,5)*lt(X,48),255,0)"
        self.bake.run()
        rows = self.pixels()
        self.assertTrue(all(max(row) < 5 for row in rows[:9]))
        self.assertGreater(rows[9][12], 248)
        self.assertGreater(rows[10][12], 248)

    def test_edited_during_bake(self):
        def change(*args):
            result = self.make_render(*args)
            self.attached.append("/new-user-selection.mov")
            return result
        self.p.StartRendering.side_effect = change
        with self.assertRaisesRegex(RuntimeError, "已有遮罩"):
            self.bake.run()
        self.attach.assert_not_called()

    def test_scaled_timeline(self):
        self.clip.GetClipProperty.return_value["Resolution"] = "192 x 108"
        self.bake.run()
        out = db.probe(self.attached[-1])
        self.assertEqual((out["width"], out["height"]), (192, 108))

    def test_missing_alpha(self):
        self.alpha = ""
        with self.assertRaisesRegex(RuntimeError, "没有读到"):
            self.bake.run()
        self.attach.assert_not_called()

    def test_all_white_or_black_even_with_padding(self):
        for value in ("255", "0"):
            self.alpha = value
            with self.assertRaisesRegex(RuntimeError, "无空间变化"):
                self.bake.run()
        self.attach.assert_not_called()

    def test_offset_or_frame_count_mismatch(self):
        self.tc = "01:00:00:11"
        with self.assertRaisesRegex(RuntimeError, "起点"):
            self.bake.run()
        self.frames = 7
        with self.assertRaisesRegex(RuntimeError, "时长"):
            self.bake.run()
        self.attach.assert_not_called()

    def test_overlap_and_retime(self):
        other = Mock()
        other.GetStart.return_value, other.GetEnd.return_value = 90012, 90019
        self.tl.GetItemListInTrack.return_value = [self.item, other]
        with self.assertRaisesRegex(RuntimeError, "叠画"):
            self.bake.run()
        self.item.GetLeftOffset.return_value = 2
        with self.assertRaisesRegex(RuntimeError, "源帧范围"):
            self.bake.run()
        self.p.AddRenderJob.assert_not_called()

    def test_busy_or_cancelled(self):
        self.p.IsRenderingInProgress.return_value = True
        with self.assertRaisesRegex(RuntimeError, "已有渲染"):
            self.bake.run()
        self.p.AddRenderJob.assert_not_called()
        self.p.IsRenderingInProgress.return_value = False
        self.p.GetRenderJobStatus.return_value = {"JobStatus": "Cancelled"}
        self.p.StartRendering.side_effect = None
        with self.assertRaisesRegex(db.Abort, "Cancelled"):
            self.bake.run()
        self.attach.assert_not_called()
        self.p.DeleteRenderJob.assert_called_once_with("only-bake")
        self.p.LoadRenderPreset.assert_called_once()

    def test_drop_frame_timecode(self):
        rate = db.fps("29.97")
        self.assertEqual(bm.tc_frame("00:01:00;02", rate), 1800)
        self.assertEqual(bm.tc_frame("01:00:00;00", rate), 107892)
        self.assertEqual(bm.tc_frame("01:00:00;00", db.fps("59.94")), 215784)
        with self.assertRaises(RuntimeError):
            bm.tc_frame("00:01:00;00", rate)


if __name__ == "__main__":
    unittest.main()
