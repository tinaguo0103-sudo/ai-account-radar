from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

import editorial_skill_runner as runner
import persona_reference_builder as persona
import persona_counterfactual_audit as persona_audit
import build_persona_counterfactual_evidence as counterfactual_builder
import topic_research_contract as research
import topic_skill_replay_evaluation as replay
import topic_research_dossier_builder as dossier_builder
import topic_research_cache_revalidator as cache_revalidator
import run_douyin_exact_source_stage as douyin_stage
import topic_editorial_state_machine as machine
import trusted_exact_source_adapter as exact_adapter
import trusted_exact_source_evidence as exact_evidence
import validate_ar020d_visible_closure as visible_closure


def decision(index: int, action: str = "生成脚本包") -> dict:
    row = {
        "index": index,
        "decision": "select",
        "recommendation_status": action,
        "natural_austin_angle": f"angle-{index}",
        "selected_visible_title": f"title-{index}",
        "title_rationale": f"rationale-{index}",
        "public_decision_summary": f"summary-{index}",
    }
    row["editorial_decision_hash"] = runner.editorial_decision_hash(row)
    row["editorial_decision_id"] = runner.editorial_decision_id(index, row["editorial_decision_hash"])
    row["locked_decision"] = "select"
    row["locked_recommendation_status"] = action
    row["locked_daily_level"] = "推荐制作"
    row["locked_should_produce"] = "是"
    row["locked_title_permission"] = "可发布标题"
    row["locked_global_rank_position"] = ""
    row["locked_global_tradeoff_reason"] = ""
    row["global_rank_hash"] = runner.global_rank_hash(row)
    return row


def ranking_row(row: dict, position: int) -> dict:
    return {
        "index": row["index"],
        "editorial_decision_id": row["editorial_decision_id"],
        "editorial_decision_hash": row["editorial_decision_hash"],
        "input_global_rank_hash": row["global_rank_hash"],
        "global_daily_level": "推荐制作",
        "final_recommendation_status": row["locked_recommendation_status"],
        "global_rank_position": str(position),
        "global_tradeoff_reason": f"公开取舍 {position}",
    }


class ResearchContractTests(unittest.TestCase):
    def test_douyin_retry_is_same_adapter_bounded_to_two_attempts(self) -> None:
        self.assertTrue(douyin_stage.should_attempt({"source_attempt_count": 0}, None))
        self.assertTrue(douyin_stage.should_attempt({"source_attempt_count": 1}, {"open_status": "failed"}))
        self.assertFalse(douyin_stage.should_attempt({"source_attempt_count": 2}, {"open_status": "failed"}))
        self.assertFalse(douyin_stage.should_attempt({"source_attempt_count": 1}, {"open_status": "opened"}))

    def test_source_attempt_is_reserved_before_browser_process(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "editorial_state_machine.json"
            state_path.write_text(json.dumps({"stages": {"source_open": {"candidates": {
                "candidate": {"status": "failed", "source_attempt_count": 1},
            }}}}), encoding="utf-8")
            self.assertEqual(douyin_stage.reserve_attempt(state_path, "candidate"), 2)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["stages"]["source_open"]["candidates"]["candidate"]["source_attempt_count"], 2)
            with self.assertRaisesRegex(RuntimeError, "retry bound exceeded"):
                douyin_stage.reserve_attempt(state_path, "candidate")
    def test_research_cache_requires_fresh_exact_source_identity(self) -> None:
        now = datetime(2026, 7, 12, 8, tzinfo=timezone.utc)
        source = {"exact_url": "https://example.com/a", "exact_title": "A", "author": "Austin", "captured_content_hash": "a" * 64}
        cached = {"protocol": "x", "status": "completed", "source_content_hash": "a" * 64, "source_type": "evergreen", "queries": ["q"], "results": [], "research_summary": "s", "hook_analysis": {}, "claim_evidence": [], "completed_at": "2026-07-12T07:00:00+00:00", "dossier_hash": "old"}
        current = {**source, "captured_content_hash": "b" * 64}
        result = cache_revalidator.revalidate(source, current, cached, now=now)
        self.assertEqual(result["source_content_hash"], "b" * 64)
        self.assertEqual(result["cache_revalidation"]["status"], "revalidated")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            cache_revalidator.revalidate(source, {**current, "exact_title": "Changed"}, cached, now=now)
    def test_domain_routes_to_exactly_one_primary_adapter(self) -> None:
        self.assertEqual(exact_adapter.primary_adapter_for_url("https://www.douyin.com/video/1"), exact_adapter.DOUYIN_ADAPTER)
        self.assertEqual(exact_adapter.primary_adapter_for_url("https://x.com/a/status/123"), exact_adapter.TRUSTED_BROWSER_ADAPTER)
        self.assertEqual(exact_adapter.primary_adapter_for_url("https://claude.com/blog/how-people-are-using-claude-cowork"), exact_adapter.TRUSTED_BROWSER_ADAPTER)
        self.assertEqual(exact_adapter.primary_adapter_for_url("https://example.com/article/1"), exact_adapter.TRUSTED_WEB_ADAPTER)

    def test_primary_adapter_rejects_failover_or_identity_mismatch(self) -> None:
        candidate = {"exact_url": "https://x.com/a/status/123", "primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER}
        base = {"primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER, "attempted_adapters": [exact_adapter.TRUSTED_BROWSER_ADAPTER],
                "page_identity": {"kind": "x_status", "status_id": "123"}, "page_state": "exact_post",
                "browser_surface": "iab", "browser_session_boundary": "current_task", "dom_text_path": "/tmp/dom",
                "screenshot_path": "/tmp/shot", "visual_capture_status": "completed"}
        exact_adapter.validate_primary_adapter(candidate, base)
        with self.assertRaisesRegex(exact_adapter.AdapterContractError, "failover"):
            exact_adapter.validate_primary_adapter(candidate, {**base, "attempted_adapters": [exact_adapter.TRUSTED_BROWSER_ADAPTER, exact_adapter.TRUSTED_WEB_ADAPTER]})
        with self.assertRaisesRegex(exact_adapter.AdapterContractError, "status ID"):
            exact_adapter.validate_primary_adapter(candidate, {**base, "page_identity": {"kind": "x_status", "status_id": "999"}})

    def test_trusted_browser_rejects_login_blank_or_generic_home(self) -> None:
        x_candidate = {"exact_url": "https://x.com/a/status/123", "primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER}
        x_output = {"primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER, "attempted_adapters": [exact_adapter.TRUSTED_BROWSER_ADAPTER],
                    "page_identity": {"kind": "x_status", "status_id": "123"}, "page_state": "login_wall",
                    "browser_surface": "iab", "browser_session_boundary": "current_task", "dom_text_path": "/tmp/dom",
                    "screenshot_path": "/tmp/shot", "visual_capture_status": "completed"}
        with self.assertRaisesRegex(exact_adapter.AdapterContractError, "not visibly open"):
            exact_adapter.validate_primary_adapter(x_candidate, x_output)
        claude_candidate = {"exact_url": "https://claude.com/blog/how-people-are-using-claude-cowork", "primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER}
        claude_output = {**x_output, "page_identity": {"kind": "claude_blog", "path": "/blog/how-people-are-using-claude-cowork"}, "page_state": "generic_home"}
        with self.assertRaisesRegex(exact_adapter.AdapterContractError, "not visibly open"):
            exact_adapter.validate_primary_adapter(claude_candidate, claude_output)

    def test_exact_evidence_builder_keeps_one_primary_adapter(self) -> None:
        candidate = {"candidate_id": "c1", "exact_url": "https://x.com/a/status/123", "primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER}
        with tempfile.TemporaryDirectory() as temp:
            dom = Path(temp) / "dom.txt"; dom.write_text("Complete visible post body " * 8, encoding="utf-8")
            output = exact_evidence.build_output(candidate, {
                "final_url": candidate["exact_url"], "page_identity": {"kind": "x_status", "status_id": "123"},
                "page_state": "exact_post", "exact_title": "Visible post", "visible_body": "Complete visible post body",
                "author": "@a", "browser_surface": "iab", "browser_session_boundary": "current_task",
                "dom_text_path": str(dom), "screenshot_path": "", "visual_capture_error": "timeout",
            })
        self.assertEqual(output["attempted_adapters"], [exact_adapter.TRUSTED_BROWSER_ADAPTER])
        self.assertEqual(len(output["content_evidence"]), 1)
        self.assertEqual(output["visual_capture_status"], "failed")
        self.assertEqual(output["screenshot_path"], "")
        self.assertTrue(output["audit_warnings"])

    def test_screenshot_timeout_with_complete_dom_is_opened_with_warning(self) -> None:
        candidate = {"candidate_id": "c1", "exact_url": "https://x.com/a/status/123", "primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER}
        with tempfile.TemporaryDirectory() as temp:
            dom = Path(temp) / "dom.txt"; dom.write_text("Complete post body " * 10, encoding="utf-8")
            output = exact_evidence.build_output(candidate, {
                "final_url": candidate["exact_url"], "page_identity": {"kind": "x_status", "status_id": "123"},
                "page_state": "exact_post", "exact_title": "Exact post", "visible_body": "Complete post body",
                "author": "@a", "browser_surface": "iab", "browser_session_boundary": "current_task",
                "dom_text_path": str(dom), "screenshot_path": "", "visual_capture_error": "timeout",
            })
        self.assertEqual(output["open_status"], "opened")
        self.assertEqual(output["visual_capture_status"], "failed")
        self.assertEqual(output["screenshot_path"], "")

    def test_screenshot_timeout_does_not_relax_missing_body(self) -> None:
        candidate = {"candidate_id": "c1", "exact_url": "https://x.com/a/status/123", "primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER}
        with self.assertRaisesRegex(exact_adapter.AdapterContractError, "title/body/author"):
            exact_evidence.build_output(candidate, {
                "final_url": candidate["exact_url"], "page_identity": {"kind": "x_status", "status_id": "123"},
                "page_state": "exact_post", "exact_title": "Exact post", "visible_body": "", "author": "@a",
                "browser_surface": "iab", "browser_session_boundary": "current_task", "dom_text_path": "/tmp/dom",
                "screenshot_path": "", "visual_capture_error": "timeout",
            })

    def test_screenshot_success_keeps_real_path(self) -> None:
        candidate = {"candidate_id": "c1", "exact_url": "https://x.com/a/status/123", "primary_adapter": exact_adapter.TRUSTED_BROWSER_ADAPTER}
        with tempfile.TemporaryDirectory() as temp:
            screenshot = Path(temp) / "page.png"
            screenshot.write_bytes(b"png")
            dom = Path(temp) / "dom.txt"; dom.write_text("Complete post body " * 10, encoding="utf-8")
            output = exact_evidence.build_output(candidate, {
                "final_url": candidate["exact_url"], "page_identity": {"kind": "x_status", "status_id": "123"},
                "page_state": "exact_post", "exact_title": "Exact post", "visible_body": "Complete post body", "author": "@a",
                "browser_surface": "iab", "browser_session_boundary": "current_task", "dom_text_path": str(dom),
                "screenshot_path": str(screenshot),
            })
        self.assertEqual(output["visual_capture_status"], "completed")
        self.assertEqual(output["screenshot_path"], str(screenshot))
    def test_dossier_builder_produces_contract_hash(self) -> None:
        spec = {
            "source_content_hash": "a" * 64,
            "queries": ["query"],
            "results": [],
            "external_corroboration_state": "no_accessible_corroboration",
            "confidence": "low",
            "corroboration_gap": "No accessible independent page.",
            "research_summary": "Source-only summary.",
            "hook_analysis": {
                "audience_hook": "A concrete result promise",
                "why_unfamiliar_audience_clicks": "The result is understandable without knowing the product.",
                "hook_evidence_ids": ["source:1"],
                "product_name_is_not_hook": True,
                "hook_type": ["result_promise"],
            },
            "claim_evidence": [],
            "completed_at": "2026-07-12T00:00:00+00:00",
        }
        dossier = dossier_builder.build_dossier(spec)
        clean = {key: value for key, value in dossier.items() if key != "dossier_hash"}
        self.assertEqual(dossier["dossier_hash"], research.hash_json(clean))

    def test_source_open_fails_closed_without_exact_open(self) -> None:
        candidate = {
            "exact_url": "https://example.com/article/123",
            "primary_adapter": exact_adapter.TRUSTED_WEB_ADAPTER,
        }
        result = research.validate_source_open(candidate, {
            "open_status": "failed",
            "primary_adapter": exact_adapter.TRUSTED_WEB_ADAPTER,
            "attempted_adapters": [exact_adapter.TRUSTED_WEB_ADAPTER],
        })
        self.assertFalse(result["eligible"])
        self.assertEqual(result["failure_reason"], "exact_source_not_opened")

    def test_source_open_rejects_home_page_substitution(self) -> None:
        candidate = {
            "exact_url": "https://example.com/article/123",
            "primary_adapter": exact_adapter.TRUSTED_WEB_ADAPTER,
        }
        payload = {
            "primary_adapter": exact_adapter.TRUSTED_WEB_ADAPTER,
            "attempted_adapters": [exact_adapter.TRUSTED_WEB_ADAPTER],
            "open_status": "opened", "exact_url": candidate["exact_url"],
            "final_url": "https://example.com/profile", "exact_title": "x", "platform": "web",
            "author": "a", "opened_at": "2026-07-11T00:00:00Z",
            "captured_content_hash": "a" * 64, "source_type": "article", "source_summary": "s",
            "content_evidence": [{"evidence_id": "src-1", "text": "e"}],
        }
        with self.assertRaises(research.ContractError):
            research.validate_source_open(candidate, payload)

    def _source_payload(self, candidate: dict, raw_path: Path, excerpt: str) -> dict:
        return {
            "primary_adapter": candidate["primary_adapter"], "attempted_adapters": [candidate["primary_adapter"]],
            "open_status": "opened", "exact_url": candidate["exact_url"], "final_url": candidate["exact_url"],
            "page_identity": exact_adapter.expected_identity(candidate["exact_url"]), "page_state": "exact_page",
            "browser_surface": "current_task_trusted_web", "browser_session_boundary": "current_task",
            "visual_capture_status": "failed", "visual_capture_error": "not_required_for_semantic_capture", "screenshot_path": "",
            "exact_title": "Exact article", "independent_title_verified": True, "platform": "web", "author": "Publisher",
            "opened_at": "2026-07-13T00:00:00Z", "captured_content_hash": hashlib.sha256(raw_path.read_bytes()).hexdigest(),
            "source_type": "article", "source_summary": "Factual source summary", "dom_text_path": str(raw_path),
            "content_evidence": [{"evidence_id": "src-1", "text": excerpt}],
        }

    def test_source_open_requires_real_raw_file_hash_body_and_literal_excerpt(self) -> None:
        candidate = {"exact_url": "https://example.com/article/123", "primary_adapter": exact_adapter.TRUSTED_WEB_ADAPTER}
        with tempfile.TemporaryDirectory() as temp:
            raw = Path(temp) / "raw.txt"; excerpt = "Literal source sentence establishing the exact opened article identity."
            raw.write_text(("Visible exact article body. " * 12) + excerpt, encoding="utf-8")
            valid = self._source_payload(candidate, raw, excerpt)
            self.assertTrue(research.validate_source_open(candidate, valid)["eligible"])
            with self.assertRaisesRegex(research.ContractError, "missing"):
                research.validate_source_open(candidate, {**valid, "dom_text_path": str(Path(temp) / "absent")})
            with self.assertRaisesRegex(research.ContractError, "hash mismatch"):
                research.validate_source_open(candidate, {**valid, "captured_content_hash": "f" * 64})
            short = Path(temp) / "short.txt"; short.write_text("tiny", encoding="utf-8")
            with self.assertRaisesRegex(research.ContractError, "too short"):
                research.validate_source_open(candidate, {**valid, "dom_text_path": str(short), "captured_content_hash": hashlib.sha256(short.read_bytes()).hexdigest()})
            with self.assertRaisesRegex(research.ContractError, "literal substring"):
                research.validate_source_open(candidate, {**valid, "content_evidence": [{"evidence_id": "src-1", "text": "Absent literal excerpt long enough to be checked"}]})


    def test_persona_only_material_claim_is_rejected(self) -> None:
        dossier = {
            "source": {"content_evidence": [{"evidence_id": "src-1"}]},
            "results": [{"evidence_id": "web-1"}],
        }
        with self.assertRaises(research.ContractError):
            research.validate_claim_trace({
                "audience_hook": "这个工具已经能完成商业交付",
                "natural_austin_angle": "", "selected_visible_title": "", "public_decision_summary": "",
                "research_evidence_ids": "", "hook_evidence_ids": "",
            }, dossier)

    def test_research_hash_mutation_fails_closed(self) -> None:
        source = {
            "open_status": "opened", "eligible": True, "captured_content_hash": "a" * 64,
            "content_evidence": [{"evidence_id": "src-1", "text": "verified source"}],
        }
        with tempfile.TemporaryDirectory() as temp:
            excerpt = "The opened article states a concrete material claim for readers."
            dom = Path(temp) / "raw.txt"; dom.write_text(("Captured body context. " * 30) + excerpt, encoding="utf-8")
            dossier = dossier_builder.build_dossier(self._research_spec(dom, excerpt))
            dossier["research_summary"] = "mutated after hashing"
            with self.assertRaisesRegex(research.ContractError, "hash mismatch"):
                research.validate_research_dossier({}, source, dossier)

    def test_exact_source_only_cannot_be_recommended(self) -> None:
        decision = {
            "decision": "select", "recommendation_status": "生成脚本包",
            "hard_fact_usage": "10亿元融资",
            "research_evidence_ids": "src-1", "hook_evidence_ids": "src-1",
        }
        dossier = {"source": {"content_evidence": [{"evidence_id": "src-1"}]}, "results": []}
        with self.assertRaisesRegex(research.ContractError, "no freshly opened"):
            research.validate_recommendation_research_eligibility(decision, dossier)

    def test_query_only_cannot_be_recommended(self) -> None:
        decision = {
            "decision": "select", "recommendation_status": "生成脚本包",
            "hard_fact_usage": "官方发布日期",
            "research_evidence_ids": "src-1", "hook_evidence_ids": "src-1",
        }
        dossier = {
            "queries": [{"query": "topic and claim"}],
            "source": {"content_evidence": [{"evidence_id": "src-1"}]},
            "results": [{"evidence_id": "web-1", "open_status": "failed"}],
        }
        with self.assertRaisesRegex(research.ContractError, "no freshly opened"):
            research.validate_recommendation_research_eligibility(decision, dossier)

    def test_requested_hard_claim_research_requires_opened_result(self) -> None:
        source = self._validated_source()
        spec = {
            "source_content_hash": "a" * 64, "queries": [{"query": "real topical query"}], "results": [],
            "external_corroboration_state": "no_accessible_corroboration", "confidence": "low",
            "corroboration_gap": "No opened page.", "research_summary": "Source-only summary.",
            "hook_analysis": {"audience_hook": "Hook", "why_unfamiliar_audience_clicks": "Reason",
                "hook_evidence_ids": ["src-1"], "product_name_is_not_hook": True},
            "claim_evidence": [],
        }
        with self.assertRaisesRegex(research.ContractError, "no freshly opened external result"):
            research.validate_research_dossier({}, source, dossier_builder.build_dossier(spec))

    def test_counterfactual_rejects_constructed_non_independent_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp); pair = out / "persona_counterfactual" / "candidate-1"; pair.mkdir(parents=True)
            shared = {"source": {"id": 1}, "research": {"id": 2}, "hook_analysis": {"id": 3}}
            for variant in ("with_persona", "without_persona"):
                envelope = {"execution_surface": "current_codex_task", "input_hash": variant, "input": shared}
                (pair / f"{variant}.input.json").write_text(json.dumps(envelope), encoding="utf-8")
                (pair / f"{variant}.output.json").write_text(json.dumps({
                    "execution_surface": "current_codex_task", "input_hash": variant,
                    "independent_execution_id": "same-constructed-output",
                    "editorial_decision": {"decision": "observe", "recommendation_status": "补证据"},
                }), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "not independently executed"):
                counterfactual_builder.validate(out)

    def test_exact_url_recheck_is_not_web_research(self) -> None:
        source = {
            "open_status": "opened", "eligible": True, "captured_content_hash": "a" * 64,
            "content_evidence": [{"evidence_id": "src-1", "text": "verified source"}],
        }
        spec = {
            "source_content_hash": "a" * 64,
            "queries": ["复核精确来源：https://example.com/article/123"], "results": [],
            "external_corroboration_state": "no_accessible_corroboration", "confidence": "low",
            "corroboration_gap": "No accessible corroboration.", "research_summary": "summary",
            "hook_analysis": {"audience_hook": "hook", "why_unfamiliar_audience_clicks": "reason",
                "hook_evidence_ids": ["src-1"], "product_name_is_not_hook": True},
            "claim_evidence": [{"claim_id": "c1", "claim": "claim", "evidence_ids": ["src-1"]}],
        }
        dossier = dossier_builder.build_dossier(spec)
        with self.assertRaisesRegex(research.ContractError, "topical/entity/claim query"):
            research.validate_research_dossier(
                {"exact_url": "https://example.com/article/123"}, source, dossier
            )

    def test_opened_research_must_be_real_artifact_not_snippet_or_prior_state(self) -> None:
        source = {
            "open_status": "opened", "eligible": True, "captured_content_hash": "a" * 64,
            "content_evidence": [{"evidence_id": "src-1", "text": "verified source"}],
        }
        for forbidden_surface in ("search_snippet", "model_memory", "prior_dossier"):
            spec = {
                "source_content_hash": "a" * 64, "queries": [{"query": "real topical query"}],
                "results": [{
                    "evidence_id": "web-1", "open_status": "opened", "url": "https://example.com/a",
                    "final_url": "https://example.com/a", "title": "Article", "publisher": "Publisher",
                    "opened_at": "2026-07-13T00:00:00Z", "captured_at": "2026-07-13T00:00:01Z",
                    "captured_content_hash": "b" * 64, "dom_text_path": "/private/tmp/missing",
                    "source_class": "independent", "supported_claim": "claim",
                    "supporting_excerpt": "literal excerpt from page body", "evidence_locator": "body",
                    "capture_method": "trusted_browser_dom",
                    "evidence_surface": forbidden_surface,
                }],
                "external_corroboration_state": "opened", "confidence": "medium", "corroboration_gap": "",
                "research_summary": "summary",
                "hook_analysis": {"audience_hook": "hook", "why_unfamiliar_audience_clicks": "reason",
                    "hook_evidence_ids": ["web-1"], "product_name_is_not_hook": True},
                "claim_evidence": [{"claim_id": "c1", "claim": "claim", "evidence_ids": ["web-1"]}],
            }
            dossier = dossier_builder.build_dossier(spec)
            with self.assertRaisesRegex(research.ContractError, "not research evidence"):
                research.validate_research_dossier({}, source, dossier)

    def _validated_source(self) -> dict:
        return {
            "open_status": "opened", "eligible": True, "captured_content_hash": "a" * 64,
            "content_evidence": [{"evidence_id": "src-1", "text": "verified source"}],
        }

    def _research_spec(self, dom_path: Path, excerpt: str) -> dict:
        return {
            "source_content_hash": "a" * 64, "queries": [{"query": "entity material claim context"}],
            "results": [{
                "evidence_id": "web-1", "open_status": "opened", "url": "https://example.com/a",
                "final_url": "https://example.com/a", "title": "Article", "publisher": "Publisher",
                "opened_at": "2026-07-13T00:00:00Z", "captured_at": "2026-07-13T00:00:01Z",
                "captured_content_hash": hashlib.sha256(dom_path.read_bytes()).hexdigest(),
                "dom_text_path": str(dom_path), "source_class": "independent",
                "supported_claim": "The opened page supports the material claim.",
                "supporting_excerpt": excerpt, "evidence_locator": "body paragraph 2",
                "capture_method": "current_task_trusted_browser_dom",
                "evidence_surface": "current_task_trusted_web_open",
            }],
            "external_corroboration_state": "opened_support", "confidence": "medium",
            "corroboration_gap": "Only the cited claim is supported.", "research_summary": "Factual summary.",
            "hook_analysis": {"audience_hook": "Public consequence", "why_unfamiliar_audience_clicks": "Clear consequence",
                "hook_evidence_ids": ["web-1"], "product_name_is_not_hook": True},
            "claim_evidence": [{"claim_id": "c1", "claim": "claim", "evidence_ids": ["web-1"]}],
        }

    def test_hash_valid_synthetic_claim_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            dom = Path(temp) / "raw.txt"
            dom.write_text("Title\nPublisher\nCanonical URL\nOpened evidence: generated claim", encoding="utf-8")
            dossier = dossier_builder.build_dossier(self._research_spec(dom, "Opened evidence: generated claim"))
            with self.assertRaisesRegex(research.ContractError, "synthetic or lacks page body"):
                research.validate_research_dossier({}, self._validated_source(), dossier)

    def test_raw_capture_missing_body_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            dom = Path(temp) / "raw.txt"; dom.write_text("", encoding="utf-8")
            dossier = dossier_builder.build_dossier(self._research_spec(dom, "missing literal excerpt long enough"))
            with self.assertRaisesRegex(research.ContractError, "no readable DOM"):
                research.validate_research_dossier({}, self._validated_source(), dossier)

    def test_excerpt_not_found_in_raw_capture_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            dom = Path(temp) / "raw.txt"; dom.write_text("Actual opened page body. " * 40, encoding="utf-8")
            dossier = dossier_builder.build_dossier(self._research_spec(dom, "This literal excerpt is absent from capture"))
            with self.assertRaisesRegex(research.ContractError, "not a literal substring"):
                research.validate_research_dossier({}, self._validated_source(), dossier)

    def test_valid_raw_capture_and_literal_excerpt_pass(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            excerpt = "The opened article states a concrete material claim for readers."
            dom = Path(temp) / "raw.txt"
            dom.write_text(("Actual browser-captured page paragraph with context. " * 12) + excerpt, encoding="utf-8")
            dossier = dossier_builder.build_dossier(self._research_spec(dom, excerpt))
            validated = research.validate_research_dossier({}, self._validated_source(), dossier)
            self.assertTrue(validated["eligible"])

    def test_claim_or_hook_without_known_evidence_fails(self) -> None:
        dossier = {"source": {"content_evidence": [{"evidence_id": "src-1"}]}, "results": []}
        with self.assertRaises(research.ContractError):
            research.validate_claim_trace({
                "audience_hook": "外部结果承诺", "natural_austin_angle": "", "selected_visible_title": "",
                "public_decision_summary": "", "research_evidence_ids": "missing", "hook_evidence_ids": "",
            }, dossier)

    def test_no_accessible_corroboration_can_only_observe_or_reject(self) -> None:
        dossier = {"source": {"content_evidence": [{"evidence_id": "src-1"}]}, "results": []}
        research.validate_recommendation_research_eligibility({
            "decision": "observe", "recommendation_status": "补证据",
            "research_evidence_ids": "src-1", "hook_evidence_ids": "src-1",
        }, dossier)
        research.validate_recommendation_research_eligibility({
            "decision": "reject", "recommendation_status": "不做",
        }, dossier)

    def test_opened_matching_corroboration_can_be_recommended(self) -> None:
        dossier = {
            "source": {"content_evidence": [{"evidence_id": "src-1"}]},
            "results": [{
                "evidence_id": "web-1", "open_status": "opened", "url": "https://example.com/a",
                "captured_content_hash": "b" * 64, "dom_text_path": "/private/tmp/web-1.txt",
                "opened_at": "2026-07-13T00:00:00Z",
            }],
        }
        research.validate_recommendation_research_eligibility({
            "decision": "select", "recommendation_status": "生成脚本包",
            "research_evidence_ids": "src-1,web-1", "hook_evidence_ids": "web-1",
        }, dossier)


class PersonaIsolationTests(unittest.TestCase):
    def test_runtime_layers_exclude_experience_archive_and_case_scaffolding(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            import zipfile
            from xml.sax.saxutils import escape
            authority = Path(temp) / "synthetic-persona.docx"
            paragraphs = ["1. 你的真实业务现场", "目的：测试目的", "我现在最头疼的事：测试问题",
                          "我真实想解决：测试目标", "我这个账号不是测试账号", "第3题",
                          "案例名：隔离案例", "source_situation 隔离内容", "第4题",
                          "我认为真实项目需要证据，所以选择之前应该先核对实际结果和相关背景。"]
            xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + "".join(
                f"<w:p><w:r><w:t>{escape(value)}</w:t></w:r></w:p>" for value in paragraphs
            ) + "</w:body></w:document>"
            with zipfile.ZipFile(authority, "w") as archive:
                archive.writestr("word/document.xml", xml)
            manifest = persona.build_bundle(authority, Path(temp))
            facts = json.loads((Path(temp) / "persona_facts.private.json").read_text())
            examples = json.loads((Path(temp) / "judgment_and_style_examples.private.json").read_text())
        self.assertEqual(manifest["experience_archive_runtime"], "excluded")
        runtime_text = json.dumps({"facts": facts, "examples": examples}, ensure_ascii=False)
        self.assertNotIn("案例名：", runtime_text)
        self.assertNotIn("source_situation", runtime_text)
        self.assertNotIn("persona_context", runtime_text)
        self.assertNotIn("natural_expression", runtime_text)

    def test_tagged_retrieval_is_candidate_specific_and_verbatim(self) -> None:
        examples = [
            {"example_id": f"e{i}", "source_hash": str(i), "verbatim_text": f"原文段落 {i}",
             "judgment_operations": [operation], "role": "judgment_and_style_reference_only"}
            for i, operation in enumerate([
                "public_contradiction", "shallow_take_rejection", "evidence_skepticism",
                "story_or_social_proof", "result_promise", "decision_tradeoff", "natural_voice",
            ])
        ]
        first = persona.retrieve_style_examples(examples, ["story_or_social_proof", "natural_voice"], candidate_id="story", limit=3)
        second = persona.retrieve_style_examples(examples, ["result_promise", "decision_tradeoff"], candidate_id="result", limit=3)
        self.assertNotEqual([item["example_id"] for item in first], [item["example_id"] for item in second])
        self.assertTrue(all(item["verbatim_text"].startswith("原文段落") for item in first + second))

    def test_operation_inference_varies_with_evidence_shape(self) -> None:
        story = machine.infer_judgment_operations({
            "hook_analysis": {"hook_type": ["story", "social_proof"]},
            "confidence": "high", "claim_evidence": [], "conflicts": [],
        })
        uncertain = machine.infer_judgment_operations({
            "hook_analysis": {"hook_type": ["audience_benefit"]},
            "confidence": "low", "claim_evidence": [], "conflicts": ["conflict"],
        })
        self.assertIn("story_or_social_proof", story)
        self.assertIn("evidence_skepticism", uncertain)
        self.assertIn("public_contradiction", uncertain)
        self.assertNotEqual(story, uncertain)

    def test_actionable_title_family_gate_detects_contrast_dominance(self) -> None:
        rows = [
            {"今日建议级别": "推荐制作", "选题命题": title}
            for title in ["不是工具，是结果", "不缺模型，缺现场", "不是会聊，是做完", "一个公开问题"]
        ]
        report = persona_audit.actionable_title_family_report(rows)
        self.assertFalse(report["ok"])
        self.assertGreater(report["max_family_rate"], 0.30)


    def test_counterfactual_computes_fact_stability_and_expression_change(self) -> None:
        base = {
            "candidate_id": "c1", "source": {"hash": "s"}, "research": {"hash": "r"},
            "hook_analysis": {"hook": "h"}, "decision": "observe", "recommendation_status": "补证据",
            "natural_austin_angle": "自然角度 A", "selected_visible_title": "标题 A",
            "title_rationale": "理由 A", "public_decision_summary": "摘要 A",
        }
        control = {**base, "natural_austin_angle": "自然角度 B", "selected_visible_title": "标题 B"}
        result = persona_audit.compare_pair(base, control)
        self.assertTrue(result["facts_stable"])
        self.assertTrue(result["eligibility_stable"])
        self.assertTrue(result["persona_changes_expression_only"])

    def test_leakage_report_detects_universal_retrieval(self) -> None:
        report = persona_audit.leakage_report(
            [{"selected_visible_title": "不同标题一"}, {"selected_visible_title": "不同标题二"}],
            [{"example_ids": ["e1", "e2"]}, {"example_ids": ["e1", "e2"]}],
        )
        self.assertTrue(report["all_candidates_same_retrieval"])


class DynamicRankingTests(unittest.TestCase):
    def test_all_recommended_rows_survive_without_dynamic_ranking_cap(self) -> None:
        decisions = [decision(index) for index in range(7)]
        ranked = runner.apply_global_ranking(decisions, [ranking_row(row, index + 1) for index, row in enumerate(decisions)])
        self.assertEqual(len(ranked), 7)
        self.assertEqual([row["locked_global_rank_position"] for row in ranked], [str(i) for i in range(1, 8)])
        self.assertTrue(all(row["locked_should_produce"] == "是" for row in ranked))

    def test_ranking_cannot_downgrade_eligibility(self) -> None:
        row = decision(0)
        output = ranking_row(row, 1)
        output["global_daily_level"] = "暂存观察"
        with self.assertRaisesRegex(RuntimeError, "change eligibility"):
            runner.apply_global_ranking([row], [output])

    def test_ranking_requires_lossless_positions(self) -> None:
        decisions = [decision(0), decision(1)]
        outputs = [ranking_row(decisions[0], 1), ranking_row(decisions[1], 1)]
        with self.assertRaisesRegex(RuntimeError, "lossless"):
            runner.apply_global_ranking(decisions, outputs)




class LegacyCliTests(unittest.TestCase):
    def test_legacy_runner_fails_before_output_creation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "business.csv"
            result = subprocess.run([
                sys.executable, str(Path(__file__).with_name("editorial_skill_runner.py")),
                "--engine", "deterministic", "--input", str(Path(temp) / "missing.csv"), "--output", str(output),
            ], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unrecognized arguments", result.stderr)
            self.assertFalse(output.exists())

    def test_active_sources_have_no_editorial_fallback_routes(self) -> None:
        prohibited = [
            "allow-deterministic-fallback", "fallback_after_error", "explicit_deterministic",
            "run_deterministic", "skill_fallback_rows", "fallback_row_count",
            'choices=["state-machine", "codex", "deterministic"]',
        ]
        active = ["editorial_skill_runner.py", "topic_editorial_state_machine.py", "topic_skill_replay_evaluation.py"]
        text = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8") for name in active)
        self.assertEqual([marker for marker in prohibited if marker in text], [])


class VisibleClosureTests(unittest.TestCase):

    def fields(self, title: str, url: str) -> dict[str, str]:
        return {
            "选题标题": title,
            "来源链接": url,
            "原始来源标题": "平台未提供独立标题",
            "原始发布文案": "发布文案",
            "研究摘要": "来源事实摘要",
            "受众钩子": "陌生观众会关心的矛盾",
            "研究置信度": "medium",
            "我的切入": "自然 Austin 角度",
            "内容结构": "1. 事实；2. 矛盾；3. 判断",
            "需要补的证据": "补一段现场画面",
            "推荐动作": "生成脚本包",
        }

    def dom(self, fields: dict[str, str]) -> tuple[str, str]:
        text = "\n".join([
            "今日选题速选 · 2026-07-13", "[AR-020D R7 VISIBLE RETEST]",
            f"1. {fields['选题标题']}", "精确来源：查看原始视频",
            f"原始标题：{fields['原始来源标题']}", f"原始发布文案：{fields['原始发布文案']}",
            f"来源摘要：{fields['研究摘要']}", f"受众钩子：{fields['受众钩子']}",
            f"Austin 角度：{fields['我的切入']}", f"内容结构：{fields['内容结构']}",
            f"研究置信度：{fields['研究置信度']}", f"缺口：{fields['需要补的证据']}", "本页都不选",
        ])
        html = f'<a href="{fields["来源链接"]}">查看原始视频</a>'
        return text, html










    def test_pm_artifacts_keep_original_title_and_publication_copy_separate(self) -> None:
        row = {
            "原始来源标题": "", "原始发布文案": "第20集 | 多宫格故事板2.0",
            "来源内容": "legacy content must not become title", "来源标题": "legacy title",
            "选题标题": "一张参考图生成故事板", "选题命题": "一张参考图生成故事板",
            "内容指纹": "fp-1", "推荐动作": "生成脚本包", "今日建议级别": "推荐制作",
            "title_quality_status": "pass", "field_contract_status": "pass",
        }
        self.assertEqual(replay.original_title_hook(row), "")
        self.assertEqual(replay.progress_rows([row], "ready")[0]["原始来源标题"], "")
        self.assertEqual(replay.progress_event(status="ready", stage="x", row=row)["原始来源标题"], "")
        self.assertEqual(replay.title_body_check_rows([row])[0]["原始来源标题"], "")
        self.assertEqual(replay.decision_rank_final_trace_rows([row])[0]["原始来源标题"], "")
        sample = replay.sample_rows([row])[0]
        self.assertEqual(sample["source_title"], "")
        self.assertEqual(sample["source_publication_copy"], "第20集 | 多宫格故事板2.0")

    def test_pm_artifacts_do_not_swap_present_title_and_publication_copy(self) -> None:
        row = {
            "原始来源标题": "Independent title", "原始发布文案": "Publication copy",
            "来源内容": "Other text", "选题标题": "Codex联动Obsidian", "内容指纹": "fp-2",
        }
        progress = replay.progress_rows([row], "ready")[0]
        self.assertEqual(progress["原始来源标题"], "Independent title")
        self.assertEqual(progress["原始发布文案"], "Publication copy")

    def test_sample_rewrite_reason_does_not_fallback_to_title_thinking(self) -> None:
        row = {
            "原始来源标题": "Codex联动Obsidian", "内容指纹": "fp-reason",
            "Austin改写理由": "", "标题思路": "This must remain title thinking only",
            "选题命题": "Codex联动Obsidian", "推荐动作": "生成脚本包",
        }
        sample = replay.sample_rows([row])[0]
        self.assertEqual(sample["austin_rewrite_reason"], "")
        self.assertEqual(sample["title_thinking"], "This must remain title thinking only")

    def test_visible_expected_snapshot_uses_proposition_and_preserves_fields(self) -> None:
        row = self.fields("旧标题", "https://example.com/article")
        actual = visible_closure.expected_staging_rows_from_original([{**row, "选题命题": "新命题"}], "[TEST] ")
        self.assertEqual(actual, [{**row, "选题标题": "[TEST] 新命题"}])

    def test_visible_expected_snapshot_fails_when_proposition_owner_is_missing(self) -> None:
        row = self.fields("Legacy title", "https://example.com/article")
        row.update({"选题命题": "", "我的选题标题": "Legacy title", "我的切入": "Natural angle"})
        with self.assertRaisesRegex(visible_closure.VisibleClosureError, "missing_owner:选题命题"):
            visible_closure.expected_staging_rows_from_original([row], "[TEST] ")

    def test_visible_expected_snapshot_fails_when_angle_owner_is_missing(self) -> None:
        row = self.fields("Topic", "https://example.com/article")
        row.update({"选题命题": "Topic", "我的切入": "", "locked_natural_austin_angle": "Locked alias"})
        with self.assertRaisesRegex(visible_closure.VisibleClosureError, "missing_owner:我的切入"):
            visible_closure.expected_staging_rows_from_original([row], "[TEST] ")

    def test_source_open_input_does_not_treat_video_caption_as_expected_title(self) -> None:
        row = {
            "来源链接": "https://www.douyin.com/video/1234567890123456789",
            "原始来源标题": "", "来源内容": "Caption body", "原始发布文案": "Publication copy",
            "原始来源账号": "Account", "来源类型": "competitor", "平台": "douyin",
        }
        self.assertEqual(machine.source_open_candidate(row, 0)["csv_title"], "")






if __name__ == "__main__":
    unittest.main()
