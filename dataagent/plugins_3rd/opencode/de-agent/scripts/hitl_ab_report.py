"""Offline A/B report for the HITL auto resolver.

The report is read-only: it scans ``state/hitl.json`` under one or more output
roots and compares auto-resolver answers with human answers for the same
normalized question.  It also counts reply modes and actions so budgets and
classification thresholds can be tuned.

Usage::

    python scripts/hitl_ab_report.py --workspace de-agent-outputs
    python scripts/hitl_ab_report.py --workspace a --workspace b --json

Human-answer baselines still have to be produced by real interactive sessions
(or a labeled regression set); this script only aggregates what is on disk.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from servers.common.checks.hitl_auto_resolver import normalize_question  # noqa: E402

HITL_FILE = "hitl.json"


def _read_state(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _iter_states(roots: list[Path]):
    for root in roots:
        if root.is_file() and root.name == HITL_FILE:
            yield root
            continue
        if not root.is_dir():
            continue
        for path in root.rglob(HITL_FILE):
            if path.is_file():
                yield path


def _norm_answer(value: object) -> str:
    return normalize_question(str(value or ""))


def _answer_matches(auto: str, human: str) -> bool:
    left, right = _norm_answer(auto), _norm_answer(human)
    if not left or not right:
        return False
    return left == right or left in right or right in left


def collect(paths) -> dict:
    asks = []
    for state_path in paths:
        for item in _read_state(state_path).get("asks", []) or []:
            if not isinstance(item, dict):
                continue
            question = ""
            questions = item.get("questions")
            if isinstance(questions, list) and questions:
                question = str(questions[0] or "")
            asks.append(
                {
                    "question_norm": str(item.get("question_norm") or "")
                    or normalize_question(question),
                    "answers": str(item.get("answers") or ""),
                    "auto": item.get("auto") is True,
                    "reply_mode": str(item.get("reply_mode") or "human"),
                    "action": str(item.get("action") or ""),
                }
            )

    reply_modes = Counter(item["reply_mode"] for item in asks)
    actions = Counter(item["action"] for item in asks if item["action"])
    auto_by_norm: dict[str, list[str]] = defaultdict(list)
    human_by_norm: dict[str, list[str]] = defaultdict(list)
    for item in asks:
        target = auto_by_norm if item["auto"] else human_by_norm
        if item["question_norm"] and item["answers"]:
            target[item["question_norm"]].append(item["answers"])

    pairs = []
    for norm in sorted(auto_by_norm.keys() & human_by_norm.keys()):
        for auto_answer in auto_by_norm[norm]:
            for human_answer in human_by_norm[norm]:
                pairs.append(
                    {
                        "question_norm": norm,
                        "auto": auto_answer,
                        "human": human_answer,
                        "matched": _answer_matches(auto_answer, human_answer),
                    }
                )
    matched = sum(1 for pair in pairs if pair["matched"])
    return {
        "asks": len(asks),
        "auto": sum(1 for item in asks if item["auto"]),
        "human": sum(1 for item in asks if not item["auto"]),
        "reply_modes": dict(reply_modes),
        "actions": dict(actions),
        "overlap_questions": len(auto_by_norm.keys() & human_by_norm.keys()),
        "pairs": len(pairs),
        "matched": matched,
        "adoption_rate": round(matched / len(pairs), 4) if pairs else None,
        "samples": pairs[:20],
    }


def render(report: dict) -> str:
    lines = [
        f"asks={report['asks']} auto={report['auto']} human={report['human']}",
        f"reply_modes={report['reply_modes']}",
        f"actions={report['actions']}",
        (
            f"overlap_questions={report['overlap_questions']} pairs={report['pairs']} "
            f"matched={report['matched']} adoption_rate={report['adoption_rate']}"
        ),
    ]
    for sample in report["samples"]:
        flag = "MATCH" if sample["matched"] else "DIFF"
        lines.append(
            f"- [{flag}] {sample['question_norm']}: auto={sample['auto']!r} "
            f"human={sample['human']!r}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace",
        action="append",
        default=[],
        help="output root or hitl.json path (repeatable; default de-agent-outputs)",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON")
    args = parser.parse_args(argv)
    roots = [Path(value).expanduser() for value in args.workspace] or [
        Path.cwd() / "de-agent-outputs"
    ]
    report = collect(_iter_states(roots))
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
