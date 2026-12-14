"""按物理行读取采集产物，保留可用记录和坏行位置。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_jsonl(path: Path, issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    bad_lines = []
    try:
        with path.open("rb") as handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    row = None
                if isinstance(row, dict):
                    rows.append(row)
                else:
                    bad_lines.append(number)
    except OSError as exc:
        issues.append({
            "path": str(path), "reason": "missing_file" if isinstance(exc, FileNotFoundError) else "read_error",
            "line_numbers": [], "count": 1,
        })
    if bad_lines:
        issues.append({
            "path": str(path), "reason": "invalid_jsonl",
            "line_numbers": bad_lines, "count": len(bad_lines),
        })
    return rows
