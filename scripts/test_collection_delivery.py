"""使用独立 SQLite、当前批次的临时产物和离线采集输入验证完整交接。"""
from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import daily_pipeline as pipeline
import douyin_video_understanding_producer as producer
import run_daily_workflow as workflow
import website_publisher_client as publisher
import wechat_public_fulltext_source as wechat
from collection_process import run_collection
from daily_workflow import DailyWorkflow
from jsonl_input import read_jsonl
from source_assembly import SourcePackageError, _read_jsonl
from source_control import SourceControl


RUN = "run_20261006_123456"
DATE = "2026-10-06"
URL = "https://mp.weixin.qq.com/s/qa123"


class CollectionDeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.state = self.root / "state"
        self.run = self.root / RUN
        self.seen = self.state / "wechat_public_fulltext_seen.json"
        self.source_db = self.state / "source_control.sqlite3"
        self.config = self.root / "wechat.json"
        self.workflow_args = [
            "run_daily_workflow.py", "--run-id", RUN, "--business-date", DATE,
            "--artifact-root", str(self.root), "--video-mode", "disabled",
        ]

    def wechat_fixture(self):
        accounts = [
            {"record_id": f"qa{i}", "display_name": f"测试账号{i}", "platform": "微信公众号",
             "homepage_url": (self.root / f"offline-{i}").as_uri()}
            for i in range(21)
        ]
        SourceControl(self.source_db).import_accounts(accounts)
        self.config.write_text(json.dumps({"sources": [
            {"account_name": row["display_name"], "source_id": "feishu_" + row["record_id"],
             "discovery_url": row["homepage_url"]} for row in accounts
        ]}))
        raw = self.root / "raw"
        raw.write_text("测试正文\u2028测试换行" * 100)
        item = Namespace(
            source_type="公众号文章", platform="微信公众号", account_name="测试账号0",
            content_title="隔离测试标题", content_url=URL, content_shape="长文",
            body_or_transcript=raw.read_text(), summary_or_description="正文摘要",
            published_at=DATE + "T00:00:00+08:00", raw_payload_path=str(raw),
            fetch_method="wechat_public_html_js_content", fetch_status="success",
            failure_reason="", content_fingerprint="qa-fixture-only",
        )
        page = f'<article class="article" data-account="测试账号0"><a class="article-title" href="{URL}">隔离测试标题</a></article>'
        argv = [
            "wechat_public_fulltext_source.py", "--config", str(self.config), "--run-id", RUN,
            "--artifact-root", str(self.root), "--defer-seen",
        ]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(wechat, "fetch_text", return_value=page),
            mock.patch.object(wechat, "resolve_wechat", return_value=[item]),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(wechat.main(), 4)
        self.assertGreater(len(stdout.getvalue()), 4000)
        self.assertFalse(self.seen.exists())
        return json.loads(stdout.getvalue())

    def test_partial_wechat_replayed_after_sampler_failure_then_recalled(self):
        result = self.wechat_fixture()
        self.assertEqual(result["rows"], 1)
        offline = ["--no-fetch-aihot", "--no-fetch-douyin", "--wechat-public-config", str(self.config)]
        first = [
            "daily_pipeline.py", "--artifact-root", str(self.root), "--run-id", RUN,
            "--fetch-wechat-public-fulltext", "--defer-editorial", *offline,
        ]
        run_step = pipeline.run_step

        def fail_sampler(name, command, **options):
            if command[1].endswith("content_sampler.py"):
                return {"name": name, "returncode": 9, "stderr": "sampler_failed"}
            return run_step(name, command, **options)

        with (
            mock.patch.object(sys, "argv", first),
            mock.patch.object(pipeline, "run_step", side_effect=fail_sampler),
            mock.patch.object(pipeline, "load_local_env"),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(pipeline.main(), 9)
        self.assertFalse(self.seen.exists())

        def offline_collection(command, **options):
            self.assertEqual(command[command.index("--artifact-root") + 1], str(self.root))
            self.assertEqual(command[command.index("--source-db") + 1], str(self.source_db))
            env = dict(os.environ, AI_ACCOUNT_RADAR_ENV_FILE=os.devnull, PYTHONDONTWRITEBYTECODE="1")
            return run_collection(command + offline, env=env, **options)

        with (
            mock.patch.object(sys, "argv", self.workflow_args),
            mock.patch.object(workflow, "run_collection", side_effect=offline_collection),
            mock.patch.object(workflow, "publish_terminal", side_effect=AssertionError("unexpected publish")),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(workflow.main(), 0, stdout.getvalue())
        self.assertEqual(pipeline.today10_count(self.run / "today_10_topics.csv"), 0)
        self.assertEqual(len(pipeline.read_collection_csv(self.run / "content_items.csv")), 1)
        checkpoint = json.loads((self.run / "workflow_collection.json").read_text())
        self.assertEqual(checkpoint["status"], "completed_with_failures")
        self.assertEqual(checkpoint["configured_account_status"], "completed_empty")
        self.assertEqual(checkpoint["source_failure_count"], 20)
        self.assertEqual(checkpoint["today_new_promotion"]["promoted_count"], 1)
        candidate, = checkpoint["candidates"]
        self.assertEqual(candidate["first_run_id"], RUN)
        self.assertNotIn("discovery_source", candidate)
        self.assertEqual(candidate["source_url"], URL)
        self.assertIn("\u2028", candidate["source_summary"])
        self.assertEqual(json.loads(self.seen.read_text())["urls"][URL]["first_run_id"], RUN)
        self.assertEqual(len(list((self.root / "logs").glob("daily_pipeline_*.json"))), 1)
        self.assertTrue((self.run / "sources/douyin/source_plan_config.json").is_file())
        flow = DailyWorkflow(self.state / "daily_workflow.sqlite3")
        self.addCleanup(flow.db.close)
        stage = flow.stage(RUN, "collection_enrichment")
        self.assertEqual(stage["status"], "completed_with_failures")
        self.assertEqual(len(stage["payload"]["candidates"]), 1)

    def test_recalled_douyin_count_is_independent_of_wechat_failure(self):
        source = self.run / "sources/current_run_rows.jsonl"
        source.parent.mkdir(parents=True)
        source.write_text(json.dumps({
            "内容链接": "https://www.douyin.com/video/12345678901", "内容标题": "隔离测试视频",
            "候选时态": "today_new", "运行批次": RUN, "首次发现批次": RUN,
        }))
        collection = workflow.merge_exact_today_new_rows({
            "run_id": RUN, "content_items": [], "candidates": [],
            "configured_account_status": "completed_empty",
            "source_runs": [{"source": "douyin", "status": "completed"}, {"source": "wechat", "status": "failed"}],
        }, run_dir=self.run, run_id=RUN)
        merged = workflow.merge_video_discovery_checkpoint(collection, {
            "status": "completed", "candidates": [], "source_ledger": [
                {"source": "recommendation", "status": "completed_empty"},
                {"source": "dynamic_search", "status": "completed_empty"},
            ],
        }, run_id=RUN)
        enriched = workflow.enrich(Namespace(run_id=RUN, video_mode="disabled", qa_frozen_packages=None), merged)
        configured = enriched["source_ledger"][0]
        self.assertEqual((configured["status"], configured["discovered_count"]), ("completed", 1))
        self.assertTrue(workflow.collection_has_failures(enriched))

    def test_whole_source_failure_exits_nonzero_but_hands_off_usable_rows(self):
        wechat_result = self.wechat_fixture()
        args = Namespace(run_id=RUN, business_date=DATE, source_db=self.source_db, artifact_root=self.root,
                         adopt_collected_artifacts=None, collection_fixture=None, source_package=None)

        def offline_step(name, command, **options):
            script = Path(command[1]).name
            if script == "wechat_public_fulltext_source.py":
                return {"name": name, "returncode": 4, "stdout": json.dumps(wechat_result)}
            if script == "content_sampler.py":
                sources = [{"source": "aihot_daily", "status": "failed", "attempted": True}] if failed == "aihot" else []
                (self.run / "content_sampler_log.json").write_text(json.dumps({"items": 1, "source_runs": sources}))
                (self.run / "content_items.csv").write_text(f"内容链接\n{URL}\n")
                (self.run / "today_10_topics.csv").write_text("内容链接\n" + (URL if candidates else ""))
            else:
                self.assertEqual(script, "editorial_skill_runner.py")
                self.assertFalse(defer)
            return {"name": name, "returncode": 0}

        for failed, defer, candidates in [
            ("douyin", False, True), ("douyin", True, True), ("aihot", True, False), ("", True, True),
        ]:
            argv = ["daily_pipeline.py", "--run-id", RUN, "--artifact-root", str(self.root),
                    "--fetch-wechat-public-fulltext", "--wechat-public-config", str(self.config)]
            argv.extend(["--douyin-cdp", "offline"] if failed == "douyin" else ["--no-fetch-douyin"])
            if failed != "aihot":
                argv.append("--no-fetch-aihot")
            if defer:
                argv.append("--defer-editorial")
            with (
                self.subTest(failed=failed, defer=defer, candidates=candidates),
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(pipeline, "load_local_env"),
                mock.patch.object(pipeline, "run_step", side_effect=offline_step),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                code = pipeline.main()
                report = json.loads(stdout.getvalue())
                self.assertEqual(code, 4 if failed else 0)
                self.assertFalse(report["ok"])
                self.assertFalse(json.loads(Path(report["log"]).read_text())["ok"])
                self.assertEqual(report["collection_status"], "completed_with_failures")
                self.assertEqual(report["downstream_usable"], candidates)
                if defer:
                    result = subprocess.CompletedProcess([], code, stdout.getvalue())
                    with mock.patch.object(workflow, "run_collection", return_value=result):
                        collection = workflow.collect(args)
                    self.assertEqual(collection["status"], "completed_with_failures")
                    self.assertEqual(collection["candidates"][0]["source_url"], URL)

    def test_failed_collection_cannot_handoff_without_exact_usable_result(self):
        args = Namespace(run_id=RUN, business_date=DATE, source_db=self.source_db, artifact_root=self.root,
                         adopt_collected_artifacts=None, collection_fixture=None, source_package=None)
        report = {"run_id": RUN, "run_output_dir": str(self.run), "collection_status": "completed_with_failures",
                  "downstream_usable": True, "whole_source_failed": True}
        for code, overrides in [(9, {}), (4, {"downstream_usable": False}), (4, {"run_id": None}),
                                (4, {"run_output_dir": str(self.root / "other")}), (4, {"collection_status": "failed"})]:
            result = subprocess.CompletedProcess([], code, json.dumps({**report, **overrides}))
            with self.subTest(code=code, overrides=overrides), mock.patch.object(workflow, "run_collection", return_value=result):
                with self.assertRaises(RuntimeError):
                    workflow.collect(args)

    def test_jsonl_preserves_text_and_reports_physical_lines_and_missing_inputs(self):
        source = self.root / "manual.jsonl"
        missing = self.root / "missing.jsonl"
        row = {"内容链接": URL, "内容标题": "甲\u2028乙\u2029丙\u0085丁"}
        source.write_text(json.dumps(row, ensure_ascii=False) + "\r\n")
        self.assertEqual(_read_jsonl(source, "bad_package"), [row])
        with source.open("ab") as handle:
            handle.write(b"bad\n\n[]\n\xff\n")
        with self.assertRaisesRegex(SourcePackageError, "bad_package"):
            _read_jsonl(source, "bad_package")
        issues = []
        output = pipeline.combine_manual_jsonl([source, missing], self.root / "all.jsonl", issues)
        self.assertEqual(read_jsonl(output, []), [row])
        self.assertEqual(issues[0]["line_numbers"], [2, 4, 5])
        self.assertEqual(issues[0]["count"], 3)
        self.assertEqual(issues[1]["reason"], "missing_file")
        self.assertEqual(issues[1]["path"], str(missing))
        report = pipeline.downstream_usability_report([], self.run, 1, self.root / "probe", jsonl_issues=issues)
        self.assertEqual(report["collection_status"], "completed_with_failures")
        self.assertTrue(report["downstream_usable"])

    def test_source_failure_reaches_terminal_with_no_item_failure(self):
        for index, row in enumerate([
            {"source": "aihot_daily", "status": "failed"},
            {"source": "wechat", "status": "blocked"},
            {"source": "douyin", "status": "partial", "failed_count": 1},
        ]):
            report = pipeline.downstream_usability_report([], self.run, 2, self.root / "probe", source_outcomes=[row])
            self.assertEqual(report["collection_status"], "completed_with_failures")
            self.assertEqual(report["source_failure_count"], 1)
            flow = DailyWorkflow(self.root / f"workflow-{index}.sqlite3")
            self.addCleanup(flow.db.close)
            flow.begin(RUN, DATE)
            flow.commit_stage(RUN, "collection_enrichment", {"source_runs": [row], "item_failures": []}, "completed")
            flow.complete(RUN, "completed", RUN)
            self.assertEqual(flow.read_run(RUN)["run"]["status"], "completed_with_failures")

    def test_pipeline_timeout_reaps_process_and_releases_workflow_lock(self):
        pid_path = self.root / "pid"
        sleeper = (
            "import os,time,pathlib,signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid())); time.sleep(60)"
        )
        parent = (
            "from collection_process import install_termination_handler,run_collection; "
            "install_termination_handler(); "
            f"run_collection([{sys.executable!r}, '-c', {sleeper!r}], timeout=30, grace=0.1)"
        )

        def stall(_command, **options):
            self.assertGreater(options["timeout"], 0)
            return run_collection([sys.executable, "-c", parent], timeout=1, cwd=Path(__file__).parent)

        with (
            mock.patch.object(sys, "argv", self.workflow_args),
            mock.patch.object(workflow, "run_collection", side_effect=stall),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(workflow.main(), 2)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_path.read_text()), 0)
        handoff = json.loads((self.run / "workflow_handoff.json").read_text())
        self.assertEqual(handoff["error"], "collection_pipeline_timeout")
        self.assertEqual(handoff["status"], "failed_recoverable")
        lock = workflow.WorkflowExecutionLock(self.state / "daily_workflow.sqlite3")
        self.addCleanup(lock.release)
        self.assertTrue(lock.acquire())

    def test_timed_out_douyin_without_other_output_is_not_success(self):
        SourceControl(self.source_db).import_accounts([{
            "record_id": "qa", "display_name": "测试账号", "platform": "抖音",
            "homepage_url": "https://www.douyin.com/user/qa",
        }])
        argv = [
            "daily_pipeline.py", "--run-id", RUN, "--artifact-root", str(self.root),
            "--no-fetch-aihot", "--defer-editorial", "--douyin-cdp", "http://127.0.0.1:9333",
        ]

        def timeout_probe(command, **options):
            if command[0] == "node":
                for key, target in (
                    ("--artifact-root", self.root), ("--source-db", self.source_db),
                    ("--seen-ledger", self.state / "douyin_seen_items.json"),
                    ("--lifecycle-ledger", self.state / "douyin_candidate_lifecycle.json"),
                ):
                    self.assertEqual(Path(command[command.index(key) + 1]), target)
                raise subprocess.TimeoutExpired("node", options["timeout"])
            self.assertIn("--no-fetch-aihot", command)
            return run_collection(command, **options)

        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(pipeline, "load_local_env"),
            mock.patch.object(pipeline, "run_collection", side_effect=timeout_probe),
            redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(pipeline.main(), 1)
        report = workflow.last_json_object(stdout.getvalue())
        self.assertEqual(report["collection_status"], "completed_with_failures")
        self.assertFalse(report["downstream_usable"])
        self.assertEqual(report["source_failure_count"], 1)
        self.assertIn("collection_step_timeout", report["isolated_source_failures"][0]["reason"])

    def test_discovery_and_media_timeouts_are_typed(self):
        with mock.patch.object(producer, "run_collection", side_effect=subprocess.TimeoutExpired("node", 1)):
            with self.assertRaisesRegex(producer.ProducerError, "video_discovery_timeout"):
                producer.load_discovery_payload(Namespace(video_mode="normal", cdp="offline"), RUN, self.root)
            with self.assertRaisesRegex(producer.ProducerError, "media_resolution_timeout"):
                producer.run_video_collection(["node"], "media_resolution")
        failure = json.loads((self.run / "video_producer/discovery.failure.json").read_text())
        self.assertEqual(failure["failure"], "video_discovery_timeout")

    def test_large_csv_and_publisher_config_use_explicit_artifact_root(self):
        self.state.mkdir()
        config = self.state / "website_publisher.json"
        config.write_text(json.dumps({"website_url": "https://qa.invalid", "authority_identity": "qa", "app_bearer": "qa"}))
        with mock.patch.dict(os.environ, {"WEBSITE_PUBLISHER_CONFIG": ""}):
            self.assertEqual(publisher.load_config(self.root)["authority_identity"], "qa")
        with mock.patch.dict(os.environ, {"WEBSITE_PUBLISHER_CONFIG": str(config)}):
            self.assertEqual(publisher.config_path(self.root / "other"), config)
        previous = csv.field_size_limit()
        body = "文" * 150000
        csv_path = self.root / "content_items.csv"
        csv_path.write_text(f"正文\n{body}\n")
        self.assertEqual(pipeline.read_collection_csv(csv_path), [{"正文": body}])
        self.assertEqual(csv.field_size_limit(), previous)


if __name__ == "__main__":
    unittest.main()
