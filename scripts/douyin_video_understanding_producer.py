#!/usr/bin/env python3
"""Product-owned Douyin discovery, OCR-first understanding, and cleanup runtime."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from collection_process import STEP_TIMEOUT, install_termination_handler, run_collection
from douyin_video_understanding import (
    apply_policy_decisions,
    budget_selection,
    canonical,
    digest,
    fold_near_duplicates,
    merge_candidates,
)
from video_evidence_merge import (
    reconcile_ocr,
    reconcile_primary_asr,
    reconcile_whisper,
    segment_coverage,
    segment_intervals,
    shift_whisper_times,
)

ROOT = Path(__file__).resolve().parents[1]
DISCOVERY = ROOT / "scripts/douyin_video_discovery.mjs"
MEDIA_RESOLVER = ROOT / "scripts/douyin_video_media_resolver.mjs"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138 Safari/537.36"
)
RUNTIME_CONFIG_ENV = "DOUYIN_VIDEO_RUNTIME_CONFIG"


class ProducerError(RuntimeError):
    pass


def run_video_collection(command: list[str], stage: str) -> subprocess.CompletedProcess[str]:
    try:
        return run_collection(command, timeout=STEP_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise ProducerError(f"{stage}_timeout") from exc
    except OSError as exc:
        raise ProducerError(f"{stage}_error:{type(exc).__name__}") from exc


def file_hash(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def compact(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def normalize_candidate_shape(raw: dict[str, Any]) -> dict[str, Any]:
    row = json.loads(json.dumps(raw, ensure_ascii=False))
    aliases = {
        "source_url": ("source_url", "来源链接", "内容链接"),
        "title": ("title", "原始来源标题", "内容标题", "选题标题"),
        "author": ("author", "账号名/公众号名", "账号", "作者"),
        "published_at": ("published_at", "发布时间"),
        "likes": ("likes", "点赞数"),
        "comments": ("comments", "评论数"),
        "favorites": ("favorites", "收藏数"),
        "shares": ("shares", "分享数"),
    }
    for target, keys in aliases.items():
        if row.get(target) not in (None, ""):
            continue
        for key in keys:
            if row.get(key) not in (None, ""):
                row[target] = row[key]
                break
    match = re.search(r"douyin\.com/video/(\d+)", str(row.get("source_url") or ""))
    if not row.get("aweme_id") and match:
        row["aweme_id"] = match.group(1)
    if row.get("aweme_id") and not row.get("source_url"):
        row["source_url"] = f"https://www.douyin.com/video/{row['aweme_id']}"
    row.setdefault("discovery_source", "configured_account")
    row.setdefault("published_at", "")
    row.setdefault("author", "")
    row.setdefault("title", "")
    row.setdefault("fact_missing_reasons", {})
    row.setdefault("fact_provenance", {"capture": "configured_account_collection"})
    if not row.get("raw_identity"):
        row["raw_identity"] = digest({
            "aweme_id": row.get("aweme_id"),
            "source_url": row.get("source_url"),
            "title": row.get("title"),
        })
    if not row.get("aweme_id") or not row.get("source_url"):
        raise ProducerError("video_candidate_identity_missing")
    return row


def atomic_json(path: Path, payload: Any) -> None:
    encoded = (canonical(payload) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() == encoded:
            return
        raise ProducerError("producer_artifact_conflict")
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)
    if path.read_bytes() != encoded:
        raise ProducerError("producer_artifact_readback_unknown")


def validate_runtime(config: dict[str, Any]) -> dict[str, Path]:
    executables = {
        "ffmpeg": "video_ffmpeg",
        "vision_ocr_binary": "video_vision_runtime",
        "sensevoice_python": "video_asr_runtime",
    }
    models = {
        "sensevoice_model": (
            "video_asr_model",
            ("model.pt", "config.yaml", "am.mvn", "tokens.json",
             "chn_jpn_yue_eng_ko_spectok.bpe.model"),
        ),
        "fsmn_vad_model": (
            "video_vad_model",
            ("model.pt", "config.yaml", "am.mvn"),
        ),
    }
    output: dict[str, Path] = {}
    for key, prefix in executables.items():
        raw = str(config.get(key) or "").strip()
        value = Path(raw).expanduser()
        if not raw:
            raise ProducerError(f"{prefix}_missing")
        if value.is_symlink() and not value.exists():
            raise ProducerError(f"{prefix}_broken_symlink")
        if not value.exists():
            raise ProducerError(f"{prefix}_missing")
        if not value.is_file():
            raise ProducerError(f"{prefix}_not_file")
        if not os.access(value, os.X_OK):
            raise ProducerError(f"{prefix}_not_executable")
        # Virtualenv Python launchers must retain their symlink path so Python
        # discovers the venv site-packages instead of the base interpreter.
        output[key] = value.absolute() if key.endswith("_python") else value.resolve()
    for key, (prefix, required_files) in models.items():
        raw = str(config.get(key) or "").strip()
        value = Path(raw).expanduser()
        if not raw or not value.exists():
            raise ProducerError(f"{prefix}_missing")
        if not value.is_dir():
            raise ProducerError(f"{prefix}_not_directory")
        for relative in required_files:
            required = value / relative
            if not required.is_file() or not os.access(required, os.R_OK):
                raise ProducerError(f"{prefix}_required_file_missing:{relative}")
            if required.stat().st_size == 0:
                raise ProducerError(f"{prefix}_required_file_empty:{relative}")
        output[key] = value.resolve()
    timeout = float(config.get("readiness_probe_timeout_seconds") or 20)
    if timeout <= 0 or timeout > 60:
        raise ProducerError("video_runtime_probe_timeout_invalid")
    _probe_runtime(
        [str(output["ffmpeg"]), "-version"],
        timeout,
        "video_ffmpeg",
        lambda result: "ffmpeg version" in (result.stdout + result.stderr).lower(),
    )
    _probe_runtime(
        [str(output["vision_ocr_binary"])],
        timeout,
        "video_vision_runtime",
        lambda result: result.stdout.strip() == "[]",
    )
    _probe_runtime(
        [
            str(output["sensevoice_python"]), "-c",
            "import funasr; from funasr import AutoModel; print('sensevoice_runtime_ready')",
        ],
        timeout,
        "video_asr_runtime",
        lambda result: result.stdout.strip().endswith("sensevoice_runtime_ready"),
    )
    return output


def _probe_runtime(
    command: list[str],
    timeout: float,
    prefix: str,
    validate_output: Any,
) -> None:
    try:
        result = subprocess.run(
            command, text=True, capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise ProducerError(f"{prefix}_probe_timeout") from error
    except OSError as error:
        raise ProducerError(f"{prefix}_probe_unavailable") from error
    if result.returncode != 0:
        raise ProducerError(f"{prefix}_probe_nonzero")
    if not validate_output(result):
        raise ProducerError(f"{prefix}_probe_invalid_output")


def policy_decisions(
    candidates: list[dict[str, Any]],
    policy: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    policy = policy or {}
    normalized_candidates = [normalize_candidate_shape(row) for row in candidates]
    eligible = [
        row for row in normalized_candidates
        if row.get("likes") is not None and (
            row.get("published_at")
            or row.get("published_recency", {}).get("minimum_seconds") is not None
        )
    ]
    totals = sorted(int(row.get("likes") or 0) for row in eligible)
    percentile = float(policy.get("relative_engagement_percentile", 0.6))
    relative_floor = totals[max(0, int(len(totals) * percentile) - 1)] if totals else 0
    title_patterns = list(policy.get("title_value_patterns") or [
        r"\bAI\b", "人工智能", "模型", "Agent", "Prompt", "工作流", "智能体", "豆包", "Claude", "GPT",
    ])
    title_expression = "|".join(f"(?:{value})" for value in title_patterns)
    exploration_limit = int(policy.get("exploration_limit", 2))
    exploration_used = 0
    output = []
    eligible_ids = {str(row["aweme_id"]) for row in eligible}
    for row in normalized_candidates:
        title_value = bool(re.search(title_expression, str(row.get("title") or ""), re.I))
        total = int(row.get("likes") or 0)
        engagement = bool(
            str(row["aweme_id"]) in eligible_ids
            and totals and total > 0 and total >= relative_floor
        )
        exploration = (
            row.get("discovery_source") == "dynamic_search"
            and not title_value and not engagement and exploration_used < exploration_limit
        )
        if exploration:
            exploration_used += 1
        reasons = [
            reason for reason, enabled in (
                ("title_value", title_value),
                ("engagement_relative", engagement),
                ("exploration", exploration),
            ) if enabled
        ]
        output.append({
            "candidate_id": f"douyin:{row['aweme_id']}",
            "selected": bool(reasons),
            "reasons": reasons,
            "evidence": {
                "likes_recency_relative": engagement,
                "complete_interaction": engagement and all(
                    row.get(key) is not None for key in ("comments", "favorites", "shares")
                ),
                "title_value": title_value,
                "persona_fit": False,
                "exploration": exploration,
            },
            "explanation": (
                "点赞与时效证据、标题价值或探索任一成立；"
                "不使用双门槛或固定点赞阈值，点赞证据不冒充完整互动热门。"
            ),
        })
    return output


def download(
    url: str,
    destination: Path,
    timeout: int,
    max_bytes: int,
    referer: str,
) -> dict[str, Any]:
    if not url.startswith(("https://", "http://")):
        raise ProducerError("video_media_url_invalid")
    if not re.fullmatch(r"https://www\.douyin\.com/video/\d+", referer):
        raise ProducerError("video_media_referer_invalid")
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Referer": referer},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, destination.open("wb") as out:
            if getattr(response, "status", 200) != 200:
                raise ProducerError("video_media_fetch_failed")
            started = time.monotonic()
            written = 0
            while True:
                if time.monotonic() - started > timeout:
                    raise ProducerError("video_media_fetch_deadline_exceeded")
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ProducerError("video_media_size_limit_exceeded")
                out.write(chunk)
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise ProducerError(f"video_media_fetch_failed:{type(error).__name__}") from error
    if not destination.exists() or not destination.stat().st_size:
        raise ProducerError("video_media_empty")
    return {"sha256": file_hash(destination), "bytes": destination.stat().st_size}


def command(
    args: list[str],
    error: str,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(args, text=True, capture_output=True, env=env, timeout=600)
    except subprocess.TimeoutExpired as timeout_error:
        raise ProducerError(f"{error}:bounded_stage_timeout") from timeout_error
    if result.returncode != 0:
        raise ProducerError(f"{error}:{result.returncode}")
    return result


def dedupe_ocr(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output = []
    for row in rows:
        text = compact(str(row.get("text") or ""))
        if not text:
            continue
        match = re.search(r"(\d+)$", Path(str(row["path"])).stem)
        second = max(0, int(match.group(1)) - 1) if match else len(output)
        output.append({
            "start": second,
            "end": second + 1,
            "text": text,
            "frame_sha256": file_hash(Path(row["path"])),
        })
    return output


def screen_facts(title: str, timeline: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    text = "\n".join(row["text"] for row in timeline)
    output: list[dict[str, Any]] = []
    urls = re.findall(r"(?:https?://|www\.)[^\s]+", text, re.I)
    output.extend({"kind": "url", "value": value, "verified": False} for value in urls[:8])
    tools = sorted(set(re.findall(
        r"\b(?:AI|AIGC|Agent|Prompt|WorkBuddy|OpenBear|LibTV|Claude|ChatGPT|GPT-\w+)\b|豆包",
        f"{title}\n{text}", re.I,
    )))
    output.extend({"kind": "tool_name", "value": value, "verified": True} for value in tools)
    output.extend({
        "kind": "number", "value": value, "verified": True,
    } for value in sorted(set(re.findall(r"\b\d+(?:\.\d+)?\b", text)))[:30])
    if re.search(r"(?:提示词|prompt)", text, re.I):
        output.append({"kind": "prompt", "value": "screen_prompt_present", "verified": False})
    if re.search(r"(?:代码|python|javascript|json|yaml|skill\.md)", text, re.I):
        output.append({"kind": "code", "value": "screen_code_present", "verified": False})
    for name, value in re.findall(
        r"([A-Za-z_][A-Za-z0-9_.-]{1,30})\s*[:=]\s*([A-Za-z0-9_.:/-]{1,80})",
        text,
    )[:20]:
        output.append({
            "kind": "parameter",
            "value": f"{name}={value}",
            "verified": True,
        })
    unresolved = []
    if re.search(r"(?:https?://|www\.)", text, re.I) and not urls:
        unresolved.append({"term": "incomplete_url", "reason": "ocr_url_incomplete"})
    ascii_terms = re.findall(r"\b[A-Za-z][A-Za-z0-9.-]{2,}\b", text)
    if ascii_terms and not tools:
        unresolved.append({"term": "english_proper_noun", "reason": "ocr_asr_confirmation_required"})
    return output, unresolved


def asr_worker(config: dict[str, Any], audio: Path) -> dict[str, Any]:
    result_path = audio.with_suffix(".sensevoice.json")
    env = os.environ.copy()
    configured_ffmpeg_dir = str(Path(config["ffmpeg"]).resolve().parent)
    env["PATH"] = f"{configured_ffmpeg_dir}{os.pathsep}{env.get('PATH', '')}"
    args = [
        str(config["sensevoice_python"]), str(Path(__file__).resolve()), "asr-worker",
        "--audio", str(audio), "--result", str(result_path),
        "--model", str(config["sensevoice_model"]), "--vad", str(config["fsmn_vad_model"]),
    ]
    command(args, "video_asr_failed", env=env)
    return json.loads(result_path.read_text())


def full_worker(config: dict[str, Any], audio: Path) -> dict[str, Any] | None:
    python = Path(str(config.get("whisper_python") or ""))
    model = str(config.get("whisper_model") or "")
    if not python.exists() or not model:
        return None
    result_path = audio.with_suffix(".full.json")
    command([
        str(python), str(Path(__file__).resolve()), "whisper-worker",
        "--audio", str(audio), "--result", str(result_path), "--model", model,
    ], "video_full_asr_failed")
    return json.loads(result_path.read_text())


def representative_frame_indices(frame_count: int) -> list[int]:
    """Return a deterministic start/middle/end spread without duplicate frames."""
    if frame_count <= 0:
        return []
    return sorted({0, frame_count // 2, frame_count - 1})


def measured_media_duration(ffmpeg: Path, media: Path) -> float:
    """Measure decoded media duration using the configured ffmpeg toolchain."""
    probe = ffmpeg.resolve().with_name("ffprobe")
    try:
        if probe.is_file():
            result = subprocess.run(
                [str(probe), "-v", "error", "-show_entries", "format=duration", "-of", "json", str(media)],
                text=True, capture_output=True, timeout=20,
            )
            if result.returncode:
                raise ProducerError("video_media_duration_unavailable")
            seconds = float(json.loads(result.stdout)["format"]["duration"])
        else:
            result = subprocess.run(
                [str(ffmpeg), "-hide_banner", "-i", str(media)],
                text=True, capture_output=True, timeout=20,
            )
            match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
            if not match:
                raise ProducerError("video_media_duration_unavailable")
            seconds = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as error:
        raise ProducerError("video_media_duration_unavailable") from error
    if not math.isfinite(seconds) or seconds <= 0:
        raise ProducerError("video_media_duration_unavailable")
    return seconds


def _owned_media_identity(candidate: dict[str, Any]) -> bool:
    identity = str(candidate.get("aweme_id") or "")
    ownership = candidate.get("media_ownership") if isinstance(candidate.get("media_ownership"), dict) else {}
    return bool(
        identity
        and ownership.get("status") == "response_media_identity_verified"
        and all(str(ownership.get(key) or "") == identity for key in ("requested_id", "landed_id", "response_id"))
    )


def _unprocessed_resolution(candidate: dict[str, Any], run_id: str, trigger: str) -> dict[str, Any]:
    status = str(candidate.get("media_resolution_status") or "media_not_extracted")
    reasons = {
        "identity_conflict": "video_identity_conflict",
        "non_video_article": "non_video_article_typed_no_media_playback",
        "non_video_image_text": "non_video_image_text_typed_no_media_playback",
        "source_not_found": "site_reported_source_not_found",
        "access_restricted": "site_reported_access_restricted",
        "playback_error_visible": "site_reported_playback_error",
        "media_not_extracted": "video_media_not_extracted",
    }
    return {
        "run_id": run_id,
        "aweme_id": str(candidate.get("aweme_id") or ""),
        "source_url": candidate.get("source_url"),
        "status": "failed",
        "failure": reasons.get(status, f"video_resolution_not_processable:{status}"),
        "media_resolution_status": status,
        "media_ownership": candidate.get("media_ownership"),
        "media_processing_attempted": False,
        "trigger": trigger,
        "substitute_count": 0,
        "temporary_media_remaining": 0,
        "evidence_quality": {
            "actual_item_type": candidate.get("item_type", "unknown"),
            "media_access": "not_verified",
            "ocr": "not_attempted",
            "asr": "not_attempted",
            "visual_understanding": "not_available",
            "fact_confirmation": "pending",
            "fully_verified": False,
        },
    }


def process_audio_only(
    candidate: dict[str, Any],
    *,
    run_id: str,
    config: dict[str, Any],
    runtime: dict[str, Path],
    work_root: Path,
    trigger: str,
) -> dict[str, Any]:
    """Transcribe only exact response-owned audio; never infer visual evidence."""
    identity = str(candidate["aweme_id"])
    package: dict[str, Any] = {
        "run_id": run_id, "aweme_id": identity, "source_url": candidate["source_url"],
        "status": "failed", "media_resolution_status": "audio_only",
        "trigger": trigger, "substitute_count": 0, "temporary_media_remaining": 0,
        "media_processing_attempted": False,
    }
    if not _owned_media_identity(candidate):
        package["failure"] = "audio_media_identity_unverified"
        return package
    work = work_root / identity
    try:
        work.mkdir(parents=True, exist_ok=False)
    except OSError:
        package["failure"] = "audio_work_checkpoint_conflict"
        return package
    try:
        cap = float(candidate.get("safety_maximum_duration_seconds") or config.get("maximum_audio_duration_seconds") or 600)
        if not math.isfinite(cap) or cap <= 0 or cap > 600:
            raise ProducerError("audio_safety_policy_invalid")
        media = work / "audio-media.mp4"
        wav = work / "audio.wav"
        package["media_processing_attempted"] = True
        info = download(
            str(candidate.get("audio_url") or ""), media,
            int(config.get("timeout", 90)), int(config.get("maximum_media_bytes", 300 * 1024 * 1024)),
            str(candidate["source_url"]),
        )
        duration = measured_media_duration(runtime["ffmpeg"], media)
        if duration > cap:
            raise ProducerError("video_audio_duration_exceeds_policy")
        command([
            str(runtime["ffmpeg"]), "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(media), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav),
        ], "video_audio_extract_failed")
        asr = asr_worker({**config, **runtime}, wav)
        package.update({
            "status": "completed_with_failures",
            "asr": asr,
            "caption_timeline": [],
            "ocr": {"status": "unavailable", "frame_count": 0},
            "keyframes": [],
            "screen_text": [],
            "unresolved_terms": [],
            "failures": [{"type": "visual_track_unavailable"}],
            "audio_duration_seconds_actual": duration,
            "duration_seconds_actual": None,
            "audio_media_sha256": info["sha256"],
            "media_ownership": candidate.get("media_ownership"),
            "evidence_quality": {
                "actual_item_type": "audio_only",
                "media_access": "owned_audio_accessible",
                "asr": "completed" if asr.get("text") else "completed_empty",
                "ocr": "unavailable",
                "visual_understanding": "unavailable",
                "fact_confirmation": "pending",
                "fully_verified": False,
                "claim_boundaries": [
                    "仅有音频，不得据此断言画面、机位运动、视觉还原或完整视频验收。"
                ],
            },
        })
    except Exception as error:
        package.update({
            "status": "failed",
            "failure": str(error) if isinstance(error, ProducerError) else f"audio_processing_failed:{type(error).__name__}",
        })
    finally:
        try:
            shutil.rmtree(work)
        except OSError:
            package.update({"status": "failed", "failure": "audio_cleanup_failed", "temporary_media_remaining": 1})
    return package


def process_long_video(
    candidate: dict[str, Any],
    *,
    run_id: str,
    config: dict[str, Any],
    runtime: dict[str, Path],
    work: Path,
    media: Path,
    audio_input: Path,
    media_info: dict[str, Any],
    audio_info: dict[str, Any] | None,
    duration: float,
    keyframe_root: Path,
    trigger: str,
    remaining_budget_seconds: float,
) -> dict[str, Any]:
    policy = config.get("long_source_segmentation") if isinstance(config.get("long_source_segmentation"), dict) else {}
    segment_seconds = float(policy.get("segment_seconds", 480))
    overlap_seconds = float(policy.get("overlap_seconds", 5))
    maximum_source_seconds = float(policy.get("maximum_source_seconds", 1200))
    planned = segment_intervals(
        duration,
        segment_seconds=segment_seconds,
        overlap_seconds=overlap_seconds,
        maximum_source_seconds=maximum_source_seconds,
    )
    segments: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    pending_intervals: list[dict[str, float]] = []
    keyframes: list[dict[str, Any]] = []
    screen_rows: list[dict[str, Any]] = []
    processed_seconds = 0.0
    maximum_processed = float(policy.get("maximum_processed_media_seconds", 6500))
    if remaining_budget_seconds < 0 or remaining_budget_seconds > maximum_processed:
        raise ProducerError("long_media_budget_state_invalid")
    for index, interval in enumerate(planned):
        expected_duration = interval["end"] - interval["start"]
        if processed_seconds + expected_duration > remaining_budget_seconds:
            pending_intervals.extend(planned[index:])
            break
        segment_root = work / f"segment_{index:03d}"
        frames = segment_root / "frames"
        frames.mkdir(parents=True, exist_ok=False)
        audio = segment_root / "audio.wav"
        try:
            command([
                str(runtime["ffmpeg"]), "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(interval["start"]), "-i", str(audio_input), "-t", str(expected_duration),
                "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(audio),
            ], "video_audio_segment_extract_failed")
            actual_segment_duration = measured_media_duration(runtime["ffmpeg"], audio)
            if actual_segment_duration > 600 or abs(actual_segment_duration - expected_duration) > 0.15:
                raise ProducerError("video_audio_segment_duration_mismatch")
            command([
                str(runtime["ffmpeg"]), "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(interval["start"]), "-i", str(media), "-t", str(expected_duration),
                "-vf", "fps=1,scale=960:-2", str(frames / "frame_%05d.jpg"),
            ], "video_frame_segment_extract_failed")
            frame_paths = sorted(frames.glob("*.jpg"))
            if not frame_paths:
                raise ProducerError("video_frames_empty")
            ocr = command([str(runtime["vision_ocr_binary"]), *map(str, frame_paths)], "video_ocr_failed")
            timeline = dedupe_ocr(json.loads(ocr.stdout))
            for row in timeline:
                row["start"] = float(row["start"]) + interval["start"]
                row["end"] = min(interval["end"], float(row["end"]) + interval["start"])
            asr = asr_worker({**config, **runtime}, audio)
            screen, unresolved = screen_facts(str(candidate.get("title") or ""), timeline)
            full = full_worker(config, audio) if unresolved else None
            if full:
                full = shift_whisper_times(full, interval["start"])
                unresolved = [{**row, "full_large_v3_text_sha256": full["text_sha256"]} for row in unresolved]
            saved = keyframe_root / f"{candidate['aweme_id']}_segment_{index:03d}"
            selected_frames = []
            for frame_index in representative_frame_indices(len(frame_paths)):
                frame = frame_paths[frame_index]
                target = saved / frame.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(frame, target)
                selected_frames.append({
                    "time_second": min(interval["end"], interval["start"] + frame_index),
                    "path": str(target), "sha256": file_hash(target),
                })
            keyframes.extend(selected_frames)
            screen_rows.extend(screen)
            segments.append({
                "index": index,
                "start": interval["start"], "end": interval["end"],
                "status": "media_read_complete_fact_review_pending",
                "caption_timeline": timeline,
                "asr": asr,
                "full_large_v3_fallback": full,
                "screen_text": screen,
                "unresolved_terms": unresolved,
                "keyframes": selected_frames,
                "audio_duration_seconds_actual": actual_segment_duration,
            })
            processed_seconds += actual_segment_duration
        except Exception as error:
            failures.append({"type": "segment_processing_failed", "segment_index": index,
                             "start": interval["start"], "end": interval["end"],
                             "detail": str(error) if isinstance(error, ProducerError) else type(error).__name__})
            pending_intervals.extend(planned[index + 1:])
            break
        finally:
            shutil.rmtree(segment_root, ignore_errors=True)

    timeline, ocr_trace = reconcile_ocr(segments)
    primary = reconcile_primary_asr(segments)
    fallback = reconcile_whisper(segments) if any(row.get("full_large_v3_fallback") for row in segments) else None
    coverage = segment_coverage(
        [{"start": row["start"], "end": row["end"]} for row in segments], duration,
    )
    unresolved = [
        {**warning, "source_segment_start": row["start"], "source_segment_end": row["end"]}
        for row in segments for warning in row.get("unresolved_terms", [])
    ]
    if pending_intervals:
        failures.append({"type": "long_media_budget_or_segment_pending", "pending_intervals": pending_intervals})
    if not coverage["full_coverage"] and not failures:
        failures.append({"type": "long_media_coverage_incomplete"})
    return {
        "run_id": run_id,
        "aweme_id": candidate["aweme_id"],
        "source_url": candidate["source_url"],
        "author": candidate.get("author", ""),
        "title": candidate.get("title", ""),
        "published_at": candidate.get("published_at", ""),
        "status": (
            "media_read_pending_resource_budget" if not segments and pending_intervals
            else "completed_with_failures" if failures or unresolved
            else "completed"
        ),
        "media_resolution_status": candidate.get("media_resolution_status", "resolved"),
        "media_ownership": candidate.get("media_ownership"),
        "media_duration_seconds_actual": duration,
        "audio_duration_seconds_actual": measured_media_duration(runtime["ffmpeg"], audio_input),
        "processed_media_seconds": processed_seconds,
        "media_processing_attempted": bool(segments),
        "planned_intervals": planned,
        "coverage": coverage,
        "pending_intervals": pending_intervals,
        "segments": segments,
        "caption_timeline": timeline,
        "ocr_duplicate_trace": ocr_trace,
        "asr": {
            "primary_model": "iic/SenseVoiceSmall",
            **primary,
        },
        "full_large_v3_fallback": fallback,
        "screen_text": list({canonical(row): row for row in screen_rows}.values()),
        "keyframes": keyframes,
        "unresolved_terms": unresolved,
        "failures": failures,
        "ocr": {
            "engine": "macOS Vision accurate zh-Hans/en-US",
            "binary_sha256": file_hash(runtime["vision_ocr_binary"]),
            "frame_rate_fps": 1,
            "frame_count": sum(len(row.get("caption_timeline", [])) for row in segments),
            "media_sha256": media_info["sha256"],
            "audio_media_sha256": audio_info["sha256"] if audio_info else media_info["sha256"],
        },
        "evidence_quality": {
            "actual_item_type": "video",
            "media_access": "owned_media_accessible",
            "ocr": "completed" if segments else "not_verified",
            "asr": "completed" if segments and any((row.get("asr") or {}).get("text") for row in segments) else "completed_empty",
            "visual_understanding": "not_reviewed",
            "fact_confirmation": "pending",
            "fully_verified": False,
            "coverage": coverage,
            "ocr_duplicate_trace": ocr_trace,
            "claim_boundaries": ["OCR/ASR 是识别观察，不等同于语义事实核实；静帧不证明连续运动。"],
        },
        "trigger": trigger,
        "substitute_count": 0,
        "temporary_media_remaining": 0,
    }


def process_one(
    candidate: dict[str, Any],
    *,
    run_id: str,
    config: dict[str, Any],
    runtime: dict[str, Path],
    work_root: Path,
    keyframe_root: Path,
    trigger: str,
    remaining_long_budget_seconds: float | None = None,
) -> dict[str, Any]:
    aweme_id = candidate["aweme_id"]
    resolution_status = str(candidate.get("media_resolution_status") or "")
    if resolution_status == "audio_only":
        return process_audio_only(
            candidate, run_id=run_id, config=config, runtime=runtime,
            work_root=work_root, trigger=trigger,
        )
    if resolution_status != "resolved":
        return _unprocessed_resolution(candidate, run_id, trigger)
    if not _owned_media_identity(candidate):
        result = _unprocessed_resolution(candidate, run_id, trigger)
        result["failure"] = "video_media_identity_unverified"
        return result
    segmentation = config.get("long_source_segmentation") if isinstance(config.get("long_source_segmentation"), dict) else {}
    maximum_source_seconds = float(segmentation.get("maximum_source_seconds", 1200))
    reported_duration = candidate.get("response_duration_seconds")
    if isinstance(reported_duration, (int, float)) and math.isfinite(float(reported_duration)) and float(reported_duration) > maximum_source_seconds:
        result = _unprocessed_resolution(candidate, run_id, trigger)
        result["failure"] = "video_source_exceeds_long_source_policy"
        result["reported_duration_seconds"] = float(reported_duration)
        result["maximum_source_duration_seconds"] = maximum_source_seconds
        return result
    work = work_root / aweme_id
    work.mkdir(parents=True, exist_ok=False)
    media = work / "video.mp4"
    audio_media = work / "audio-media.mp4"
    audio = work / "audio.wav"
    frames = work / "frames"
    frames.mkdir()
    package: dict[str, Any]
    actual_duration = None
    try:
        media_info = download(
            str(candidate.get("playable_url") or ""),
            media,
            int(config.get("timeout", 90)),
            int(config.get("maximum_media_bytes", 300 * 1024 * 1024)),
            str(candidate.get("source_url") or ""),
        )
        actual_duration = measured_media_duration(runtime["ffmpeg"], media)
        if actual_duration > maximum_source_seconds:
            raise ProducerError("video_source_exceeds_long_source_policy")
        audio_info = None
        audio_input = media
        if candidate.get("audio_url"):
            audio_info = download(
                str(candidate["audio_url"]),
                audio_media,
                int(config.get("timeout", 90)),
                int(config.get("maximum_media_bytes", 300 * 1024 * 1024)),
                str(candidate.get("source_url") or ""),
            )
            audio_input = audio_media
        actual_audio_duration = measured_media_duration(runtime["ffmpeg"], audio_input)
        if abs(actual_audio_duration - actual_duration) > 2:
            raise ProducerError("source_video_audio_duration_conflict")
        maximum_regular_seconds = float(candidate.get("safety_maximum_duration_seconds") or config.get("maximum_video_duration_seconds") or 600)
        if actual_duration > maximum_regular_seconds:
            package = process_long_video(
                candidate,
                run_id=run_id,
                config=config,
                runtime=runtime,
                work=work,
                media=media,
                audio_input=audio_input,
                media_info=media_info,
                audio_info=audio_info,
                duration=actual_duration,
                keyframe_root=keyframe_root,
                trigger=trigger,
                remaining_budget_seconds=(
                    float(remaining_long_budget_seconds)
                    if remaining_long_budget_seconds is not None
                    else float(segmentation.get("maximum_processed_media_seconds", 6500))
                ),
            )
            return package
        command([
            str(runtime["ffmpeg"]), "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(audio_input), "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", str(audio),
        ], "video_audio_extract_failed")
        command([
            str(runtime["ffmpeg"]), "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(media), "-vf", "fps=1,scale=960:-2", str(frames / "frame_%05d.jpg"),
        ], "video_frame_extract_failed")
        frame_paths = sorted(frames.glob("*.jpg"))
        if not frame_paths:
            raise ProducerError("video_frames_empty")
        ocr = command(
            [str(runtime["vision_ocr_binary"]), *map(str, frame_paths)],
            "video_ocr_failed",
        )
        timeline = dedupe_ocr(json.loads(ocr.stdout))
        asr = asr_worker({**config, **runtime}, audio)
        screen_text, unresolved = screen_facts(candidate["title"], timeline)
        full = full_worker(config, audio) if unresolved else None
        if full:
            unresolved = [
                {**row, "full_large_v3_text_sha256": full["text_sha256"]}
                for row in unresolved
            ]
        keyframes = []
        for index in representative_frame_indices(len(frame_paths)):
            source = frame_paths[index]
            destination = keyframe_root / f"{aweme_id}_{source.name}"
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            keyframes.append({
                "time_second": index,
                "path": str(destination),
                "sha256": file_hash(destination),
            })
        package = {
            "run_id": run_id,
            "aweme_id": aweme_id,
            "source_url": candidate["source_url"],
            "author": candidate["author"],
            "title": candidate["title"],
            "published_at": candidate["published_at"],
            "public_engagement": {
                key: candidate.get(key) for key in ("likes", "comments", "favorites", "shares")
            },
            "discovery_source": candidate["discovery_source"],
            "status": "completed_with_failures" if unresolved else "completed",
            "media_resolution_status": candidate.get("media_resolution_status", "resolved"),
            "media_ownership": candidate.get("media_ownership"),
            "duration_seconds_actual": actual_duration,
            "audio_duration_seconds_actual": actual_audio_duration,
            "caption_timeline": timeline,
            "ocr": {
                "engine": "macOS Vision accurate zh-Hans/en-US",
                "binary_sha256": file_hash(runtime["vision_ocr_binary"]),
                "frame_rate_fps": 1,
                "frame_count": len(frame_paths),
                "media_sha256": media_info["sha256"],
                "audio_media_sha256": (
                    audio_info["sha256"] if audio_info else media_info["sha256"]
                ),
            },
            "asr": asr,
            "full_large_v3_fallback": full,
            "screen_text": screen_text,
            "keyframes": keyframes,
            "unresolved_terms": unresolved,
            "failures": (
                [{"type": "screen_text_unresolved", "count": len(unresolved)}] if unresolved else []
            ),
            "evidence_quality": {
                "actual_item_type": "video",
                "media_access": "owned_media_accessible" if resolution_status == "resolved" else "accessible_identity_not_reported",
                "ocr": "completed" if frame_paths else "not_verified",
                "asr": "completed" if asr.get("text") else "completed_empty",
                "visual_understanding": "not_reviewed",
                "fact_confirmation": "pending",
                "fully_verified": False,
                "claim_boundaries": [
                    "OCR/ASR 是识别观察，不等同于语义事实核实；静帧不证明连续运动。"
                ],
            },
            "trigger": trigger,
            "substitute_count": 0,
            "temporary_media_remaining": 0,
            "runtime_provenance": {
                "producer_sha256": file_hash(Path(__file__).resolve()),
                "ffmpeg_sha256": file_hash(runtime["ffmpeg"]),
                "vision_source_sha256": file_hash(ROOT / "scripts/douyin_video_vision_ocr.swift"),
                "sensevoice_model": str(runtime["sensevoice_model"]),
                "fsmn_vad_model": str(runtime["fsmn_vad_model"]),
            },
        }
        package["input_identity_sha256"] = digest({
            "run_id": run_id,
            "candidate_raw_identity": candidate["raw_identity"],
            "media_sha256": media_info["sha256"],
            "duration_seconds_actual": actual_duration,
            "audio_media_sha256": (
                audio_info["sha256"] if audio_info else media_info["sha256"]
            ),
            "runtime": package["runtime_provenance"],
        })
    except (OSError, ValueError, json.JSONDecodeError, ProducerError) as error:
        package = {
            "run_id": run_id,
            "aweme_id": aweme_id,
            "source_url": candidate["source_url"],
            "status": "failed",
            "failure": str(error),
            "trigger": trigger,
            "substitute_count": 0,
            "temporary_media_remaining": 0,
        }
    except Exception as error:
        package = {
            "run_id": run_id,
            "aweme_id": aweme_id,
            "source_url": candidate["source_url"],
            "status": "failed",
            "failure": f"video_candidate_unexpected:{type(error).__name__}",
            "trigger": trigger,
            "substitute_count": 0,
            "temporary_media_remaining": 0,
        }
    finally:
        try:
            shutil.rmtree(work)
        except OSError as error:
            package["status"] = "failed"
            package["failure"] = f"video_cleanup_failed:{type(error).__name__}"
            package["temporary_media_remaining"] = 1
    return package


def load_discovery_payload(
    args: argparse.Namespace,
    run_id: str,
    output_root: Path,
) -> dict[str, Any]:
    discovery_path = output_root / run_id / "video_producer" / "discovery.json"
    mode = getattr(args, "mode", "") or args.video_mode
    if discovery_path.is_file():
        payload = json.loads(discovery_path.read_text())
    elif mode == "normal":
        command = [
            "node", str(DISCOVERY), "--output", str(discovery_path),
            "--cdp", args.cdp,
        ]
        query = str(getattr(args, "search_query", "") or "").strip()
        if query:
            command.extend(["--query", query])
        try:
            result = run_video_collection(command, "video_discovery")
            if result.returncode:
                try:
                    error = json.loads(result.stdout).get("error")
                except (ValueError, AttributeError):
                    error = "discovery_failed"
                raise ProducerError(str(error or "discovery_failed"))
        except ProducerError as error:
            atomic_json(
                discovery_path.with_name("discovery.failure.json"),
                {
                    "run_id": run_id,
                    "status": "failed",
                    "failure": str(error),
                    "substitute_count": 0,
                },
            )
            raise
        payload = json.loads(discovery_path.read_text())
    elif mode == "qa-fixture":
        if not args.discovery_fixture:
            raise ProducerError("video_discovery_fixture_missing")
        payload = json.loads(Path(args.discovery_fixture).read_text())
        atomic_json(discovery_path, payload)
    else:
        raise ProducerError("video_producer_mode_invalid")
    if (payload.get("status") or payload.get("source_global_status")) != "completed":
        raise ProducerError("video_discovery_not_completed")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list):
        raise ProducerError("video_discovery_candidates_invalid")
    for row in candidates:
        row["run_id"] = run_id
    return payload


def load_discovery(args: argparse.Namespace, run_id: str, output_root: Path) -> list[dict[str, Any]]:
    return load_discovery_payload(args, run_id, output_root)["candidates"]


def produce(
    args: argparse.Namespace,
    *,
    on_demand_ids: set[str] | None = None,
    discovered_candidates: list[dict[str, Any]] | None = None,
    include_automatic: bool = True,
) -> dict[str, Any]:
    runtime_config = (
        getattr(args, "runtime_config", "")
        or getattr(args, "video_runtime_config", "")
        or os.environ.get(RUNTIME_CONFIG_ENV, "")
    )
    if not str(runtime_config).strip():
        raise ProducerError("video_runtime_config_missing")
    config = json.loads(Path(runtime_config).read_text())
    runtime = validate_runtime(config)
    output_root = Path(getattr(args, "output_root", "") or args.artifact_root).resolve()
    candidates = (
        load_discovery(args, args.run_id, output_root)
        if discovered_candidates is None
        else discovered_candidates
    )
    candidates = [normalize_candidate_shape(row) for row in candidates]
    merged = merge_candidates([candidates], args.run_id)
    policy_path = (
        getattr(args, "video_policy", "")
        or getattr(args, "policy", "")
        or config.get("policy_path", "")
    )
    if not policy_path:
        raise ProducerError("video_policy_missing")
    policy = json.loads(Path(policy_path).read_text())
    policy_segmentation = policy.get("long_source_segmentation") if isinstance(policy.get("long_source_segmentation"), dict) else {}
    config["maximum_video_duration_seconds"] = float(policy.get("maximum_video_duration_seconds") or 600)
    config["long_source_segmentation"] = {
        **{
            "maximum_source_seconds": 1200,
            "maximum_processed_media_seconds": 6500,
            "segment_seconds": 480,
            "overlap_seconds": 5,
        },
        **policy_segmentation,
        **(config.get("long_source_segmentation") if isinstance(config.get("long_source_segmentation"), dict) else {}),
    }
    for row in candidates:
        row.setdefault("safety_maximum_duration_seconds", config["maximum_video_duration_seconds"])
    decisions = policy_decisions(candidates, policy)
    plan = budget_selection(
        fold_near_duplicates(apply_policy_decisions(merged, decisions, policy)),
        policy,
    )
    automatic = {
        row["id"] for row in plan["selected"]
    } if include_automatic else set()
    selected = automatic | (on_demand_ids or set())
    by_id = {f"douyin:{row['aweme_id']}": row for row in candidates}
    work_root = output_root / args.run_id / "video_producer" / "work"
    keyframe_root = output_root / args.run_id / "video_understanding" / "keyframes"
    checkpoint_root = output_root / args.run_id / "video_understanding" / "packages"
    aggregate_path = (
        output_root / args.run_id / "video_producer"
        / ("packages.json" if include_automatic
           else f"packages_on_demand_{digest(sorted(on_demand_ids or set()))[:16]}.json")
    )
    aggregate_by_id: dict[str, dict[str, Any]] = {}
    if aggregate_path.is_file():
        aggregate = json.loads(aggregate_path.read_text())
        if not isinstance(aggregate, list):
            raise ProducerError("video_package_checkpoint_invalid")
        aggregate_by_id = {
            f"douyin:{row.get('aweme_id')}": row for row in aggregate
            if isinstance(row, dict)
        }
        if set(aggregate_by_id) != selected:
            raise ProducerError("video_package_checkpoint_identity_conflict")
    checkpoint_by_id: dict[str, dict[str, Any]] = {}
    for identity in sorted(selected - set(aggregate_by_id)):
        candidate = by_id.get(identity)
        if not candidate:
            continue
        checkpoint = checkpoint_root / f"{candidate['aweme_id']}.json"
        if not checkpoint.is_file():
            continue
        package = json.loads(checkpoint.read_text())
        if (
            package.get("run_id") != args.run_id
            or package.get("aweme_id") != candidate["aweme_id"]
            or package.get("source_url") != candidate["source_url"]
        ):
            raise ProducerError("video_package_checkpoint_identity_conflict")
        checkpoint_by_id[identity] = package
    unresolved = selected - set(aggregate_by_id) - set(checkpoint_by_id)
    maximum_long_processed = float(config["long_source_segmentation"]["maximum_processed_media_seconds"])
    long_processed = sum(
        float(row.get("processed_media_seconds") or 0)
        for row in [*aggregate_by_id.values(), *checkpoint_by_id.values()]
    )
    if long_processed > maximum_long_processed:
        raise ProducerError("long_media_checkpoint_budget_conflict")
    mode = getattr(args, "mode", "") or args.video_mode
    if mode == "normal" and unresolved:
        producer_root = output_root / args.run_id / "video_producer"
        resolver_input = producer_root / (
            "media_resolver_input.json" if include_automatic
            else f"media_resolver_input_{digest(sorted(selected))[:16]}.json"
        )
        resolver_output = producer_root / (
            "media_resolver.json" if include_automatic
            else f"media_resolver_{digest(sorted(selected))[:16]}.json"
        )
        atomic_json(resolver_input, [by_id[identity] for identity in sorted(unresolved) if identity in by_id])
        if not resolver_output.is_file():
            resolution = run_video_collection([
                "node", str(MEDIA_RESOLVER), "--cdp", args.cdp,
                "--input", str(resolver_input), "--output", str(resolver_output),
            ], "media_resolution")
            if resolution.returncode:
                try:
                    error = json.loads(resolution.stdout).get("error")
                except (ValueError, AttributeError):
                    error = "media_resolution_failed"
                raise ProducerError(str(error or "media_resolution_failed"))
        resolved = json.loads(resolver_output.read_text())
        if resolved.get("status") != "completed":
            raise ProducerError("media_resolution_not_completed")
        for candidate in resolved.get("candidates") or []:
            by_id[f"douyin:{candidate['aweme_id']}"] = candidate
    work_root.mkdir(parents=True, exist_ok=True)
    packages = []
    cleanup_blocked = False
    for identity in sorted(selected):
        if cleanup_blocked:
            break
        candidate = by_id.get(identity)
        if not candidate:
            packages.append({
                "run_id": args.run_id, "aweme_id": identity.removeprefix("douyin:"),
                "source_url": "", "status": "failed", "failure": "on_demand_candidate_missing",
                "substitute_count": 0, "temporary_media_remaining": 0,
            })
            continue
        checkpoint = checkpoint_root / f"{candidate['aweme_id']}.json"
        if identity in aggregate_by_id:
            package = aggregate_by_id[identity]
        elif identity in checkpoint_by_id:
            package = checkpoint_by_id[identity]
        else:
            remaining_long_budget = max(0.0, maximum_long_processed - long_processed)
            package = process_one(
                candidate,
                run_id=args.run_id,
                config=config,
                runtime=runtime,
                work_root=work_root,
                keyframe_root=keyframe_root,
                trigger="on_demand" if identity in (on_demand_ids or set()) else "automatic",
                remaining_long_budget_seconds=remaining_long_budget,
            )
            atomic_json(checkpoint, package)
            long_processed += float(package.get("processed_media_seconds") or 0)
        packages.append(package)
        cleanup_blocked = package.get("temporary_media_remaining") != 0
    if work_root.exists() and any(work_root.iterdir()):
        raise ProducerError("video_cleanup_incomplete")
    result = {
        "candidates": merged,
        "raw_candidates": candidates,
        "decisions": decisions,
        "packages": packages,
        "plan": plan,
        "long_media_budget": {
            "maximum_processed_media_seconds": maximum_long_processed,
            "processed_media_seconds": long_processed,
            "remaining_media_seconds": max(0.0, maximum_long_processed - long_processed),
        },
        "failures": [
            {
                "candidate_id": f"douyin:{row.get('aweme_id')}",
                "source_url": row.get("source_url"),
                "failure": row.get("failure") or (
                    "long_media_pending_resource_budget"
                    if row.get("status") == "media_read_pending_resource_budget" else ""
                ),
            }
            for row in packages
            if row.get("status") in {"failed", "media_read_pending_resource_budget"}
        ],
    }
    producer_root = output_root / args.run_id / "video_producer"
    atomic_json(producer_root / "candidates.json", [candidates])
    atomic_json(producer_root / "decisions.json", decisions)
    atomic_json(aggregate_path, packages)
    return result


def worker_main(args: argparse.Namespace) -> int:
    if args.worker == "asr-worker":
        try:
            from funasr import AutoModel
        except Exception as error:
            raise ProducerError("video_asr_runtime_missing") from error
        model = AutoModel(
            model=args.model, vad_model=args.vad,
            vad_kwargs={"max_single_segment_time": 30000}, disable_update=True,
        )
        rows = model.generate(
            input=args.audio, cache={}, language="auto", use_itn=True,
            batch_size_s=300, merge_vad=True, merge_length_s=15,
        )
        text = compact(" ".join(str(row.get("text") or "") for row in rows))
        atomic_json(Path(args.result), {
            "primary_model": "iic/SenseVoiceSmall",
            "vad_model": "fsmn-vad",
            "max_single_segment_time": 30000,
            "merge_vad": True,
            "merge_length_s": 15,
            "text": text,
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        })
        return 0
    try:
        import mlx_whisper
    except Exception as error:
        raise ProducerError("video_full_asr_runtime_missing") from error
    result = mlx_whisper.transcribe(
        args.audio, path_or_hf_repo=args.model, language=None,
        condition_on_previous_text=True, word_timestamps=True, verbose=False,
    )
    text = compact(str(result.get("text") or ""))
    atomic_json(Path(args.result), {
        "model": args.model,
        "text": text,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "segments": result.get("segments") or [],
    })
    return 0


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser()
    sub = value.add_subparsers(dest="worker")
    for name in ("asr-worker", "whisper-worker"):
        worker = sub.add_parser(name)
        worker.add_argument("--audio", required=True)
        worker.add_argument("--result", required=True)
        worker.add_argument("--model", required=True)
        if name == "asr-worker":
            worker.add_argument("--vad", required=True)
    value.add_argument("--run-id")
    value.add_argument("--business-date")
    value.add_argument("--runtime-config")
    value.add_argument("--policy")
    value.add_argument("--output-root")
    value.add_argument("--mode", choices=("normal", "qa-fixture"), default="normal")
    value.add_argument("--discovery-fixture", default="")
    value.add_argument("--cdp", default="http://127.0.0.1:9333")
    value.add_argument("--search-query", default="AI")
    value.add_argument("--on-demand", action="append", default=[])
    value.add_argument("--check-only", action="store_true")
    return value


def main() -> int:
    args = parser().parse_args()
    try:
        if args.worker:
            return worker_main(args)
        args.runtime_config = (
            args.runtime_config or os.environ.get(RUNTIME_CONFIG_ENV, "")
        )
        if not str(args.runtime_config).strip():
            raise ProducerError("video_runtime_config_missing")
        config = json.loads(Path(args.runtime_config).read_text())
        policy_path = str(config.get("policy_path") or "").strip()
        if not policy_path:
            raise ProducerError("video_policy_missing")
        policy = json.loads(Path(policy_path).read_text())
        if not isinstance(policy, dict):
            raise ProducerError("video_policy_invalid")
        runtime = validate_runtime(config)
        if args.check_only:
            print(json.dumps({
                "ok": True,
                "status": "ready",
                "runtime": sorted(runtime),
            }))
            return 0
        result = produce(args, on_demand_ids=set(args.on_demand))
        print(json.dumps({
            "ok": True,
            "candidate_count": len(result["candidates"]),
            "package_count": len(result["packages"]),
            "failure_count": len(result["failures"]),
        }))
        return 0
    except (OSError, ValueError, json.JSONDecodeError, ProducerError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    install_termination_handler()
    raise SystemExit(main())
