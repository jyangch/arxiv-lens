"""CLI for refreshing and inspecting NASA SciX / INSPIRE-HEP paper citations."""

import argparse
import sys

from core import citations, config, render
from core.io_utils import parse_iso_date


def _validate_optional_date(raw: str, flag_name: str) -> str:
    """Return canonical ISO date string or raise ``ValueError`` on bad input."""
    clean = (raw or '').strip()
    if not clean:
        return ''
    parsed = parse_iso_date(clean)
    if parsed is None:
        raise ValueError(f'invalid {flag_name} date {raw!r} (expected YYYY-MM-DD)')
    return parsed.isoformat()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Manage citation counts for the arXiv Lens corpus')
    subparsers = parser.add_subparsers(dest='cmd', required=True)

    subparsers.add_parser('status', help='Show citation coverage and provider status')

    refresh_parser = subparsers.add_parser(
        'refresh', help='Fetch/refresh citations via SciX or INSPIRE-HEP'
    )
    refresh_parser.add_argument(
        '--provider',
        choices=['auto', 'scix', 'inspire'],
        default='auto',
        help='Citation backend override',
    )
    refresh_parser.add_argument(
        '--days', type=int, default=0, help='Restrict to recent N days (0=all)'
    )
    refresh_parser.add_argument('--since', default='', help='Lower bound report date YYYY-MM-DD')
    refresh_parser.add_argument('--until', default='', help='Upper bound report date YYYY-MM-DD')
    refresh_parser.add_argument(
        '--stale-days',
        type=float,
        default=7.0,
        help='Re-query records older than this many days',
    )
    refresh_parser.add_argument(
        '--max-requests', type=int, default=40, help='Maximum API requests to issue'
    )
    refresh_parser.add_argument('--all', action='store_true', help='Ignore staleness window')
    refresh_parser.add_argument(
        '--rerender',
        action='store_true',
        help='Re-render daily HTML reports after refreshing citations',
    )

    top_parser = subparsers.add_parser('top', help='Show top cited papers in the corpus')
    top_parser.add_argument('-n', '--limit', type=int, default=20, help='Maximum papers to show')
    top_parser.add_argument('--days', type=int, default=0, help='Restrict to recent N days (0=all)')
    top_parser.add_argument('--since', default='', help='Lower bound report date YYYY-MM-DD')
    top_parser.add_argument('--until', default='', help='Upper bound report date YYYY-MM-DD')
    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch citation status, refresh, and leaderboard CLI commands.

    Args:
        argv: Optional command-line arguments list (defaults to ``sys.argv[1:]``).

    Returns:
        ``0`` on success, ``1`` on validation, config, or API failure.
    """
    args = _build_parser().parse_args(argv)

    try:
        config.require_valid_config()
    except (ValueError, RuntimeError) as exc:
        print(f'Invalid configuration: {exc}', file=sys.stderr)
        return 1

    if args.cmd == 'status':
        stats = citations.get_citation_stats()
        mode = stats.get('mode', config.get_citation_mode())
        if mode == 'off':
            print('Citation mode: off (disabled for active category)')
            print(
                f'Stored records: {stats["found_papers"]}/{stats["total_papers"]} found '
                f'({stats["cited_papers"]} cited, max={stats["max_citations"]})'
            )
            return 0
        stale = citations.list_stale_pids(stale_days=7.0)
        if stats['token_configured']:
            token_status = 'configured'
        elif mode == 'scix':
            token_status = 'not set (required when CITATION_PROVIDER=scix)'
        else:
            token_status = 'not set (INSPIRE fallback active)'
        print(f'Citation mode: {mode} | SciX/ADS token: {token_status}')
        print(
            f'Citations: {stats["found_papers"]}/{stats["total_papers"]} found '
            f'({stats["cited_papers"]} cited, max={stats["max_citations"]})'
        )
        print(
            f'Providers: scix={stats["scix_records"]}, inspire={stats["inspire_records"]} '
            f'| latest={stats["latest_fetched"] or "never"} | stale(>7d)={len(stale)}'
        )
        return 0

    if args.cmd == 'refresh':
        try:
            since = _validate_optional_date(args.since, '--since')
            until = _validate_optional_date(args.until, '--until')
            res = citations.refresh_citations(
                provider=args.provider,
                stale_days=0.0 if args.all else args.stale_days,
                days=args.days,
                since=since,
                until=until,
                max_requests=args.max_requests,
            )
        except (citations.CitationError, ValueError) as exc:
            print(f'Citation refresh failed: {exc}', file=sys.stderr)
            return 1
        print(
            f'Refreshed ({res["provider"]}): {res["fetched"]}/{res["requested"]} queried '
            f'in {res["requests"]} reqs, found={res["found"]}, '
            f'remaining={res["remaining"]}' + (' (rate limited)' if res['rate_limited'] else '')
        )
        if args.rerender and res['provider'] != 'off':
            rerendered_count = render.rerender_all_reports()
            print(f'Re-rendered {rerendered_count} daily report HTML files + starred.html')
        return 0

    if args.cmd == 'top':
        try:
            since = _validate_optional_date(args.since, '--since')
            until = _validate_optional_date(args.until, '--until')
        except ValueError as exc:
            print(f'Invalid arguments: {exc}', file=sys.stderr)
            return 1
        if config.get_citation_mode() == 'off':
            print('Citations are disabled (CITATION_PROVIDER=off).')
            return 0
        items = citations.list_top_cited_papers(
            limit=args.limit,
            days=args.days,
            since=since,
            until=until,
        )
        if not items:
            print('No cited papers recorded yet. Run `python citations.py refresh` first.')
            return 0
        for i, item in enumerate(items, start=1):
            cites = item.get('citation_count') or 0
            title = item.get('title_zh') or item.get('title')
            print(f'{i:2d}. [{cites:3d} cites] {item["arxiv_id"]} ({item["report_date"]})  {title}')
            if item.get('title_zh') and item.get('title'):
                print(f'    EN: {item["title"]}')
        return 0

    return 1


if __name__ == '__main__':
    raise SystemExit(main())
