"""
Command-line interface for citeaudit-cli.
MIT License · Copyright (c) 2026 iloara (https://iloara.com/citeaudit)
"""

from __future__ import annotations

import argparse
import pathlib
import sys
from typing import List, Optional

from . import __version__
from .core import (
    JsonFetcher,
    audit_bibliography,
    format_audit_report,
    parse_references,
    summarize_results,
)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="citeaudit",
        description=(
            "Audit BibTeX (.bib), plain-text reference lists, and raw DOI lists against "
            "CrossRef and OpenAlex to catch AI-hallucinated citations, retractions, and metadata mismatches."
        ),
        epilog=(
            "Zero-install browser interactive auditor: https://iloara.com/citeaudit"
        ),
    )
    parser.add_argument(
        "input",
        nargs="?",
        help="Path to .bib, plain-text bibliography, or DOI list file (use '-' for stdin).",
    )
    parser.add_argument(
        "--text",
        help="Audit raw BibTeX, reference text, or DOI string passed directly on the command line.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Run 100%% offline syntax, BibTeX anomaly, and DOI format pre-check without HTTP calls.",
    )
    parser.add_argument(
        "--format",
        choices=("table", "json", "markdown"),
        default="table",
        help="Output report format (default: table).",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Write formatted report to file instead of stdout.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent CrossRef/OpenAlex lookup workers (default: 4).",
    )
    parser.add_argument(
        "--mailto",
        default="",
        help="Contact email for CrossRef/OpenAlex polite pool User-Agent header.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return non-zero exit code on metadata mismatches/warnings as well as hallucinations/retractions.",
    )
    parser.add_argument(
        "--exit-zero",
        action="store_true",
        help="Always exit with code 0 after generating the report.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"citeaudit {__version__}",
    )
    return parser


def main(
    argv: Optional[List[str]] = None,
    *,
    fetcher: Optional[JsonFetcher] = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    raw_text = ""
    if args.text:
        raw_text = args.text
    elif args.input == "-":
        raw_text = sys.stdin.read()
    elif args.input:
        in_path = pathlib.Path(args.input)
        if not in_path.is_file():
            sys.stderr.write(f"citeaudit: error: input file not found: {args.input}\n")
            return 2
        raw_text = in_path.read_text(encoding="utf-8", errors="replace")
    elif not sys.stdin.isatty():
        raw_text = sys.stdin.read()
    else:
        parser.print_help(sys.stderr)
        return 2

    records = parse_references(raw_text)
    if not records:
        sys.stderr.write("citeaudit: error: no parseable BibTeX entries, references, or DOIs found in input.\n")
        return 2

    results = audit_bibliography(
        records,
        offline=args.offline,
        workers=args.workers,
        fetcher=fetcher,
        mailto=args.mailto,
    )

    report = format_audit_report(
        results,
        output_format=args.format,
        offline=args.offline,
    )

    if args.output:
        out_path = pathlib.Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report, encoding="utf-8")
    else:
        sys.stdout.write(report)

    if args.exit_zero:
        return 0

    summary = summarize_results(results, offline=args.offline)
    if args.offline:
        if summary["offline_invalid"] > 0:
            return 1
        if args.strict and summary["offline_warn"] > 0:
            return 1
        return 0

    if summary["hallucinated"] > 0 or summary["retracted"] > 0:
        return 1
    if args.strict and summary["mismatch"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
