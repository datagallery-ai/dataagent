/**
 * Footer lines for the /outputs download flow.
 *
 * The fixed hint (what already exists, which keys do what) is reserved in
 * full and only the path truncates, middle-shortened with a bias toward the
 * tail so the filename — the part that identifies the target — survives.
 * End-truncating the whole line instead would eat the warning and the
 * y/n/Esc keys on long paths, leaving an invisible-but-live confirm state.
 */

import { graphemeWidth, graphemes, textWidth, truncateToWidth } from "./text-width.js";

/** The download-flow states rendered in the footer line. */
export type DownloadFooterFlow =
  | { phase: "prompt"; value: string }
  | { phase: "confirm"; value: string; reason?: "exists" | "unsafe" | undefined }
  | { phase: "busy"; value: string };

const PROMPT_HINT = "▏ Enter 确认 - Esc 取消";
const EXISTS_HINT = " 已存在 - y 覆盖 - n/Esc 取消";
const UNSAFE_HINT = " - y 覆盖 - n/Esc 取消";
const BUSY_HINT = "… - Esc 取消";

/** Middle-truncate to `width` cells, keeping the (identifying) tail intact. */
function middleTruncate(value: string, width: number): string {
  if (textWidth(value) <= width) {
    return value;
  }
  const ellipsis = "…";
  if (width < 4) {
    // Too narrow for a head/tail split; a plain end truncation is all that fits.
    return truncateToWidth(value, width, ellipsis);
  }
  const segments = graphemes(value);
  // Tail bias: path tails carry the distinguishing filename.
  const tailBudget = Math.max(1, Math.floor((width - 1) * 0.6));
  let tailWidth = 0;
  let cut = segments.length;
  while (cut > 0 && tailWidth + graphemeWidth(segments[cut - 1]) <= tailBudget) {
    cut -= 1;
    tailWidth += graphemeWidth(segments[cut]);
  }
  if (tailWidth + textWidth(ellipsis) > width) {
    return truncateToWidth(value, width, ellipsis);
  }
  const headBudget = width - tailWidth - textWidth(ellipsis);
  let head = "";
  let headWidth = 0;
  for (const segment of segments.slice(0, cut)) {
    const segmentWidth = graphemeWidth(segment);
    if (headWidth + segmentWidth > headBudget) {
      break;
    }
    head += segment;
    headWidth += segmentWidth;
  }
  return `${head}${ellipsis}${segments.slice(cut).join("")}`;
}

/** One footer line for the download flow: fixed hint plus a fitted path. */
export function downloadFooterLine(flow: DownloadFooterFlow, width: number): string {
  const label =
    flow.phase === "prompt"
      ? "保存到 "
      : flow.phase === "busy"
        ? "正在下载 "
        : flow.reason === "unsafe"
          ? "无法安全写入 "
          : "";
  const hint =
    flow.phase === "prompt"
      ? PROMPT_HINT
      : flow.phase === "busy"
        ? BUSY_HINT
        : flow.reason === "unsafe"
          ? UNSAFE_HINT
          : EXISTS_HINT;
  const path = flow.phase === "prompt" && !flow.value ? "（空）" : flow.value;
  const pathBudget = width - textWidth(label) - textWidth(hint);
  const shownPath = pathBudget >= 4 ? middleTruncate(path, pathBudget) : "";
  return `${label}${shownPath}${hint}`;
}
