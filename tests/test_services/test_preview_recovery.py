import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import recover_preview_api as recovery
from src.services import local_previews as service


class RecoveryTests(unittest.TestCase):
    def test_only_project_dev_api_matches(self):
        process = Mock()
        process.exe.return_value = sys.executable
        process.cwd.return_value = str(recovery.ROOT)
        process.cmdline.return_value = [sys.executable, *recovery.ARGS, "--no-access-log"]
        self.assertTrue(recovery.matches(process))
        process.cwd.return_value = str(recovery.ROOT.parent)
        self.assertFalse(recovery.matches(process))
        process.cwd.return_value = str(recovery.ROOT)
        process.cmdline.return_value += ["--reload"]
        self.assertFalse(recovery.matches(process))

    def test_failed_probe_preserves_api(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(recovery, "ROOT", Path(tmp)), \
                patch.object(recovery, "listener") as active, patch.object(recovery.subprocess, "Popen") as spawn, \
                patch.object(recovery, "wait_ready", side_effect=RuntimeError("startup")):
            spawn.return_value.poll.return_value = None
            with self.assertRaisesRegex(RuntimeError, "startup"):
                recovery.restart()
            active.return_value.terminate.assert_not_called()
            spawn.return_value.terminate.assert_called_once()

    def test_current_rules_restore_eight_not_sixteen(self):
        scenes = [SimpleNamespace(id=i, scene_number=i, image_path="a", dialogue="", visual_description="")
                  for i in range(1, 17)]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {
            "src.services.launch_story": SimpleNamespace(trial_prompt=Mock())
        }), patch.object(service, "preview_opening", return_value="a"):
            root = Path(tmp).resolve()
            folder = root / "previews"
            folder.mkdir()
            for i in range(1, 11):
                path = folder / (f"scene_{i}_" + "a"*36 + ".mp4")
                path.write_bytes(b"test")
                meta = '{"signature":"new"}' if i <= 8 else '{"signature":"stale"}'
                if i == 10:
                    meta = '{"signature":"new","rejected":"bad"}'
                path.with_suffix(".source.json").write_text(meta)
            for version, count in (("legacy", 0), ("new", 8)):
                clips = service.preview_catalog(root, {s.id:s.scene_number for s in scenes})
                with patch.object(service, "scene_signature", return_value=version):
                    takes, rows = service.scene_inventory(root, scenes, clips, allow_trimming=True)
                self.assertEqual(len(rows), 16)
                self.assertEqual(sum(r["versions"] > 0 for r in rows), count)
                self.assertEqual(sorted(t["number"] for t in takes), list(range(1, count+1)))
