#!/usr/bin/env python3
"""Loopback-only HTTP adapter over the source-control domain service."""
from __future__ import annotations

import argparse
import hmac
import json
import os
import subprocess
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from collection_process import run_collection
from daily_workflow import artifact_state_dir
from source_control import DEFAULT_DB, RUN_RE, SourceControl, SourceControlError

ROOT = Path(__file__).resolve().parents[1]
CANONICAL_PROFILE_IDENTITY = "fixed_douyin_profile_9333"
MAX_BODY_BYTES = 1 * 1024 * 1024
ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class HttpGuardError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def run_preflight() -> dict:
    try:
        result = run_collection(
            ["python3", str(ROOT / "scripts" / "check_douyin_session.py"), "--port", "9333"],
            cwd=ROOT, timeout=35,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "login_preflight_timeout", "login_state": "indeterminate"}
    except OSError:
        return {"ok": False, "status": "login_preflight_failed", "login_state": "indeterminate"}
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = {"ok": False, "status": "login_preflight_failed", "login_state": "indeterminate"}
    payload["returncode"] = result.returncode
    return payload


def open_fixed_profile_foreground() -> dict:
    result = subprocess.run(
        ["python3", str(ROOT / "scripts" / "start_douyin_cdp_chrome.py"), "--port", "9333", "--foreground"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    return {
        "ok": result.returncode == 0,
        "status": "fixed_profile_foreground_requested" if result.returncode == 0 else "fixed_profile_foreground_failed",
        "profile_identity": CANONICAL_PROFILE_IDENTITY,
    }


def start_exact_resume(run_id: str, database: Path, artifact_root: Path | None = None) -> dict:
    if not RUN_RE.fullmatch(run_id):
        raise SourceControlError("wrong_run")
    run_root = (artifact_root or ROOT / "output" / "runs") / run_id / "sources" / "douyin"
    if not (run_root / "source_plan_config.json").is_file():
        raise SourceControlError("douyin_resume_artifacts_missing")
    command = [
        "python3", str(ROOT / "scripts" / "resume_douyin_risk_run.py"),
        "--run-id", run_id, "--source-db", str(database),
    ]
    if artifact_root is not None:
        command.extend(["--artifact-root", str(artifact_root.resolve())])
    with (run_root / "manual_resume.log").open("ab") as handle:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return {
        "ok": True,
        "status": "resuming",
        "run_id": run_id,
        "profile_identity": CANONICAL_PROFILE_IDENTITY,
        "process_id": process.pid,
    }


class Handler(BaseHTTPRequestHandler):
    service: SourceControl
    instance_id: str
    artifact_root: Path | None = None
    shared_secret: str = ""
    request_counts: dict[str, int] = {}

    def count_request(self, path: str) -> None:
        self.request_counts[path] = self.request_counts.get(path, 0) + 1

    def send_json(self, status: int, value: object) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def check_guard(self, *, write: bool) -> None:
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed_origin = urlparse(origin)
            if parsed_origin.scheme != "http" or parsed_origin.hostname not in ALLOWED_LOOPBACK_HOSTS:
                raise HttpGuardError(403, "forbidden_origin")
        if self.shared_secret:
            provided = (self.headers.get("X-Source-Control-Token") or "").strip()
            if not provided or not hmac.compare_digest(provided, self.shared_secret):
                raise HttpGuardError(401, "unauthorized_source_control_token")
        if write:
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise HttpGuardError(415, "unsupported_content_type")

    def body(self) -> dict:
        raw_length = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_length)
        except ValueError as error:
            raise HttpGuardError(400, "invalid_content_length") from error
        if length < 0 or length > MAX_BODY_BYTES:
            raise HttpGuardError(413, "request_body_too_large")
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            value = json.loads(raw or b"{}")
        except json.JSONDecodeError as error:
            raise HttpGuardError(400, "invalid_json_body") from error
        if not isinstance(value, dict):
            raise SourceControlError("request_body_invalid")
        return value

    def do_GET(self) -> None:  # noqa: N802
        route = urlparse(self.path)
        self.count_request(route.path)
        try:
            self.check_guard(write=False)
            if route.path == "/v1/sources":
                value = self.service.get_source_snapshot()
            elif route.path == "/v1/identity":
                value = self.service.get_authority_identity(self.instance_id)
            elif route.path == "/v1/plan":
                value = self.service.build_collection_plan()
            elif route.path == "/v1/douyin-risk":
                value = self.service.get_douyin_risk_state(parse_qs(route.query).get("run_id", [None])[0])
            elif route.path.startswith("/v1/commands/"):
                value = self.service.get_command_result(route.path.rsplit("/", 1)[-1])
            elif route.path == "/v1/request-counts":
                value = {"ok": True, "counts": dict(self.request_counts)}
            else:
                return self.send_json(404, {"error": "not_found"})
            self.send_json(200, value)
        except HttpGuardError as error:
            if error.status == 413:
                self.close_connection = True
            self.send_json(error.status, {"error": error.code})
        except SourceControlError as error:
            self.send_json(409, {"error": str(error)})

    def do_POST(self) -> None:  # noqa: N802
        route = urlparse(self.path)
        self.count_request(route.path)
        try:
            self.check_guard(write=True)
            payload = self.body()
            if route.path == "/v1/commands":
                value = self.service.apply_config_command(
                    str(payload.get("command_id") or ""),
                    int(payload.get("expected_revision")),
                    list(payload.get("operations") or []),
                    actor=str(payload.get("actor") or "local_ui"),
                )
            elif route.path == "/v1/rollback":
                value = self.service.rollback_to_revision(
                    str(payload.get("command_id") or ""),
                    int(payload.get("expected_revision")),
                    int(payload.get("target_revision")),
                )
            elif route.path == "/v1/douyin-risk/open-foreground":
                value = open_fixed_profile_foreground()
                if not value["ok"]:
                    return self.send_json(409, value)
            elif route.path == "/v1/douyin-risk/confirm-verification":
                run_id = str(payload.get("run_id") or "")
                if not RUN_RE.fullmatch(run_id):
                    raise SourceControlError("wrong_run")
                current = self.service.get_douyin_risk_state(run_id)
                if current["state"]["status"] != "waiting_manual_verification":
                    raise SourceControlError("douyin_risk_not_waiting")
                if current["state"]["profile_identity"] != CANONICAL_PROFILE_IDENTITY:
                    raise SourceControlError("douyin_profile_identity_mismatch")
                preflight = run_preflight()
                verified = (
                    preflight.get("ok") is True and preflight.get("login_state") == "logged_in"
                    and preflight.get("status") == "session_verified" and preflight.get("returncode", 0) == 0
                )
                try:
                    value = self.service.confirm_douyin_verification(
                        run_id, CANONICAL_PROFILE_IDENTITY, "session_verified" if verified else "indeterminate",
                        start_resume=lambda: start_exact_resume(run_id, self.service.path, self.artifact_root),
                    )
                except OSError:
                    return self.send_json(503, {"error": "douyin_resume_start_failed"})
                if not value["claimed"] and value["state"]["status"] != "waiting_manual_verification":
                    raise SourceControlError("douyin_risk_not_waiting")
                value["preflight"] = {
                    "ok": verified,
                    "status": str(preflight.get("status") or ""),
                    "login_state": str(preflight.get("login_state") or "indeterminate"),
                }
                if preflight.get("error") == "dom_probe_timeout":
                    value["preflight"]["error"] = "dom_probe_timeout"
            else:
                return self.send_json(404, {"error": "not_found"})
            self.send_json(200, value)
        except HttpGuardError as error:
            if error.status == 413:
                self.close_connection = True
            self.send_json(error.status, {"error": error.code})
        except (SourceControlError, ValueError, TypeError) as error:
            self.send_json(409, {"error": str(error)})

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path)
    parser.add_argument("--artifact-root", type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4180)
    parser.add_argument("--instance-id", required=True)
    parser.add_argument("--secret", default=os.environ.get("SOURCE_CONTROL_TOKEN", ""))
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost"}:
        raise SystemExit("source_control_http_must_bind_loopback")
    Handler.artifact_root = args.artifact_root.resolve() if args.artifact_root else None
    Handler.service = SourceControl(args.db or artifact_state_dir(Handler.artifact_root) / DEFAULT_DB.name)
    Handler.instance_id = args.instance_id
    Handler.shared_secret = str(args.secret or "").strip()
    Handler.request_counts = {}
    Handler.service.initialize()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
