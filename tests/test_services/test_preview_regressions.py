import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from src.services.local_previews import TrialVideoRejected, chroma_flashes, validate_trial_video
from src.services.preview_editor import Beat, Cut, render, speak
from src.services.screen_direction import screen_preview_motion


class PreviewTests(unittest.TestCase):
    def test_trim_avoids_all_flashes_and_rejects_short_gaps(self):
        from src.services.local_previews import _suggest_trim
        self.assertEqual(_suggest_trim([2, 3, 19, 20], 24), (19, 53))
        self.assertEqual(_suggest_trim([2], 16), (16, 46))
        self.assertIsNone(_suggest_trim([2, 5, 8], 10))
        self.assertIsNone(_suggest_trim([], 10))

    def test_pointing_at_metric(self):
        visual = "陈默指向公式里的首日点击事件，过肩近景，电脑屏幕居中"
        self.assertIn("points", screen_preview_motion(visual, 1)[0])
        self.assertIsNone(screen_preview_motion(visual, 2))
        self.assertIsNone(screen_preview_motion("陈默指向电脑屏幕，点击确认，过肩近景", 1))

    def test_manual_trim_requires_current_signature(self):
        from src.services import local_previews as service
        scene = SimpleNamespace(id=5, scene_number=2, image_path="a", dialogue="", visual_description="")
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {
            "src.services.launch_story": SimpleNamespace(trial_prompt=Mock())
        }), patch.object(service, "scene_signature", return_value="current"), patch.object(
            service, "preview_opening", return_value="a"
        ):
            root = Path(folder).resolve()
            path = root / "previews" / ("scene_5_" + "a"*36 + ".mp4")
            path.parent.mkdir()
            path.touch()
            clips = [{"path": str(path), "title": "第二镜"}]
            for signature in (None, "old", "current"):
                path.with_suffix(".source.json").write_text(json.dumps({
                    "rejected": "flash", "trim_signature": signature, "trim_frames": [5, 25]
                }), encoding="utf8")
                self.assertFalse(service.scene_inventory(root, [scene], clips)[0])
                takes, rows = service.scene_inventory(root, [scene], clips, allow_trimming=True)
                self.assertEqual(rows[0]["versions"], 0)
                self.assertEqual(bool(takes), signature == "current")
            self.assertEqual(takes[0]["trim_warning"], "flash")
            self.assertEqual(takes[0]["trim_frames"], [5, 25])

    def test_alternate_piper_package(self):
        voice = Mock()
        with patch.dict(sys.modules, {"piper": None, "piper_tts": SimpleNamespace(PiperVoice=voice)}):
            speak([], None)
        voice.load.assert_called_once()

    def test_global_changes_and_single_cut(self):
        frames = np.zeros((8, 289, 161, 3), dtype=np.uint8)
        frames[::2, :, :, 0] = 255
        self.assertFalse(chroma_flashes(frames))
        frames[:] = 0
        frames[4:, :64, :64, 1] = 255
        self.assertFalse(chroma_flashes(frames))
        frames[5::2] = 0
        self.assertTrue(chroma_flashes(frames))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg")
class RenderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "scene.mp4"
        self.take = "scene/scene.mp4"
        self.rows = [{"path": str(self.path), "take": self.take, "number": 1}]
        frames = np.full((75, 288, 160, 3), 128, dtype=np.uint8)
        for i in range(25, 50):
            frames[i, 64:128, 32:96] = [0, 255, 0] if i//3 % 2 else [255, 0, 255]
        subprocess.run(["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                        "-s", "160x288", "-r", "25", "-i", "-", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", str(self.path)], input=frames.tobytes(), check=True)

    def test_suggested_interval_passes_real_export(self):
        from src.services.local_previews import TrialChromaRejected
        with self.assertRaises(TrialChromaRejected) as rejected:
            validate_trial_video(self.path)
        start, end = rejected.exception.trim_frames
        self.assertTrue(end <= 25 or start >= 50)
        cut = Cut(title="恢复", shots=[Beat(take=self.take, start=start/25, seconds=(end-start)/25)])
        self.assertTrue(Path(render(self.root, self.rows, cut)).is_file())

    def test_reject_before_voice(self):
        with self.assertRaisesRegex(TrialVideoRejected, "色块"):
            validate_trial_video(self.path)
        cut = Cut(title="检查", shots=[Beat(take=self.take, seconds=.8),
                                     Beat(take=self.take, start=1, seconds=1, line="test")])
        with self.assertRaisesRegex(ValueError, "第 2 镜.*1[.].. 秒.*色块"):
            render(self.root, self.rows, cut)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_trim_both_sides(self):
        cut = Cut(title="保留首尾", shots=[Beat(take=self.take, start=start, seconds=.8,
                                             line="test", voice="silent") for start in (0, 2.2)])
        result = render(self.root, self.rows, cut)
        info = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams",
                                                  "-of", "json", result]))
        streams = {s["codec_type"]: s for s in info["streams"]}
        self.assertEqual(int(streams["video"]["nb_frames"]), 40)
        for kind in ("audio", "video"):
            self.assertAlmostEqual(float(streams[kind]["duration"]), 1.6, delta=.04)
