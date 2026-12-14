from __future__ import annotations

import json
import hashlib
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import douyin_video_understanding_producer as producer
from daily_workflow import DailyWorkflow
from run_daily_workflow import (
    collect_with_checkpoint,
    merge_exact_today_new_rows,
    normalize_page_owned_facts,
    prepare_replay_inputs,
)


class TodayHotspotRecallTest(unittest.TestCase):
    def test_replay_inputs_materialize_complete_public_contract_before_db(self):
        run_id = "run_20260801_080215"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = root / "inputs"
            output = root / "artifacts"
            files = {
                "collection_checkpoint": "workflow_collection.json",
                "today_new_rows": "current_run_rows.jsonl",
                "discovery_checkpoint": "discovery.json",
                "video_packages": "packages.json",
                "editorial_result": "editorial_result.json",
                "scripts_result": "scripts_result.json",
            }
            inputs.mkdir()
            entries = []
            for role, name in files.items():
                data = (role + "\n").encode()
                (inputs / name).write_bytes(data)
                entries.append({
                    "role": role, "path": name,
                    "sha256": hashlib.sha256(data).hexdigest(),
                })
            (inputs / "manifest.json").write_text(json.dumps({
                "schema_version": 1, "run_id": run_id,
                "business_date": "2026-08-01", "files": entries,
            }))
            args = Namespace(
                replay_inputs=str(inputs), artifact_root=str(output), run_id=run_id,
                business_date="2026-08-01", editorial_result_file="",
                scripts_result_file="",
            )
            prepare_replay_inputs(args)
            run_dir = output / run_id
            self.assertEqual(
                (run_dir / "video_producer/discovery.json").read_bytes(),
                (inputs / "discovery.json").read_bytes(),
            )
            self.assertEqual(args.editorial_result_file, str((inputs / "editorial_result.json").resolve()))
            self.assertEqual(args.scripts_result_file, "")
            self.assertFalse((root / "workflow.sqlite3").exists())

    def test_replay_inputs_reject_incomplete_manifest_without_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "manifest.json").write_text(json.dumps({
                "schema_version": 1, "run_id": "run_20260801_080215",
                "business_date": "2026-08-01",
                "files": [],
            }))
            args = Namespace(
                replay_inputs=str(inputs), artifact_root=str(root / "artifacts"),
                run_id="run_20260801_080215", business_date="2026-08-01",
                editorial_result_file="", scripts_result_file="",
            )
            with self.assertRaisesRegex(Exception, "replay_input_missing"):
                prepare_replay_inputs(args)
            self.assertFalse((root / "artifacts").exists())

    def test_checkpoint_recovery_promotes_today_new_without_mutating_checkpoint(self):
        run_id = "run_20260801_080215"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / run_id
            (run_dir / "sources").mkdir(parents=True)
            checkpoint = {
                "run_id": run_id,
                "business_date": "2026-08-01",
                "content_items": [{"id": "existing", "source_url": "https://example.com/old"}],
                "candidates": [],
            }
            checkpoint_path = run_dir / "workflow_collection.json"
            checkpoint_path.write_text(
                json.dumps(checkpoint, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            original = checkpoint_path.read_bytes()
            row = {
                "候选时态": "today_new",
                "首次发现批次": run_id,
                "运行批次": run_id,
                "内容标题": "DeepSeek V4 正式版",
                "内容链接": "https://www.douyin.com/video/1",
            }
            (run_dir / "sources" / "current_run_rows.jsonl").write_text(
                json.dumps(row, ensure_ascii=False), encoding="utf-8",
            )
            workflow_db = root / "workflow.sqlite3"
            workflow = DailyWorkflow(workflow_db)
            workflow.begin(run_id, "2026-08-01")
            workflow.commit_stage(run_id, "collection_enrichment", checkpoint, "completed")
            workflow.db.close()

            recovered = collect_with_checkpoint(Namespace(
                artifact_root=str(root), run_id=run_id, business_date="2026-08-01",
                workflow_db=workflow_db,
            ))
            normal = merge_exact_today_new_rows(
                checkpoint, run_dir=run_dir, run_id=run_id,
            )

            self.assertEqual(checkpoint_path.read_bytes(), original)
            self.assertEqual(recovered, normal)
            self.assertEqual(recovered["today_new_promotion"]["encountered_count"], 1)
            self.assertEqual(recovered["today_new_promotion"]["promoted_count"], 1)
            self.assertEqual(len(recovered["content_items"]), 2)
            self.assertEqual(len(recovered["candidates"]), 1)

    def test_uncommitted_stale_checkpoint_reaches_existing_collection_path(self):
        run_id = "run_20260805_080110"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / run_id
            run_dir.mkdir(parents=True)
            stale = {
                "run_id": run_id,
                "business_date": "2026-08-05",
                "content_items": [{"item_id": "stale"}],
                "candidates": [],
            }
            (run_dir / "workflow_collection.json").write_text(json.dumps(stale))
            workflow_db = root / "workflow.sqlite3"
            workflow = DailyWorkflow(workflow_db)
            workflow.begin(run_id, "2026-08-05")
            workflow.db.close()
            fresh = {
                "run_id": run_id,
                "business_date": "2026-08-05",
                "content_items": [{"item_id": "rehydrated"}],
                "candidates": [{"candidate_id": "rehydrated"}],
            }
            args = Namespace(
                artifact_root=str(root), run_id=run_id,
                business_date="2026-08-05", workflow_db=workflow_db,
            )
            with patch("run_daily_workflow.collect", return_value=fresh) as source_path:
                recovered = collect_with_checkpoint(args)
            source_path.assert_called_once_with(args)
            self.assertEqual(recovered, fresh)
            self.assertEqual(
                json.loads((run_dir / "workflow_collection.json").read_text()), stale,
            )

    def test_fresh_run_without_checkpoint_uses_existing_collection_path(self):
        run_id = "run_20260805_080110"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fresh = {
                "run_id": run_id,
                "business_date": "2026-08-05",
                "content_items": [],
                "candidates": [],
            }
            args = Namespace(
                artifact_root=str(root), run_id=run_id,
                business_date="2026-08-05", workflow_db=root / "workflow.sqlite3",
            )
            with patch("run_daily_workflow.collect", return_value=fresh) as source_path:
                recovered = collect_with_checkpoint(args)
            source_path.assert_called_once_with(args)
            self.assertEqual(recovered, fresh)

    def test_uncommitted_checkpoint_with_usable_source_artifact_is_reused(self):
        run_id = "run_20260805_080110"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / run_id
            douyin_dir = run_dir / "sources" / "douyin"
            douyin_dir.mkdir(parents=True)
            checkpoint = {
                "run_id": run_id,
                "business_date": "2026-08-05",
                "content_items": [{"item_id": "usable"}],
                "candidates": [],
            }
            (run_dir / "workflow_collection.json").write_text(json.dumps(checkpoint))
            manual_path = douyin_dir / "content_items_manual.jsonl"
            manual_row = {
                "运行批次": run_id,
                "账号名/公众号名": "qa-account",
                "内容链接": "https://www.douyin.com/video/1",
                "候选时态": "today_new",
            }
            manual_path.write_text(json.dumps(manual_row, ensure_ascii=False) + "\n")
            raw = manual_path.read_bytes()
            (douyin_dir / "cdp_probe_results.json").write_text(json.dumps({
                "run_id": run_id,
                "status": "completed",
                "source_runtime_failure": None,
                "item_lineage": {"ok": True},
                "coverage": {"failed_accounts": []},
                "manual_artifact": {
                    "run_id": run_id,
                    "path": str(manual_path.resolve()),
                    "row_count": 1,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                },
                "candidate_lifecycle": {
                    "today_new_count": 1,
                    "historical_unreviewed_count": 0,
                },
            }))
            workflow_db = root / "workflow.sqlite3"
            workflow = DailyWorkflow(workflow_db)
            workflow.begin(run_id, "2026-08-05")
            workflow.db.close()
            args = Namespace(
                artifact_root=str(root), run_id=run_id,
                business_date="2026-08-05", workflow_db=workflow_db,
            )
            with patch("run_daily_workflow.collect") as source_path:
                recovered = collect_with_checkpoint(args)
            source_path.assert_not_called()
            self.assertEqual(recovered, checkpoint)

    def test_exact_today_new_is_promoted_before_legacy_filter(self):
        run_id = "run_20260801_080215"
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            source_dir = run_dir / "sources"
            source_dir.mkdir()
            rows = [
                {
                    "候选时态": "today_new",
                    "首次发现批次": run_id,
                    "运行批次": run_id,
                    "内容标题": "DeepSeek V4 正式版",
                    "内容链接": "https://www.douyin.com/video/1",
                    "aweme_id": "1",
                    "published_at": "2026-07-31T08:00:00Z",
                    "likes": 1917,
                    "comments": 0,
                    "favorites": 12,
                    "shares": 3,
                },
                {
                    "候选时态": "today_new",
                    "首次发现批次": "run_wrong",
                    "运行批次": "run_wrong",
                    "内容标题": "wrong run",
                    "内容链接": "https://www.douyin.com/video/2",
                },
            ]
            (source_dir / "current_run_rows.jsonl").write_text(
                "\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
                encoding="utf-8",
            )
            output = merge_exact_today_new_rows(
                {"content_items": [], "candidates": []},
                run_dir=run_dir,
                run_id=run_id,
            )
        self.assertEqual(output["today_new_promotion"]["promoted_count"], 1)
        self.assertEqual(output["today_new_promotion"]["encountered_count"], 2)
        self.assertEqual(len(output["content_items"]), 1)
        self.assertEqual(len(output["candidates"]), 1)
        self.assertEqual(output["candidates"][0]["likes"], 1917)
        self.assertEqual(output["candidates"][0]["comments"], 0)
        self.assertEqual(
            output["today_new_promotion"]["exclusions"][0]["reason"],
            "today_new_wrong_run",
        )

    def test_missing_identity_is_typed_local_exclusion(self):
        run_id = "run_20260801_080215"
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            source_dir = run_dir / "sources"
            source_dir.mkdir()
            row = {
                "候选时态": "today_new",
                "首次发现批次": run_id,
                "运行批次": run_id,
                "内容标题": "没有链接",
            }
            (source_dir / "current_run_rows.jsonl").write_text(
                json.dumps(row, ensure_ascii=False), encoding="utf-8",
            )
            output = merge_exact_today_new_rows(
                {"content_items": [], "candidates": []},
                run_dir=run_dir,
                run_id=run_id,
            )
        self.assertEqual(output["candidates"], [])
        self.assertEqual(
            output["today_new_promotion"]["exclusions"][0]["reason"],
            "today_new_identity_missing",
        )

    def test_discovery_only_overrides_queries_when_supplied(self):
        def discover(command, stage):
            self.assertEqual(stage, "video_discovery")
            target = Path(command[command.index("--output") + 1])
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps({"status": "completed", "candidates": []}))
            return Namespace(returncode=0)

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            producer, "run_video_collection", side_effect=discover,
        ) as runner:
            args = Namespace(mode="normal", cdp="http://fixture.invalid", search_query="")
            producer.load_discovery_payload(args, "default", Path(tmp))
            self.assertNotIn("--query", runner.call_args.args[0])
            args.search_query = "AI 现场 | 动手实测"
            producer.load_discovery_payload(args, "custom", Path(tmp))
            self.assertEqual(runner.call_args.args[0][-2:], ["--query", args.search_query])

    def test_page_owned_media_identity_is_preserved_without_browser_resolution(self):
        facts = normalize_page_owned_facts({
            "aweme_id": "1",
            "create_time": 1785400000,
            "statistics": {
                "digg_count": 0, "comment_count": 2,
                "collect_count": 3, "share_count": 4,
            },
            "video": {
                "duration": 12000,
                "play_addr": {
                    "uri": "video-identity",
                    "url_list": ["https://media.example/video.mp4"],
                },
            },
        }, Path("raw.json"))
        self.assertEqual(facts["playable_url"], "https://media.example/video.mp4")
        self.assertEqual(facts["media_identity"], "video-identity")
        self.assertEqual(facts["likes"], 0)


if __name__ == "__main__":
    unittest.main()
