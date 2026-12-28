"""模拟最近 30 天的订单。每次查询都从原始数据重新构建，不修改原始订单。"""

from datetime import date, timedelta

SOURCES = {"online": "线上商城", "offline": "线下门店"}
REGIONS = ["华东", "华南", "华北", "西南"]
OUTLIER = 100_000


def sample_orders(source, as_of):
    rows = []
    for i in range(1, 61):
        store = REGIONS[i % 4]
        region = REGIONS[(i + 1) % 4] if source == "online" else store
        amount = 100 + i * 13
        if source == "offline":
            if i in (3, 7, 11):
                amount = 120_000 + i
            if i in (3, 7, 15, 24, 31):
                region = None
            if i == 24:
                store = None
        cancelled = i % 13 == 0
        row = {
            "source": source,
            "order_id": f"{source}-{i:03}",
            "paid_date": (date.fromisoformat(as_of) - timedelta(days=i % 30)).isoformat(),
            "region": region,
            "store_region": store,
            "amount": amount,
            "paid": 0 if cancelled else amount - 10,
            "refund": 50 if not cancelled and i % 10 == 0 else 0,
            "status": "cancelled" if cancelled else "paid",
            "revision": 1,
        }
        rows.append(row)
        if source == "online" and i in (6, 12, 18, 24):
            rows.append({**row, "revision": 2, "refund": 20})
    return rows


def profile(source, as_of):
    rows = sample_orders(source, as_of)
    large = [r for r in rows if r["paid"] > OUTLIER]
    missing = [r for r in rows if not r["region"]]
    return {
        "as_of": as_of,
        "rows": len(rows),
        "duplicates": len(rows) - len({r["order_id"] for r in rows}),
        "outliers": len(large),
        "outlier_total": sum(r["paid"] for r in large),
        "missing": len(missing),
        "missing_large": sum(r["paid"] > OUTLIER for r in missing),
        "unmatched": sum(not r["store_region"] for r in missing),
        "unmatched_large": sum(not r["store_region"] and r["paid"] > OUTLIER for r in missing),
        "region_basis": "收货地" if source == "online" else "门店所在地",
    }


def missing_counts(source, summary, choices):
    """先扣掉用户决定排除的大额订单，再统计剩余的缺失与不可补全笔数。"""
    count = summary["missing"]
    unmatched = summary["unmatched"]
    if choices.get(f"{source}:outliers") == "exclude":
        count -= summary["missing_large"]
        unmatched -= summary["unmatched_large"]
    return count, unmatched


def pending_issue(state):
    """自由文本导致重新规划时，下一步先处理未决问题，不能静默套用清洗规则。"""
    choices = state.get("choices", {})
    profiles = state.get("profiles", {})
    if choices.get("scope") == "both" and len(profiles) < 2:
        return "用户要求合并两个来源，请先检查另一个来源。"
    for source, summary in profiles.items():
        missing, _ = missing_counts(source, summary, choices)
        for issue, count in [
            ("duplicates", summary["duplicates"]),
            ("outliers", summary["outliers"]),
            ("missing", missing),
        ]:
            if count and f"{source}:{issue}" not in choices:
                return f"请先重新检查{SOURCES[source]}并确认 {issue} 的处理方式。"
    return None


def clean_orders(source, state, *, include_outliers=False):
    """按用户批准的顺序应用清洗规则。仅对模拟数据的副本操作。"""
    rows = sample_orders(source, state["profiles"][source]["as_of"])
    choices = state.get("choices", {})
    duplicate = choices.get(f"{source}:duplicates")
    if duplicate in {"latest", "earliest"}:
        # 模拟数据按 revision 升序排列，字典保留每个订单最后出现的版本。
        if duplicate == "earliest":
            rows.reverse()
        rows = list({r["order_id"]: r for r in rows}.values())

    result = []
    for row in rows:
        row["is_outlier"] = int(row["paid"] > OUTLIER)
        if (
            not include_outliers
            and row["is_outlier"]
            and choices.get(f"{source}:outliers") == "exclude"
        ):
            continue
        if not row["region"]:
            missing = choices.get(f"{source}:missing")
            if missing == "drop":
                continue
            if missing == "fill":
                row["region"] = row["store_region"]
        if source == "online" and choices.get("region") == "store":
            row["region"] = row["store_region"]
        row["region"] = row["region"] or "未知地区"
        result.append(row)
    return result
