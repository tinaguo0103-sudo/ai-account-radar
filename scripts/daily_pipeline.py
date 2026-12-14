#!/usr/bin/env python3
"""Daily entrypoint for AI account radar.

Each configured
source is attempted once and only current-run successful rows enter planning.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import csv
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from local_env import load_local_env
from collection_process import DOUYIN_TIMEOUT, STEP_TIMEOUT, install_termination_handler, run_collection
from daily_workflow import artifact_state_dir, source_failed
from full_account_collection_contract import rejection_payload, validate_account_limit_argv
from jsonl_input import read_jsonl
from source_control import SourceControl
from source_assembly import SOURCE_REGISTRY, SourcePackageError, import_source_package
from wechat_public_fulltext_source import commit_seen

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "output"
LOG_DIR = OUT / "logs"
URL_RESOLVED = OUT / "url_content_items.jsonl"
URL_RESOLVED_MANUAL = OUT / "url_content_items_manual.jsonl"
DEFAULT_WECHAT_PUBLIC_CONFIG = ROOT / "config" / "wechat_public_fulltext_sources.json"
DOUYIN_CDP_RESULT = OUT / "spikes" / "douyin_cdp_source_watch_probe" / "cdp_probe_results.json"
PARTIAL_COLLECTION_EXIT = 4


def douyin_run_artifact_paths(run_id: str, artifact_root: Path | None = None) -> dict[str, Path]:
    root = (artifact_root or OUT / "runs") / run_id / "sources" / "douyin"
    return {
        "dir": root,
        "result": root / "cdp_probe_results.json",
        "manual": root / "content_items_manual.jsonl",
    }

def run_step(
    name: str, command: list[str], env: dict[str, str] | None = None, *, timeout: float = STEP_TIMEOUT,
) -> dict[str, Any]:
    print(f"\n== {name} ==")
    print(" ".join(command))
    started = datetime.now().isoformat(timespec="seconds")
    try:
        result = run_collection(command, cwd=ROOT, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        result = subprocess.CompletedProcess(command, 124, "", f"collection_step_timeout:{timeout}s")
    except OSError as exc:
        result = subprocess.CompletedProcess(command, 1, "", f"collection_step_error:{exc}")
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)
    return {
        "name": name,
        "command": command,
        "started_at": started,
        "returncode": result.returncode,
        "stdout": result.stdout[-4000:],
        "stderr": result.stderr[-4000:],
    }


def isolate_source_failure(
    step: dict[str, Any],
    *,
    source: str,
    state: str,
    reason: str = "",
) -> dict[str, Any]:
    original_returncode = int(step.get("returncode") or 1)
    step.update({
        "returncode": 0,
        "source_returncode": original_returncode,
        "source_local_failure": True,
        "source": source,
        "source_outcome": state,
        "source_rows": 0,
        "note": f"{source} source failed and was isolated; unrelated sources continue.",
    })
    if reason:
        step["source_failure_reason"] = reason
    return step


def machine_failure_reason(payload: dict[str, Any], step: dict[str, Any], fallback: str) -> str:
    return str(payload.get("reason") or payload.get("error") or step.get("stderr") or fallback)


def collection_failure_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        step for step in steps
        if not step.get("deferred") and (
            step.get("returncode") != 0
            or step.get("source_local_failure")
            or step.get("candidate_local_partial")
        )
    ]


def deferred_exit_code(steps: list[dict[str, Any]]) -> int:
    return 1 if collection_failure_steps(steps) else 0


def business_steps_ok(steps: list[dict[str, Any]]) -> bool:
    return all(step.get("returncode") == 0 for step in steps)




def write_run_log(
    steps: list[dict[str, Any]],
    mode: str,
    run_id: str = "",
    downstream_report: dict[str, Any] | None = None,
    artifact_root: Path | None = None,
) -> Path:
    log_dir = LOG_DIR if artifact_root in (None, OUT / "runs") else artifact_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"daily_pipeline_{datetime.now().strftime('%Y-%m-%d')}.json"
    output_dir = artifact_root / run_id if artifact_root else (
        pipeline_output_dir(run_id, False, mode == "local") if run_id else OUT
    )
    payload = {
        "ok": all(step["returncode"] == 0 for step in steps),
        "mode": mode,
        "run_id": run_id,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "steps": steps,
        "outputs": {
            "run_output_dir": str(output_dir),
            "today_10_topics": str(output_dir / "today_10_topics.csv"),
            "today_10_markdown": str(output_dir / f"today_10_topics_{datetime.now().strftime('%Y-%m-%d')}.md"),
        },
    }
    if downstream_report is not None:
        payload.update(downstream_report)
        if downstream_report.get("full_collection_success") is False:
            payload["ok"] = False
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def pipeline_output_dir(run_id: str, write_feishu: bool, local_authority: bool = False) -> Path:
    return OUT / ("runs" if write_feishu or local_authority else "dry_runs") / run_id


def read_collection_csv(path: Path) -> list[dict[str, str]]:
    # 微信全文可能超过 csv 默认的单字段上限。
    previous = csv.field_size_limit(sys.maxsize)
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))
    finally:
        csv.field_size_limit(previous)


def today10_count(path: Path) -> int:
    return len(read_collection_csv(path)) if path.is_file() else 0


def new_run_id() -> str:
    return f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}"


def today_key() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def stdout_json(step: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(str(step.get("stdout") or ""))
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def wechat_terminal_failure(payload: dict[str, Any]) -> tuple[str, str]:
    outcomes = list(payload.get("outcomes") or [])
    terminal = next((row for row in outcomes if not row.get("ok")), {})
    state = str(terminal.get("status") or payload.get("status") or "provider_failed")
    reason = str(terminal.get("reason") or state or "wechat_public_fulltext_failed")
    return state, reason


def source_run_row(run_id: str, source: str, status: str, *, planned: int = 0,
                   succeeded: int = 0, failed: int = 0, item_count: int = 0,
                   error: str = "", completed_at: str = "", source_id: str = "") -> dict[str, Any]:
    return {
        "id": f"{run_id}:{source}", "run_id": run_id, "source": source,
        "source_id": source_id, "status": status, "planned_count": planned,
        "succeeded_count": succeeded, "failed_count": failed,
        "item_count": item_count, "error_summary": error[:240],
        "completed_at": completed_at,
    }


def provider_source_run(run_id: str, source: str, outcome: dict[str, Any]) -> dict[str, Any]:
    status = str(outcome.get("status") or "failed")
    attempted = bool(outcome.get("attempted_at"))
    if status in {"success", "updated_no_new_items"}:
        site_status, succeeded, failed = "completed", 1, 0
    elif status == "completed_empty":
        site_status, succeeded, failed = "completed_empty", 1, 0
    elif not attempted:
        site_status, succeeded, failed = "not_attempted", 0, 0
    elif status in {"blocked", "challenge", "login_required", "verification_required"}:
        site_status, succeeded, failed = "blocked", 0, 1
    elif status in {"partial", "completed_with_failures"}:
        site_status, succeeded, failed = "partial", 0, 1
    else:
        site_status, succeeded, failed = "failed", 0, 1
    return source_run_row(
        run_id, source, site_status, planned=1 if attempted else 0,
        succeeded=succeeded, failed=failed,
        item_count=int(outcome.get("rows") or outcome.get("artifact_count") or 0),
        error="" if succeeded else status, completed_at=str(outcome.get("attempted_at") or ""),
        source_id=str(outcome.get("source_id") or ""),
    )


def source_events(outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    events = []
    for row in outcomes:
        if not row.get("attempted_at") or not row.get("source_id"):
            continue
        event_outcome = str(row.get("outcome") or row.get("status") or "failed")
        failure = str(row.get("failure_class") or row.get("status") or "")
        if event_outcome in {"success", "updated_no_new_items"}:
            failure = ""
        if not re.fullmatch(r"[a-z0-9_]{1,80}", failure):
            failure = "source_attempt_failed" if failure else ""
        events.append({
            "source_id": str(row["source_id"]), "attempted_at": str(row["attempted_at"]),
            "outcome": event_outcome, "failure_class": failure,
            "artifact_count": int(row.get("artifact_count") or row.get("rows") or 0),
            "verified_identity": str(row.get("verified_identity") or ""),
            "substitute_count": 0,
        })
    return events


def douyin_source_run(run_id: str, result: dict[str, Any], planned_fallback: int = 31) -> dict[str, Any]:
    rows = [row for row in result.get("rows", []) if isinstance(row, dict)]
    coverage = result.get("coverage") if isinstance(result.get("coverage"), dict) else {}
    plan = result.get("source_plan") if isinstance(result.get("source_plan"), dict) else {}
    planned = int(coverage.get("planned_accounts") or plan.get("planned_accounts") or planned_fallback)
    attempted_rows = [row for row in rows if row.get("attempted_at")]
    succeeded = sum(str(row.get("status") or "") in {"success", "updated_no_new_items"} for row in attempted_rows)
    failed = sum(str(row.get("status") or "") not in {"success", "updated_no_new_items"} for row in attempted_rows)
    not_attempted = max(0, planned - len(attempted_rows))
    if not attempted_rows:
        status = "not_attempted"
    elif failed or not_attempted:
        status = "partial" if succeeded or not_attempted else "failed"
    else:
        status = "completed"
    item_count = sum(int(row.get("artifact_count") or 0) for row in rows)
    completed_at = max((str(row.get("attempted_at") or "") for row in attempted_rows), default="")
    error = ";".join(part for part in (
        f"failed:{failed}" if failed else "",
        f"not_attempted:{not_attempted}" if not_attempted else "",
    ) if part)
    return source_run_row(
        run_id, "douyin", status, planned=planned, succeeded=succeeded,
        failed=failed, item_count=item_count, error=error, completed_at=completed_at,
    )


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def cdp_port(cdp_url: str) -> int:
    parsed = urlparse(cdp_url)
    return parsed.port or 9333


def canonical_douyin_cdp(cdp_url: str) -> bool:
    parsed = urlparse(cdp_url)
    return parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and cdp_port(cdp_url) == 9333


def is_douyin_account_level_partial(step: dict[str, Any], probe: dict[str, Any]) -> bool:
    if step.get("name") != "fetch daily Douyin homepage title/caption samples through Chrome CDP":
        return False
    return str(probe.get("status") or "") == "completed_with_failures"


def is_candidate_local_partial(step: dict[str, Any], probe: dict[str, Any]) -> bool:
    return (
        is_douyin_account_level_partial(step, probe)
        or bool(step.get("candidate_local_partial"))
        or bool(step.get("source_local_failure"))
    )


def downstream_usability_report(
    steps: list[dict[str, Any]],
    output_dir: Path,
    today_candidates: int,
    probe_result_path: Path = DOUYIN_CDP_RESULT,
    wechat_read_outcome: dict[str, Any] | None = None,
    source_outcomes: list[dict[str, Any]] | None = None,
    jsonl_issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    probe = read_json(probe_result_path)
    coverage = probe.get("coverage") if isinstance(probe.get("coverage"), dict) else {}
    failed_accounts = coverage.get("failed_accounts") if isinstance(coverage.get("failed_accounts"), list) else []
    per_account_artifacts = coverage.get("per_account_artifact_counts")
    if not isinstance(per_account_artifacts, dict):
        per_account_artifacts = {}

    full_collection_failures = collection_failure_steps(steps)
    hard_failures = [
        step for step in full_collection_failures
        if not is_candidate_local_partial(step, probe)
        and step.get("external_status_unknown_after_reconciliation")
    ]
    failed_artifact_leaks = [
        str(row.get("account_name") or "")
        for row in failed_accounts
        if int(row.get("artifact_count") or 0) != 0
    ]
    failure_names = {str(row.get("account_name") or "") for row in failed_accounts}
    successful_artifact_accounts = [
        name for name, count in per_account_artifacts.items()
        if name not in failure_names and int(count or 0) > 0
    ]

    checks = {"today_candidates_nonempty": today_candidates > 0}
    blocking_checks = {
        "today_candidates_nonempty": today_candidates > 0,
        "no_unreconciled_external_failures": not hard_failures,
    }
    douyin_isolated = any(
        step.get("source_local_failure") and step.get("source") == "douyin"
        for step in steps
    )
    if not douyin_isolated:
        source_checks = {"failed_accounts_have_zero_artifacts": not failed_artifact_leaks}
        checks.update(source_checks)
        blocking_checks["failed_accounts_have_zero_artifacts"] = not failed_artifact_leaks
    wechat_read = wechat_read_outcome if isinstance(wechat_read_outcome, dict) else {}
    checks["no_unreconciled_external_failures"] = not hard_failures
    blocked_reasons = [name for name, ok in blocking_checks.items() if not ok]
    downstream_usable = not blocked_reasons
    failed_sources = [row for row in source_outcomes or [] if source_failed(row)]
    # 多账号渠道中，单个账号失败不等于整源失败。AIHOT 等来源只有采样器回执，没有单独步骤。
    succeeded_sources = {
        row.get("source") for row in source_outcomes or []
        if row.get("status") in {"completed", "completed_empty"}
    }
    whole_source_failed = any(step.get("source_local_failure") for step in full_collection_failures) or any(
        row.get("status") in {"failed", "blocked"} and row.get("source") not in succeeded_sources
        for row in failed_sources
    )
    reported = {row["source"] for row in failed_sources if row.get("source")}
    failure_count = len(failed_sources) + sum(
        step.get("source") not in reported for step in full_collection_failures
    )
    full_collection_success = not (failure_count or jsonl_issues)
    return {
        "full_collection_success": full_collection_success,
        "whole_source_failed": whole_source_failed,
        "collection_status": "completed" if full_collection_success else "completed_with_failures",
        "downstream_usable": downstream_usable,
        "downstream_usable_reason": "full_collection_success" if full_collection_success else (
            "blocked" if not downstream_usable else
            "source_failures_isolated" if whole_source_failed else "account_failures_isolated"
        ),
        "downstream_usable_checks": checks,
        "downstream_blocked_reasons": blocked_reasons,
        "source_failure_count": failure_count,
        "jsonl_issues": jsonl_issues or [],
        "system_failure_count": len(hard_failures),
        "isolated_source_failures": [
            {
                "source": str(step.get("source") or ""),
                "state": str(step.get("source_outcome") or ""),
                "reason": str(step.get("source_failure_reason") or ""),
                "rows": int(step.get("source_rows") or 0),
            }
            for step in full_collection_failures
            if step.get("source_local_failure")
        ],
        "isolated_failed_account_count": len(failed_accounts),
        "isolated_failed_wechat_item_count": int(wechat_read.get("failed") or 0),
        "isolated_failed_accounts": [
            {
                "account_name": row.get("account_name", ""),
                "status": row.get("status", ""),
                "failure_reason": row.get("failure_reason", ""),
                "artifact_count": int(row.get("artifact_count") or 0),
            }
            for row in failed_accounts
        ],
        "probe_result_path": str(probe_result_path),
        "run_output_dir": str(output_dir),
        "today_candidates": today_candidates,
        "source_outcomes": source_outcomes or [],
    }


def row_key(row: dict[str, Any]) -> str:
    return str(row.get("内容指纹") or row.get("内容链接") or row.get("内容标题") or "")


def combine_manual_jsonl(
    paths: list[Path], output: Path, issues: list[dict[str, Any]] | None = None,
) -> Path:
    rows: list[dict[str, Any]] = []
    positions: dict[str, int] = {}
    diagnostics = issues if issues is not None else []
    for path in paths:
        for row in read_jsonl(path, diagnostics):
            key = row_key(row)
            if key and key in positions:
                current = rows[positions[key]]
                if row.get("候选时态") == "today_new" and not current.get("候选时态"):
                    for field in ("运行批次", "候选时态", "首次发现批次", "first_run_id"):
                        if row.get(field):
                            current[field] = row[field]
                merged_sources = {
                    json.dumps(source, ensure_ascii=False, sort_keys=True): source
                    for source in [
                        *(current.get("source_provenance") if isinstance(current.get("source_provenance"), list) else []),
                        *(row.get("source_provenance") if isinstance(row.get("source_provenance"), list) else []),
                    ]
                    if isinstance(source, dict) and source.get("source_id")
                }
                if merged_sources:
                    current["source_provenance"] = [merged_sources[value] for value in sorted(merged_sources)]
                    current["source_ids"] = sorted({
                        str(source["source_id"]) for source in current["source_provenance"]
                    })
                continue
            if key:
                positions[key] = len(rows)
            rows.append(row)
    if issues is None and diagnostics:
        print(json.dumps({"jsonl_issues": diagnostics}, ensure_ascii=False), file=sys.stderr)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + ("\n" if rows else ""), encoding="utf-8")
    return output


def current_douyin_artifact(result_path: Path, manual_path: Path, run_id: str) -> dict[str, Any]:
    result = read_json(result_path)
    status = str(result.get("status") or "")
    if str(result.get("run_id") or "") != run_id:
        return {"ok": False, "row_count": 0, "reason": "douyin_run_mismatch"}
    if status not in {"completed", "completed_with_failures"}:
        return {"ok": False, "row_count": 0, "reason": "douyin_status_not_usable"}
    if result.get("source_runtime_failure"):
        return {"ok": False, "row_count": 0, "reason": "douyin_shared_runtime_failure"}
    lineage = result.get("item_lineage")
    if not isinstance(lineage, dict) or lineage.get("ok") is not True:
        return {"ok": False, "row_count": 0, "reason": "douyin_item_lineage_invalid"}
    issues = []
    rows = read_jsonl(manual_path, issues)
    if issues:
        reason = "douyin_manual_artifact_missing" if issues[0]["reason"] == "missing_file" else "douyin_manual_artifact_unreadable"
        return {"ok": False, "row_count": 0, "reason": reason, "jsonl_issues": issues}
    artifact = result.get("manual_artifact")
    if not isinstance(artifact, dict):
        return {"ok": False, "row_count": 0, "reason": "douyin_manual_artifact_identity_missing"}
    raw = manual_path.read_bytes()
    if (
        str(artifact.get("run_id") or "") != run_id
        or str(artifact.get("path") or "") != str(manual_path.resolve())
        or int(artifact.get("row_count") or -1) != len(rows)
        or str(artifact.get("sha256") or "") != hashlib.sha256(raw).hexdigest()
    ):
        return {"ok": False, "row_count": 0, "reason": "douyin_manual_artifact_identity_mismatch"}
    coverage = result.get("coverage")
    if not isinstance(coverage, dict):
        return {"ok": False, "row_count": 0, "reason": "douyin_coverage_missing"}
    failed_accounts = coverage.get("failed_accounts")
    if not isinstance(failed_accounts, list):
        return {"ok": False, "row_count": 0, "reason": "douyin_failed_accounts_missing"}
    if any(int(row.get("artifact_count") or 0) != 0 for row in failed_accounts if isinstance(row, dict)):
        return {"ok": False, "row_count": 0, "reason": "douyin_failed_account_artifact_pollution"}
    failed_names = {
        str(row.get("account_name") or "")
        for row in failed_accounts if isinstance(row, dict)
    }
    if any(str(row.get("运行批次") or "") != run_id for row in rows):
        return {"ok": False, "row_count": 0, "reason": "douyin_manual_row_run_mismatch"}
    if any(str(row.get("账号名/公众号名") or "") in failed_names for row in rows):
        return {"ok": False, "row_count": 0, "reason": "douyin_failed_account_row_pollution"}
    temporal_counts = {
        "today_new": sum(str(row.get("候选时态") or "") == "today_new" for row in rows),
        "historical_unreviewed": sum(str(row.get("候选时态") or "") == "historical_unreviewed" for row in rows),
    }
    if sum(temporal_counts.values()) != len(rows):
        return {"ok": False, "row_count": 0, "reason": "douyin_candidate_temporal_state_invalid"}
    lifecycle = result.get("candidate_lifecycle")
    if not isinstance(lifecycle, dict) or (
        int(lifecycle.get("today_new_count") or 0) != temporal_counts["today_new"]
        or int(lifecycle.get("historical_unreviewed_count") or 0) != temporal_counts["historical_unreviewed"]
    ):
        return {"ok": False, "row_count": 0, "reason": "douyin_candidate_temporal_count_mismatch"}
    if not rows:
        return {"ok": False, "row_count": 0, "reason": "douyin_safe_rows_empty"}
    return {
        "ok": True,
        "row_count": len(rows),
        "status": status,
        "partial": status == "completed_with_failures",
        "failed_account_count": len(failed_accounts),
        **temporal_counts,
    }


def current_douyin_rows(result_path: Path, manual_path: Path, run_id: str) -> int:
    return int(current_douyin_artifact(result_path, manual_path, run_id).get("row_count") or 0)


def attach_current_douyin_artifact(
    step: dict[str, Any],
    artifact: dict[str, Any],
    manual_path: Path,
    manual_inputs: list[Path],
) -> bool:
    if artifact.get("ok") is not True:
        return False
    manual_inputs.append(manual_path)
    step["source_rows"] = int(artifact.get("row_count") or 0)
    step["source_outcome"] = str(artifact["status"])
    step["today_new_rows"] = int(artifact["today_new"])
    step["historical_unreviewed_rows"] = int(artifact["historical_unreviewed"])
    if artifact.get("partial"):
        step["source_returncode"] = step["returncode"]
        step["returncode"] = 0
        step["candidate_local_partial"] = True
        step["source"] = "douyin"
        step["source_failure_reason"] = (
            f"{int(artifact['failed_account_count'])} account failures isolated"
        )
    return True


def main() -> int:
    account_gate = validate_account_limit_argv(sys.argv[1:])
    if not account_gate.ok:
        print(json.dumps(rejection_payload("daily_pipeline", account_gate), ensure_ascii=False, indent=2))
        return 2

    parser = argparse.ArgumentParser(description="Run the daily AI account radar pipeline.")
    parser.add_argument("--no-feishu-runtime", action="store_true", help="Write exact local run artifacts with every Feishu path disabled.")
    parser.add_argument("--no-fetch-aihot", action="store_true", help="Skip AIHOT network fetch for an isolated test run.")
    parser.add_argument("--run-id", default="", help="Use an explicit run id across source, 03, editorial, 04, and card state.")
    parser.add_argument("--business-date", default="", help="Exact Asia/Shanghai business date associated with --run-id.")
    parser.add_argument("--source-package", default="", help="Exact-run source-only package directory; validated before source collection and manual merge.")
    parser.add_argument("--fetch-wechat-public-fulltext", action="store_true", help="Discover exact public WeChat article URLs and parse their full text.")
    parser.add_argument("--wechat-public-config", default=str(DEFAULT_WECHAT_PUBLIC_CONFIG))
    parser.add_argument("--wechat-article-limit", type=int, default=1)
    parser.add_argument("--no-fetch-douyin", action="store_true", help="Skip the daily Douyin collection attempt.")
    parser.add_argument("--douyin-cdp", default=os.getenv("DOUYIN_CDP_URL", "http://127.0.0.1:9333"), help="Chrome DevTools endpoint for explicit Douyin homepage probe.")
    parser.add_argument("--douyin-account-limit", type=int, default=0, help="Max Douyin accounts to probe; 0 means every eligible account.")
    parser.add_argument("--douyin-video-limit", type=int, default=3, help="Max videos per Douyin account.")
    parser.add_argument("--artifact-root", type=Path, default=OUT / "runs")
    parser.add_argument("--source-db", type=Path, help="Source-control SQLite authority.")
    parser.add_argument(
        "--defer-editorial",
        action="store_true",
        help="Stop after raw candidate generation so the outer Codex automation can apply ai-account-editorial-director without nested codex exec.",
    )
    args = parser.parse_args()
    args.douyin_account_limit = account_gate.value
    artifact_root = args.artifact_root.resolve()
    state_dir = artifact_state_dir(artifact_root)
    args.source_db = (args.source_db or state_dir / "source_control.sqlite3").resolve()

    load_local_env()

    py = sys.executable
    steps: list[dict[str, Any]] = []
    manual_inputs: list[Path] = []
    jsonl_issues: list[dict[str, Any]] = []
    wechat_freshness: dict[str, Any] | None = None
    wechat_read_outcome: dict[str, Any] | None = None
    run_id = args.run_id or new_run_id()
    output_dir = artifact_root / run_id
    douyin_artifacts = douyin_run_artifact_paths(run_id, artifact_root)
    active_douyin_probe_result = douyin_artifacts["result"]
    runtime_source_config = douyin_artifacts["dir"] / "source_plan_config.json"
    runtime_source_config.parent.mkdir(parents=True, exist_ok=True)
    runtime_source_config_value = SourceControl(args.source_db).export_runtime_config()
    runtime_source_config.write_text(
        json.dumps(runtime_source_config_value, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    run_match = re.fullmatch(r"run_(\d{8})_\d{6}(?:_[A-Za-z0-9_-]+)?", run_id)
    derived_business_date = (
        f"{run_match.group(1)[:4]}-{run_match.group(1)[4:6]}-{run_match.group(1)[6:8]}"
        if run_match else ""
    )
    business_date = args.business_date or derived_business_date
    if args.business_date and args.business_date != derived_business_date:
        print(json.dumps({
            "ok": False, "reason": "source_package_run_date_invalid",
            "run_id": run_id, "business_date": args.business_date,
        }, ensure_ascii=False))
        return 2
    try:
        source_package = import_source_package(
            args.source_package or None,
            run_id=run_id,
            business_date=business_date,
            run_root=output_dir,
            runtime_config=runtime_source_config_value,
        )
    except SourcePackageError as exc:
        print(json.dumps({"ok": False, "reason": str(exc), "run_id": run_id}, ensure_ascii=False))
        return 2
    source_package_runs = list(source_package.get("source_runs") or []) if source_package else []
    source_package_events = [
        {
            "source_id": row["source_id"],
            "attempted_at": row["attempted_at"],
            "outcome": row["outcome"],
            "failure_class": row["failure_class"] if row["outcome"] not in {"success", "updated_no_new_items"} else "",
            "artifact_count": row["artifact_count"],
            "verified_identity": row["verified_identity"],
            "substitute_count": 0,
        }
        for row in source_package_runs if row.get("attempted") is True
    ]
    if source_package_events:
        try:
            SourceControl(args.source_db).record_run_outcomes(run_id, source_package_events)
        except Exception:
            print(json.dumps({
                "ok": False, "reason": "source_package_event_record_failed",
                "run_id": run_id,
            }, ensure_ascii=False))
            return 2
    if source_package:
        manual_inputs.append(Path(source_package["manual_path"]))
    else:
        source_package_runs = [
            source_run_row(run_id, str(meta["source"]), "not_attempted", source_id=source_id,
                           error="source_package_not_provided")
            for source_id, meta in sorted(SOURCE_REGISTRY.items())
        ]
    step_env = os.environ.copy()
    step_env["RUN_ID"] = run_id
    step_env["AI_ACCOUNT_RADAR_RUN_ID"] = run_id

    wechat_dir = output_dir / "sources" / "wechat"
    wechat_manual = wechat_dir / "content_items_manual.jsonl"
    wechat_seen = state_dir / "wechat_public_fulltext_seen.json"
    if args.fetch_wechat_public_fulltext:
        provider_cmd = [
            py,
            str(ROOT / "scripts" / "wechat_public_fulltext_source.py"),
            "--config",
            args.wechat_public_config,
            "--run-id",
            run_id,
            "--out-dir",
            str(wechat_dir),
            "--artifact-root", str(artifact_root),
            "--seen-ledger", str(wechat_seen),
            "--defer-seen",
            "--limit",
            str(args.wechat_article_limit),
        ]
        steps.append(run_step("discover exact public WeChat article and parse full text", provider_cmd, env=step_env))
        wechat_step = steps[-1]
        wechat_read_outcome = stdout_json(wechat_step)
        if not wechat_read_outcome and wechat_step["returncode"] in (0, 4):
            # 多账号结果可能超过日志尾部保留长度。
            saved = read_json(wechat_dir / "result.json")
            if saved.get("run_id") == run_id:
                wechat_read_outcome = saved
        jsonl_issues.extend(wechat_read_outcome.get("jsonl_issues") or [])
        runtime_by_id = {
            str(row.get("id") or row.get("source_id") or ""): row
            for row in runtime_source_config_value.get("sources", []) if isinstance(row, dict)
        }
        wechat_events = []
        for outcome in wechat_read_outcome.get("outcomes", []):
            if not isinstance(outcome, dict):
                continue
            source_id = str(outcome.get("source_id") or "")
            control_row = runtime_by_id.get(source_id, {})
            outcome = dict(outcome)
            outcome["verified_identity"] = str(control_row.get("verified_identity") or "")
            source_package_runs.append(provider_source_run(run_id, "wechat", outcome))
            wechat_events.extend(source_events([outcome]))
        if wechat_events:
            try:
                SourceControl(args.source_db).record_run_outcomes(run_id, wechat_events)
            except Exception:
                print(json.dumps({
                    "ok": False, "reason": "wechat_source_event_record_failed", "run_id": run_id,
                }, ensure_ascii=False))
                return 2
        wechat_freshness = {
            "ok": wechat_read_outcome.get("ok") is True,
            "state": str(wechat_read_outcome.get("status") or "provider_failed"),
            "run_id": run_id,
            "source_rows": int(wechat_read_outcome.get("rows") or 0),
            "outcomes": list(wechat_read_outcome.get("outcomes") or []),
        }
        usable_partial = (
            wechat_step["returncode"] in (0, 4)
            and wechat_freshness["state"] == "completed_with_failures"
            and (wechat_freshness["source_rows"] > 0 or any(
                row.get("status") == "updated_no_new_items" for row in wechat_freshness["outcomes"]
            ))
        )
        if not usable_partial and (wechat_step["returncode"] != 0 or not wechat_freshness["ok"]):
            terminal_state, terminal_reason = wechat_terminal_failure(wechat_read_outcome)
            isolate_source_failure(
                wechat_step,
                source="wechat",
                state=terminal_state,
                reason=wechat_step.get("stderr") or terminal_reason,
            )
        else:
            manual_inputs.append(wechat_manual)
            wechat_step["source"] = "wechat"
            wechat_step["source_rows"] = wechat_freshness["source_rows"]
            wechat_step["source_outcome"] = wechat_freshness["state"]
            if usable_partial:
                wechat_step["source_returncode"] = wechat_step["returncode"]
                wechat_step["returncode"] = 0
                wechat_step["candidate_local_partial"] = True
                wechat_step["source_failure_reason"] = wechat_terminal_failure(wechat_read_outcome)[1]
        if not wechat_read_outcome.get("outcomes"):
            source_package_runs.append(source_run_row(
                run_id, "wechat", "blocked", planned=1, failed=1,
                error="wechat_source_outcome_missing",
                source_id="feishu_recvlm0QvTIDMe",
            ))
    else:
        source_package_runs.append(source_run_row(
            run_id, "wechat", "not_attempted", error="collector_disabled",
            source_id="feishu_recvlm0QvTIDMe",
        ))

    fetch_douyin = not args.no_fetch_douyin
    if fetch_douyin:
        if not canonical_douyin_cdp(args.douyin_cdp):
            failed = {
                "name": "verify canonical Douyin CDP endpoint",
                "command": ["canonical-cdp-check", args.douyin_cdp],
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "returncode": 3,
                "stdout": "",
                "stderr": "non_canonical_douyin_cdp: expected http://127.0.0.1:9333",
            }
            isolate_source_failure(failed, source="douyin", state="cdp_invalid", reason=failed["stderr"])
            steps.append(failed)
        else:
            douyin_cmd = [
                "node",
                str(ROOT / "scripts" / "douyin_cdp_source_watch_probe.mjs"),
                "--cdp",
                args.douyin_cdp,
                "--out-dir",
                str(douyin_artifacts["dir"]),
                "--artifact-root", str(artifact_root),
                "--seen-ledger", str(state_dir / "douyin_seen_items.json"),
                "--lifecycle-ledger", str(state_dir / "douyin_candidate_lifecycle.json"),
                "--config",
                str(runtime_source_config),
                "--source-db",
                str(args.source_db),
                "--account-limit",
                str(args.douyin_account_limit),
                "--video-limit",
                str(args.douyin_video_limit),
            ]
            douyin_step = run_step(
                "fetch daily Douyin homepage title/caption samples through Chrome CDP",
                douyin_cmd, env=step_env, timeout=DOUYIN_TIMEOUT,
            )
            steps.append(douyin_step)
            douyin_artifact = current_douyin_artifact(
                douyin_artifacts["result"], douyin_artifacts["manual"], run_id,
            )
            jsonl_issues.extend(douyin_artifact.get("jsonl_issues") or [])
            if douyin_step["returncode"] not in (0, 3) or not attach_current_douyin_artifact(
                douyin_step, douyin_artifact, douyin_artifacts["manual"], manual_inputs,
            ):
                isolate_source_failure(
                    douyin_step,
                    source="douyin",
                    state="collection_failed",
                    reason=str(douyin_step.get("stderr") or douyin_artifact.get("reason") or "douyin_current_run_rows_missing"),
                )
        source_package_runs.append(douyin_source_run(
            run_id, read_json(douyin_artifacts["result"]),
            planned_fallback=sum(
                bool(row.get("default_enabled", True))
                and ("抖音" in str(row.get("platform") or "") or "douyin" in str(row.get("platform") or "").lower())
                for row in runtime_source_config_value.get("sources", []) if isinstance(row, dict)
            ) or 31,
        ))
    else:
        douyin_plan_count = sum(
            bool(row.get("default_enabled", True))
            and ("抖音" in str(row.get("platform") or "") or "douyin" in str(row.get("platform") or "").lower())
            for row in runtime_source_config_value.get("sources", []) if isinstance(row, dict)
        ) or 31
        source_package_runs.append(source_run_row(
            run_id, "douyin", "not_attempted", planned=douyin_plan_count,
            error="collector_disabled",
        ))

    manual_path = str(combine_manual_jsonl(
        manual_inputs,
        output_dir / "sources" / "current_run_rows.jsonl",
        jsonl_issues,
    ))

    sampler_cmd = [
        py, str(ROOT / "scripts" / "content_sampler.py"),
        "--manual", manual_path, "--run-id", run_id,
        "--artifact-root", str(artifact_root),
        "--source-db", str(args.source_db),
    ]
    sampler_cmd.append("--local-authority-output")
    if args.no_fetch_aihot:
        sampler_cmd.append("--no-fetch-aihot")
    steps.append(run_step("generate content breakdowns and 今日候选池", sampler_cmd, env=step_env))
    if steps[-1]["returncode"] != 0:
        log_path = write_run_log(steps, "local", run_id, {"jsonl_issues": jsonl_issues}, artifact_root)
        print(json.dumps({"ok": False, "log": str(log_path)}, ensure_ascii=False, indent=2))
        return steps[-1]["returncode"]

    sampler_log = read_json(output_dir / "content_sampler_log.json")
    if not sampler_log:
        steps[-1]["returncode"] = 1
        steps[-1]["stderr"] = "content_sampler_log_missing_or_invalid"
        log_path = write_run_log(steps, "local", run_id, {"jsonl_issues": jsonl_issues}, artifact_root)
        print(json.dumps({"ok": False, "log": str(log_path)}, ensure_ascii=False))
        return 1
    jsonl_issues.extend(sampler_log.get("jsonl_issues") or [])
    aihot_events = []
    for outcome in sampler_log.get("source_runs", []):
        if not isinstance(outcome, dict):
            continue
        row = dict(outcome)
        source = str(row.get("source") or row.get("id") or "")
        if source not in {"aihot_selected", "aihot_daily"}:
            continue
        attempted = bool(row.get("attempted"))
        status = str(row.get("status") or "failed")
        if status == "blocked" and not args.no_fetch_aihot:
            site_status, succeeded, failed = "blocked", 0, 1
        elif not attempted:
            site_status, succeeded, failed = "not_attempted", 0, 0
        elif status == "completed_empty":
            site_status, succeeded, failed = "completed_empty", 1, 0
        elif status == "completed":
            site_status, succeeded, failed = "completed", 1, 0
        elif status == "partial":
            site_status, succeeded, failed = "partial", 0, 1
        else:
            site_status, succeeded, failed = "failed", 0, 1
        source_package_runs.append(source_run_row(
            run_id, source, site_status,
            planned=int(row.get("attempt_count") or (1 if attempted else 0)),
            succeeded=succeeded, failed=failed,
            item_count=int(row.get("item_count") or row.get("artifact_count") or 0),
            error="collector_disabled" if args.no_fetch_aihot else str(
                row.get("failure_class") or row.get("error_summary") or (status if failed else "")
            ),
            completed_at=str(row.get("attempted_at") or ""),
            source_id=str(row.get("source_id") or ""),
        ))
        aihot_events.extend(source_events([row]))
    if aihot_events:
        try:
            SourceControl(args.source_db).record_run_outcomes(run_id, aihot_events)
        except Exception:
            print(json.dumps({
                "ok": False, "reason": "aihot_source_event_record_failed", "run_id": run_id,
            }, ensure_ascii=False))
            return 2
    today10_path = output_dir / "today_10_topics.csv"
    generated_count = today10_count(today10_path)
    accepted_wechat = []
    if wechat_manual in manual_inputs and wechat_freshness and wechat_freshness["source_rows"]:
        # 只有本轮采样器实际接收的文章才进入跨批次去重表。
        received = {row.get("内容链接") for row in read_collection_csv(output_dir / "content_items.csv")}
        merged_urls = {
            row.get("内容链接") for row in read_jsonl(Path(manual_path), jsonl_issues)
            if row.get("候选时态") == "today_new" and row.get("运行批次") == run_id
            and (row.get("first_run_id") or row.get("首次发现批次")) == run_id
        }
        receipt_issues = []
        accepted_wechat = [
            row for row in read_jsonl(wechat_manual, receipt_issues)
            if row.get("内容链接") in received and row.get("内容链接") in merged_urls
            and row.get("first_run_id") == row.get("运行批次") == run_id
        ]
        jsonl_issues.extend(issue for issue in receipt_issues if issue not in jsonl_issues)
        if len(accepted_wechat) != wechat_freshness["source_rows"]:
            wechat_step["candidate_local_partial"] = True
            wechat_step["source_failure_reason"] = "wechat_rows_not_received"
    downstream_report = downstream_usability_report(
        steps, output_dir, generated_count, active_douyin_probe_result,
        wechat_read_outcome=wechat_read_outcome,
        source_outcomes=source_package_runs,
        jsonl_issues=jsonl_issues,
    )
    downstream_report["source_package_input_sha256"] = str((source_package or {}).get("input_sha256") or "")
    downstream_report["wechat_recallable_count"] = len(accepted_wechat)
    # 采样已接收内容但旧初筛为空时，仍交给外层按本轮 JSONL 补召回。
    defer_for_recall = bool(
        args.defer_editorial and int(sampler_log.get("items") or 0) > 0
        and downstream_report["downstream_blocked_reasons"] == ["today_candidates_nonempty"]
    )
    downstream_report["defer_for_recall"] = defer_for_recall
    collection_exit = PARTIAL_COLLECTION_EXIT if downstream_report["whole_source_failed"] else 0
    if downstream_report["downstream_usable"] or defer_for_recall:
        commit_seen(wechat_seen, accepted_wechat)
    if generated_count == 0:
        failures = not downstream_report["full_collection_success"]
        log_path = write_run_log(
            steps,
            "local",
            run_id,
            downstream_report=downstream_report,
            artifact_root=artifact_root,
        )
        payload = {
            "ok": not failures,
            "status": "failed_or_partial" if failures else "completed_empty",
            "mode": "local",
            "run_id": run_id,
            "today_10_topics": 0,
            "wrote_feishu": False,
            "log": str(log_path),
            "run_output_dir": str(output_dir),
            "note": f"No daily topic candidates generated. Check URL parsing failures in {output_dir / 'content_items.csv'} and {output_dir / 'content_breakdowns.csv'}.",
        }
        payload.update(downstream_report)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1 if failures and not defer_for_recall else collection_exit

    if args.defer_editorial:
        defer_step = {
            "name": "defer ai-account-editorial-director fields to outer Codex",
            "command": ["outer-codex", "apply-ai-account-editorial-director"],
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "returncode": 75,
            "stdout": (
                "Raw candidates generated. The outer Codex automation must enrich "
                "today_10_topics.csv, then run finalize_daily_pipeline_after_editorial.py."
            ),
            "stderr": "",
            "deferred": True,
        }
        steps.append(defer_step)
        source_failures = collection_failure_steps(steps)
        collection_ok = downstream_report["full_collection_success"]
        log_path = write_run_log(
            steps,
            "local",
            run_id,
            downstream_report=downstream_report,
            artifact_root=artifact_root,
        )
        payload = {
            "ok": False,
            "deferred_editorial": True,
            "collection_ok": collection_ok,
            "collection_status": "deferred_editorial" if collection_ok else downstream_report["collection_status"],
            "source_failure_steps": [str(step.get("name") or "") for step in source_failures],
            "mode": "local",
            "run_id": run_id,
            "run_output_dir": str(output_dir),
            "today_10_topics": str(today10_path),
            "log": str(log_path),
            "note": "Outer Codex automation must apply ai-account-editorial-director and finalize the run to complete the local run.",
        }
        payload.update(downstream_report)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return collection_exit if downstream_report["downstream_usable"] else 1

    editorial_report_path = output_dir / "editorial_skill_report.json"
    editorial_cmd = [
        py,
        str(ROOT / "scripts" / "editorial_skill_runner.py"),
        "--input",
        str(today10_path),
        "--output",
        str(today10_path),
        "--report",
        str(editorial_report_path),
    ]
    steps.append(run_step("apply ai-account-editorial-director fields", editorial_cmd, env=step_env))
    if steps[-1]["returncode"] != 0:
        log_path = write_run_log(steps, "local", run_id, downstream_report, artifact_root)
        print(json.dumps({"ok": False, "log": str(log_path)}, ensure_ascii=False, indent=2))
        return steps[-1]["returncode"]
    ok = business_steps_ok(steps)
    final_report = dict(downstream_report)
    final_report.update({
        "editorial_finalized": ok,
        "finalization_ok": ok,
        "status": "completed" if ok and downstream_report.get("full_collection_success") else (
            "completed_with_failures" if ok else "failed"
        ),
    })
    log_path = write_run_log(
        steps,
        "local",
        run_id,
        downstream_report=final_report,
        artifact_root=artifact_root,
    )
    payload = {
        "ok": ok and downstream_report["full_collection_success"],
        "mode": "local",
        "run_id": run_id,
        "run_output_dir": str(output_dir),
        "today_10_topics": str(today10_path),
        "log": str(log_path),
        "wrote_feishu": False,
    }
    payload.update(final_report)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return collection_exit if ok else 1


if __name__ == "__main__":
    install_termination_handler()
    raise SystemExit(main())
