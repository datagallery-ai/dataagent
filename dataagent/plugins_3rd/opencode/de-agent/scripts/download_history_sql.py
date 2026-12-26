"""Prepare the local historical-SQL corpus from the semantic service.

Usage::

    python scripts/download_history_sql.py --if-enabled
    python scripts/download_history_sql.py --output-dir /abs/corpus --compare-dir /abs/old
    python scripts/download_history_sql.py --verified-only

The corpus is a read-only snapshot of every ``sql_process`` entity.  A manifest
with per-file sha256 protects refreshes: only files written by this downloader
are pruned, and foreign/modified SQL is never overwritten.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from servers.common.config import load_config  # noqa: E402
from servers.common.history_sql import (  # noqa: E402
    CorpusDownloadError,
    compare_corpora,
    fetch_all_entities,
    write_corpus,
)
from servers.common.semantic_client import SemanticServiceClient  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", help="Absolute corpus directory override")
    parser.add_argument("--compare-dir", help="Compare the new corpus with this directory")
    parser.add_argument("--page-size", type=int, default=200)
    parser.add_argument(
        "--if-enabled", action="store_true", help="Skip when history_sql is disabled"
    )
    parser.add_argument(
        "--no-lock", action="store_true", help="Do not chmod the snapshot read-only"
    )
    parser.add_argument(
        "--clean-dir-if-exists",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Compatibility flag. Refresh prunes only managed SQL after a successful download.",
    )
    parser.add_argument(
        "--verified-only", action="store_true", help="Only include explicitly verified SQL records"
    )
    args = parser.parse_args(argv)

    config = load_config()
    if args.if_enabled and not config.history_sql_enabled:
        print(json.dumps({"status": "disabled", "written": 0}))
        return 0
    if args.output_dir:
        destination = Path(args.output_dir).expanduser()
        if not destination.is_absolute():
            print("--output-dir must be absolute", file=sys.stderr)
            return 2
        destination = destination.absolute()
    else:
        destination = config.history_sql_corpus

    try:
        with SemanticServiceClient(
            config.semantic.base_url,
            auth=config.semantic.auth,
            timeout=config.semantic.timeout,
            verify=config.semantic.verify_tls,
        ) as client:
            fetched = fetch_all_entities(client, page_size=args.page_size)
            stats = write_corpus(
                fetched.entities,
                destination,
                lock=not args.no_lock,
                verified_only=args.verified_only,
                source_base_url=client.base_url,
            )
            stats.total_fetched = len(fetched.entities)
            stats.pages = fetched.pages
            stats.duplicates_skipped = fetched.duplicates_skipped
            report: dict = {"status": "ready", **asdict(stats)}
            if args.compare_dir:
                report["comparison"] = asdict(compare_corpora(destination, args.compare_dir))
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
    except (CorpusDownloadError, OSError, ValueError) as exc:
        print(f"History SQL download failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
