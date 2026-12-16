"""Privacy-safe static site exporter sharing Jinja2 templates and static JS/CSS."""

from contextlib import closing
import glob
from html import unescape as _html_unescape
import json
import os
import re
from urllib.parse import quote, unquote_plus

from jinja2 import Environment, FileSystemLoader, select_autoescape

from core import config, rollups, topics
from core.citations import build_citation_url, get_citation_map
from core.config import STARRED_REPORT
from core.corpus import connect, ensure_bootstrapped
from core.fragments import (
    extract_fragment_from_report_html,
    get_fragments_dir,
    iter_paper_item_spans,
    load_fragment,
    parse_fragment,
)
from core.io_utils import (
    ANY_REPORT_FILENAME_RE,
    ISO_DATE_RE,
    atomic_write_text,
    build_report_filename,
    build_report_path,
    get_report_filename_prefix,
    get_report_filename_re,
    parse_json_list,
    resolve_db_path,
    safe_inline_json,
)
from core.nav import build_static_nav_meta
from core.pub_status import normalize_status_label
from core.render import render_report_html, write_starred_html
from core.ui_assets import (
    FAVICON_SVG,
    get_asset_version,
    render_brand_icon_svg,
    render_shell_topic_dot_css,
)

_STATIC_DIR = os.path.join(config.PROJECT_ROOT, 'static')
_TEMPLATES_DIR = os.path.join(config.PROJECT_ROOT, 'templates')
SHARED_STATIC_ASSETS = (
    'style.css',
    'ui_shell.js',
    'corpus_cards.js',
    'static_spa.js',
)
_SHARED_STATIC_ASSETS = SHARED_STATIC_ASSETS
_JINJA_ENV = Environment(
    loader=FileSystemLoader(_TEMPLATES_DIR),
    autoescape=select_autoescape(['html', 'xml']),
)
_JINJA_ENV.globals['render_brand_icon_svg'] = render_brand_icon_svg
_JINJA_ENV.globals['get_asset_version'] = get_asset_version
_JINJA_ENV.globals['render_shell_topic_dot_css'] = render_shell_topic_dot_css
_JINJA_ENV.globals['get_active_method_tags'] = topics.get_active_method_tags
_JINJA_ENV.globals['is_astro_objects_enabled'] = config.is_astro_objects_enabled
_JINJA_ENV.globals['is_citations_enabled'] = lambda: config.get_citation_mode() != 'off'
_JINJA_ENV.globals['is_legacy_he_categories'] = config.is_legacy_he_categories

_HEAD_TAG_RE = re.compile(r'<head[^>]*>', re.IGNORECASE)
_STATIC_OBJ_LINK_RE = re.compile(
    r'(<a\b[^>]*\bclass="[^"]*\bobj-tag\b[^"]*"[^>]*\bhref=")/search\?q=([^"]+)(")',
    re.IGNORECASE,
)
_STATIC_FLAGS_SCRIPT = (
    '<script>window.__ARXIV_CAN_WRITE__ = false; window.__ARXIV_STATIC_SITE__ = true;</script>'
)


def _inject_static_flags(html_text: str) -> str:
    patched, count = _HEAD_TAG_RE.subn(
        lambda match: match.group(0) + _STATIC_FLAGS_SCRIPT, html_text, count=1
    )
    if count == 0:
        return _STATIC_FLAGS_SCRIPT + html_text
    return patched


def _rewrite_static_obj_links(html_text: str) -> str:
    """Rewrite root-relative ``/search?q=...`` object-tag hrefs for subpath hosts."""

    def _replace(match: re.Match[str]) -> str:
        raw_query = unquote_plus(_html_unescape(match.group(2)))
        encoded = quote(raw_query, safe='')
        return f'{match.group(1)}index.html#search/{encoded}{match.group(3)}'

    return _STATIC_OBJ_LINK_RE.sub(_replace, html_text)


def _export_shared_assets(out_dir: str) -> None:
    """Copy shared CSS and JS modules from ``static/`` into the static bundle root."""
    for asset_name in _SHARED_STATIC_ASSETS:
        src_path = os.path.join(_STATIC_DIR, asset_name)
        with open(src_path, encoding='utf-8') as f:
            content = f.read()
        atomic_write_text(os.path.join(out_dir, asset_name), content, encoding='utf-8')


def _export_daily_reports(
    reports_dir: str,
    out_dir: str,
    resolved_db: str | None,
) -> list[str]:
    dates_set: set[str] = set()
    frag_dir = get_fragments_dir(reports_dir)
    if os.path.isdir(frag_dir):
        for path in glob.glob(os.path.join(frag_dir, '*.html')):
            stem = os.path.splitext(os.path.basename(path))[0]
            if ISO_DATE_RE.fullmatch(stem):
                dates_set.add(stem)

    prefix = get_report_filename_prefix()
    name_re = get_report_filename_re()
    for path in glob.glob(os.path.join(reports_dir, f'{prefix}*.html')):
        match = name_re.fullmatch(os.path.basename(path))
        if match:
            dates_set.add(match.group(1))

    exported_files: set[str] = set()
    exported_dates: list[str] = []
    for date_str in sorted(dates_set, reverse=True):
        loaded = load_fragment(date_str, reports_dir=reports_dir)
        if loaded is not None:
            frag_html, provider = loaded
        else:
            src_report = build_report_path(date_str, reports_dir)
            if not os.path.exists(src_report):
                continue
            with open(src_report, encoding='utf-8-sig') as f:
                raw_report = f.read()
            try:
                frag_html, provider = extract_fragment_from_report_html(raw_report)
            except ValueError as exc:
                raise ValueError(f'failed to extract fragment from {src_report}: {exc}') from exc

        parsed = parse_fragment(frag_html)
        n_papers = len(iter_paper_item_spans(frag_html)) or len(parsed.get('items', {}))
        full_html = render_report_html(
            date_str=date_str,
            paper_count=n_papers,
            provider=provider,
            body_content=frag_html,
            db_path=resolved_db,
            reports_dir=reports_dir,
        )
        full_html = _inject_static_flags(full_html)
        full_html = _rewrite_static_obj_links(full_html)
        fname = build_report_filename(date_str)
        atomic_write_text(os.path.join(out_dir, fname), full_html, encoding='utf-8-sig')
        exported_files.add(fname)
        exported_dates.append(date_str)

    # remove stale reports from current or previously exported categories
    for stale in glob.glob(os.path.join(out_dir, 'arXiv_*_daily_report_*.html')):
        stale_name = os.path.basename(stale)
        if ANY_REPORT_FILENAME_RE.fullmatch(stale_name) and stale_name not in exported_files:
            os.remove(stale)

    return exported_dates


def _export_starred_page(out_dir: str) -> None:
    starred_path = write_starred_html('local', reports_dir=out_dir)

    with open(starred_path, encoding='utf-8-sig') as f:
        raw_html = f.read()
    atomic_write_text(starred_path, _inject_static_flags(raw_html), encoding='utf-8-sig')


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

    def _build_day_or_search_href(day_key: str, *, has_digest: bool) -> str:
        safe_key = quote(str(day_key), safe='')
        if has_digest and (exported_dates is None or day_key in exported_dates):
            return f'../index.html#day/{safe_key}'
        return f'../index.html#search/{safe_key}'

    def _build_matrix_col_href(col: dict) -> str:
        col_key = str(col['key'])
        safe_key = quote(col_key, safe='')
        if kind_val == 'week':
            has_digest = str(col.get('href') or '').startswith('/r/')
            return _build_day_or_search_href(col_key, has_digest=has_digest)
        if kind_val == 'month':
            return f'../index.html#rollup/week/{safe_key}'
        return f'../index.html#rollup/month/{safe_key}'

    matrix = out.get('topic_matrix')
    if matrix:
        out['topic_matrix'] = {
            **matrix,
            'columns': [
                {**col, 'href': _build_matrix_col_href(col)}
                for col in (matrix.get('columns') or [])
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
        {
            **topic_row,
            'search_href': f'../index.html#search/?topic={quote(topic_row["slug"], safe="")}',
        }
        for topic_row in (out.get('topic_breakdown') or [])
    ]
    out['timeline'] = [
        {
            **slot,
            'href': (
                _build_day_or_search_href(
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
            **method_row,
            'search_href': f'../index.html#search/?method={quote(method_row["method"], safe="")}',
        }
        for method_row in (out.get('method_breakdown') or [])
    ]
    out['top_objects'] = [
        {**obj, 'href': f'../index.html#search/{quote(str(obj["name"]), safe="")}'}
        for obj in (out.get('top_objects') or [])
    ]
    out['highlights'] = [_prepare_static_card(card) for card in (out.get('highlights') or [])]
    out['top_cited'] = [_prepare_static_card(card) for card in (out.get('top_cited') or [])]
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
                f'{data["label"]} \u00b7 {kind.title()} Rollup'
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
                default_lang=config.DEFAULT_LANG,
                page_title=page_title,
                rollup=data,
            )
            fname = f'{kind}-{key}.html'
            atomic_write_text(os.path.join(rollups_dir, fname), rendered, encoding='utf-8')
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
    cite_mode = config.get_citation_mode()
    citations_enabled = cite_mode != 'off'
    default_source = 'inspire' if cite_mode == 'inspire' else ('scix' if citations_enabled else '')
    objects_enabled = config.is_astro_objects_enabled()
    cite_map = (
        get_citation_map([row['pid'] for row in rows], db_path=db_path) if citations_enabled else {}
    )

    entries: list[dict] = []
    for row in rows:
        pid = row['pid']
        disp_id = row['arxiv_id'] or pid
        slugs = parse_json_list(row['topic_slugs_json'])
        objs = parse_json_list(row['objects_json']) if objects_enabled else []
        q_zh = (row['question_zh'] or '').strip()
        q_en = (row['question_en'] or '').strip()
        m_zh = (row['method_zh'] or '').strip()
        m_en = (row['method_en'] or '').strip()
        r_zh = (row['result_zh'] or '').strip()
        r_en = (row['result_en'] or '').strip()
        c_zh = (row['caveat_zh'] or '').strip()
        c_en = (row['caveat_en'] or '').strip()
        summary_raw = str(row['summary'] or '').strip()
        cinfo = cite_map.get(pid) if citations_enabled else None
        cite_source = (cinfo['source'] if cinfo else default_source) if citations_enabled else ''
        cite_url = (
            cinfo['scix_url']
            if cinfo
            else (build_citation_url(pid, '', default_source) if citations_enabled else '')
        )
        entries.append(
            {
                'pid': pid,
                'arxiv_id': disp_id,
                'date': row['report_date'] or '',
                'number': int(row['number'] or 0),
                'title': row['title'] or '',
                'title_zh': row['title_zh'] or '',
                'authors': row['authors'] or '',
                'method': row['method_tag'] or '',
                'status': row['pub_status'] or 'submitted',
                'status_label': normalize_status_label(row['status_label'] or ''),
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
                'sum': summary_raw,
                'is_highlight': bool(row['is_highlight']),
                'citation_count': cinfo['citation_count'] if cinfo else 0,
                'bibcode': cinfo['bibcode'] if cinfo else '',
                'cite_source': cite_source,
                'cite_fetched_ts': int(cinfo.get('fetched_ts') or 0) if cinfo else 0,
                'scix_url': cite_url,
                'url': row['url'] or f'https://arxiv.org/abs/{disp_id}',
            }
        )

    atomic_write_text(
        os.path.join(out_dir, 'search_index.json'),
        json.dumps(entries, ensure_ascii=False, separators=(',', ':')),
        encoding='utf-8',
    )
    return len(entries)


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
        'standalone_href': build_report_filename(latest_day) if latest_day else '',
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
            date_key: {'count': info['count'], 'week': info['week']}
            for date_key, info in nav_meta.get('days', {}).items()
        },
        'weeks': nav_meta.get('weeks', {}),
        'months': nav_meta.get('months', {}),
        'years': nav_meta.get('years', {}),
    }
    topic_meta = [
        {'slug': topic.slug, 'short': topic.short, 'label': topic.label_en}
        for topic in topics.get_topics()
    ]
    site_boot_payload = {
        'siteTitle': site_title,
        'dates': dates,
        'periods': periods,
        'navMeta': nav_meta,
        'topics': topic_meta,
        'starred': STARRED_REPORT,
        'paperCount': paper_count,
        'reportPrefix': get_report_filename_prefix(),
        'citationsEnabled': config.get_citation_mode() != 'off',
        'objectsEnabled': config.is_astro_objects_enabled(),
    }

    return _JINJA_ENV.get_template('base.html').render(
        static_mode=True,
        asset_prefix='',
        site_title=site_title,
        default_lang=config.DEFAULT_LANG,
        repo_url=repo_url,
        nav=nav_ctx,
        nav_json=safe_inline_json(nav_payload),
        site_boot_json=safe_inline_json(site_boot_payload),
        topics=topic_meta,
    )


def build_static_site(
    *,
    out_dir: str | None = None,
    reports_dir: str | None = None,
    db_path: str | None = None,
    site_title: str | None = None,
    repo_url: str | None = None,
) -> dict:
    """Export a privacy-safe static HTML + search bundle outside ``reports_dir``.

    Args:
        out_dir: Destination directory for the static site bundle. Defaults
            to ``SITE_OUTPUT_DIR``. Must differ from and not overlap ``reports_dir``.
        reports_dir: Source directory containing reports and fragments.
        db_path: Optional SQLite corpus path override.
        site_title: Title displayed in exported pages.
        repo_url: Optional GitHub repository URL rendered as a topbar icon link.
            Defaults to ``SITE_REPO_URL``; pass ``""`` to omit the link.

    Returns:
        Summary dictionary with keys ``out_dir``, ``days``, ``weeks``,
        ``months``, ``years``, and ``indexed_papers``.

    Raises:
        ValueError: If ``out_dir`` overlaps ``reports_dir``.
    """
    target_out = out_dir or config.SITE_OUTPUT_DIR
    target_reports = config.REPORTS_DIR if reports_dir is None else reports_dir
    real_out = os.path.realpath(target_out)
    real_reports = os.path.realpath(target_reports)
    try:
        common = os.path.commonpath([real_out, real_reports])
    except ValueError:
        common = ''
    if real_out == real_reports or common in (real_out, real_reports):
        raise ValueError('SITE_OUTPUT_DIR must not equal or overlap reports_dir')

    resolved_db = resolve_db_path(target_reports, db_path)
    ensure_bootstrapped(db_path=resolved_db, reports_dir=target_reports)
    resolved_title = site_title or config.SITE_TITLE
    resolved_repo_url = config.resolve_site_repo_url(
        config.SITE_REPO_URL if repo_url is None else repo_url
    )

    os.makedirs(target_out, exist_ok=True)
    _export_shared_assets(target_out)
    dates = _export_daily_reports(target_reports, target_out, resolved_db)
    _export_starred_page(target_out)
    periods = _export_rollups(
        target_out,
        resolved_db,
        resolved_title,
        exported_dates=set(dates),
    )
    paper_count = _export_search_index(target_out, resolved_db)
    nav_meta = build_static_nav_meta(dates, periods, resolved_db)

    index_html = _render_static_index_html(
        site_title=resolved_title,
        dates=dates,
        periods=periods,
        paper_count=paper_count,
        nav_meta=nav_meta,
        repo_url=resolved_repo_url,
    )
    atomic_write_text(os.path.join(target_out, 'index.html'), index_html, encoding='utf-8')
    atomic_write_text(os.path.join(target_out, 'favicon.svg'), FAVICON_SVG, encoding='utf-8')

    latest_target = build_report_filename(dates[0]) if dates else 'index.html'
    latest_html = (
        '<!DOCTYPE html><meta charset="utf-8">'
        f'<meta http-equiv="refresh" content="0; url={latest_target}">'
        f'<link rel="canonical" href="{latest_target}">'
        f'<a href="{latest_target}">Latest report</a>\n'
    )
    atomic_write_text(os.path.join(target_out, 'latest.html'), latest_html, encoding='utf-8')
    atomic_write_text(os.path.join(target_out, '.nojekyll'), '', encoding='utf-8')

    return {
        'out_dir': target_out,
        'days': len(dates),
        'weeks': len(periods['weeks']),
        'months': len(periods['months']),
        'years': len(periods['years']),
        'indexed_papers': paper_count,
    }
