"""CLI entry point for generating daily arXiv Lens digests with catch-up support."""

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
import datetime
import json
import os
import sys

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    _fcntl = None

from core import config, paper_updates, publisher
from core.fetcher import (
    ARXIV_TZ,
    ListingPendingError,
    classify_listing_day,
    fetch_arxiv_papers,
    fetch_listings_by_category,
    resolve_announcement_as_of,
)
from core.io_utils import (
    atomic_write_text,
    build_report_path,
    get_cache_namespace_prefix,
    list_report_dates,
    parse_iso_date,
)
from core.providers import generate_report
from core.render import save_html


def _parse_as_of(date_str: str | None) -> datetime.datetime | None:
    """Parse a ``YYYY-MM-DD`` string into noon ET; exit cleanly on bad format."""
    if not date_str:
        return None
    parsed = parse_iso_date(date_str)
    if parsed is None:
        raise SystemExit(f'[ERR] Invalid --date format: {date_str!r}. Use YYYY-MM-DD.')
    return ARXIV_TZ.localize(datetime.datetime.combine(parsed, datetime.time(hour=12)))


def _date_to_noon_et(day: datetime.date) -> datetime.datetime:
    return ARXIV_TZ.localize(datetime.datetime(day.year, day.month, day.day, 12, 0))


def _build_backfill_budget_path(reports_dir: str | None = None) -> str:
    root = config.REPORTS_DIR if reports_dir is None else reports_dir
    ns = get_cache_namespace_prefix()
    return os.path.join(root, '.cache', f'backfill_budget_{ns}state.json')


def _read_daily_backfill_used(today_iso: str, reports_dir: str | None = None) -> int:
    path = _build_backfill_budget_path(reports_dir)
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return 0
    if not isinstance(data, dict) or data.get('day') != today_iso:
        return 0
    dates = data.get('backfilled')
    return len(dates) if isinstance(dates, list) else 0


def _record_daily_backfill(
    today_iso: str,
    backfilled_date_iso: str,
    reports_dir: str | None = None,
) -> None:
    path = _build_backfill_budget_path(reports_dir)
    existing: list[str] = []
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get('day') == today_iso:
            raw_list = data.get('backfilled')
            if isinstance(raw_list, list):
                existing = [str(item) for item in raw_list if item]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        existing = []
    if backfilled_date_iso not in existing:
        existing.append(backfilled_date_iso)
    atomic_write_text(
        path,
        json.dumps({'day': today_iso, 'backfilled': existing}, indent=2),
        encoding='utf-8',
    )


def plan_catchup_dates(
    listed_dates: list[datetime.date],
    existing_dates: list[str] | set[str],
    *,
    max_backfill: int = 1,
    remaining_daily_budget: int = 2,
) -> tuple[list[datetime.date], list[datetime.date]]:
    """Select latest and bounded historical catch-up dates from confirmed listings.

    Three guardrails prevent quota bursts on fresh deployments or after outages:
    1. Empty archive (fresh install): generate only the latest announcement date;
       never backfill earlier days predating first use.
    2. Once reports exist, ``min(existing_dates)`` serves as the backfill floor,
       and historical gaps are ordered oldest-first so dates about to roll off
       arXiv's 5-day ``pastweek`` window are recovered before they disappear.
    3. Historical backfill count per run is bounded by both ``max_backfill`` and
       ``remaining_daily_budget`` (negative ``remaining_daily_budget`` disables
       the per-day cap).

    Args:
        listed_dates: Announcement dates confirmed complete across active categories.
        existing_dates: ISO ``YYYY-MM-DD`` dates already present in ``reports_dir``.
        max_backfill: Maximum historical gap dates to generate in one invocation.
        remaining_daily_budget: Remaining auto-backfill quota for today.

    Returns:
        Tuple ``(latest_to_run, backfills_to_run)``.
    """
    sorted_listed = sorted(set(listed_dates), reverse=True)
    if not sorted_listed:
        return ([], [])

    existing_set = set(existing_dates)
    newest = sorted_listed[0]
    latest_to_run = [] if newest.isoformat() in existing_set else [newest]

    if not existing_set or max_backfill <= 0:
        return (latest_to_run, [])

    floor_iso = min(existing_set)
    eligible_gaps = sorted(
        day
        for day in sorted_listed[1:]
        if day.isoformat() >= floor_iso and day.isoformat() not in existing_set
    )
    if remaining_daily_budget < 0:
        allowed = max_backfill
    else:
        allowed = max(0, min(max_backfill, remaining_daily_budget))

    return (latest_to_run, eligible_gaps[:allowed])


@contextmanager
def _acquire_run_lock(reports_dir: str) -> Iterator[bool]:
    """Acquire a non-blocking exclusive lock to prevent overlapping scheduled runs."""
    if _fcntl is None:
        yield True
        return
    ns = get_cache_namespace_prefix()
    lock_path = os.path.join(reports_dir, '.cache', f'report_{ns}run.lock')
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, 'w', encoding='utf-8') as fh:
        try:
            _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)


def _generate_for_date(
    as_of: datetime.datetime,
    *,
    skip_existing: bool,
    allow_not_ready: bool,
    skip_empty: bool,
    allow_api_fallback: bool,
) -> tuple[int, bool]:
    """Generate one daily digest for ``as_of``; return ``(exit_code, generated_bool)``."""
    date_str = as_of.strftime('%Y-%m-%d')

    if skip_existing and os.path.exists(build_report_path(date_str, config.REPORTS_DIR)):
        print(f'[SKIP] Report for {date_str} already exists; skipping.')
        return (0, False)

    try:
        papers = fetch_arxiv_papers(as_of=as_of, allow_api_fallback=allow_api_fallback)
    except ListingPendingError as exc:
        if allow_not_ready:
            print(f'[PENDING] {exc}')
            return (0, False)
        print(f'[ERR] {exc}', file=sys.stderr)
        return (1, False)
    except Exception as exc:
        print(f'[ERR] Failed to fetch arXiv papers for {date_str}: {exc}', file=sys.stderr)
        return (1, False)

    if not papers and skip_empty:
        print(f'[SKIP] No papers announced for {date_str}; skipping empty report.')
        return (0, False)

    try:
        report, provider = generate_report(papers)
    except Exception as error:
        print(f'[ERR] Report generation failed for {date_str}: {error}', file=sys.stderr)
        return (1, False)

    save_html(papers, report, provider, as_of=as_of)
    return (0, True)


def _run_optional_update_refresh() -> None:
    """Refresh stale Starred/Obsidian arXiv status softly without failing the run."""
    try:
        res = paper_updates.refresh_tracked_paper_updates(stale_days=7.0, max_requests=4)
        if res['queried'] > 0:
            print(
                f'[UPDATES] Checked {res["queried"]}/{res["tracked"]} saved papers '
                f'(updated={res["updated"]}, version_bumped={res["version_bumped"]}, '
                f'status_changed={res["status_changed"]}, withdrawn={res["withdrawn"]}).'
            )
    except Exception as exc:
        print(f'[WARN] Saved paper status refresh skipped: {exc}')


def _run_optional_publish() -> int:
    """Publish static site snapshot once after generating one or more new digests."""
    try:
        res = publisher.publish_static_site()
    except (ValueError, RuntimeError, OSError) as exc:
        print(f'[ERR] Static site publish failed: {exc}', file=sys.stderr)
        return 1
    audit = res['privacy']
    size_mb = audit['total_bytes'] / (1024 * 1024)
    print(
        f'[PUBLISH] Pushed to {res["remote"]}/{res["branch"]} at {(res["commit"] or "")[:7]}: '
        f'{res["days"]} days, {res["indexed_papers"]} papers, '
        f'{audit["files_checked"]} files ({size_mb:.1f} MB).'
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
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
        help='Exit 0 if arXiv has not published a complete listing for the target date yet.',
    )
    parser.add_argument(
        '--skip-empty',
        action='store_true',
        help='Exit 0 without writing an empty HTML report on weekends or holidays.',
    )
    parser.add_argument(
        '--catch-up',
        action='store_true',
        help='Also check recent arXiv pastweek dates for missed reports with quota guardrails.',
    )
    parser.add_argument(
        '--max-backfill',
        type=int,
        default=1,
        help='Maximum historical gap reports to backfill per catch-up run (default: 1).',
    )
    parser.add_argument(
        '--max-daily-backfill',
        type=int,
        default=2,
        help='Maximum cumulative historical gap reports per calendar day (default: 2; 0=none).',
    )
    parser.add_argument(
        '--allow-api-fallback',
        action='store_true',
        help='Allow manual submission-window API fallback if pastweek is unreachable.',
    )
    parser.add_argument(
        '--refresh-updates',
        action='store_true',
        help='Also check stale (>7d) Starred/Obsidian papers for arXiv version/status updates.',
    )
    parser.add_argument(
        '--publish',
        action='store_true',
        help='Publish static site to gh-pages once if at least one new report was generated.',
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run daily digest generation (single date or bounded catch-up) and exit.

    Args:
        argv: Optional command-line arguments list (defaults to ``sys.argv[1:]``).

    Returns:
        ``0`` on success or clean skip, ``1`` on config, fetch, LLM, or publish failure.
    """
    args = _build_parser().parse_args(argv)

    try:
        config.require_valid_config()
    except (ValueError, RuntimeError) as exc:
        print(f'[ERR] Invalid configuration: {exc}', file=sys.stderr)
        return 1

    if args.max_backfill < 0:
        print('[ERR] --max-backfill must be >= 0.', file=sys.stderr)
        return 1

    generated_any = False

    if args.catch_up and not args.date:
        with _acquire_run_lock(config.REPORTS_DIR) as locked:
            if not locked:
                print('[SKIP] Another digest generation is already in progress.')
                return 0

            by_category = fetch_listings_by_category()
            if by_category is None:
                msg = 'arXiv pastweek listing is temporarily unreachable; retry later.'
                if args.allow_not_ready:
                    print(f'[PENDING] {msg}')
                    if args.refresh_updates:
                        _run_optional_update_refresh()
                    return 0
                print(f'[ERR] {msg}', file=sys.stderr)
                return 1

            active_day = resolve_announcement_as_of().date()
            active_state, _, active_detail = classify_listing_day(active_day, by_category)
            if active_state in ('pending', 'incomplete'):
                print(f'[PENDING] Active announcement {active_day}: {active_detail}')

            all_days = sorted(
                {day for cat_map in by_category.values() for day in cat_map},
                reverse=True,
            )
            confirmed_days = [
                day for day in all_days if classify_listing_day(day, by_category)[0] == 'listed'
            ]
            existing_dates = list_report_dates(config.REPORTS_DIR)
            today_iso = datetime.date.today().isoformat()
            used_today = _read_daily_backfill_used(today_iso, config.REPORTS_DIR)
            remaining_budget = (
                -1 if args.max_daily_backfill < 0 else max(0, args.max_daily_backfill - used_today)
            )
            latest_days, backfill_days = plan_catchup_dates(
                confirmed_days,
                existing_dates,
                max_backfill=args.max_backfill,
                remaining_daily_budget=remaining_budget,
            )

            if not latest_days and not backfill_days:
                if args.max_daily_backfill >= 0 and used_today >= args.max_daily_backfill:
                    print(
                        f'[SKIP] Latest listing already exists; daily backfill cap '
                        f'({used_today}/{args.max_daily_backfill}) reached.'
                    )
                else:
                    print('[SKIP] All confirmed pastweek listings are up to date.')
            else:
                for day in latest_days:
                    rc, did_gen = _generate_for_date(
                        _date_to_noon_et(day),
                        skip_existing=True,
                        allow_not_ready=args.allow_not_ready,
                        skip_empty=args.skip_empty,
                        allow_api_fallback=False,
                    )
                    if rc != 0:
                        return rc
                    if did_gen:
                        generated_any = True

                for day in backfill_days:
                    print(f'[CATCH-UP] Backfilling missed announcement date {day.isoformat()}...')
                    rc, did_gen = _generate_for_date(
                        _date_to_noon_et(day),
                        skip_existing=True,
                        allow_not_ready=args.allow_not_ready,
                        skip_empty=args.skip_empty,
                        allow_api_fallback=False,
                    )
                    if rc != 0:
                        return rc
                    if did_gen:
                        generated_any = True
                        _record_daily_backfill(today_iso, day.isoformat(), config.REPORTS_DIR)

            if args.refresh_updates:
                _run_optional_update_refresh()
            if args.publish and generated_any:
                return _run_optional_publish()
            return 0

    as_of = _parse_as_of(args.date) or resolve_announcement_as_of()
    rc, generated_any = _generate_for_date(
        as_of,
        skip_existing=args.skip_existing,
        allow_not_ready=args.allow_not_ready,
        skip_empty=args.skip_empty,
        allow_api_fallback=args.allow_api_fallback,
    )
    if rc != 0:
        return rc
    if args.refresh_updates:
        _run_optional_update_refresh()
    if args.publish and generated_any:
        return _run_optional_publish()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
