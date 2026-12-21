#!/usr/bin/env python3
"""Validate AR-020D staging records, card pages, and visible DOM by content identity."""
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

DOM_LABELS = {
    "原始来源标题": "原始标题：",
    "原始发布文案": "原始发布文案：",
    "研究摘要": "来源摘要：",
    "受众钩子": "受众钩子：",
    "我的切入": "Austin 角度：",
    "内容结构": "内容结构：",
    "研究置信度": "研究置信度：",
    "需要补的证据": "缺口：",
}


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


def display_equivalent(source: str, displayed: str, *, empty_placeholder: str = "") -> bool:
    source = normalized(source)
    displayed = normalized(displayed)
    if not source and empty_placeholder:
        return displayed == empty_placeholder
    if displayed == source:
        return True
    return displayed.endswith("...") and source.startswith(displayed[:-3].rstrip())


def assert_record_readback(expected: list[dict[str, Any]], actual: list[dict[str, Any]]) -> list[dict[str, str]]:
    if len(expected) != len(actual):
        raise VisibleClosureError(f"record_count_mismatch:{len(expected)}!={len(actual)}")
    results = []
    for index, (expected_row, actual_row) in enumerate(zip(expected, actual), start=1):
        expected_fields = canonical_snapshot(expected_row)
        actual_fields = canonical_snapshot(actual_row.get("fields", actual_row))
        mismatches = [name for name in VISIBLE_FIELDS if expected_fields[name] != actual_fields[name]]
        if mismatches:
            raise VisibleClosureError(f"record_{index}_field_mismatch:{','.join(mismatches)}")
        results.append({
            "record_id": normalized(actual_row.get("record_id")),
            "source_url": expected_fields["来源链接"],
            "snapshot_hash": snapshot_hash(expected_fields),
        })
    record_ids = [item["record_id"] for item in results]
    if any(not item for item in record_ids) or len(record_ids) != len(set(record_ids)):
        raise VisibleClosureError("record_ids_missing_or_duplicate")
    return results


def card_markdown_rows(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in manifest.get("pages", []):
        candidate_ids = page.get("candidate_ids", [])
        markdown = [
            item.get("content", "")
            for item in page.get("card", {}).get("body", {}).get("elements", [])
            if item.get("tag") == "markdown" and str(item.get("content", "")).startswith("**")
        ]
        if len(markdown) != len(candidate_ids):
            raise VisibleClosureError(f"page_{page.get('page')}_manifest_candidate_count_mismatch")
        for candidate_id, content in zip(candidate_ids, markdown):
            title_match = re.match(r"\*\*\d+\.\s*(.*?)\*\*", content)
            link_match = re.search(r"\[查看原始(?:视频|文章)\]\((https?://[^)]+)\)", content)
            values = {"选题标题": normalized(title_match.group(1) if title_match else ""), "来源链接": normalized(link_match.group(1) if link_match else "")}
            for field, label in DOM_LABELS.items():
                match = re.search(rf"(?:^|\n){re.escape(label)}([^\n]*)", content)
                values[field] = normalized(match.group(1) if match else "")
            values["推荐动作"] = "生成脚本包"
            rows.append({"record_id": normalized(candidate_id), "fields": values})
    return rows


def parse_dom_page(text: str, html: str) -> list[dict[str, Any]]:
    starts = list(re.finditer(r"(?m)^(\d+)\.\s+(.+)$", text))
    links = re.findall(r'href="(https?://[^"]+)"[^>]*>查看原始(?:视频|文章)</a>', html)
    rows = []
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        block = text[start.end():end]
        values = {"选题标题": normalized(start.group(2)), "来源链接": normalized(links[index] if index < len(links) else "")}
        for field, label in DOM_LABELS.items():
            match = re.search(rf"(?m)^{re.escape(label)}(.*)$", block)
            values[field] = normalized(match.group(1) if match else "")
        values["推荐动作"] = "生成脚本包"
        rows.append({"fields": values})
    return rows


def dom_snapshot_hash(text: str, html: str) -> str:
    return hashlib.sha256((normalized(text) + "\n" + html).encode("utf-8")).hexdigest()
