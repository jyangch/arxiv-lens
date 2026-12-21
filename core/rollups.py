"""Week, month, and year corpus aggregation and statistics rollups."""

from collections import Counter
from contextlib import closing, suppress
import datetime
import re
from urllib.parse import quote_plus

from core import config, topics
from core.citations import get_citation_map
from core.corpus import connect, ensure_bootstrapped, row_to_card
from core.io_utils import parse_iso_date, parse_json_list, safe_inline_json

_WEEK_KEY_RE = re.compile(r'^(\d{4})-W(\d{2})$')
_MONTH_KEY_RE = re.compile(r'^(\d{4})-(\d{2})$')
_YEAR_KEY_RE = re.compile(r'^(\d{4})$')


def date_to_iso_week(date_str: str) -> str:
    """Convert ``YYYY-MM-DD`` into ISO week identifier ``YYYY-Www``.

    Args:
        date_str: ISO calendar date string.

    Returns:
        ISO week identifier such as ``'2026-W46'``.
    """
    day = datetime.date.fromisoformat(date_str)
    iso_year, iso_week, _ = day.isocalendar()
    return f'{iso_year}-W{iso_week:02d}'


def iso_week_to_date_span(week_key: str) -> tuple[datetime.date, datetime.date]:
    """Return ``(monday, sunday)`` dates for an ISO week key ``YYYY-Www``.

    Args:
        week_key: ISO week identifier formatted as ``YYYY-Www``.

    Returns:
        Tuple of ``(monday_date, sunday_date)``.

    Raises:
        ValueError: If ``week_key`` is not a valid ISO week identifier.
    """
    match = _WEEK_KEY_RE.fullmatch((week_key or '').strip())
    if not match:
        raise ValueError(f'invalid ISO week key {week_key!r}; expected YYYY-Www')
    monday = datetime.date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)
    return monday, monday + datetime.timedelta(days=6)


def validate_period_key(kind: str, key: str) -> str:
    """Validate and normalize a rollup period key for ``kind``.

    Args:
        kind: One of ``'week'``, ``'month'``, or ``'year'``.
        key: Candidate period key string.

    Returns:
        Normalized period key string.

    Raises:
        ValueError: If ``kind`` or ``key`` is malformed or out of calendar range.
    """
    cleaned = (key or '').strip()
    if kind == 'week':
        iso_week_to_date_span(cleaned)
        return cleaned
    if kind == 'month':
        match = _MONTH_KEY_RE.fullmatch(cleaned)
        if not match:
            raise ValueError(f'invalid month key {key!r}; expected YYYY-MM')
        month_num = int(match.group(2))
        if not (1 <= month_num <= 12):
            raise ValueError(f'invalid month number in {key!r}')
        return cleaned
    if kind == 'year':
        if not _YEAR_KEY_RE.fullmatch(cleaned):
            raise ValueError(f'invalid year key {key!r}; expected YYYY')
        return cleaned
    raise ValueError(f'Unsupported rollup kind: {kind!r}')


def format_period_label(kind: str, key: str) -> str:
    """Return a concise human-readable label for a week, month, or year key.

    Args:
        kind: One of ``'week'``, ``'month'``, or ``'year'``.
        key: Period identifier string.

    Returns:
        Formatted display label (falling back to ``key`` on parse failure).
    """
    if not key:
        return ''
    if kind == 'week':
        try:
            mon, sun = iso_week_to_date_span(key)
            if mon.year != sun.year:
                return f'{mon:%b} {mon.day}, {mon:%Y} \u2013 {sun:%b} {sun.day}, {sun:%Y}'
            return f'{mon:%b} {mon.day} \u2013 {sun:%b} {sun.day}, {sun:%Y}'
        except ValueError:
            return key
    if kind == 'month':
        try:
            year_str, month_str = key.split('-')
            first_day = datetime.date(int(year_str), int(month_str), 1)
            return f'{first_day:%B %Y}'
        except ValueError:
            return key
    return key


def list_periods(db_path: str | None = None) -> dict:
    """List distinct ISO weeks, months, and years present in the paper corpus.

    Args:
        db_path: Optional SQLite corpus path override.

    Returns:
        Dict with sorted ``dates``, ``weeks``, ``months``, ``years``, and ``latest_*`` keys.
    """
    ensure_bootstrapped(db_path=db_path)
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            'SELECT DISTINCT report_date FROM papers '
            'WHERE report_date != "" ORDER BY report_date DESC'
        ).fetchall()
    dates = [row['report_date'] for row in rows if parse_iso_date(str(row['report_date'] or ''))]
    weeks_set: set[str] = set()
    months_set: set[str] = set()
    years_set: set[str] = set()
    for date_str in dates:
        with suppress(ValueError):
            weeks_set.add(date_to_iso_week(date_str))
        months_set.add(date_str[:7])
        years_set.add(date_str[:4])

    weeks = sorted(weeks_set, reverse=True)
    months = sorted(months_set, reverse=True)
    years = sorted(years_set, reverse=True)
    return {
        'dates': dates,
        'weeks': weeks,
        'months': months,
        'years': years,
        'latest_date': dates[0] if dates else '',
        'latest_week': weeks[0] if weeks else '',
        'latest_month': months[0] if months else '',
        'latest_year': years[0] if years else '',
    }


def _fetch_period_rows(kind: str, key: str, db_path: str | None) -> list[dict]:
    if not key:
        return []
    validated_key = validate_period_key(kind, key)
    with closing(connect(db_path)) as conn:
        if kind == 'week':
            mon, sun = iso_week_to_date_span(validated_key)
            rows = conn.execute(
                'SELECT * FROM papers WHERE report_date >= ? AND report_date <= ? '
                'ORDER BY report_date DESC, has_report DESC, number ASC, pid DESC',
                (mon.isoformat(), sun.isoformat()),
            ).fetchall()
        elif kind == 'month':
            rows = conn.execute(
                'SELECT * FROM papers WHERE report_date >= ? AND report_date <= ? '
                'ORDER BY report_date DESC, has_report DESC, number ASC, pid DESC',
                (f'{validated_key}-01', f'{validated_key}-31'),
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM papers WHERE report_date >= ? AND report_date <= ? '
                'ORDER BY report_date DESC, has_report DESC, number ASC, pid DESC',
                (f'{validated_key}-01-01', f'{validated_key}-12-31'),
            ).fetchall()
    return [dict(row) for row in rows]


def build_rollup(
    kind: str = 'month',
    key: str = '',
    db_path: str | None = None,
) -> dict:
    """Compute KPIs, topic breakdown, timeline, objects, citations, and highlights.

    Args:
        kind: One of ``'week'``, ``'month'``, or ``'year'``.
        key: Period identifier (e.g. ``'2026-W46'``, ``'2026-11'``, ``'2026'``);
            defaults to the latest available period for ``kind``.
        db_path: Optional SQLite corpus path override.

    Returns:
        Dictionary ready for HTML template or JSON serialization.
    """
    if kind not in ('week', 'month', 'year'):
        raise ValueError(f'Unsupported rollup kind: {kind!r}')

    periods = list_periods(db_path=db_path)
    keys_for_kind = periods[f'{kind}s']
    resolved_key = key.strip() if key else ''
    if resolved_key:
        resolved_key = validate_period_key(kind, resolved_key)
    else:
        resolved_key = periods[f'latest_{kind}']

    prev_key = ''
    next_key = ''
    if resolved_key in keys_for_kind:
        idx = keys_for_kind.index(resolved_key)
        if idx + 1 < len(keys_for_kind):
            prev_key = keys_for_kind[idx + 1]
        if idx > 0:
            next_key = keys_for_kind[idx - 1]

    rows = _fetch_period_rows(kind, resolved_key, db_path)
    citations_enabled = config.get_citation_mode() != 'off'
    objects_enabled = config.is_astro_objects_enabled()
    cite_map = (
        get_citation_map([row['pid'] for row in rows], db_path=db_path) if citations_enabled else {}
    )

    total_papers = len(rows)
    digest_papers = sum(1 for row in rows if row.get('has_report'))
    report_dates = {
        row['report_date'] for row in rows if row.get('has_report') and row.get('report_date')
    }
    if not report_dates:
        report_dates = {row['report_date'] for row in rows if row.get('report_date')}
    highlight_rows = [row for row in rows if row.get('is_highlight')]
    accepted_or_published = sum(
        1 for row in rows if (row.get('pub_status') or '') in ('accepted', 'published')
    )
    cited_rows = [
        (row, cite_map[row['pid']])
        for row in rows
        if row['pid'] in cite_map and int(cite_map[row['pid']].get('citation_count') or 0) > 0
    ]
    total_citations = sum(int(ci.get('citation_count') or 0) for _, ci in cited_rows)

    topic_counts: Counter[str] = Counter()
    method_counts: Counter[str] = Counter()
    object_counts: Counter[str] = Counter()
    matrix_counts: dict[str, Counter[str]] = {}
    by_day: dict[str, dict] = {}
    by_week: dict[str, dict] = {}
    by_month: dict[str, dict] = {}

    for row in rows:
        date_str = row.get('report_date') or ''
        col_key = ''
        if date_str:
            if kind == 'week':
                col_key = date_str
            elif kind == 'month':
                with suppress(ValueError):
                    col_key = date_to_iso_week(date_str)
            else:
                col_key = date_str[:7]

        for slug in parse_json_list(row.get('topic_slugs_json')):
            topic_counts[slug] += 1
            if col_key:
                matrix_counts.setdefault(slug, Counter())[col_key] += 1
        mtag = (row.get('method_tag') or '').strip()
        if mtag:
            method_counts[mtag] += 1
        if objects_enabled:
            for obj in parse_json_list(row.get('objects_json')):
                object_counts[obj] += 1

        if date_str:
            day_bucket = by_day.setdefault(date_str, {'total': 0, 'digested': 0, 'highlights': 0})
            day_bucket['total'] += 1
            if row.get('has_report'):
                day_bucket['digested'] += 1
            if row.get('is_highlight'):
                day_bucket['highlights'] += 1

            with suppress(ValueError):
                week_str = date_to_iso_week(date_str)
                week_bucket = by_week.setdefault(week_str, {'total': 0, 'digested': 0})
                week_bucket['total'] += 1
                if row.get('has_report'):
                    week_bucket['digested'] += 1

            month_str = date_str[:7]
            month_bucket = by_month.setdefault(
                month_str, {'total': 0, 'digested': 0, 'highlights': 0, 'days': set()}
            )
            month_bucket['total'] += 1
            if row.get('has_report'):
                month_bucket['digested'] += 1
                month_bucket['days'].add(date_str)
            if row.get('is_highlight'):
                month_bucket['highlights'] += 1

    max_topic = max(topic_counts.values(), default=0) or 1
    denom_digest = digest_papers or total_papers or 1
    topic_breakdown: list[dict] = []
    for spec in topics.get_topics():
        cnt = int(topic_counts.get(spec.slug, 0))
        if cnt <= 0:
            continue
        topic_breakdown.append(
            {
                'slug': spec.slug,
                'short': spec.short,
                'label': spec.label,
                'label_en': spec.label_en,
                'count': cnt,
                'pct_of_max': round(100.0 * cnt / max_topic, 1),
                'pct_of_digest': round(100.0 * cnt / denom_digest, 1),
                'search_href': f'/search?topic={spec.slug}',
            }
        )
    topic_breakdown.sort(key=lambda item: item['count'], reverse=True)

    method_total = sum(method_counts.values()) or 1
    method_order = list(topics.get_active_method_tags())
    for seen_method in sorted(method_counts):
        if seen_method not in method_order:
            method_order.append(seen_method)
    method_breakdown = [
        {
            'method': method_name,
            'count': int(method_counts[method_name]),
            'pct': round(100.0 * method_counts[method_name] / method_total, 1),
            'search_href': f'/search?method={quote_plus(method_name)}',
        }
        for method_name in method_order
        if method_counts.get(method_name, 0) > 0
    ]

    timeline: list[dict] = []
    if kind in ('week', 'month'):
        max_bar = max((bucket['total'] for bucket in by_day.values()), default=0) or 1
        for d_str in sorted(by_day):
            info = by_day[d_str]
            try:
                dt = datetime.date.fromisoformat(d_str)
                lbl = f'{dt:%m-%d %a}'
                lbl_main = f'{dt:%m-%d}'
                lbl_sub = f'{dt:%a}'
            except ValueError:
                lbl = d_str
                lbl_main = d_str
                lbl_sub = ''
            timeline.append(
                {
                    'date': d_str,
                    'label': lbl,
                    'label_main': lbl_main,
                    'label_sub': lbl_sub,
                    'total': info['total'],
                    'digested': info['digested'],
                    'highlights': info['highlights'],
                    'pct_of_max': max(8.0, round(100.0 * info['total'] / max_bar, 1)),
                    'href': f'/r/{d_str}'
                    if info['digested'] > 0
                    else f'/search?q={quote_plus(d_str)}',
                }
            )
    else:
        max_bar = max((bucket['total'] for bucket in by_month.values()), default=0) or 1
        for m_str in sorted(by_month):
            info = by_month[m_str]
            try:
                dt = datetime.date.fromisoformat(f'{m_str}-01')
                lbl_main = f'{dt:%b}'
            except ValueError:
                lbl_main = m_str
            timeline.append(
                {
                    'month': m_str,
                    'label': m_str,
                    'label_main': lbl_main,
                    'label_sub': '',
                    'total': info['total'],
                    'digested': info['digested'],
                    'highlights': info['highlights'],
                    'days': len(info['days']),
                    'pct_of_max': max(8.0, round(100.0 * info['total'] / max_bar, 1)),
                    'href': f'/summary/month/{m_str}',
                }
            )

    top_objects = [
        {'name': obj, 'count': cnt, 'href': f'/search?q={quote_plus(obj)}'}
        for obj, cnt in object_counts.most_common(18)
    ]

    cited_rows.sort(
        key=lambda pair: (
            int(pair[1].get('citation_count') or 0),
            int(pair[1].get('read_count') or 0),
            pair[0].get('report_date') or '',
        ),
        reverse=True,
    )
    top_cited = [row_to_card(row, cite_info=cite_info) for row, cite_info in cited_rows[:15]]

    highlight_rows.sort(
        key=lambda row: (row.get('report_date') or '', -int(row.get('number') or 0)),
        reverse=True,
    )
    highlights = [
        row_to_card(row, cite_info=cite_map.get(row['pid'])) for row in highlight_rows[:50]
    ]

    matrix_columns: list[dict] = []
    if kind == 'week':
        for d_str in sorted(by_day):
            info = by_day[d_str]
            try:
                dt = datetime.date.fromisoformat(d_str)
                col_lbl = f'{dt:%m-%d %a}'
            except ValueError:
                col_lbl = d_str
            matrix_columns.append(
                {
                    'key': d_str,
                    'label': col_lbl,
                    'href': f'/r/{d_str}'
                    if info['digested'] > 0
                    else f'/search?q={quote_plus(d_str)}',
                }
            )
    elif kind == 'month':
        for w_str in sorted(by_week):
            short_w = w_str.split('-')[1] if '-' in w_str else w_str
            matrix_columns.append(
                {
                    'key': w_str,
                    'label': short_w,
                    'href': f'/summary/week/{w_str}',
                }
            )
    else:
        for m_str in sorted(by_month):
            try:
                dt = datetime.date.fromisoformat(f'{m_str}-01')
                col_lbl = f'{dt:%b}'
            except ValueError:
                col_lbl = m_str
            matrix_columns.append(
                {
                    'key': m_str,
                    'label': col_lbl,
                    'href': f'/summary/month/{m_str}',
                }
            )

    max_cell = (
        max((cnt for counter in matrix_counts.values() for cnt in counter.values()), default=0) or 1
    )
    matrix_rows: list[dict] = []
    for topic_item in topic_breakdown:
        per_col = matrix_counts.get(topic_item['slug'], {})
        cells: list[dict] = []
        for col in matrix_columns:
            count = int(per_col.get(col['key'], 0))
            level = 0 if count == 0 else 1 + min(3, int(3 * count / max_cell))
            cells.append({'key': col['key'], 'count': count, 'level': level})
        matrix_rows.append(
            {
                'slug': topic_item['slug'],
                'short': topic_item['short'],
                'label': topic_item['label'],
                'label_en': topic_item['label_en'],
                'search_href': topic_item['search_href'],
                'total': topic_item['count'],
                'cells': cells,
            }
        )

    return {
        'kind': kind,
        'key': resolved_key,
        'label': format_period_label(kind, resolved_key),
        'available_keys': keys_for_kind,
        'prev_key': prev_key,
        'next_key': next_key,
        'periods': {
            'weeks': periods['weeks'],
            'months': periods['months'],
            'years': periods['years'],
        },
        'kpis': {
            'total_papers': total_papers,
            'digest_papers': digest_papers,
            'report_days': len(report_dates),
            'highlight_count': len(highlight_rows),
            'cited_papers': len(cited_rows),
            'total_citations': total_citations,
            'accepted_or_published': accepted_or_published,
        },
        'topic_breakdown': topic_breakdown,
        'topic_matrix': {
            'columns': matrix_columns,
            'rows': matrix_rows,
        },
        'method_breakdown': method_breakdown,
        'timeline': timeline,
        'top_objects': top_objects,
        'top_cited': top_cited,
        'highlights': highlights,
        'highlights_total': len(highlight_rows),
        'meta_json': safe_inline_json({'kind': kind, 'key': resolved_key}),
    }
