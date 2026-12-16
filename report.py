"""CLI entry point for generating a single daily arXiv Lens digest."""

import argparse
import datetime

from core.fetcher import ARXIV_TZ, fetch_arxiv_papers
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


def main() -> int:
    """Run the daily digest generation flow once and exit.

    Returns:
        ``0`` on success, ``1`` if every LLM provider failed.
    """
    parser = argparse.ArgumentParser(description='Generate an arXiv Lens daily digest.')
    parser.add_argument(
        '--date',
        default=None,
        help='Target date YYYY-MM-DD (ET). Defaults to today.',
    )
    args = parser.parse_args()
    as_of = _parse_as_of(args.date)

    papers = fetch_arxiv_papers(as_of=as_of)
    try:
        report, provider = generate_report(papers)
    except Exception as error:
        print(f'❌ Report generation failed: {error}')
        return 1
    save_html(papers, report, provider, as_of=as_of)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
