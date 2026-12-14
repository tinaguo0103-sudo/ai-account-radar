import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { loadSeenVideoIds, parseArgs, runDouyinPreflight } from "./douyin_cdp_source_watch_probe.mjs";

const probe = fileURLToPath(new URL("./douyin_cdp_source_watch_probe.mjs", import.meta.url));

test("隔离目录的历史记录和去重账本共同生效", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "douyin-state-"));
  t.after(() => fs.rmSync(root, { recursive: true }));
  const options = parseArgs(["--artifact-root", root]);
  assert.equal(options.lifecycleLedger, path.join(root, "state/douyin_candidate_lifecycle.json"));
  assert.equal(options.sourceDb, path.join(root, "state/source_control.sqlite3"));
  assert.equal(options.seenLedger, path.join(root, "state/douyin_seen_items.json"));
  fs.mkdirSync(path.join(root, "state"));
  fs.writeFileSync(options.seenLedger, JSON.stringify({ video_ids: ["10000000001"] }));
  fs.mkdirSync(path.join(root, "run_20261212_080000"));
  fs.writeFileSync(path.join(root, "run_20261212_080000/content_items.csv"), "/video/10000000002");
  assert.deepEqual([...loadSeenVideoIds(options.seenLedger, options.artifactRoot)], ["10000000001", "10000000002"]);
});

test("预检子进程超时不会被识别为已登录", () => {
  const result = runDouyinPreflight("/fixture", (_command, _args, options) => {
    assert.ok(options.timeout > 0);
    return { error: { code: "ETIMEDOUT" }, status: null };
  });
  assert.equal(result.ok, false);
  assert.equal(result.status, "login_preflight_timeout");
});

for (const scenario of ["open_error", "reload_error", "malformed_message", "reload_timeout", "still_inconclusive"]) {
  test(`预检连接仅关闭一次，退出时无未清理的命令计时器 ${scenario}`, (t) => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "douyin-session-"));
    t.after(() => fs.rmSync(root, { recursive: true }));
    const config = path.join(root, "config.json");
    const marker = path.join(root, "closed.log");
    fs.writeFileSync(config, JSON.stringify({ sources: [{
      id: "test", source_role: "current_aux_competitor", platform: "抖音",
      account_name: "测试", url: "https://www.douyin.com/user/test",
    }] }));
    // 子进程只有模拟预检可执行，网络和浏览器连接均由本地对象替代。
    const python = path.join(root, "python3");
    fs.writeFileSync(python, `#!/bin/sh
echo '{"ok":false,"status":"browser_readiness_inconclusive","login_state":"indeterminate"}'
exit 4
`, { mode: 0o700 });
    const fixture = path.join(root, "fixture.mjs");
    fs.writeFileSync(fixture, `
      import fs from "node:fs";
      const scenario = process.env.TEST_CASE;
      const timer = globalThis.setTimeout;
      globalThis.setTimeout = (fn, delay) => timer(fn,
        delay === 1200 || (scenario === "reload_timeout" && delay === 20000) ? 10 : delay);
      globalThis.fetch = async () => Response.json([{
        id: "fixed", type: "page", url: "https://www.douyin.com/", webSocketDebuggerUrl: "ws://fixture",
      }]);
      globalThis.WebSocket = class extends EventTarget {
        constructor() {
          super();
          queueMicrotask(() => this.dispatchEvent(new Event(scenario === "open_error" ? "error" : "open")));
        }
        send(raw) {
          const { id, method } = JSON.parse(raw);
          if (method === "Page.reload" && scenario === "reload_timeout") return;
          const error = method === "Page.reload" && scenario === "reload_error" ? { message: "reload failed" } : null;
          const data = scenario === "malformed_message" ? "{" : JSON.stringify({ id, result: {}, error });
          queueMicrotask(() => this.dispatchEvent(new MessageEvent("message", { data })));
        }
        close() { fs.appendFileSync(process.env.CLOSED, "closed"); }
      };
    `);
    const runId = "run_20261213_080000";
    const result = spawnSync(process.execPath, [
      "--import", fixture, probe, "--config", config, "--artifact-root", root,
    ], {
      encoding: "utf8", timeout: 4000,
      env: { PATH: root, TEST_CASE: scenario, CLOSED: marker, AI_ACCOUNT_RADAR_RUN_ID: runId },
    });
    assert.ifError(result.error);
    assert.equal(result.status, scenario === "still_inconclusive" ? 5 : 1, result.stderr);
    assert.equal(fs.readFileSync(marker, "utf8"), "closed");
    if (scenario === "still_inconclusive") {
      const output = path.join(root, runId, "sources/douyin/cdp_probe_results.json");
      assert.equal(JSON.parse(fs.readFileSync(output)).status, "browser_readiness_inconclusive");
    }
  });
}
