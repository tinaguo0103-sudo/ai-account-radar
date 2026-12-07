#!/usr/bin/env python3
"""AR-026 source-pool dry-run governance and coverage reporting.

Reports are generated from local configuration.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import topic_flow_rework as flow
from local_env import load_local_env


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "content_sources.yaml"
DEFAULT_OUT = ROOT / "output" / "source_governance"
TABLE_KEY = "source_sampling"
CONTENT_TABLE_KEY = "content_inbox"
POLLUTED_NAMES = set(flow.POLLUTED_SOURCE_NAMES)
MIGRATION_FIELDS = {
    "来源角色": "quarantined_source",
    "默认启用": "停用",
    "是否参与主采样": "否",
    "优先级": "low",
}


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "、".join(cell_text(item) for item in value if cell_text(item))
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or value.get("value") or "")
    return str(value)


def source_from_feishu_record(record: dict[str, Any]) -> dict[str, Any]:
    fields = record.get("fields", {})
    return {
        "id": record.get("record_id", ""),
        "source_group": cell_text(fields.get("来源角色")),
        "source_role": cell_text(fields.get("来源角色")),
        "is_main_competitor": cell_text(fields.get("来源角色")) == "current_main_competitor",
        "participates_main_sampling": cell_text(fields.get("是否参与主采样")) in {"是", "启用", "true", "True", "1"},
        "default_enabled": cell_text(fields.get("默认启用")) in {"是", "启用", "true", "True", "1"},
        "source_type": "competitor_video" if cell_text(fields.get("平台")) == "抖音" else "competitor_article",
        "platform": cell_text(fields.get("平台")),
        "account_name": cell_text(fields.get("名称")),
        "url": cell_text(fields.get("主页链接")),
        "fetch_method": cell_text(fields.get("抓取方式")),
        "priority": cell_text(fields.get("优先级")),
        "remarks": cell_text(fields.get("备注")),
    }


def load_config_sources(path: Path) -> list[dict[str, Any]]:
    return flow.load_json_config(path).get("sources", [])


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()




def migration_plan(records: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(records, key=lambda row: str(row.get("record_id") or ""))
    targets = [
        row for row in ordered
        if cell_text((row.get("fields") or {}).get("名称")) in POLLUTED_NAMES
    ]
    target_names = [cell_text((row.get("fields") or {}).get("名称")) for row in targets]
    duplicates = sorted({name for name in target_names if target_names.count(name) > 1})
    missing = sorted(POLLUTED_NAMES - set(target_names))
    target_ids = {str(row.get("record_id") or "") for row in targets}
    untouched = [row for row in ordered if str(row.get("record_id") or "") not in target_ids]
    mutations = []
    rollback = []
    for row in targets:
        fields = row.get("fields") or {}
        record_id = str(row.get("record_id") or "")
        mutations.append({
            "record_id": record_id,
            "account_name": cell_text(fields.get("名称")),
            "fields": dict(MIGRATION_FIELDS),
        })
        rollback.append({
            "record_id": record_id,
            "account_name": cell_text(fields.get("名称")),
            "fields": {name: fields.get(name) for name in MIGRATION_FIELDS},
        })
    return {
        "ok": len(ordered) == 51 and len(targets) == 8 and not duplicates and not missing,
        "mode": "GET-only-plan",
        "record_count": len(ordered),
        "target_count": len(targets),
        "untouched_count": len(untouched),
        "missing_polluted_names": missing,
        "duplicate_polluted_names": duplicates,
        "before_snapshot_sha256": canonical_hash(ordered),
        "target_snapshot_sha256": canonical_hash(targets),
        "untouched_snapshot_sha256": canonical_hash(untouched),
        "planned_mutations": mutations,
        "readback_contract": mutations,
        "rollback_payload": rollback,
        "writes_feishu": False,
    }


def post_migration_sources(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sources = []
    for record in records:
        copied = {**record, "fields": dict(record.get("fields") or {})}
        if cell_text(copied["fields"].get("名称")) in POLLUTED_NAMES:
            copied["fields"].update(MIGRATION_FIELDS)
        sources.append(source_from_feishu_record(copied))
    return sources


def historical_content_audit(records: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(records, key=lambda row: str(row.get("record_id") or ""))
    matches = []
    for row in ordered:
        text = json.dumps(row.get("fields") or {}, ensure_ascii=False, sort_keys=True)
        matched = sorted(name for name in POLLUTED_NAMES if name in text)
        if matched:
            matches.append({"record_id": row.get("record_id", ""), "matched_names": matched})
    return {
        "mode": "GET-only",
        "record_count": len(ordered),
        "snapshot_sha256": canonical_hash(ordered),
        "polluted_name_historical_match_count": len(matches),
        "polluted_name_historical_matches": matches,
        "writes_feishu": False,
        "touches_historical_03": False,
    }




def zero_fallback_audit(root: Path = ROOT) -> dict[str, Any]:
    node = (root / "scripts" / "douyin_cdp_source_watch_probe.mjs").read_text(encoding="utf-8")
    daily = (root / "scripts" / "daily_pipeline.py").read_text(encoding="utf-8")
    outer = (root / "scripts" / "run_daily_collection_job.py").read_text(encoding="utf-8")
    checks = {
        "scheduled_runs_one_current_douyin_attempt": (
            outer.count("daily_pipeline.py") == 1
            and daily.count("douyin_cdp_source_watch_probe.mjs") == 1
            and "--force-fetch-douyin" not in outer + daily
        ),
        "outer_rejects_limited_plan_before_env": "validate_account_limit_argv(sys.argv" in outer and outer.index("validate_account_limit_argv(sys.argv") < outer.index("load_local_env()"),
        "daily_rejects_limited_plan_before_env": "validate_account_limit_argv(sys.argv" in daily and daily.index("validate_account_limit_argv(sys.argv") < daily.index("load_local_env()"),
        "node_rejects_limited_plan_before_output": "validateFullAccountLimitArgs(process.argv.slice(2))" in node and node.index("validateFullAccountLimitArgs(process.argv.slice(2))") < node.index("fs.mkdirSync(options.outDir"),
        "no_subset_account_alias": "--only-account-names" not in node + daily + outer and "onlyAccountNames" not in node,
        "no_account_limit_environment_override": "DOUYIN_ACCOUNT_LIMIT" not in node + daily + outer,
        "no_account_plan_truncation": "rows.slice(0" not in node,
        "canonical_cdp_only": "127.0.0.1:9333" in node and "127.0.0.1:9222" not in node,
        "no_legacy_http_probe_in_scheduled_path": "douyin_source_watch_probe.py" not in outer + daily,
        "no_editorial_fallback_item_builder": "buildFallbackContentItem" not in node and "fallbackItems" not in node,
        "check_only_does_not_contact_cdp": "cdp_contacted: false" in node and node.index("if (options.checkOnly)") < node.index("let version;"),
    }
    return {
        "ok": all(checks.values()),
        "prohibited_path_count": sum(1 for value in checks.values() if not value),
        "checks": checks,
    }


def load_probe_rows(path: str) -> list[dict[str, Any]]:
    if not path:
        return []
    file_path = Path(path).expanduser()
    if not file_path.exists():
        raise SystemExit(f"Missing probe report: {file_path}")
    if file_path.suffix.lower() == ".csv":
        with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))
    data = json.loads(file_path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("rows"), list):
        return data["rows"]
    if isinstance(data, list):
        return data
    return []


def write_report(report: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "source_governance_report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path




def main() -> int:
    parser = argparse.ArgumentParser(description="AR-026 source governance dry-run and full-account coverage report.")
    parser.add_argument("--config", default=str(CONFIG))
    parser.add_argument("--probe-report", default="", help="Optional Douyin probe JSON/CSV to merge into coverage.")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    sources = load_config_sources(Path(args.config))
    probe_rows = load_probe_rows(args.probe_report)
    governance = flow.source_governance_plan(sources)
    coverage = flow.collection_coverage_report(sources, probe_rows)
    report = {
        "ok": True,
        "mode": "local-config",
        "dry_run_only": True,
        "source_count": len(sources),
        "governance": governance,
        "coverage": coverage,
        "safety": {
            "writes_feishu": False,
            "deletes_sources": False,
            "touches_historical_03": False,
        },
        "zero_fallback_audit": zero_fallback_audit(),
    }
    report["ok"] = report["ok"] and report["zero_fallback_audit"]["ok"]
    out_dir = Path(args.out_dir)
    path = write_report(report, out_dir)
    audit_path = out_dir / "zero_fallback_audit.json"
    audit_path.write_text(json.dumps(report["zero_fallback_audit"], ensure_ascii=False, indent=2), encoding="utf-8")
    report["zero_fallback_audit_path"] = str(audit_path)
    write_report(report, out_dir)
    report["output"] = str(path)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
