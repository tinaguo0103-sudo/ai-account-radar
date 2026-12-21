import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import run_douyin_exact_source_stage as stage
from process_lock import directory_lock


class DouyinExactSourceStageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "source_open" / "qa"
        self.folder.mkdir(parents=True)
        self.lock = self.folder / ".source_open_retry.lock"
        self.state = self.root / "editorial_state_machine.json"
        self.state.write_text(json.dumps({"stages": {"source_open": {"candidates": {"qa": {}}}}}))
        (self.root / "shortlist_candidates.json").write_text(json.dumps([{
            "candidate_id": "qa", "primary_adapter": "douyin_cdp_exact_video_v1",
            "exact_url": "https://qa.invalid", "csv_title": "测试",
        }]))

    def invoke(self):
        with patch.object(sys, "argv", ["test", "--out-dir", str(self.root)]), redirect_stdout(io.StringIO()) as out:
            code = stage.main()
        self.assertEqual(code, 1)
        return json.loads(out.getvalue())["results"][0]

    def test_reservation_error_releases_owned_lock(self):
        with patch.object(stage, "reserve_attempt", side_effect=OSError("write failed")), patch("subprocess.run") as run:
            with self.assertRaisesRegex(OSError, "write failed"):
                self.invoke()
            run.assert_not_called()
        self.assertFalse(self.lock.exists())

    def test_active_lock_never_deleted_or_counted_as_attempt(self):
        self.lock.write_text(json.dumps({"pid": os.getpid(), "created_at": time.time()}))
        before = self.state.read_bytes()
        with patch("subprocess.run") as run:
            self.assertTrue(self.invoke()["locked"])
            with directory_lock(self.folder):
                self.lock.write_text("")
                os.utime(self.lock, (1, 1))
                self.assertTrue(self.invoke()["locked"])
            run.assert_not_called()
        self.assertTrue(self.lock.is_file())
        self.assertEqual(before, self.state.read_bytes())

    def test_dead_and_legacy_stale_locks_recovered_and_both_timeouts_bounded(self):
        real_run = subprocess.run

        def isolated_child(command, **options):
            owner = json.loads(self.lock.read_text())
            self.assertEqual(owner["pid"], os.getpid())
            self.assertGreater(owner["created_at"], 0)
            if command[0] == "node" and timeout_stage == "validate":
                capture = self.folder / "cdp_capture"
                capture.mkdir()
                (capture / "source_open.json").write_text("{}")
                return subprocess.CompletedProcess(command, 0)
            self.assertEqual(options["timeout"], 0.05)
            return real_run([sys.executable, "-c", "import time; time.sleep(2)"], **options)

        with patch.object(stage, "OPEN_TIMEOUT_SECONDS", 0.05), patch.object(
            stage, "VALIDATE_TIMEOUT_SECONDS", 0.05,
        ), patch("subprocess.run", side_effect=isolated_child):
            for count, timeout_stage in enumerate(("open", "validate"), start=1):
                if timeout_stage == "open":
                    stale = json.dumps({"pid": 99999999, "created_at": time.time()})
                    sentinel = self.root / "unrelated"
                    sentinel.write_text(stale)
                    self.lock.symlink_to(sentinel)
                else:
                    self.lock.write_text("")
                    os.utime(self.lock, (1, 1))
                self.assertEqual(self.invoke()["timeout_stage"], timeout_stage)
                self.assertFalse(self.lock.exists())
                self.assertEqual(sentinel.read_text(), stale)
                record = json.loads(self.state.read_text())["stages"]["source_open"]["candidates"]["qa"]
                self.assertEqual(record["source_attempt_count"], count)
            self.assertTrue(self.invoke()["bounded_failure"])
