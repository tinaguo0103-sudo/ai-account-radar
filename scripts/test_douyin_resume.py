"""在临时 SQLite 和本地 HTTP 端点验证人工确认，只替换浏览器和拉起动作。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import resume_douyin_risk_run as resume
import source_control_http as control
from source_control import SourceControl
from test_source_control import account

RUN = "run_20261213_080000"
PROFILE = control.CANONICAL_PROFILE_IDENTITY
VERIFIED = {"ok": True, "status": "session_verified", "login_state": "logged_in", "returncode": 0}


class DouyinResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.service = SourceControl(self.root / "state/source_control.sqlite3")
        accounts = self.service.import_accounts([account(1), account(2)])["accounts"]
        self.paused = self.service.record_douyin_checkpoint(RUN, PROFILE, [
            {"source_id": accounts[0]["source_id"], "status": "completed", "artifact_count": 1,
             "artifact_sha256": "a" * 64, "ordinal": 0},
            {"source_id": accounts[1]["source_id"], "status": "not_attempted_waiting_manual_verification",
             "ordinal": 1},
        ], risk_status="waiting_manual_verification", risk_reason="verification_required")
        self.config = self.root / RUN / "sources/douyin/source_plan_config.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text("{}")

        class Handler(control.Handler):
            service = self.service
            artifact_root = self.root
            request_counts = {}

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.preflight = self.enterContext(mock.patch.object(control, "run_preflight", return_value=VERIFIED))
        self.popen = self.enterContext(mock.patch.object(control.subprocess, "Popen"))
        self.popen.return_value.pid = 1234

    def confirm(self, run_id=RUN):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=6)
        try:
            conn.request("POST", "/v1/douyin-risk/confirm-verification", json.dumps({"run_id": run_id}),
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_concurrent_confirmation_claims_once_and_preserves_completed(self):
        barrier = threading.Barrier(2, timeout=4)
        def verified():
            barrier.wait()
            return VERIFIED
        self.preflight.side_effect = verified
        with ThreadPoolExecutor(2) as pool:
            results = sorted(pool.map(self.confirm, [RUN, RUN]))
        self.assertEqual([status for status, _ in results], [200, 409])
        self.assertTrue(results[0][1]["claimed"])
        self.assertEqual(results[0][1]["resume"]["process_id"], 1234)
        self.assertEqual(results[1][1]["error"], "douyin_risk_not_waiting")
        current = self.service.get_douyin_risk_state(RUN)
        self.assertEqual(current["state"]["status"], "resume_ready")
        self.assertEqual(current["checkpoints"][0], self.paused["checkpoints"][0])
        self.assertEqual(current["checkpoints"][1]["status"], "pending")
        self.assertEqual(self.confirm()[0], 409)
        self.assertEqual(self.preflight.call_count, 2)
        self.popen.assert_called_once()

    def test_failed_start_rolls_back_for_retry(self):
        self.popen.side_effect = OSError("cannot start")
        self.assertEqual(self.confirm(), (503, {"error": "douyin_resume_start_failed"}))
        self.assertEqual(self.service.get_douyin_risk_state(RUN), self.paused)
        self.popen.side_effect = None
        self.assertEqual(self.confirm()[0], 200)
        self.assertEqual(self.popen.call_count, 2)

    def test_ignored_claim_does_not_resume_or_reset_checkpoints(self):
        with self.service.connect() as db:
            db.execute("""CREATE TRIGGER ignore_claim BEFORE UPDATE ON douyin_risk_state
                          BEGIN SELECT RAISE(IGNORE); END""")
        status, result = self.confirm()
        self.assertEqual(status, 200)
        self.assertFalse(result["claimed"])
        self.popen.assert_not_called()
        self.assertEqual(self.service.get_douyin_risk_state(RUN), self.paused)

    def test_non_waiting_and_other_run_never_reach_preflight(self):
        self.assertEqual(self.confirm("run_20261214_080000")[0], 409)
        self.assertEqual(self.confirm("")[0], 409)
        for status in ["running", "resume_ready", "resuming", "completed"]:
            self.service.record_douyin_checkpoint(RUN, PROFILE, [], risk_status=status)
            self.assertEqual(self.confirm()[0], 409)
        self.preflight.assert_not_called()
        self.popen.assert_not_called()

    def test_preflight_cannot_replace_new_run(self):
        other = "run_20261214_080000"
        def switch_run():
            self.service.record_douyin_checkpoint(other, PROFILE, [], risk_status="waiting_manual_verification")
            return VERIFIED
        self.preflight.side_effect = switch_run
        self.assertEqual(self.confirm(), (409, {"error": "douyin_risk_run_mismatch"}))
        self.assertEqual(self.service.get_douyin_risk_state(other)["state"]["status"], "waiting_manual_verification")
        self.popen.assert_not_called()

    def test_failed_preflight_does_not_claim(self):
        for failure in [
            dict(VERIFIED, ok=False), dict(VERIFIED, returncode=4), dict(VERIFIED, login_state="logged_out"),
            {"ok": False, "status": "login_preflight_timeout", "login_state": "indeterminate"},
        ]:
            self.preflight.return_value = failure
            status, result = self.confirm()
            self.assertEqual(status, 200)
            self.assertFalse(result["claimed"])
            self.assertFalse(result["preflight"]["ok"])
            self.assertEqual(result["preflight"]["status"], failure["status"])
            self.assertEqual(self.service.get_douyin_risk_state(RUN), self.paused)
        self.popen.assert_not_called()

    def test_claimed_run_passes_isolated_root_to_probe(self):
        self.assertEqual(self.confirm()[0], 200)
        argv = self.popen.call_args.args[0][1:]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(
            resume, "run_collection", return_value=subprocess.CompletedProcess([], 0),
        ) as runner:
            self.assertEqual(resume.main(), 0)
        command = runner.call_args.args[0]
        self.assertEqual(command[command.index("--config") + 1], str(self.config))
        self.assertEqual(command[command.index("--source-db") + 1], str(self.service.path))
        self.assertEqual(command[command.index("--artifact-root") + 1], str(self.root))
        self.assertEqual(runner.call_args.kwargs["env"]["AI_ACCOUNT_RADAR_RUN_ID"], RUN)
        self.assertEqual(runner.call_args.kwargs["timeout"], resume.DOUYIN_TIMEOUT)
