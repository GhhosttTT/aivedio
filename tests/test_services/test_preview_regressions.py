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


@unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
class EditGridQualityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "beat.mp4"

    def encode(self, flashes=(), *, count=50, global_change=False):
        frames = np.full((count, 288, 160, 3), 120, dtype=np.uint8)
        for index in flashes:
            if global_change:
                frames[index] = [30, 230, 20]
            else:
                frames[index, 64:128, 32:96] = [0, 255, 0]
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                        "-s", "160x288", "-r", "25", "-i", "-", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", str(self.path)], input=frames.tobytes(), check=True)

    def test_single_frame_chroma_defects_are_found_on_the_actual_edit_grid(self):
        from src.services.local_previews import TrialChromaRejected
        for frame in (2, 9, 17, 29, 42, 47):
            with self.subTest(frame=frame):
                self.encode([frame])
                with self.assertRaises(TrialChromaRejected) as rejected:
                    validate_trial_video(self.path)
                self.assertIn(f"{frame/25:.2f}", str(rejected.exception))
                start, end = rejected.exception.trim_frames
                self.assertFalse(start <= frame < end)
                validate_trial_video(self.path, start=start/25, seconds=(end-start)/25)

    def test_subrange_reports_time_relative_to_the_source(self):
        self.encode([27])
        validate_trial_video(self.path, seconds=1)
        with self.assertRaisesRegex(TrialVideoRejected, r"1\.08 秒"):
            validate_trial_video(self.path, start=0.8, seconds=0.8)

    def test_global_changes_and_hard_cuts_are_still_permitted(self):
        self.encode([12, 13, 14, 27, 31], global_change=True)
        validate_trial_video(self.path)
        self.encode(range(13, 50))
        validate_trial_video(self.path)

    def test_70ms_or_more_of_missing_footage_cannot_be_hidden_by_downsampling(self):
        self.encode(count=23)
        with self.assertRaisesRegex(TrialVideoRejected, "提前结束"):
            validate_trial_video(self.path, seconds=1)

    def test_refuse_source_that_was_only_checked_for_its_first_thirty_seconds(self):
        self.encode(count=755)
        with self.assertRaisesRegex(TrialVideoRejected, "30 秒"):
            validate_trial_video(self.path)


class LocalFlashWindowTests(unittest.TestCase):
    def test_reversible_glitches_do_not_depend_on_sampling_phase_or_buffer_boundary(self):
        from src.services.local_previews import _edit_grid_flashes
        for length in range(1, 7):
            for before in (3, 4, 5, 45, 46, 47, 48, 49):
                with self.subTest(length=length, before=before):
                    frames = np.full((62, 48, 48, 3), 120, dtype=np.uint8)
                    frames[before:before+length, 16:32, 16:32] = [0, 255, 0]
                    hits, _ = _edit_grid_flashes(frames)
                    self.assertIn(before, hits)
                    self.assertIn(before+length-1, hits)

    def test_ordinary_light_change_and_a_stable_new_object_are_not_flashes(self):
        from src.services.local_previews import _edit_grid_flashes
        rgb = np.full((80, 144, 80, 3), 120, dtype=np.uint8)
        rgb[8:15] = 230
        rgb[45:, 16:48, 16:48] = [0, 255, 0]
        self.assertFalse(_edit_grid_flashes(rgb)[0])
