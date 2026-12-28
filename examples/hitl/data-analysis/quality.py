"""同一工具的三个 after_tool 策略，按 .plugin.yaml 的 priority 顺序执行。"""

from orders import OUTLIER, SOURCES, missing_counts
from questions import DataChoice, choice

from dataagent import TriggerDecision, read_plugin_state


def current_profile(context):
    source = context.tool_call["args"].get("source")
    # after_tool 的预览包含当前工具的 Command.update，以及同分支前面策略的决定。
    state = read_plugin_state(context.state, "data-analysis")
    summary = state.get("profiles", {}).get(source, {})
    return source, summary, state.get("choices", {})


class DuplicateReview(DataChoice):
    def trigger_policy(self, context, *, params):
        source, summary, choices = current_profile(context)
        key = f"{source}:duplicates"
        if not summary.get("duplicates") or key in choices:
            return TriggerDecision(triggered=False)
        count = summary["duplicates"]
        return choice(
            key,
            f"{SOURCES[source]}的 {summary['rows']} 条记录中，有 {count} 条旧版本。"
            "同一订单的新旧版本退款金额不同。",
            {
                f"保留最新版本，去除 {count} 条旧记录": "latest",
                "保留最早版本": "earliest",
                "保留全部版本": "keep",
            },
        )


class OutlierReview(DataChoice):
    def trigger_policy(self, context, *, params):
        source, summary, choices = current_profile(context)
        key = f"{source}:outliers"
        if not summary.get("outliers") or key in choices:
            return TriggerDecision(triggered=False)
        count = summary["outliers"]
        return choice(
            key,
            f"{SOURCES[source]}有 {count} 笔订单实付超过 {OUTLIER:,} 元，"
            f"合计 {summary['outlier_total']:,} 元，其中 {summary['missing_large']} 笔缺少地区。",
            {"保留并标记大额订单": "flag", f"排除这 {count} 笔大额订单": "exclude"},
        )


class MissingValueReview(DataChoice):
    def trigger_policy(self, context, *, params):
        source, summary, choices = current_profile(context)
        key = f"{source}:missing"
        if not summary.get("missing") or key in choices:
            return TriggerDecision(triggered=False)
        count, unmatched = missing_counts(source, summary, choices)
        if not count:
            return TriggerDecision(triggered=False)
        options = {"全部归入未知地区": "unknown", f"排除这 {count} 笔": "drop"}
        if count > unmatched:
            options = {f"补全 {count - unmatched} 笔，其余归入未知地区": "fill", **options}
        return choice(
            key,
            f"根据刚才的处理决定，{SOURCES[source]}仍有 {count} 笔缺少地区，"
            f"其中 {count - unmatched} 笔可通过门店补全。",
            options,
        )
