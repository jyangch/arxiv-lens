"""CLI entry point for generating a single daily arXiv Lens digest."""

import argparse
import datetime
import os
import sys

from core import config
from core.fetcher import (
    ARXIV_TZ,
    ListingPendingError,
    fetch_arxiv_papers,
    resolve_announcement_as_of,
)
from core.io_utils import build_report_path
from core.providers import generate_report
from core.render import save_html


def _parse_as_of(date_str: str | None) -> datetime.datetime | None:
    """Parse a ``YYYY-MM-DD`` string into noon ET; exit cleanly on bad format."""
    if not date_str:
        return None
    try:
        naive = datetime.datetime.strptime(date_str, '%Y-%m-%d')
    except ValueError as exc:
        raise SystemExit(f'❌ Invalid --date format: {date_str!r}. Use YYYY-MM-DD.') from exc
    return ARXIV_TZ.localize(naive.replace(hour=12))


def main(argv: list[str] | None = None) -> int:
    """Run the daily digest generation flow once and exit.

    Args:
        argv: Optional command-line arguments list (defaults to ``sys.argv[1:]``).

    Returns:
        ``0`` on success or clean skip, ``1`` on fetch or LLM provider failure.
    """
    parser = argparse.ArgumentParser(description='Generate an arXiv Lens daily digest.')
    parser.add_argument(
        '--date',
        default=None,
        help='Target date YYYY-MM-DD (ET). Defaults to the active announcement date.',
    )
    parser.add_argument(
        '--skip-existing',
        action='store_true',
        help='Exit 0 without fetching or calling an LLM if the report HTML already exists.',
    )
    parser.add_argument(
        '--allow-not-ready',
        action='store_true',
        help='Exit 0 if arXiv has not published the target listing date yet.',
    )
    parser.add_argument(
        '--skip-empty',
        action='store_true',
        help='Exit 0 without writing an empty HTML report on weekends or holidays.',
    )
    args = parser.parse_args(argv)

    as_of = _parse_as_of(args.date) or resolve_announcement_as_of()
    date_str = as_of.strftime('%Y-%m-%d')

    if args.skip_existing and os.path.exists(build_report_path(date_str, config.REPORTS_DIR)):
        print(f'⏭️  Report for {date_str} already exists; skipping.')
        return 0

    try:
        papers = fetch_arxiv_papers(as_of=as_of)
    except ListingPendingError as exc:
        if args.allow_not_ready:
            print(f'⏳ {exc}')
            return 0
        print(f'❌ {exc}', file=sys.stderr)
        return 1

    if not papers and args.skip_empty:
        print(f'⏭️  No papers announced for {date_str}; skipping empty report.')
        return 0

    try:
        report, provider = generate_report(papers)
    except Exception as error:
        print(f'❌ Report generation failed: {error}', file=sys.stderr)
        return 1
    save_html(papers, report, provider, as_of=as_of)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
