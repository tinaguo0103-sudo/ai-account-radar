import assert from "node:assert/strict";
import test from "node:test";
import { runInNewContext } from "node:vm";
import { pageRiskExpression } from "./douyin_page_risk.mjs";

function inspect({ text = "", frames = [], buttons = [] } = {}, options) {
  return JSON.parse(runInNewContext(pageRiskExpression(options), {
    document: {
      title: "测试页",
      body: { innerText: text },
      querySelectorAll: (selector) => ({ iframe: frames, "button,a": buttons })[selector],
    },
    location: { href: "https://example.test/" },
    getComputedStyle: (element) => element.style || {},
  }));
}

const visible = { getBoundingClientRect: () => ({ width: 80, height: 20 }) };
const captcha = { ...visible, src: "/captcha" };

test("隐藏验证框不拦截，只有发现端需要网址和标题", () => {
  const page = { frames: [{ ...captcha, style: { display: "none" } }] };
  const clear = { clear: true, frame_count: 0, verification_text: false, login_button: false };
  assert.deepEqual(inspect(page), clear);
  assert.deepEqual(inspect(page, { includePageInfo: true }), {
    ...clear, url: "https://example.test/", title: "测试页",
  });
});

test("可见验证框、验证提示和登录按钮分别触发拦截", () => {
  for (const page of [
    { frames: [captcha] },
    { text: "请完成安全验证" },
    { buttons: [{ ...visible, textContent: " 立即登录 " }] },
  ]) {
    assert.equal(inspect(page).clear, false);
    assert.equal(inspect(page, { includePageInfo: true }).clear, false);
  }
});
