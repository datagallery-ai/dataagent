import assert from "node:assert/strict";
import { it } from "node:test";
import { downloadFooterLine } from "./download-footer.js";
import { textWidth } from "./text-width.js";

/** 60-column view: contentWidth is the panel minus borders and padding. */
const WIDTH = 56;

it("keeps the overwrite warning and keys visible for long paths", () => {
  const line = downloadFooterLine({ phase: "confirm", value: `${"a".repeat(60)}.csv` }, WIDTH);
  assert.ok(line.includes("已存在"));
  assert.ok(line.includes("y 覆盖"));
  assert.ok(line.includes("n/Esc 取消"));
  // The path (middle-truncated) still ends in the filename, hint behind it.
  assert.ok(line.includes(".csv 已存在"), line);
  assert.ok(textWidth(line) <= WIDTH, line);
});

it("keeps the hard-link-unavailable warning and keys visible for long paths", () => {
  const line = downloadFooterLine(
    { phase: "confirm", value: `${"b".repeat(70)}.txt`, reason: "unsafe" },
    WIDTH,
  );
  assert.ok(line.includes("无法安全写入"));
  assert.ok(line.includes("y 覆盖"));
  assert.ok(line.includes("n/Esc 取消"));
  assert.ok(line.includes(".txt - y"), line);
  assert.ok(textWidth(line) <= WIDTH, line);
});

it("keeps prompt and busy hints visible for long paths", () => {
  const prompt = downloadFooterLine({ phase: "prompt", value: `${"c".repeat(80)}.md` }, WIDTH);
  assert.ok(prompt.includes("Enter 确认"));
  assert.ok(prompt.includes("Esc 取消"));
  const busy = downloadFooterLine({ phase: "busy", value: `${"d".repeat(80)}.md` }, WIDTH);
  assert.ok(busy.includes("正在下载"));
  assert.ok(busy.includes("Esc 取消"));
});

it("truncates the path middle and keeps the distinguishing tail", () => {
  const line = downloadFooterLine(
    { phase: "confirm", value: `/tmp/长目录/${"x".repeat(40)}/report-最终.csv` },
    WIDTH,
  );
  assert.ok(line.includes("…"), line);
  assert.ok(line.includes("report-最终.csv 已存在"), line);
  assert.ok(textWidth(line) <= WIDTH, line);
});

it("renders short paths verbatim", () => {
  assert.equal(
    downloadFooterLine({ phase: "confirm", value: "report.csv" }, WIDTH),
    "report.csv 已存在 - y 覆盖 - n/Esc 取消",
  );
});

it("keeps the empty-path placeholder in the prompt", () => {
  assert.equal(
    downloadFooterLine({ phase: "prompt", value: "" }, WIDTH),
    "保存到 （空）▏ Enter 确认 - Esc 取消",
  );
});

it("stays within budget for CJK paths on narrow views", () => {
  const line = downloadFooterLine({ phase: "prompt", value: `${"季".repeat(30)}.md` }, 40);
  assert.ok(line.includes("Enter 确认"));
  assert.ok(textWidth(line) <= 40, line);
});
