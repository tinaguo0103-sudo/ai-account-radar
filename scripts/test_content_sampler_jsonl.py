"""验证本地采样入口的真实 JSONL、SQLite 和 CSV 产物。"""
import csv
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import content_sampler
from source_control import SourceControl


class SamplerInputTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.manual = self.root / "manual.jsonl"
        self.run_id = "run_20261213_080000"
        self.run_dir = self.root / self.run_id

    def sample(self):
        result = subprocess.run([
            sys.executable, str(Path(__file__).with_name("content_sampler.py")),
            "--artifact-root", str(self.root), "--run-id", self.run_id, "--manual", str(self.manual),
            "--no-fetch-aihot", "--source-id", "manual_only",
        ], text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "state/source_control.sqlite3").is_file())
        log = json.loads((self.run_dir / "content_sampler_log.json").read_text())
        self.assertEqual(log, json.loads(result.stdout))
        return log

    def test_physical_lines_keep_valid_rows_and_report_corruption(self):
        text = "段落一\u2028段落二\u2029段落三\x85结尾"
        first = json.dumps({"内容标题": "首条", "正文/字幕/简介片段": text}, ensure_ascii=False).encode()
        last = json.dumps({"内容标题": "末条"}, ensure_ascii=False).encode()
        self.manual.write_bytes(b"\r\n".join([first, b"", b"{broken", b"[]", b"\xff", last]))
        log = self.sample()
        self.assertEqual(log["status"], "completed_with_failures")
        self.assertEqual(log["jsonl_issues"], [{
            "path": str(self.manual), "reason": "invalid_jsonl", "count": 3, "line_numbers": [3, 4, 5],
        }])
        with (self.run_dir / "content_items.csv").open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([row["内容标题"] for row in rows], ["首条", "末条"])
        self.assertEqual(rows[0]["正文/字幕/简介片段"], text)

    def test_missing_input_differs_from_empty_input(self):
        missing = self.sample()
        self.assertEqual(missing["status"], "completed_with_failures")
        self.assertEqual(missing["jsonl_issues"], [{
            "path": str(self.manual), "reason": "missing_file", "count": 1, "line_numbers": [],
        }])
        self.manual.touch()
        empty = self.sample()
        self.assertEqual(empty["status"], "completed")
        self.assertEqual(empty["jsonl_issues"], [])
        self.assertEqual(empty["items"], 0)

    def test_aihot_network_failure_differs_from_intentional_no_fetch(self):
        self.manual.touch()
        sources = [{"id": key, "account_name": key, "source_type": "AIHOT热点",
                    "source_control_id": f"feishu_{key}", "url": f"https://fixture.invalid/{key}"}
                   for key in ("aihot_selected", "aihot_daily")]
        SourceControl(self.root / "state/source_control.sqlite3").import_accounts([
            {**item, "record_id": item["id"], "platform": "AIHOT"} for item in sources
        ])
        argv = ["content_sampler.py", "--artifact-root", str(self.root), "--run-id", self.run_id,
                "--manual", str(self.manual)]
        for flags, status, expected, calls in [
            ([], "completed_with_failures", "failed", 2),
            (["--no-fetch-aihot"], "completed", "not_attempted", 0),
        ]:
            with mock.patch.object(content_sampler, "urlopen", side_effect=TimeoutError) as fetch, \
                    mock.patch.object(content_sampler, "load_json", return_value={"sources": sources}), \
                    mock.patch.object(sys, "argv", argv + flags), redirect_stdout(io.StringIO()):
                self.assertEqual(content_sampler.main(), 0)
            log = json.loads((self.run_dir / "content_sampler_log.json").read_text())
            self.assertEqual(log["status"], status)
            self.assertEqual([row["status"] for row in log["source_runs"]], [expected, expected])
            self.assertEqual(fetch.call_count, calls)
