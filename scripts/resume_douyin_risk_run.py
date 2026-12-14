#!/usr/bin/env python3
"""Resume only checkpoint-pending Douyin accounts for one exact run."""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from collection_process import DOUYIN_TIMEOUT, install_termination_handler, run_collection
from source_control import RUN_RE, SourceControl

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source-db", required=True, type=Path)
    parser.add_argument("--artifact-root", type=Path)
    args = parser.parse_args()
    if not RUN_RE.fullmatch(args.run_id):
        raise SystemExit("wrong_run")
    artifact_root = args.artifact_root.resolve() if args.artifact_root else ROOT / "output" / "runs"
    run_root = artifact_root / args.run_id
    out_dir = run_root / "sources" / "douyin"
    config = out_dir / "source_plan_config.json"
    if not config.is_file() or not out_dir.is_dir():
        raise SystemExit("douyin_resume_artifacts_missing")
    risk = SourceControl(args.source_db).get_douyin_risk_state(args.run_id)
    if risk["state"]["status"] != "resume_ready":
        raise SystemExit("douyin_resume_not_ready")
    env = dict(os.environ, AI_ACCOUNT_RADAR_RUN_ID=args.run_id)
    command = [
        "node", str(ROOT / "scripts" / "douyin_cdp_source_watch_probe.mjs"),
        "--cdp", "http://127.0.0.1:9333",
        "--out-dir", str(out_dir),
        "--config", str(config),
        "--source-db", str(args.source_db.resolve()),
        "--account-limit", "0",
    ]
    if args.artifact_root:
        command.extend(["--artifact-root", str(artifact_root)])
    return run_collection(
        command, timeout=DOUYIN_TIMEOUT, cwd=ROOT, env=env, stdout=None, stderr=None,
    ).returncode


if __name__ == "__main__":
    install_termination_handler()
    raise SystemExit(main())
