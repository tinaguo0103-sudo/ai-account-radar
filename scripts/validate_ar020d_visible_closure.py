#!/usr/bin/env python3
"""Build expected AR-020D staging rows and canonical field snapshots."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any


VISIBLE_FIELDS = (
    "选题标题",
    "来源链接",
    "原始来源标题",
    "原始发布文案",
    "研究摘要",
    "受众钩子",
    "研究置信度",
    "我的切入",
    "内容结构",
    "需要补的证据",
    "推荐动作",
)


class VisibleClosureError(RuntimeError):
    pass


def normalized(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def canonical_snapshot(fields: dict[str, Any]) -> dict[str, str]:
    return {name: normalized(fields.get(name, "")) for name in VISIBLE_FIELDS}


def expected_staging_rows_from_original(
    original_rows: list[dict[str, Any]], visible_title_marker: str
) -> list[dict[str, str]]:
    """Map original final rows without consulting writer output or fallback helpers."""
    expected = []
    for index, row in enumerate(original_rows):
        title = normalized(row.get("选题命题"))
        natural_angle = normalized(row.get("我的切入"))
        if not title:
            raise VisibleClosureError(f"original_row_{index}_missing_owner:选题命题")
        if not natural_angle:
            raise VisibleClosureError(f"original_row_{index}_missing_owner:我的切入")
        expected.append({
            "选题标题": f"{visible_title_marker}{title}",
            "来源链接": normalized(row.get("来源链接")),
            "原始来源标题": normalized(row.get("原始来源标题")),
            "原始发布文案": normalized(row.get("原始发布文案")),
            "研究摘要": normalized(row.get("研究摘要")),
            "受众钩子": normalized(row.get("受众钩子")),
            "研究置信度": normalized(row.get("研究置信度")),
            "我的切入": natural_angle,
            "内容结构": normalized(row.get("内容结构")),
            "需要补的证据": normalized(row.get("需要补的证据")),
            "推荐动作": normalized(row.get("推荐动作")),
        })
    return expected


def snapshot_hash(fields: dict[str, Any]) -> str:
    payload = json.dumps(canonical_snapshot(fields), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
