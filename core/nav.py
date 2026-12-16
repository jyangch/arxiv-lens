"""Shared Day/Week/Month/Year navigation aggregation for server and static site."""

from contextlib import closing, suppress
import datetime
import os
import sqlite3
import warnings

from core import config, corpus, rollups
from core.io_utils import (
    build_report_path,
    list_report_dates,
    parse_iso_date,
    resolve_db_path,
    safe_inline_json,
)

_TOOL_TITLES = {
    'search': 'Search Corpus',
    'similar': 'Similar Papers',
    'recommend': 'Recommended Papers',
    'starred': 'Starred Papers',
    'unlock': 'Owner Access',
}


def load_db_date_counts(db_path: str | None = None) -> dict[str, dict[str, int]]:
    """Query per-day total and digested paper counts from the SQLite corpus.

    Args:
        db_path: Optional SQLite corpus path override.

    Returns:
        Mapping ``{date_str: {'total': int, 'digested': int}}``.
    """
    resolved_db = db_path or corpus.get_default_db_path()
    counts: dict[str, dict[str, int]] = {}
    if not os.path.isfile(resolved_db):
        return counts
    try:
        with closing(corpus.connect(resolved_db)) as conn:
            rows = conn.execute(
                'SELECT report_date, COUNT(*) AS total, SUM(has_report) AS digested '
                'FROM papers WHERE report_date != "" GROUP BY report_date'
            ).fetchall()
            for row in rows:
                date_str = str(row['report_date'] or '')
                if parse_iso_date(date_str):
                    counts[date_str] = {
                        'total': int(row['total'] or 0),
                        'digested': int(row['digested'] or 0),
                    }
    except (sqlite3.Error, OSError) as exc:
        warnings.warn(
            f'Failed to load per-day corpus counts from {resolved_db}: {exc}',
            UserWarning,
            stacklevel=2,
        )
    return counts


def _extract_day_count(info: dict[str, int]) -> tuple[int, int]:
    """Return ``(digested, total)`` preserving explicit ``digested == 0``."""
    total = int(info.get('total') or 0)
    if 'digested' in info and info['digested'] is not None:
        digested = int(info['digested'])
    else:
        digested = total
    return digested, max(total, digested)


def _aggregate_period_totals(
    all_dates: list[str],
    db_counts: dict[str, dict[str, int]],
    file_set: set[str],
) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict], dict[str, dict]]:
    """Aggregate per-day, week, month, and year counts from valid ISO dates."""
    days_map: dict[str, dict] = {}
    weeks_map: dict[str, dict] = {}
    months_map: dict[str, dict] = {}
    years_map: dict[str, dict] = {}

    for date_str in all_dates:
        if not parse_iso_date(date_str):
            continue
        info = db_counts.get(date_str, {})
        digested, total = _extract_day_count(info)
        has_file = date_str in file_set
        week_key = ''
        with suppress(ValueError):
            week_key = rollups.date_to_iso_week(date_str)
        month_key = date_str[:7]
        year_key = date_str[:4]

        if has_file:
            days_map[date_str] = {
                'count': digested,
                'total': total,
                'has_file': True,
                'week': week_key,
                'month': month_key,
            }
        if week_key:
            week_bucket = weeks_map.setdefault(
                week_key,
                {'count': 0, 'days': 0, 'span': rollups.format_period_label('week', week_key)},
            )
            week_bucket['count'] += total
            if has_file:
                week_bucket['days'] += 1
        month_bucket = months_map.setdefault(
            month_key,
            {'count': 0, 'days': 0, 'label': rollups.format_period_label('month', month_key)},
        )
        month_bucket['count'] += total
        if has_file:
            month_bucket['days'] += 1
        year_bucket = years_map.setdefault(year_key, {'count': 0, 'days': 0})
        year_bucket['count'] += total
        if has_file:
            year_bucket['days'] += 1

    return days_map, weeks_map, months_map, years_map


def build_nav_context(
    selected_date: datetime.date | None,
    active_nav: str,
    rollup_kind: str = '',
    rollup_key: str = '',
    *,
    reports_dir: str | None = None,
    db_path: str | None = None,
) -> tuple[dict, str]:
    """Build navigation context and safe inline JSON for the web UI shell.

    Args:
        selected_date: Currently selected daily report date, if any.
        active_nav: Active navigation section (``'report'``, ``'summary'``, etc.).
        rollup_kind: Rollup granularity when ``active_nav == 'summary'``.
        rollup_key: Period key when ``active_nav == 'summary'``.
        reports_dir: Directory containing generated daily digest HTML files.
        db_path: Optional SQLite corpus path override.

    Returns:
        Tuple of ``(nav_context_dict, nav_json_string)``.
    """
    target_reports = config.REPORTS_DIR if reports_dir is None else reports_dir
    file_dates = list_report_dates(target_reports)
    file_set = set(file_dates)
    resolved_db = resolve_db_path(target_reports, db_path)
    db_counts = load_db_date_counts(resolved_db)

    all_dates = sorted(file_set | set(db_counts), reverse=True)
    days_map, weeks_map, months_map, years_map = _aggregate_period_totals(
        all_dates, db_counts, file_set
    )

    day_order = sorted(days_map.keys(), reverse=True)
    week_order = sorted(weeks_map.keys(), reverse=True)
    month_order = sorted(months_map.keys(), reverse=True)
    year_order = sorted(years_map.keys(), reverse=True)

    latest_day = day_order[0] if day_order else ''
    latest_week = week_order[0] if week_order else ''
    latest_month = month_order[0] if month_order else ''
    latest_year = year_order[0] if year_order else ''

    if active_nav == 'summary' and rollup_kind in ('week', 'month', 'year'):
        nav_mode = rollup_kind
    elif active_nav == 'report':
        nav_mode = 'day'
    else:
        nav_mode = 'tool'

    current_key = ''
    current_label = ''
    current_label_sub = ''
    current_count = 0
    prev_href = ''
    next_href = ''
    latest_href = ''
    standalone_href = ''

    if nav_mode == 'day':
        current_key = selected_date.isoformat() if selected_date else latest_day
        if current_key:
            current_label = current_key
            with suppress(ValueError):
                current_dt = datetime.date.fromisoformat(current_key)
                current_label_sub = f'{current_dt:%a}'
            day_info = days_map.get(current_key)
            if day_info:
                current_count = int(day_info.get('count', 0))
            if current_key in day_order:
                idx = day_order.index(current_key)
                if idx + 1 < len(day_order):
                    prev_href = f'/r/{day_order[idx + 1]}'
                if idx > 0:
                    next_href = f'/r/{day_order[idx - 1]}'
            if latest_day and current_key != latest_day:
                latest_href = f'/r/{latest_day}'
            if os.path.exists(build_report_path(current_key, target_reports)):
                standalone_href = f'/r/{current_key}/raw'
        else:
            current_label = 'No reports yet'
    elif nav_mode in ('week', 'month', 'year'):
        order_map = {'week': week_order, 'month': month_order, 'year': year_order}
        latest_map = {'week': latest_week, 'month': latest_month, 'year': latest_year}
        counts_map = {'week': weeks_map, 'month': months_map, 'year': years_map}
        order = order_map[nav_mode]
        current_key = rollup_key or latest_map[nav_mode]
        current_label = rollups.format_period_label(nav_mode, current_key) or nav_mode.title()
        current_count = int(counts_map[nav_mode].get(current_key, {}).get('count') or 0)
        if current_key in order:
            idx = order.index(current_key)
            if idx + 1 < len(order):
                prev_href = f'/summary/{nav_mode}/{order[idx + 1]}'
            if idx > 0:
                next_href = f'/summary/{nav_mode}/{order[idx - 1]}'
        if latest_map[nav_mode] and current_key != latest_map[nav_mode]:
            latest_href = f'/summary/{nav_mode}/{latest_map[nav_mode]}'
        if current_key:
            standalone_href = f'/summary/{nav_mode}/{current_key}/raw'
    else:
        current_label = _TOOL_TITLES.get(active_nav, 'Archive')
        if active_nav == 'starred':
            standalone_href = '/starred/raw'

    nav = {
        'mode': nav_mode,
        'active_nav': active_nav,
        'current_key': current_key,
        'current_label': current_label,
        'current_label_sub': current_label_sub,
        'current_count': current_count,
        'prev_href': prev_href,
        'next_href': next_href,
        'latest_href': latest_href,
        'standalone_href': standalone_href,
        'latest_day': latest_day,
        'latest_week': latest_week,
        'latest_month': latest_month,
        'latest_year': latest_year,
        'days': days_map,
        'weeks': weeks_map,
        'months': months_map,
        'years': years_map,
        'day_order': day_order,
        'week_order': week_order,
        'month_order': month_order,
        'year_order': year_order,
    }
    nav_json = safe_inline_json(
        {
            'mode': nav_mode,
            'currentKey': current_key,
            'latestDay': latest_day,
            'latestWeek': latest_week,
            'latestMonth': latest_month,
            'latestYear': latest_year,
            'days': days_map,
            'weeks': weeks_map,
            'months': months_map,
            'years': years_map,
            'dayOrder': day_order,
            'weekOrder': week_order,
            'monthOrder': month_order,
            'yearOrder': year_order,
        }
    )
    return nav, nav_json


def build_static_nav_meta(
    dates: list[str],
    periods: dict[str, list[str]],
    db_path: str | None = None,
) -> dict:
    """Build per-day and per-period counts/labels for static SPA calendar navigation.

    Args:
        dates: Exported daily report dates in descending ISO order.
        periods: Mapping with ``weeks``, ``months``, and ``years`` key lists.
        db_path: Optional SQLite corpus path override.

    Returns:
        Dictionary with ``days``, ``weeks``, ``months``, and ``years`` metadata maps.
    """
    db_counts = load_db_date_counts(db_path)
    all_dates = sorted(set(dates) | set(db_counts), reverse=True)
    days_map, weeks_map, months_map, years_map = _aggregate_period_totals(
        all_dates, db_counts, set(dates)
    )

    day_meta: dict[str, dict] = {}
    for date_str in dates:
        day_entry = days_map.get(date_str, {})
        digested = int(day_entry.get('count', 0))
        sub = ''
        week_key = ''
        with suppress(ValueError):
            sub = f'{datetime.date.fromisoformat(date_str):%a}'
            week_key = rollups.date_to_iso_week(date_str)
        day_meta[date_str] = {'sub': sub, 'count': digested, 'week': week_key}

    week_meta = {
        week_key: {
            'label': rollups.format_period_label('week', week_key) or week_key,
            'count': int(weeks_map.get(week_key, {}).get('count', 0)),
        }
        for week_key in periods.get('weeks', [])
    }
    month_meta = {
        month_key: {
            'label': rollups.format_period_label('month', month_key) or month_key,
            'count': int(months_map.get(month_key, {}).get('count', 0)),
        }
        for month_key in periods.get('months', [])
    }
    year_meta = {
        year_key: {'label': year_key, 'count': int(years_map.get(year_key, {}).get('count', 0))}
        for year_key in periods.get('years', [])
    }

    return {
        'days': day_meta,
        'weeks': week_meta,
        'months': month_meta,
        'years': year_meta,
    }
