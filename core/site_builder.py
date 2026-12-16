"""Privacy-safe static site exporter sharing Jinja2 templates and static JS/CSS."""

from contextlib import closing, suppress
import datetime
import glob
from html import unescape as _html_unescape
import json
import os
from pathlib import Path
import re
from urllib.parse import quote, unquote_plus

from jinja2 import Environment, FileSystemLoader, select_autoescape

from core import config, rollups
from core.citations import get_citation_map
from core.corpus import connect, default_db_path, ensure_bootstrapped
from core.fragments import (
    extract_fragment_from_report_html,
    iter_paper_item_spans,
    load_fragment,
    parse_fragment,
)
from core.pub_status import normalize_status_label
from core.render import (
    STARRED_REPORT,
    _write_starred_html,
    render_report_html,
)
from core.sanity import _parse_json_list
from core.topics import TOPICS
from core.ui_tokens import FAVICON_SVG, asset_version, brand_icon_svg

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_STATIC_DIR = _PROJECT_ROOT / 'static'
_TEMPLATES_DIR = _PROJECT_ROOT / 'templates'
_SHARED_STATIC_ASSETS = (
    'style.css',
    'ui_shell.js',
    'corpus_cards.js',
    'static_spa.js',
)
_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(['html', 'xml']),
)
_JINJA_ENV.globals['brand_icon_svg'] = brand_icon_svg
_JINJA_ENV.globals['asset_version'] = asset_version

_REPORT_FILE_RE = re.compile(r'arXiv_astro_ph_HE_daily_report_(\d{4}-\d{2}-\d{2})\.html$')
_HEAD_TAG_RE = re.compile(r'<head[^>]*>', re.IGNORECASE)
_STATIC_OBJ_LINK_RE = re.compile(
    r'(<a\b[^>]*\bclass="[^"]*\bobj-tag\b[^"]*"[^>]*\bhref=")/search\?q=([^"]+)(")',
    re.IGNORECASE,
)
_STATIC_FLAGS_SCRIPT = (
    '<script>window.__ARXIV_CAN_WRITE__ = false; window.__ARXIV_STATIC_SITE__ = true;</script>'
)


def _write_atomic(path: str, text: str, encoding: str = 'utf-8') -> None:
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    tmp_path = f'{path}.tmp'
    with open(tmp_path, 'w', encoding=encoding) as f:
        f.write(text)
    os.replace(tmp_path, path)


def _safe_inline_json(payload: dict) -> str:
    """Serialize ``payload`` to JSON safe for embedding inside an HTML ``<script>`` tag."""
    return (
        json.dumps(payload, ensure_ascii=False)
        .replace('&', '\\u0026')
        .replace('<', '\\u003c')
        .replace('>', '\\u003e')
    )


def _inject_static_flags(html_text: str) -> str:
    patched, count = _HEAD_TAG_RE.subn(
        lambda m: m.group(0) + _STATIC_FLAGS_SCRIPT, html_text, count=1
    )
    if count == 0:
        return _STATIC_FLAGS_SCRIPT + html_text
    return patched


def _rewrite_static_obj_links(html_text: str) -> str:
    """Rewrite root-relative ``/search?q=...`` object-tag hrefs for subpath static hosts."""

    def _replace(match: re.Match[str]) -> str:
        raw_query = unquote_plus(_html_unescape(match.group(2)))
        encoded = quote(raw_query, safe='')
        return f'{match.group(1)}index.html#search/{encoded}{match.group(3)}'

    return _STATIC_OBJ_LINK_RE.sub(_replace, html_text)


def _resolve_db_path(reports_dir: str, db_path: str | None) -> str | None:
    if db_path:
        return db_path
    if os.path.normpath(reports_dir) != 'reports':
        return os.path.join(reports_dir, '.data', 'papers.db')
    return default_db_path()


def _export_shared_assets(out_dir: str) -> None:
    """Copy shared CSS and JS modules from ``static/`` into the static bundle root."""
    for asset_name in _SHARED_STATIC_ASSETS:
        src = _STATIC_DIR / asset_name
        _write_atomic(
            os.path.join(out_dir, asset_name),
            src.read_text(encoding='utf-8'),
            encoding='utf-8',
        )


def _export_daily_reports(
    reports_dir: str,
    out_dir: str,
    resolved_db: str | None,
) -> list[str]:
    dates_set: set[str] = set()
    frag_dir = os.path.join(reports_dir, 'fragments')
    if os.path.isdir(frag_dir):
        for p in glob.glob(os.path.join(frag_dir, '*.html')):
            base = os.path.basename(p)
            if base.endswith('.meta.json'):
                continue
            stem = os.path.splitext(base)[0]
            if re.match(r'^\d{4}-\d{2}-\d{2}$', stem):
                dates_set.add(stem)

    for p in glob.glob(os.path.join(reports_dir, 'arXiv_astro_ph_HE_daily_report_*.html')):
        m = _REPORT_FILE_RE.search(os.path.basename(p))
        if m:
            dates_set.add(m.group(1))

    exported_files: set[str] = set()
    exported_dates: list[str] = []
    for date_str in sorted(dates_set, reverse=True):
        loaded = load_fragment(date_str, reports_dir=reports_dir)
        if loaded is not None:
            frag_html, provider = loaded
        else:
            src_report = os.path.join(
                reports_dir, f'arXiv_astro_ph_HE_daily_report_{date_str}.html'
            )
            if not os.path.exists(src_report):
                continue
            with open(src_report, encoding='utf-8-sig') as f:
                raw_report = f.read()
            frag_html, provider = extract_fragment_from_report_html(raw_report)

        parsed = parse_fragment(frag_html)
        n_papers = len(iter_paper_item_spans(frag_html)) or len(parsed.get('items', {}))
        full_html = render_report_html(
            date_str=date_str,
            paper_count=n_papers,
            provider=provider,
            body_content=frag_html,
            db_path=resolved_db,
        )
        full_html = _inject_static_flags(full_html)
        full_html = _rewrite_static_obj_links(full_html)
        fname = f'arXiv_astro_ph_HE_daily_report_{date_str}.html'
        _write_atomic(os.path.join(out_dir, fname), full_html, encoding='utf-8-sig')
        exported_files.add(fname)
        exported_dates.append(date_str)

    for stale in glob.glob(os.path.join(out_dir, 'arXiv_astro_ph_HE_daily_report_*.html')):
        if os.path.basename(stale) not in exported_files:
            os.remove(stale)

    return exported_dates


def _export_starred_page(out_dir: str) -> None:
    starred_path = _write_starred_html('local', reports_dir=out_dir)

    with open(starred_path, encoding='utf-8-sig') as f:
        raw_html = f.read()
    _write_atomic(starred_path, _inject_static_flags(raw_html), encoding='utf-8-sig')


def _prepare_static_card(card: dict) -> dict:
    """Return a copy of a paper card with relative static-site hash hrefs."""
    out = dict(card)
    pid = str(out.get('pid') or '')
    rep_date = str(out.get('report_date') or '')
    rep_num = int(out.get('number') or 0)
    has_report = bool(out.get('has_report', bool(out.get('report_href'))))
    out['status_label'] = normalize_status_label(str(out.get('status_label') or ''))
    if has_report and rep_date and rep_num:
        day_suffix = f'{quote(rep_date, safe="")}/p{rep_num}'
        out['report_href'] = f'../index.html#day/{day_suffix}'
        out['snapshot_report_href'] = f'index.html#day/{day_suffix}'
    else:
        out['report_href'] = ''
        out['snapshot_report_href'] = ''
    out['similar_href'] = f'../index.html#similar/{quote(pid, safe="")}'
    out['topic_chips'] = [
        {**tc, 'search_href': f'../index.html#search/?topic={quote(tc["slug"], safe="")}'}
        for tc in (out.get('topic_chips') or [])
    ]
    out['object_links'] = [
        {'name': obj, 'href': f'../index.html#search/{quote(str(obj), safe="")}'}
        for obj in (out.get('objects') or [])
    ]
    return out


def _prepare_static_rollup_data(
    data: dict,
    *,
    exported_dates: set[str] | None = None,
) -> dict:
    """Return a copy of rollup aggregation data with relative static-site hrefs."""
    out = dict(data)
    kind_val = str(out.get('kind') or 'month')

    def _day_or_search_href(day_key: str, *, has_digest: bool) -> str:
        safe_key = quote(str(day_key), safe='')
        if has_digest and (exported_dates is None or day_key in exported_dates):
            return f'../index.html#day/{safe_key}'
        return f'../index.html#search/{safe_key}'

    def _matrix_col_href(col: dict) -> str:
        col_key = str(col['key'])
        safe_key = quote(col_key, safe='')
        if kind_val == 'week':
            has_digest = str(col.get('href') or '').startswith('/r/')
            return _day_or_search_href(col_key, has_digest=has_digest)
        if kind_val == 'month':
            return f'../index.html#rollup/week/{safe_key}'
        return f'../index.html#rollup/month/{safe_key}'

    matrix = out.get('topic_matrix')
    if matrix:
        out['topic_matrix'] = {
            **matrix,
            'columns': [
                {**col, 'href': _matrix_col_href(col)} for col in (matrix.get('columns') or [])
            ],
            'rows': [
                {
                    **row,
                    'search_href': f'../index.html#search/?topic={quote(row["slug"], safe="")}',
                }
                for row in (matrix.get('rows') or [])
            ],
        }

    out['topic_breakdown'] = [
        {**t, 'search_href': f'../index.html#search/?topic={quote(t["slug"], safe="")}'}
        for t in (out.get('topic_breakdown') or [])
    ]
    out['timeline'] = [
        {
            **slot,
            'href': (
                _day_or_search_href(
                    str(slot['date']),
                    has_digest=int(slot.get('digested') or 0) > 0,
                )
                if kind_val in ('week', 'month')
                else f'../index.html#rollup/month/{quote(str(slot["month"]), safe="")}'
            ),
        }
        for slot in (out.get('timeline') or [])
    ]
    out['method_breakdown'] = [
        {
            **m,
            'search_href': f'../index.html#search/?method={quote(m["method"], safe="")}',
        }
        for m in (out.get('method_breakdown') or [])
    ]
    out['top_objects'] = [
        {**obj, 'href': f'../index.html#search/{quote(str(obj["name"]), safe="")}'}
        for obj in (out.get('top_objects') or [])
    ]
    out['highlights'] = [_prepare_static_card(p) for p in (out.get('highlights') or [])]
    out['top_cited'] = [_prepare_static_card(p) for p in (out.get('top_cited') or [])]
    return out


def _export_rollups(
    out_dir: str,
    db_path: str | None,
    title: str,
    *,
    exported_dates: set[str] | None = None,
) -> dict[str, list[str]]:
    periods = rollups.list_periods(db_path=db_path)
    rollups_dir = os.path.join(out_dir, 'rollups')
    os.makedirs(rollups_dir, exist_ok=True)
    tmpl = _JINJA_ENV.get_template('standalone_rollup.html')

    wanted: set[str] = set()
    for kind in ('week', 'month', 'year'):
        for key in periods[f'{kind}s']:
            data = _prepare_static_rollup_data(
                rollups.build_rollup(kind=kind, key=key, db_path=db_path),
                exported_dates=exported_dates,
            )
            page_title = (
                f'{data["label"]} · {kind.title()} Rollup'
                if data.get('label')
                else f'{kind.title()} Rollup'
            )
            rendered = tmpl.render(
                static_mode=True,
                standalone_rollup=True,
                asset_prefix='../',
                link_target='_top',
                cited_browse_href='../index.html#search/?sort=citations',
                site_title=title,
                page_title=page_title,
                rollup=data,
            )
            fname = f'{kind}-{key}.html'
            _write_atomic(os.path.join(rollups_dir, fname), rendered, encoding='utf-8')
            wanted.add(fname)

    for stale in glob.glob(os.path.join(rollups_dir, '*.html')):
        if os.path.basename(stale) not in wanted:
            os.remove(stale)

    return {
        'weeks': periods['weeks'],
        'months': periods['months'],
        'years': periods['years'],
    }


def _export_search_index(out_dir: str, db_path: str | None) -> int:
    ensure_bootstrapped(db_path=db_path)
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            'SELECT pid, arxiv_id, title, title_zh, authors, summary, method_tag, '
            'pub_status, status_label, question_zh, question_en, method_zh, method_en, '
            'result_zh, result_en, caveat_zh, caveat_en, topic_slugs_json, '
            'objects_json, is_highlight, url, report_date, number '
            'FROM papers ORDER BY report_date DESC, has_report DESC, number ASC, pid DESC'
        ).fetchall()
    cite_map = get_citation_map([r['pid'] for r in rows], db_path=db_path)

    entries: list[dict] = []
    for r in rows:
        pid = r['pid']
        disp_id = r['arxiv_id'] or pid
        slugs = _parse_json_list(r['topic_slugs_json'])
        objs = _parse_json_list(r['objects_json'])
        q_zh = (r['question_zh'] or '').strip()
        q_en = (r['question_en'] or '').strip()
        m_zh = (r['method_zh'] or '').strip()
        m_en = (r['method_en'] or '').strip()
        r_zh = (r['result_zh'] or '').strip()
        r_en = (r['result_en'] or '').strip()
        c_zh = (r['caveat_zh'] or '').strip()
        c_en = (r['caveat_en'] or '').strip()
        has_en_digest = bool(q_en or m_en or r_en or c_en)
        s_raw = str(r['summary'] or '').strip()
        sum_fallback = s_raw if not has_en_digest else ''
        cinfo = cite_map.get(pid)
        entries.append(
            {
                'pid': pid,
                'arxiv_id': disp_id,
                'date': r['report_date'] or '',
                'number': int(r['number'] or 0),
                'title': r['title'] or '',
                'title_zh': r['title_zh'] or '',
                'authors': r['authors'] or '',
                'method': r['method_tag'] or '',
                'status': r['pub_status'] or 'submitted',
                'status_label': normalize_status_label(r['status_label'] or ''),
                'topics': slugs,
                'objects': objs,
                'q': q_zh,
                'qe': q_en,
                'm': m_zh,
                'me': m_en,
                'r': r_zh,
                're': r_en,
                'c': c_zh,
                'ce': c_en,
                'sum': sum_fallback,
                'is_highlight': bool(r['is_highlight']),
                'citation_count': cinfo['citation_count'] if cinfo else 0,
                'scix_url': cinfo['scix_url']
                if cinfo
                else f'https://scixplorer.org/abs/arXiv:{pid}/abstract',
                'url': r['url'] or f'https://arxiv.org/abs/{disp_id}',
            }
        )

    _write_atomic(
        os.path.join(out_dir, 'search_index.json'),
        json.dumps(entries, ensure_ascii=False, separators=(',', ':')),
        encoding='utf-8',
    )
    return len(entries)


def _build_static_nav_meta(
    dates: list[str],
    periods: dict[str, list[str]],
    db_path: str | None,
) -> dict:
    """Build per-day weekday labels and period counts matching ``server._build_nav_context``."""
    day_counts: dict[str, int] = {}
    with suppress(Exception), closing(connect(db_path)) as conn:
        for r in conn.execute(
            'SELECT report_date, COUNT(*) AS total, SUM(has_report) AS digested '
            'FROM papers WHERE report_date != "" GROUP BY report_date'
        ).fetchall():
            d_str = str(r['report_date'] or '')
            if d_str:
                day_counts[d_str] = int(r['total'] or r['digested'] or 0)

    day_meta: dict[str, dict] = {}
    week_counts: dict[str, int] = {}
    month_counts: dict[str, int] = {}
    year_counts: dict[str, int] = {}

    for d_str in dates:
        sub = ''
        wk_key = ''
        with suppress(ValueError):
            sub = f'{datetime.date.fromisoformat(d_str):%a}'
            wk_key = rollups.iso_week_key(d_str)
        cnt = day_counts.get(d_str, 0)
        day_meta[d_str] = {'sub': sub, 'count': cnt, 'week': wk_key}

    for d_str, cnt in day_counts.items():
        with suppress(ValueError):
            wk = rollups.iso_week_key(d_str)
            week_counts[wk] = week_counts.get(wk, 0) + cnt
        if len(d_str) >= 7:
            mk = d_str[:7]
            month_counts[mk] = month_counts.get(mk, 0) + cnt
        if len(d_str) >= 4:
            yk = d_str[:4]
            year_counts[yk] = year_counts.get(yk, 0) + cnt

    week_meta = {
        wk: {
            'label': rollups.format_period_label('week', wk) or wk,
            'count': week_counts.get(wk, 0),
        }
        for wk in periods.get('weeks', [])
    }
    month_meta = {
        mk: {
            'label': rollups.format_period_label('month', mk) or mk,
            'count': month_counts.get(mk, 0),
        }
        for mk in periods.get('months', [])
    }
    year_meta = {
        yk: {'label': yk, 'count': year_counts.get(yk, 0)} for yk in periods.get('years', [])
    }

    return {
        'days': day_meta,
        'weeks': week_meta,
        'months': month_meta,
        'years': year_meta,
    }


def _render_static_index_html(
    *,
    site_title: str,
    dates: list[str],
    periods: dict[str, list[str]],
    paper_count: int,
    nav_meta: dict,
    repo_url: str = '',
) -> str:
    """Render static ``index.html`` from shared ``templates/base.html``."""
    latest_day = dates[0] if dates else ''
    latest_week = (periods.get('weeks') or [''])[0]
    latest_month = (periods.get('months') or [''])[0]
    latest_year = (periods.get('years') or [''])[0]
    latest_sub = (nav_meta.get('days', {}).get(latest_day) or {}).get('sub', '')

    nav_ctx = {
        'mode': 'day' if latest_day else 'search',
        'latest_day': latest_day,
        'latest_week': latest_week,
        'latest_month': latest_month,
        'latest_year': latest_year,
        'current_label': latest_day or 'Archive',
        'current_label_sub': latest_sub,
        'standalone_href': f'arXiv_astro_ph_HE_daily_report_{latest_day}.html'
        if latest_day
        else '',
    }
    nav_payload = {
        'mode': nav_ctx['mode'],
        'currentKey': latest_day,
        'latestDay': latest_day,
        'dayOrder': dates,
        'weekOrder': periods.get('weeks', []),
        'monthOrder': periods.get('months', []),
        'yearOrder': periods.get('years', []),
        'days': {
            d: {'count': info['count'], 'week': info['week']}
            for d, info in nav_meta.get('days', {}).items()
        },
        'weeks': nav_meta.get('weeks', {}),
        'months': nav_meta.get('months', {}),
        'years': nav_meta.get('years', {}),
    }
    topic_meta = [{'slug': t.slug, 'short': t.short, 'label': t.label_en} for t in TOPICS]
    site_boot_payload = {
        'dates': dates,
        'periods': periods,
        'navMeta': nav_meta,
        'topics': topic_meta,
        'starred': STARRED_REPORT,
        'paperCount': paper_count,
    }

    return _JINJA_ENV.get_template('base.html').render(
        static_mode=True,
        asset_prefix='',
        site_title=site_title,
        repo_url=repo_url,
        nav=nav_ctx,
        nav_json=_safe_inline_json(nav_payload),
        site_boot_json=_safe_inline_json(site_boot_payload),
        topics=topic_meta,
    )


def build_static_site(
    *,
    out_dir: str | None = None,
    reports_dir: str = './reports',
    db_path: str | None = None,
    site_title: str | None = None,
    repo_url: str | None = None,
) -> dict:
    """Export a privacy-safe static HTML + search bundle outside ``reports_dir``.

    Args:
        out_dir: Destination directory for the static site bundle. Defaults
            to ``SITE_OUTPUT_DIR``. Must differ from ``reports_dir``.
        reports_dir: Source directory containing reports and fragments.
        db_path: Optional SQLite corpus path override.
        site_title: Title displayed in exported pages.
        repo_url: Optional GitHub repository URL rendered as a topbar icon link.
            Defaults to ``SITE_REPO_URL``; pass ``""`` to omit the link.

    Returns:
        Summary dictionary with keys ``out_dir``, ``days``, ``weeks``,
        ``months``, ``years``, and ``indexed_papers``.

    Raises:
        ValueError: If ``out_dir`` resolves to ``reports_dir``.
    """
    target_out = out_dir or config.SITE_OUTPUT_DIR
    if os.path.abspath(target_out) == os.path.abspath(reports_dir):
        raise ValueError('SITE_OUTPUT_DIR must not equal reports_dir')

    resolved_db = _resolve_db_path(reports_dir, db_path)
    ensure_bootstrapped(db_path=resolved_db, reports_dir=reports_dir)
    resolved_title = site_title or config.SITE_TITLE
    resolved_repo_url = (config.SITE_REPO_URL if repo_url is None else repo_url).strip()

    os.makedirs(target_out, exist_ok=True)
    _export_shared_assets(target_out)
    dates = _export_daily_reports(reports_dir, target_out, resolved_db)
    _export_starred_page(target_out)
    periods = _export_rollups(
        target_out,
        resolved_db,
        resolved_title,
        exported_dates=set(dates),
    )
    paper_count = _export_search_index(target_out, resolved_db)
    nav_meta = _build_static_nav_meta(dates, periods, resolved_db)

    index_html = _render_static_index_html(
        site_title=resolved_title,
        dates=dates,
        periods=periods,
        paper_count=paper_count,
        nav_meta=nav_meta,
        repo_url=resolved_repo_url,
    )
    _write_atomic(os.path.join(target_out, 'index.html'), index_html, encoding='utf-8')
    _write_atomic(os.path.join(target_out, 'favicon.svg'), FAVICON_SVG, encoding='utf-8')

    latest_target = f'arXiv_astro_ph_HE_daily_report_{dates[0]}.html' if dates else 'index.html'
    latest_html = (
        '<!DOCTYPE html><meta charset="utf-8">'
        f'<meta http-equiv="refresh" content="0; url={latest_target}">'
        f'<link rel="canonical" href="{latest_target}">'
        f'<a href="{latest_target}">Latest report</a>\n'
    )
    _write_atomic(os.path.join(target_out, 'latest.html'), latest_html, encoding='utf-8')
    _write_atomic(os.path.join(target_out, '.nojekyll'), '', encoding='utf-8')

    return {
        'out_dir': target_out,
        'days': len(dates),
        'weeks': len(periods['weeks']),
        'months': len(periods['months']),
        'years': len(periods['years']),
        'indexed_papers': paper_count,
    }
