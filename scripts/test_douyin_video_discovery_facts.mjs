#!/usr/bin/env node
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { writeAtomicJson } from "./atomic_json.mjs";
import {
  buildSourceLedger,
  discoveryQueries,
  normalizePageOwnedCandidate,
  normalizeVisibleCard,
} from "./douyin_video_discovery.mjs";

const portfolio = discoveryQueries("");
assert.deepEqual(portfolio.map(({ role }) => role), [
  "today_release", "real_test", "workflow_change", "creator_business",
]);
assert.ok(portfolio.every(({ query }) => query && query !== "AI 工具 人工智能"));
assert.deepEqual(discoveryQueries(" 甲 | 乙 || 丙 | 丁 | 戊 ").map(({ query }) => query), ["甲", "乙", "丙", "丁"]);
const directory = fs.mkdtempSync(path.join(os.tmpdir(), "discovery-json-"));
try {
  const target = path.join(directory, "artifacts", "discovery.json");
  writeAtomicJson(target, { count: 1 });
  writeAtomicJson(target, { count: 2 });
  assert.deepEqual(JSON.parse(fs.readFileSync(target, "utf8")), { count: 2 });
  assert.deepEqual(fs.readdirSync(path.dirname(target)), ["discovery.json"]);
} finally {
  fs.rmSync(directory, { recursive: true });
}

const owned = normalizePageOwnedCandidate({
  aweme_id: "7660000000000000001",
  create_time: 1753766400,
  desc: "AI Agent workflow",
  author: { nickname: "Owner" },
  statistics: {
    digg_count: 0,
    comment_count: 0,
    collect_count: 0,
    share_count: 0,
  },
  video: { duration: 31000, play_addr: { url_list: ["https://media.example/video"] } },
}, "recommendation", {
  endpoint: "https://www.douyin.com/aweme/v1/web/tab/feed/?device=ignored",
});
assert.equal(owned.published_at, new Date(1753766400 * 1000).toISOString());
assert.deepEqual(
  [owned.likes, owned.comments, owned.favorites, owned.shares],
  [0, 0, 0, 0],
);
assert.deepEqual(owned.fact_missing_reasons, {});
assert.equal(owned.fact_provenance.capture, "page_owned_response");

const visible = normalizeVisibleCard({
  href: "https://www.douyin.com/video/7660000000000000002",
  text: "00:31\n102\nAI demo\n@Owner\n1周前",
}, "dynamic_search");
assert.equal(visible.published_at, "");
assert.equal(visible.published_at_display, "1周前");
assert.deepEqual(visible.published_recency, {
  minimum_seconds: 604800,
  maximum_seconds: 1209600,
  missing_reason: "",
});
assert.equal(visible.likes, 102);
assert.equal(visible.comments, null);
assert.equal(visible.favorites, null);
assert.equal(visible.shares, null);
assert.equal(visible.fact_missing_reasons.comments, "field_not_visible");

const ledger = buildSourceLedger([owned, visible], "AI Agent", "2026-07-29T00:00:00Z");
assert.deepEqual(ledger.map((row) => row.source), [
  "configured_account", "recommendation", "dynamic_search",
]);
assert.equal(ledger[1].fact_complete_count, 1);
assert.equal(ledger[2].fact_incomplete_count, 1);
assert.equal(ledger[2].discovery_minimum_count, 1);
assert.equal(ledger[2].query, "AI Agent");

const unreadable = normalizeVisibleCard({
  href: "https://www.douyin.com/video/7660000000000000003",
  text: "00:31\n热\nAI demo\n@Owner\n刚刚",
}, "recommendation");
assert.equal(unreadable.likes, null);
assert.equal(unreadable.fact_missing_reasons.likes, "visible_count_unparseable");
assert.equal(unreadable.fact_missing_reasons.published_recency, "recency_unparseable");

process.stdout.write("douyin video discovery facts: ok\n");
