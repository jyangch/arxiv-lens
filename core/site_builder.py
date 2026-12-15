"""Privacy-safe static HTML + client-search site exporter sharing ``static/style.css``."""

from contextlib import closing, suppress
import datetime
import glob
from html import escape as _html_escape, unescape as _html_unescape
import json
import os
from pathlib import Path
import re
from urllib.parse import quote, unquote_plus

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
from core.ui_tokens import (
    FAVICON_SVG,
    GOOGLE_FONTS_HREF,
    brand_icon_svg,
)

_REPORT_FILE_RE = re.compile(r'arXiv_astro_ph_HE_daily_report_(\d{4}-\d{2}-\d{2})\.html$')
_HEAD_TAG_RE = re.compile(r'<head[^>]*>', re.IGNORECASE)
_STATIC_OBJ_LINK_RE = re.compile(
    r'(<a\b[^>]*\bclass="[^"]*\bobj-tag\b[^"]*"[^>]*\bhref=")/search\?q=([^"]+)(")',
    re.IGNORECASE,
)
_STATIC_FLAGS_SCRIPT = (
    '<script>window.__ARXIV_CAN_WRITE__ = false; window.__ARXIV_STATIC_SITE__ = true;</script>'
)
_STYLE_CSS_VERSION = '74'
_STYLE_CSS_SRC = Path(__file__).resolve().parent.parent / 'static' / 'style.css'


def _write_atomic(path: str, text: str, encoding: str = 'utf-8') -> None:
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    tmp_path = f'{path}.tmp'
    with open(tmp_path, 'w', encoding=encoding) as f:
        f.write(text)
    os.replace(tmp_path, path)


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


def _export_style_css(out_dir: str) -> None:
    """Copy ``static/style.css`` as the single styling source of truth."""
    css_text = _STYLE_CSS_SRC.read_text(encoding='utf-8')
    _write_atomic(os.path.join(out_dir, 'style.css'), css_text, encoding='utf-8')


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


def _render_static_rollup_cards(
    items: list[dict],
    *,
    hide_highlight_badge: bool = False,
    empty_message: str = 'No matching papers found.',
) -> str:
    """Render paper cards matching ``templates/partials/paper_card_list.html``."""
    if not items:
        return f'<div class="corpus-empty"><p>{_html_escape(empty_message)}</p></div>'

    blocks: list[str] = []
    for idx, p in enumerate(items, 1):
        pid = p['pid']
        title_zh = _html_escape(p.get('title_zh') or '')
        title_en = _html_escape(p.get('title') or '')
        authors = _html_escape(p.get('authors') or '')
        rep_date = str(p.get('report_date') or '')
        rep_num = int(p.get('number') or 0)
        arxiv_disp = str(p.get('arxiv_id') or pid)
        arxiv_url = str(p.get('url') or f'https://arxiv.org/abs/{arxiv_disp}')
        pub_status = str(p.get('pub_status') or 'submitted')
        status_label = normalize_status_label(str(p.get('status_label') or ''))
        is_hl = bool(p.get('is_highlight'))

        day_href = (
            f'../index.html#day/{_html_escape(rep_date)}' + (f'/p{rep_num}' if rep_num else '')
            if rep_date
            else ''
        )
        sim_href = f'../index.html#similar/{quote(pid, safe="")}'

        snapshot = {
            'url': arxiv_url,
            'arxivId': arxiv_disp,
            'titleEn': p.get('title') or '',
            'titleZh': p.get('title_zh') or '',
            'authors': p.get('authors') or '',
            'question': p.get('question_zh') or '',
            'questionEn': p.get('question_en') or '',
            'method': p.get('method_zh') or '',
            'methodEn': p.get('method_en') or '',
            'methodTag': p.get('method_tag') or '',
            'result': p.get('result_zh') or '',
            'resultEn': p.get('result_en') or '',
            'caveat': p.get('caveat_zh') or '',
            'caveatEn': p.get('caveat_en') or '',
            'status': pub_status,
            'statusLabel': status_label,
            'reportDate': rep_date,
            'reportHref': f'index.html#day/{rep_date}' + (f'/p{rep_num}' if rep_num else '')
            if rep_date
            else '',
            'number': rep_num,
            'topics': p.get('topic_slugs') or [tc['slug'] for tc in (p.get('topic_chips') or [])],
            'objects': p.get('objects') or [],
            'scixUrl': p.get('scix_url') or '',
            'citationCount': int(p.get('citation_count') or 0),
            'citeSource': p.get('cite_source') or 'scix',
        }
        snapshot_attr = _html_escape(json.dumps(snapshot, ensure_ascii=False), quote=True)

        ledger_parts = [f'<span class="rank-badge">#{idx}</span>']
        if day_href and rep_num:
            ledger_parts.append(
                f'<a class="ledger-link" href="{day_href}" target="_top">'
                f'{_html_escape(rep_date)} #{rep_num}</a>'
                '<span class="ui-sep" aria-hidden="true"></span>'
            )
        elif rep_date:
            ledger_parts.append(
                f'<span class="ledger-text">{_html_escape(rep_date)}</span>'
                '<span class="ui-sep" aria-hidden="true"></span>'
            )
        ledger_parts.append(
            f'<a class="ledger-arxiv" href="{_html_escape(arxiv_url)}" '
            f'target="_blank" rel="noopener noreferrer">{_html_escape(arxiv_disp)}</a>'
        )
        if status_label and pub_status != 'submitted':
            ledger_parts.append(
                f'<span class="ledger-status status-{_html_escape(pub_status)}">'
                f'{_html_escape(status_label)}</span>'
            )
        if is_hl and not hide_highlight_badge:
            ledger_parts.append('<span class="ledger-highlight">★ Highlight</span>')

        has_title_pair = bool(title_zh and title_en)
        title_zh_html = (
            f'<h3 class="corpus-title-zh corpus-lang-zh{" has-en-pair" if has_title_pair else ""}">'
            f'{title_zh}</h3>'
            if title_zh
            else ''
        )
        title_en_html = (
            f'<p class="corpus-title-en corpus-lang-en{" has-zh-pair" if has_title_pair else ""}">'
            f'{title_en}</p>'
            if title_en
            else ''
        )
        authors_html = f'<p class="corpus-authors">{authors}</p>' if authors else ''

        q_zh = (p.get('question_zh') or '').strip()
        q_en = (p.get('question_en') or '').strip()
        m_zh = (p.get('method_zh') or '').strip()
        m_en = (p.get('method_en') or '').strip()
        r_zh = (p.get('result_zh') or '').strip()
        r_en = (p.get('result_en') or '').strip()
        c_zh = (p.get('caveat_zh') or '').strip()
        c_en = (p.get('caveat_en') or '').strip()
        summary_raw = str(p.get('summary') or '').strip()
        m_tag = _html_escape(p.get('method_tag') or '')
        m_badge = f'<span class="ledger-method">[{m_tag}]</span>' if m_tag else ''

        has_digest = bool(q_zh or q_en or m_zh or m_en or r_zh or r_en or c_zh or c_en)
        has_en_digest = bool(q_en or m_en or r_en or c_en)
        use_en_fallback = bool(has_digest and not has_en_digest and summary_raw)

        field_parts: list[str] = []
        if has_digest:
            for zh_v, en_v, zh_lbl, en_lbl, prefix in (
                (q_zh, q_en, '研究问题：', 'Research Question', ''),
                (m_zh, m_en, '研究方法：', 'Method', m_badge),
                (r_zh, r_en, '研究结果：', 'Results', ''),
                (c_zh, c_en, '潜在不足与延伸方向：', 'Limitations & Next Steps', ''),
            ):
                if zh_v:
                    pair_cls = ' has-en-pair' if (en_v or use_en_fallback) else ''
                    field_parts.append(
                        f'<p class="corpus-field corpus-lang-zh{pair_cls}">'
                        f'<strong data-en-label="{_html_escape(en_lbl)}">{zh_lbl}</strong>'
                        f'{prefix}{_html_escape(zh_v)}</p>'
                    )
                if en_v:
                    pair_cls = ' has-zh-pair' if zh_v else ''
                    field_parts.append(
                        f'<p class="corpus-field corpus-lang-en{pair_cls}">'
                        f'<strong>{_html_escape(en_lbl)}:</strong> '
                        f'{prefix}{_html_escape(en_v)}</p>'
                    )
            if use_en_fallback:
                field_parts.append(
                    f'<p class="corpus-field corpus-lang-en has-zh-pair">'
                    f'<strong>Abstract:</strong> {_html_escape(summary_raw)}</p>'
                )
        elif summary_raw:
            field_parts.append(
                f'<p class="corpus-field"><strong>Abstract:</strong> '
                f'{_html_escape(summary_raw)}</p>'
            )
        fields_html = (
            f'<div class="corpus-fields">{"".join(field_parts)}</div>' if field_parts else ''
        )

        chips = ''.join(
            f'<a class="card-topic-pill" data-topic="{_html_escape(tc["slug"])}" '
            f'href="../index.html#search/{quote("topic:" + tc["slug"], safe="")}" target="_top">'
            f'{_html_escape(tc["short"])}</a>'
            for tc in p.get('topic_chips') or []
        )
        objs = ''.join(
            f'<a class="obj-tag" href="../index.html#search/{quote(o, safe="")}" target="_top">'
            f'{_html_escape(o)}</a>'
            for o in (p.get('objects') or [])
        )
        c_cnt = int(p.get('citation_count') or 0)
        scix_url = p.get('scix_url') or ''
        cite_html = ''
        if scix_url:
            if c_cnt > 0:
                cite_src = str(p.get('cite_source') or 'SciX').upper()
                cite_html = (
                    f'<a class="scix-tag is-cited" href="{_html_escape(scix_url)}" '
                    'target="_blank" rel="noopener noreferrer" '
                    f'title="Cited {c_cnt} times ({_html_escape(cite_src)}) · Open in NASA SciX">'
                    f'<span>SciX</span><span class="ui-sep" aria-hidden="true"></span>'
                    f'<span>{c_cnt}</span></a>'
                )
            else:
                cite_html = (
                    f'<a class="scix-tag" href="{_html_escape(scix_url)}" '
                    'target="_blank" rel="noopener noreferrer" '
                    'title="Open in NASA SciX / ADS">SciX</a>'
                )
        tags_html = (
            f'<div class="corpus-tags">{chips}{objs}{cite_html}</div>'
            if (chips or objs or cite_html)
            else ''
        )

        blocks.append(
            f'<article class="corpus-card" data-paper=\'{snapshot_attr}\'>'
            '<header class="corpus-card-head">'
            f'<div class="corpus-card-ledger">{"".join(ledger_parts)}</div>'
            '<div class="corpus-card-actions">'
            '<button type="button" class="corpus-action-btn corpus-star-btn" '
            'title="Mark as starred" aria-label="Mark as starred">'
            '<svg viewBox="0 0 24 24" aria-hidden="true">'
            '<path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/>'
            '</svg></button>'
            '<button type="button" class="corpus-action-btn corpus-copy-btn" '
            'title="Copy Markdown" aria-label="Copy Markdown">'
            '<svg viewBox="0 0 24 24" aria-hidden="true">'
            '<rect x="8" y="8" width="11" height="11" rx="2"/>'
            '<path d="M5 15H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1"/>'
            '</svg></button>'
            f'<a class="corpus-action-btn" href="{sim_href}" target="_top" '
            'title="Find similar papers" aria-label="Find similar papers">'
            '<svg viewBox="0 0 24 24" aria-hidden="true">'
            '<circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/>'
            '<circle cx="18" cy="18" r="2.5"/>'
            '<path d="M8.3 10.9l7.4-3.8"/><path d="M8.3 13.1l7.4 3.8"/>'
            '</svg></a>'
            '</div>'
            '</header>'
            f'{title_zh_html}{title_en_html}{authors_html}{fields_html}{tags_html}'
            '</article>'
        )

    return '<div class="corpus-list">' + '\n'.join(blocks) + '</div>'


def _render_static_rollup_html(data: dict, title: str) -> str:
    """Render a period rollup page matching ``templates/partials/summary_panel.html``."""
    kpis = data['kpis']
    kind_val = str(data.get('kind') or 'month')
    kind_title = kind_val.title()

    topic_rows = '\n'.join(
        f'<a class="topic-bar-row" href="../index.html#search/{quote("topic:" + t["slug"], safe="")}" '
        f'target="_top" title="{_html_escape(t.get("label_en") or t.get("label") or t["short"])}">'
        f'<span class="card-topic-pill" data-topic="{_html_escape(t["slug"])}">{_html_escape(t["short"])}</span>'
        f'<span class="topic-bar-track"><span class="topic-bar-fill" data-topic="{_html_escape(t["slug"])}" '
        f'style="width: {t["pct_of_max"]}%;"></span></span>'
        f'<span class="topic-bar-val">{t["count"]}</span></a>'
        for t in data['topic_breakdown']
    )
    topic_breakdown_html = (
        f'<div class="topic-bars">{topic_rows}</div>'
        if topic_rows
        else '<p class="rollup-muted">No topic annotations in this period.</p>'
    )

    timeline_parts: list[str] = []
    for slot in data['timeline']:
        if kind_val in ('week', 'month'):
            slot_href = f'../index.html#day/{_html_escape(slot["date"])}'
        else:
            slot_href = f'../index.html#rollup/month/{_html_escape(slot["month"])}'
        digested = int(slot.get('digested') or 0)
        dig_cls = ' has-digest' if digested > 0 else ''
        timeline_parts.append(
            f'<a class="timeline-bar-col" href="{slot_href}" target="_top" '
            f'title="{_html_escape(slot["label"])}: {slot["total"]} papers ({digested} digested)">'
            f'<span class="timeline-bar-num">{slot["total"]}</span>'
            f'<span class="timeline-bar-track">'
            f'<span class="timeline-bar-fill{dig_cls}" style="height: {slot["pct_of_max"]}%;"></span>'
            f'</span>'
            f'<span class="timeline-bar-lbl">{_html_escape(slot["label"])}</span></a>'
        )
    timeline_html = (
        f'<div class="timeline-bars">{"".join(timeline_parts)}</div>'
        if timeline_parts
        else '<p class="rollup-muted">No daily or monthly time-series data yet.</p>'
    )

    methods_html = ''.join(
        f'<a class="obj-tag is-plain" href="../index.html#search/{quote("method:" + m["method"], safe="")}" target="_top">'
        f'<span>{_html_escape(m["method"])}</span><span class="ui-sep" aria-hidden="true"></span>'
        f'<span>{m["count"]} ({m["pct"]}%)</span></a>'
        for m in (data.get('method_breakdown') or [])
    )
    methods_section = (
        f'<h3 class="rollup-subhead">Research Methods</h3>'
        f'<div class="rollup-chips-row">{methods_html}</div>'
        if methods_html
        else ''
    )

    objs_html = ''.join(
        f'<a class="obj-tag" href="../index.html#search/{quote(o["name"], safe="")}" target="_top">'
        f'{_html_escape(o["name"])} ({o["count"]})</a>'
        for o in data['top_objects']
    )
    objs_section = (
        f'<h3 class="rollup-subhead">Top Astrophysical Objects</h3>'
        f'<div class="rollup-chips-row">{objs_html}</div>'
        if objs_html
        else ''
    )

    has_cited = bool(data.get('top_cited'))
    cited_tab_btn = (
        '<button type="button" id="rollup-tab-cited" class="seg-item" role="tab" '
        'aria-selected="false" aria-controls="rollup-panel-cited" '
        'data-rollup-tab="cited" tabindex="-1">Top Cited</button>'
        if has_cited
        else ''
    )
    cited_browse_link = (
        '<a class="tool-reset-link rollup-cited-link" '
        'href="../index.html#search/?sort=citations" target="_top" hidden>'
        'Browse all by citations &rarr;</a>'
        if has_cited
        else ''
    )
    top_cited_panel = (
        '<div id="rollup-panel-cited" class="rollup-tabpanel" role="tabpanel" '
        'aria-labelledby="rollup-tab-cited" data-rollup-panel="cited" hidden>'
        f'{_render_static_rollup_cards(data["top_cited"], hide_highlight_badge=False)}'
        '</div>'
        if has_cited
        else ''
    )
    highlights_html = _render_static_rollup_cards(
        data['highlights'],
        hide_highlight_badge=True,
        empty_message='No period highlights recorded for this period yet.',
    )

    matrix = data.get('topic_matrix') or {}
    matrix_cols = matrix.get('columns') or []
    matrix_rows = matrix.get('rows') or []
    if matrix_cols and matrix_rows:

        def _col_hash(col_key: str) -> str:
            esc_key = _html_escape(col_key)
            if kind_val == 'week':
                return f'day/{esc_key}'
            if kind_val == 'month':
                return f'rollup/week/{esc_key}'
            return f'rollup/month/{esc_key}'

        th_cells = ''.join(
            f'<th scope="col"><a href="../index.html#{_col_hash(c["key"])}" '
            f'target="_top" title="{_html_escape(c["key"])}">{_html_escape(c["label"])}</a></th>'
            for c in matrix_cols
        )
        body_rows_parts = []
        for mr in matrix_rows:
            cells_html = ''.join(
                f'<td class="heat-{c["level"]}">{c["count"] if c["count"] > 0 else "·"}</td>'
                for c in mr['cells']
            )
            t_name = _html_escape(mr.get('label_en') or mr.get('label') or mr['short'])
            body_rows_parts.append(
                '<tr><th scope="row">'
                f'<a class="matrix-topic-link" href="../index.html#search/{quote("topic:" + mr["slug"], safe="")}" '
                f'target="_top" title="{t_name}">'
                f'<span class="card-topic-pill" data-topic="{_html_escape(mr["slug"])}">'
                f'{_html_escape(mr["short"])}</span>'
                f'<span class="matrix-topic-name">{t_name}</span></a></th>'
                f'{cells_html}<td class="matrix-tot-cell">{mr["total"]}</td></tr>'
            )
        n_rows = len(matrix_rows)
        n_cols = len(matrix_cols)
        row_lbl = 'topic' if n_rows == 1 else 'topics'
        col_lbl = 'period' if n_cols == 1 else 'periods'
        matrix_html = (
            '<section class="rollup-card matrix-card">'
            '<div class="rollup-section-head">'
            '<h3>Topic-Time Matrix</h3>'
            f'<span class="rollup-muted"><span>{n_rows} active {row_lbl}</span>'
            f'<span class="ui-sep" aria-hidden="true"></span>'
            f'<span>{n_cols} {col_lbl}</span></span>'
            '</div>'
            '<div class="matrix-scroll" tabindex="0" role="region" aria-label="Topic by time matrix">'
            '<table class="matrix-table"><thead><tr>'
            f'<th scope="col" class="matrix-topic-col">Topic</th>{th_cells}'
            '<th scope="col" class="matrix-tot-col">Total</th></tr></thead>'
            f'<tbody>{"".join(body_rows_parts)}</tbody></table></div></section>'
        )
    else:
        matrix_html = ''

    heading_html = _html_escape(data['label'] or 'No period data available')
    day_word = 'day' if kpis['report_days'] == 1 else 'days'

    return f"""\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="light dark" />
  <title>{_html_escape(data['label'] or title)} · {_html_escape(title)}</title>
  <script>
    (function() {{
      try {{
        if (window.self !== window.top) document.documentElement.classList.add('in-frame');
      }} catch (_e) {{
        document.documentElement.classList.add('in-frame');
      }}
      try {{
        var lang = localStorage.getItem('arxiv-report:lang');
        document.documentElement.dataset.lang = lang === 'en' ? 'en' : 'zh';
      }} catch (_e) {{
        document.documentElement.dataset.lang = 'zh';
      }}
      var meta = document.querySelector ? document.querySelector('meta[name="color-scheme"]') : null;
      try {{
        var t = localStorage.getItem('arxiv-report:theme');
        if (t === 'light' || t === 'dark') {{
          document.documentElement.dataset.theme = t;
          if (meta) meta.setAttribute('content', t);
          return;
        }}
      }} catch (_e) {{}}
      if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {{
        document.documentElement.dataset.theme = 'dark';
      }} else {{
        document.documentElement.dataset.theme = 'light';
      }}
    }})();
  </script>
  <link rel="icon" type="image/svg+xml" href="../favicon.svg" />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link rel="stylesheet" href="{GOOGLE_FONTS_HREF}" />
  <link rel="stylesheet" href="../style.css?v={_STYLE_CSS_VERSION}" />
</head>
<body class="standalone-rollup-body">
  <div class="corpus-page rollup-page">
    <header class="corpus-header">
      <div class="page-heading">
        <span class="page-head-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 19V11M10 19V5M16 19v-8M20 19H4"/></svg>
        </span>
        <div class="page-head-titles">
          <h2>{heading_html}</h2>
          <span class="page-head-sep" aria-hidden="true"></span>
          <p class="page-head-sub">{_html_escape(kind_title)} rollup</p>
        </div>
      </div>
      <div class="header-right">
        <p class="corpus-stats-line">
          <span>{kpis['total_papers']} papers</span>
          <span class="ui-sep" aria-hidden="true"></span>
          <span>{kpis['report_days']} digest {day_word}</span>
        </p>
        <div class="standalone-controls">
          <button id="lang-toggle" type="button" class="lang-toggle-btn" title="Switch content language (中文 / EN)" aria-label="Switch content language">
            <span class="lang-opt" data-lang-opt="zh">中</span><span class="lang-opt" data-lang-opt="en">EN</span>
          </button>
          <button id="theme-toggle" type="button" class="theme-toggle-btn" title="Toggle theme" aria-label="Toggle color theme">
            <svg class="ico-sun" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <circle cx="12" cy="12" r="4" stroke="currentColor" stroke-width="1.8" />
              <path d="M12 2.5v2.2M12 19.3v2.2M4.7 4.7l1.6 1.6M17.7 17.7l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.7 19.3l1.6-1.6M17.7 6.3l1.6-1.6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
            </svg>
            <svg class="ico-moon" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <path d="M20.2 14.5A8.5 8.5 0 0 1 9.5 3.8a8.5 8.5 0 1 0 10.7 10.7z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" />
            </svg>
          </button>
        </div>
      </div>
    </header>

    <div class="rollup-tab-bar" data-rollup-tabs>
      <div class="seg-group rollup-seg-group" role="tablist" aria-label="Rollup sections">
        <button type="button" id="rollup-tab-overview" class="seg-item is-active" role="tab" aria-selected="true" aria-controls="rollup-panel-overview" data-rollup-tab="overview">Overview</button>
        <button type="button" id="rollup-tab-highlights" class="seg-item" role="tab" aria-selected="false" aria-controls="rollup-panel-highlights" data-rollup-tab="highlights" tabindex="-1">Period Highlights</button>
        {cited_tab_btn}
      </div>
      {cited_browse_link}
    </div>

    <div id="rollup-panel-overview" class="rollup-tabpanel" role="tabpanel" aria-labelledby="rollup-tab-overview" data-rollup-panel="overview">
      {matrix_html}
      <section class="rollup-grid">
        <article class="rollup-card">
          <h3>Topic Breakdown</h3>
          {topic_breakdown_html}
        </article>
        <article class="rollup-card">
          <h3>Publishing Timeline</h3>
          {timeline_html}
          {methods_section}
          {objs_section}
        </article>
      </section>
    </div>

    <div id="rollup-panel-highlights" class="rollup-tabpanel" role="tabpanel" aria-labelledby="rollup-tab-highlights" data-rollup-panel="highlights" hidden>
      {highlights_html}
    </div>
    {top_cited_panel}
  </div>
<script>
(function() {{
  var THEME_KEY = 'arxiv-report:theme';
  var LANG_KEY = 'arxiv-report:lang';
  var ICONS = {{
    star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
    starFilled: '<svg class="is-filled" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
    check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 13l4 4L19 7"/></svg>'
  }};
  var toastTimer = null;
  function showToast(msg) {{
    if (!document.body) return;
    var el = document.getElementById('ui-toast');
    if (!el) {{
      el = document.createElement('div');
      el.id = 'ui-toast';
      el.className = 'ui-toast';
      el.setAttribute('role', 'status');
      document.body.appendChild(el);
    }}
    el.textContent = msg;
    el.classList.add('is-open');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function() {{ el.classList.remove('is-open'); }}, 1800);
  }}
  function cardData(card) {{
    try {{ return JSON.parse(card.dataset.paper || '{{}}'); }} catch (_e) {{ return {{}}; }}
  }}
  function cardBase(d) {{
    return 'arxiv-report:' + (d.reportDate || 'corpus') + ':' + (d.arxivId || 'paper');
  }}
  function formatMarkdown(d) {{
    var lines = [d.titleEn || 'Unknown', '', '[arXiv:' + (d.arxivId || 'Unknown') + '](' + (d.url || '') + ')', '', '**作者：** ' + (d.authors || 'Unknown'), ''];
    var parts = [];
    if (d.question) parts.push('**研究问题：** ' + d.question);
    if (d.method) parts.push('**研究方法：** ' + (d.methodTag ? '[' + d.methodTag + '] ' : '') + d.method);
    if (d.result) parts.push('**研究结果：** ' + d.result);
    if (d.caveat) parts.push('**潜在不足与延伸方向：** ' + d.caveat);
    if (parts.length) lines.push(parts.join('\\n'));
    return lines.join('\\n') + '\\n';
  }}
  function syncCards() {{
    document.querySelectorAll('.corpus-card').forEach(function(card) {{
      var d = cardData(card);
      var starred = false;
      try {{ starred = localStorage.getItem(cardBase(d) + ':starred') === '1'; }} catch (_e) {{}}
      card.classList.toggle('is-starred', starred);
      var sb = card.querySelector('.corpus-star-btn');
      if (sb) {{
        sb.classList.toggle('is-active', starred);
        sb.innerHTML = starred ? ICONS.starFilled : ICONS.star;
        sb.title = starred ? 'Remove star' : 'Mark as starred';
      }}
    }});
  }}
  document.addEventListener('click', function(e) {{
    var starBtn = e.target.closest ? e.target.closest('.corpus-star-btn') : null;
    if (starBtn) {{
      var card = starBtn.closest('.corpus-card');
      if (!card) return;
      var d = cardData(card);
      var base = cardBase(d);
      try {{
        if (localStorage.getItem(base + ':starred') === '1') {{
          localStorage.removeItem(base + ':starred');
        }} else {{
          localStorage.setItem(base + ':paper', JSON.stringify(d));
          localStorage.setItem(base + ':starred', '1');
        }}
      }} catch (_e) {{}}
      syncCards();
      return;
    }}
    var copyBtn = e.target.closest ? e.target.closest('.corpus-copy-btn') : null;
    if (copyBtn) {{
      var cCard = copyBtn.closest('.corpus-card');
      if (!cCard) return;
      var md = formatMarkdown(cardData(cCard));
      var oldHtml = copyBtn.innerHTML;
      function done() {{
        copyBtn.innerHTML = ICONS.check;
        showToast('Copied Markdown');
        setTimeout(function() {{ copyBtn.innerHTML = oldHtml; }}, 1400);
      }}
      if (navigator.clipboard && window.isSecureContext) {{
        navigator.clipboard.writeText(md).then(done);
      }} else {{
        var ta = document.createElement('textarea');
        ta.value = md;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
        done();
      }}
    }}
  }});
  syncCards();

  var tabs = Array.prototype.slice.call(document.querySelectorAll('[data-rollup-tab]'));
  var panels = Array.prototype.slice.call(document.querySelectorAll('[data-rollup-panel]'));
  var citedLink = document.querySelector('.rollup-cited-link');
  function activateTab(key, updateHash, focusTab) {{
    if (!tabs.length || !panels.length) return;
    var resolved = key;
    if (!tabs.some(function(t) {{ return t.dataset.rollupTab === resolved; }})) resolved = tabs[0].dataset.rollupTab;
    tabs.forEach(function(t) {{
      var on = t.dataset.rollupTab === resolved;
      t.classList.toggle('is-active', on);
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      t.setAttribute('tabindex', on ? '0' : '-1');
      if (on && focusTab && typeof t.focus === 'function') t.focus();
    }});
    panels.forEach(function(p) {{ p.hidden = p.dataset.rollupPanel !== resolved; }});
    if (citedLink) citedLink.hidden = resolved !== 'cited';
    if (updateHash && window.history && typeof window.history.replaceState === 'function') {{
      var base = (location.pathname || '') + (location.search || '');
      try {{ history.replaceState(null, '', resolved === 'overview' ? base : base + '#' + resolved); }} catch (_e) {{}}
    }}
  }}
  tabs.forEach(function(tab, idx) {{
    tab.addEventListener('click', function() {{ activateTab(tab.dataset.rollupTab, true, false); }});
    tab.addEventListener('keydown', function(e) {{
      var nextIdx = -1;
      if (e.key === 'ArrowRight') nextIdx = (idx + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') nextIdx = 0;
      else if (e.key === 'End') nextIdx = tabs.length - 1;
      if (nextIdx !== -1) {{ e.preventDefault(); activateTab(tabs[nextIdx].dataset.rollupTab, true, true); }}
    }});
  }});
  function syncTabHash() {{
    var h = String(location.hash || '').replace(/^#/, '').toLowerCase();
    if (h === 'top-cited') h = 'cited';
    activateTab(h || 'overview', false, false);
  }}
  syncTabHash();
  window.addEventListener('hashchange', syncTabHash);

  var langBtn = document.getElementById('lang-toggle');
  var themeBtn = document.getElementById('theme-toggle');
  if (langBtn) {{
    langBtn.addEventListener('click', function() {{
      var next = document.documentElement.dataset.lang === 'en' ? 'zh' : 'en';
      document.documentElement.dataset.lang = next;
      try {{ localStorage.setItem(LANG_KEY, next); }} catch (_e) {{}}
    }});
  }}
  if (themeBtn) {{
    themeBtn.addEventListener('click', function() {{
      var next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
      document.documentElement.dataset.theme = next;
      try {{ localStorage.setItem(THEME_KEY, next); }} catch (_e) {{}}
    }});
  }}
  window.addEventListener('message', function(e) {{
    var msg = e && e.data;
    if (!msg) return;
    if (msg.type === 'arxiv-lang-change') {{
      document.documentElement.dataset.lang = msg.lang === 'en' ? 'en' : 'zh';
      return;
    }}
    if (msg.type !== 'arxiv-theme-change') return;
    if (msg.theme === 'light' || msg.theme === 'dark') document.documentElement.dataset.theme = msg.theme;
    else document.documentElement.removeAttribute('data-theme');
  }});
  document.addEventListener('keydown', function(e) {{
    if (!e || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
    if (e.key !== '/' && e.code !== 'Slash') return;
    var act = document.activeElement;
    var tag = act ? act.tagName : '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (act && act.isContentEditable)) return;
    e.preventDefault();
    try {{ if (window.parent && window.parent !== window) window.parent.postMessage({{type: 'arxiv-focus-search'}}, '*'); }} catch (_e) {{}}
  }});
}})();
</script>
</body>
</html>"""


def _export_rollups(out_dir: str, db_path: str | None, title: str) -> dict[str, list[str]]:
    periods = rollups.list_periods(db_path=db_path)
    rollups_dir = os.path.join(out_dir, 'rollups')
    os.makedirs(rollups_dir, exist_ok=True)

    wanted: set[str] = set()
    for kind in ('week', 'month', 'year'):
        for key in periods[f'{kind}s']:
            data = rollups.build_rollup(kind=kind, key=key, db_path=db_path)
            fname = f'{kind}-{key}.html'
            _write_atomic(
                os.path.join(rollups_dir, fname),
                _render_static_rollup_html(data, title),
                encoding='utf-8',
            )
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
        with suppress(ValueError):
            sub = f'{datetime.date.fromisoformat(d_str):%a}'
        cnt = day_counts.get(d_str, 0)
        day_meta[d_str] = {'sub': sub, 'count': cnt}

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
    year_meta = {yk: {'count': year_counts.get(yk, 0)} for yk in periods.get('years', [])}

    return {
        'days': day_meta,
        'weeks': week_meta,
        'months': month_meta,
        'years': year_meta,
    }


def _brand_title_html(title: str) -> str:
    """Render topbar brand title with sculpted Outfit lead and accent spans."""
    lead, sep, accent = title.strip().rpartition(' ')
    if sep and lead and accent:
        return (
            f'<span class="brand-title">'
            f'<span class="brand-lead">{_html_escape(lead)}</span> '
            f'<span class="brand-accent">{_html_escape(accent)}</span>'
            f'</span>'
        )
    return f'<span class="brand-title">{_html_escape(title)}</span>'


def _render_static_index_html(
    *,
    site_title: str,
    dates: list[str],
    periods: dict[str, list[str]],
    paper_count: int,
    nav_meta: dict,
    repo_url: str = '',
) -> str:
    """Render the static shell ``index.html`` matching ``templates/base.html`` 1:1."""
    topic_meta = [{'slug': t.slug, 'short': t.short, 'label': t.label_en} for t in TOPICS]
    boot_data = json.dumps(
        {
            'dates': dates,
            'periods': periods,
            'navMeta': nav_meta,
            'topics': topic_meta,
            'starred': STARRED_REPORT,
            'paperCount': paper_count,
        },
        ensure_ascii=False,
    ).replace('</', '<\\/')

    topic_options = '\n'.join(
        f'<option value="{_html_escape(t.slug)}">{_html_escape(t.short)}</option>' for t in TOPICS
    )
    repo_link_html = ''
    if repo_url:
        repo_link_html = (
            f'<a class="topbar-icon-link" href="{_html_escape(repo_url)}" '
            'target="_blank" rel="noopener noreferrer" '
            'title="View source on GitHub" aria-label="View source on GitHub">'
            '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
            '<path d="M12 2C6.48 2 2 6.58 2 12.23c0 4.52 2.87 8.35 6.84 9.7.5.1.68-.22.68-.49'
            ' 0-.24-.01-.88-.01-1.73-2.78.62-3.37-1.37-3.37-1.37-.46-1.18-1.11-1.5-1.11-1.5'
            '-.91-.64.07-.62.07-.62 1 .07 1.53 1.05 1.53 1.05.9 1.57 2.35 1.12 2.92.85'
            '.09-.66.35-1.12.64-1.38-2.22-.26-4.56-1.14-4.56-5.06 0-1.12.39-2.03 1.03-2.75'
            '-.1-.26-.45-1.3.1-2.71 0 0 .84-.27 2.75 1.05A9.35 9.35 0 0 1 12 6.94c.85 0'
            ' 1.71.12 2.51.35 1.91-1.32 2.75-1.05 2.75-1.05.55 1.41.2 2.45.1 2.71.64.72'
            ' 1.03 1.63 1.03 2.75 0 3.93-2.34 4.8-4.57 5.05.36.32.68.94.68 1.9 0 1.37-.01'
            ' 2.47-.01 2.81 0 .27.18.6.69.49A10.22 10.22 0 0 0 22 12.23C22 6.58 17.52 2 12 2z"/>'
            '</svg></a>'
        )

    latest_day = dates[0] if dates else ''
    latest_sub = (nav_meta.get('days', {}).get(latest_day) or {}).get('sub', '')
    latest_sub_hidden = '' if latest_sub else ' hidden'

    return f"""\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="light dark" />
  <title>{_html_escape(site_title)}</title>
  <script>
    (function() {{
      try {{
        var lang = localStorage.getItem('arxiv-report:lang');
        document.documentElement.dataset.lang = lang === 'en' ? 'en' : 'zh';
      }} catch (_e) {{
        document.documentElement.dataset.lang = 'zh';
      }}
      var meta = document.querySelector ? document.querySelector('meta[name="color-scheme"]') : null;
      try {{
        var t = localStorage.getItem('arxiv-report:theme');
        if (t === 'light' || t === 'dark') {{
          document.documentElement.dataset.theme = t;
          if (meta) meta.setAttribute('content', t);
          return;
        }}
      }} catch (_e) {{}}
      if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {{
        document.documentElement.dataset.theme = 'dark';
      }} else {{
        document.documentElement.dataset.theme = 'light';
      }}
    }})();
  </script>
  <link rel="icon" type="image/svg+xml" href="favicon.svg" />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link rel="stylesheet" href="{GOOGLE_FONTS_HREF}" />
  <link rel="stylesheet" href="style.css?v={_STYLE_CSS_VERSION}" />
</head>
<body class="shell-topbar static-shell">
  <div class="site-chrome">
    <header class="site-topbar">
      <div class="topbar-inner">
        <div class="topbar-left">
          <a class="brand-link" href="#latest" id="brand-home" aria-label="{_html_escape(site_title)}">
            {brand_icon_svg()}
            <span class="brand-text">
              {_brand_title_html(site_title)}
            </span>
          </a>
          <nav class="dim-tabs" aria-label="Time dimensions">
            <button type="button" class="dim-tab" data-dim="day"><span class="dim-name">Day</span><span class="dim-sub" id="dim-day-sub">{_html_escape(latest_day)}</span></button>
            <button type="button" class="dim-tab" data-dim="week"><span class="dim-name">Week</span><span class="dim-sub" id="dim-week-sub">{_html_escape((periods.get('weeks') or [''])[0])}</span></button>
            <button type="button" class="dim-tab" data-dim="month"><span class="dim-name">Month</span><span class="dim-sub" id="dim-month-sub">{_html_escape((periods.get('months') or [''])[0])}</span></button>
            <button type="button" class="dim-tab" data-dim="year"><span class="dim-name">Year</span><span class="dim-sub" id="dim-year-sub">{_html_escape((periods.get('years') or [''])[0])}</span></button>
          </nav>
        </div>

        <div class="topbar-right">
          <nav class="topbar-links" aria-label="Views">
            <button type="button" class="topbar-pill" data-view="starred"><svg class="pill-ico" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round" aria-hidden="true"><path d="M12 3.2l2.6 5.4 5.9.9-4.3 4.2 1 5.9-5.2-2.8-5.2 2.8 1-5.9-4.3-4.2 5.9-.9z"/></svg><span>Starred</span></button>
          </nav>
          <form class="topbar-search" id="sb-search-form" role="search">
            <button type="submit" class="search-ico-btn" title="Open corpus search" aria-label="Open corpus search">
              <svg class="search-ico" viewBox="0 0 20 20" fill="none" aria-hidden="true">
                <circle cx="8.5" cy="8.5" r="5.5" stroke="currentColor" stroke-width="1.7" />
                <path d="M12.8 12.8L17 17" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" />
              </svg>
            </button>
            <input type="search" id="sb-q" placeholder="Search corpus..." aria-label="Search corpus" autocomplete="off" />
            <kbd class="search-kbd" title="Press / to search">/</kbd>
          </form>
          <button id="lang-toggle" type="button" class="lang-toggle-btn" title="Switch content language (中文 / EN)" aria-label="Switch content language">
            <span class="lang-opt" data-lang-opt="zh">中</span><span class="lang-opt" data-lang-opt="en">EN</span>
          </button>
          <button id="theme-toggle" type="button" class="theme-toggle-btn" title="Toggle theme" aria-label="Toggle color theme">
            <svg class="ico-sun" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <circle cx="12" cy="12" r="4" stroke="currentColor" stroke-width="1.8" />
              <path d="M12 2.5v2.2M12 19.3v2.2M4.7 4.7l1.6 1.6M17.7 17.7l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.7 19.3l1.6-1.6M17.7 6.3l1.6-1.6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
            </svg>
            <svg class="ico-moon" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <path d="M20.2 14.5A8.5 8.5 0 0 1 9.5 3.8a8.5 8.5 0 1 0 10.7 10.7z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" />
            </svg>
          </button>
          {repo_link_html}
        </div>
      </div>
    </header>

    <div class="site-subbar">
      <div class="subbar-inner">
        <div class="period-nav">
          <button type="button" class="nav-step" id="cal-prev-btn" title="Older period" aria-label="Older period"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 18 9 12 15 6"/></svg></button>
          <div id="cal-wrap" class="cal-wrap">
            <button id="cal-trigger-btn" type="button" class="cal-trigger" aria-expanded="false" aria-haspopup="dialog">
              <svg viewBox="0 0 20 20" fill="none" aria-hidden="true">
                <rect x="3" y="4.2" width="14" height="12.8" rx="2.2" stroke="currentColor" stroke-width="1.5" />
                <path d="M3 8.2h14M6.8 2.5v2.8M13.2 2.5v2.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
              </svg>
              <span class="cal-trigger-label">
                <span id="cal-trigger-label">{_html_escape(latest_day) if latest_day else 'Archive'}</span>
                <span id="cal-trigger-sep" class="ui-sep" aria-hidden="true"{latest_sub_hidden}></span>
                <span id="cal-trigger-sub" class="cal-trigger-sub"{latest_sub_hidden}>{_html_escape(latest_sub)}</span>
              </span>
              <svg class="cal-caret-ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>
            </button>
            <div id="cal-popover" class="cal-popover" hidden role="dialog" aria-label="Calendar navigator"></div>
          </div>
          <button type="button" class="nav-step" id="cal-next-btn" title="Newer period" aria-label="Newer period"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 6 15 12 9 18"/></svg></button>
          <a class="nav-latest-btn" id="nav-latest-link" href="#day/{_html_escape(latest_day)}" hidden>Latest</a>
        </div>

        <div class="subbar-right">
          <a class="nav-standalone-link" id="nav-standalone-link" href="arXiv_astro_ph_HE_daily_report_{_html_escape(latest_day)}.html" target="_blank" rel="noopener noreferrer"{'' if latest_day else ' hidden'}>
            <svg class="standalone-ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 17L17 7"/><path d="M8 7h9v9"/></svg>
            <span>Standalone</span>
          </a>
        </div>
      </div>
    </div>
  </div>

  <main id="main-area">
    <iframe id="viewer" title="Report Viewer"></iframe>
    <div id="corpus-view">
      <div class="corpus-page">
        <header class="corpus-header">
          <div class="page-heading">
            <span class="page-head-icon" id="cv-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5" stroke-linecap="round"/></svg>
            </span>
            <div class="page-head-titles">
              <h2 id="cv-title">Search Corpus</h2>
              <span class="page-head-sep" aria-hidden="true"></span>
              <p class="page-head-sub" id="cv-desc">Cross-day bilingual archive</p>
            </div>
          </div>
          <p id="cv-sub" class="corpus-stats-line"></p>
        </header>

        <form class="filter-bar" id="cv-filters">
          <input class="filter-query" type="search" id="cv-q" placeholder="Search titles, abstracts, results, authors, or objects (e.g., EP240414a, magnetar, jet)..." autocomplete="off" />
          <select id="cv-days" aria-label="Time window">
            <option value="0">All dates</option>
            <option value="7">Last 7d</option>
            <option value="30">Last 30d</option>
            <option value="90">Last 90d</option>
            <option value="180">Last 180d</option>
          </select>
          <select id="cv-topic" aria-label="Topic">
            <option value="">All topics</option>
            {topic_options}
          </select>
          <select id="cv-method" aria-label="Method">
            <option value="">All methods</option>
            <option value="Observation">Observation</option>
            <option value="Modeling">Modeling</option>
            <option value="Simulation">Simulation</option>
            <option value="Theory">Theory</option>
          </select>
          <select id="cv-status" aria-label="Status">
            <option value="">All status</option>
            <option value="published">Published</option>
            <option value="accepted">Accepted</option>
            <option value="submitted">Submitted</option>
          </select>
          <select id="cv-sort" aria-label="Sort">
            <option value="relevance">Relevance</option>
            <option value="date">Newest</option>
            <option value="citations">Most cited</option>
          </select>
          <button class="btn-primary filter-submit" type="submit">Search</button>
          <a class="tool-reset-link" id="cv-reset" href="#search">Reset</a>
        </form>

        <div id="cv-seed" hidden></div>
        <div id="cv-results"></div>
      </div>
    </div>
  </main>
<script>
window.__SITE_DATA__ = {boot_data};
(function() {{
  var THEME_KEY = 'arxiv-report:theme';
  var LANG_KEY = 'arxiv-report:lang';
  var DATA = window.__SITE_DATA__ || {{}};
  var NAV_META = DATA.navMeta || {{}};
  var viewer = document.getElementById('viewer');
  var corpusView = document.getElementById('corpus-view');
  var cvIcon = document.getElementById('cv-icon');
  var cvQ = document.getElementById('cv-q');
  var cvDays = document.getElementById('cv-days');
  var cvTopic = document.getElementById('cv-topic');
  var cvMethod = document.getElementById('cv-method');
  var cvStatus = document.getElementById('cv-status');
  var cvSort = document.getElementById('cv-sort');
  var cvFilters = document.getElementById('cv-filters');
  var cvReset = document.getElementById('cv-reset');
  var cvSeed = document.getElementById('cv-seed');
  var cvTitle = document.getElementById('cv-title');
  var cvDesc = document.getElementById('cv-desc');
  var cvSub = document.getElementById('cv-sub');
  var cvResults = document.getElementById('cv-results');
  var sbForm = document.getElementById('sb-search-form');
  var sbQ = document.getElementById('sb-q');
  var langBtn = document.getElementById('lang-toggle');
  var themeBtn = document.getElementById('theme-toggle');
  var calWrap = document.getElementById('cal-wrap');
  var calTrig = document.getElementById('cal-trigger-btn');
  var calLbl = document.getElementById('cal-trigger-label');
  var calSep = document.getElementById('cal-trigger-sep');
  var calSub = document.getElementById('cal-trigger-sub');
  var calPop = document.getElementById('cal-popover');
  var calPrev = document.getElementById('cal-prev-btn');
  var calNext = document.getElementById('cal-next-btn');
  var navLatest = document.getElementById('nav-latest-link');
  var navStandalone = document.getElementById('nav-standalone-link');
  var indexCache = null;

  var ICON_SEARCH = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5" stroke-linecap="round"/></svg>';
  var ICON_SIMILAR = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 10.9l7.4-3.8M8.3 13.1l7.4 3.8"/></svg>';
  var CARD_ICONS = {{
    star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
    starFilled: '<svg class="is-filled" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
    copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1"/></svg>',
    check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 13l4 4L19 7"/></svg>',
    similar: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 10.9l7.4-3.8"/><path d="M8.3 13.1l7.4 3.8"/></svg>'
  }};

  var curMode = 'day';
  var curKey = (DATA.dates || [])[0] || '';
  var curSimDays = 0;
  var curSimPid = '';
  var pendingTarget = '';
  var dateSet = {{}};
  (DATA.dates || []).forEach(function(d) {{ dateSet[d] = true; }});
  var weekSet = {{}};
  ((DATA.periods && DATA.periods.weeks) || []).forEach(function(w) {{ weekSet[w] = true; }});
  var monthSet = {{}};
  ((DATA.periods && DATA.periods.months) || []).forEach(function(m) {{ monthSet[m] = true; }});

  function esc(s) {{
    return String(s || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }}

  var toastTimer = null;
  function showToast(msg) {{
    if (!document.body) return;
    var el = document.getElementById('ui-toast');
    if (!el) {{
      el = document.createElement('div');
      el.id = 'ui-toast';
      el.className = 'ui-toast';
      el.setAttribute('role', 'status');
      document.body.appendChild(el);
    }}
    el.textContent = msg;
    el.classList.add('is-open');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function() {{ el.classList.remove('is-open'); }}, 1800);
  }}

  function sysTheme() {{
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }}
  function storedTheme() {{
    try {{
      var s = localStorage.getItem(THEME_KEY);
      if (s === 'light' || s === 'dark') return s;
    }} catch (_e) {{}}
    return '';
  }}
  function curTheme() {{
    var s = storedTheme();
    if (s) return s;
    return (document.documentElement && document.documentElement.dataset && document.documentElement.dataset.theme) || sysTheme();
  }}
  function syncColorSchemeMeta(mode) {{
    if (!document.querySelector) return;
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.setAttribute('content', mode === 'light' || mode === 'dark' ? mode : 'light dark');
  }}
  function broadcastTheme(t) {{
    try {{
      if (viewer && viewer.contentWindow) {{
        viewer.contentWindow.postMessage({{type: 'arxiv-theme-change', theme: t}}, '*');
      }}
    }} catch (_e) {{}}
  }}
  function curLang() {{
    try {{
      var l = localStorage.getItem(LANG_KEY);
      if (l === 'en' || l === 'zh') return l;
    }} catch (_e) {{}}
    return (document.documentElement && document.documentElement.dataset && document.documentElement.dataset.lang === 'en') ? 'en' : 'zh';
  }}
  function broadcastLang(l) {{
    try {{
      if (viewer && viewer.contentWindow) {{
        viewer.contentWindow.postMessage({{type: 'arxiv-lang-change', lang: l}}, '*');
      }}
    }} catch (_e) {{}}
  }}
  function applyLang(l, save) {{
    var norm = l === 'en' ? 'en' : 'zh';
    if (document.documentElement && document.documentElement.dataset) document.documentElement.dataset.lang = norm;
    if (save) {{
      try {{ localStorage.setItem(LANG_KEY, norm); }} catch (_e) {{}}
    }}
    if (langBtn) {{
      langBtn.classList.toggle('is-en', norm === 'en');
      langBtn.setAttribute('aria-pressed', norm === 'en' ? 'true' : 'false');
    }}
    broadcastLang(norm);
  }}
  function applyTheme(t, save) {{
    var norm = t === 'dark' ? 'dark' : 'light';
    if (document.documentElement) document.documentElement.dataset.theme = norm;
    if (save) {{
      try {{
        if (norm === sysTheme()) {{
          if (typeof localStorage.removeItem === 'function') localStorage.removeItem(THEME_KEY);
          else localStorage.setItem(THEME_KEY, norm);
        }} else {{
          localStorage.setItem(THEME_KEY, norm);
        }}
      }} catch (_e) {{}}
    }}
    syncColorSchemeMeta(storedTheme() || 'light dark');
    if (themeBtn) {{
      themeBtn.classList.toggle('is-dark', norm === 'dark');
      themeBtn.setAttribute('aria-pressed', norm === 'dark' ? 'true' : 'false');
    }}
    broadcastTheme(norm);
  }}

  function pad2(n) {{ return n < 10 ? '0' + n : String(n); }}
  function isoDateUTC(d) {{ return d.getUTCFullYear() + '-' + pad2(d.getUTCMonth() + 1) + '-' + pad2(d.getUTCDate()); }}
  function isoWeekUTC(d) {{
    var tmp = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()));
    var dayNum = tmp.getUTCDay() || 7;
    tmp.setUTCDate(tmp.getUTCDate() + 4 - dayNum);
    var yearStart = new Date(Date.UTC(tmp.getUTCFullYear(), 0, 1));
    var weekNo = Math.ceil(((tmp - yearStart) / 86400000 + 1) / 7);
    return tmp.getUTCFullYear() + '-W' + pad2(weekNo);
  }}
  function makeEl(tag, cls, txt) {{
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (txt !== undefined && txt !== null) n.textContent = txt;
    return n;
  }}

  var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  var WDAYS = ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su'];
  var calTab = 'day';
  var viewYear = 2026;
  var viewMonth = 0;

  function syncCalendarAnchor() {{
    var anchor = (DATA.dates || [])[0] || new Date().toISOString().slice(0, 10);
    if (curMode === 'day' && /^\\d{{4}}-\\d{{2}}-\\d{{2}}$/.test(curKey)) anchor = curKey;
    else if (curMode === 'month' && /^\\d{{4}}-\\d{{2}}$/.test(curKey)) anchor = curKey + '-01';
    else if (curMode === 'year' && /^\\d{{4}}$/.test(curKey)) anchor = curKey + '-01-01';
    viewYear = parseInt(anchor.slice(0, 4), 10) || 2026;
    viewMonth = (parseInt(anchor.slice(5, 7), 10) || 1) - 1;
    if (curMode === 'week' || curMode === 'month' || curMode === 'year' || curMode === 'day') calTab = curMode;
  }}

  function renderPopover() {{
    if (!calPop) return;
    calPop.innerHTML = '';
    function makeStepBtn(dir, label) {{
      var b = makeEl('button', 'cal-step');
      b.type = 'button';
      b.setAttribute('aria-label', label);
      b.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="' + (dir < 0 ? '15 18 9 12 15 6' : '9 6 15 12 9 18') + '"/></svg>';
      return b;
    }}
    var tabs = makeEl('div', 'cal-tabs');
    [['day', 'Day'], ['week', 'Week'], ['month', 'Month'], ['year', 'Year']].forEach(function(pair) {{
      var b = makeEl('button', 'cal-tab' + (calTab === pair[0] ? ' is-active' : ''), pair[1]);
      b.type = 'button';
      b.addEventListener('click', function(e) {{
        e.stopPropagation();
        calTab = pair[0];
        renderPopover();
      }});
      tabs.appendChild(b);
    }});
    calPop.appendChild(tabs);

    var yrs = (DATA.periods && DATA.periods.years) || [];
    if (calTab === 'year') {{
      var yGrid = makeEl('div', 'cal-years-grid');
      yrs.forEach(function(yk) {{
        var yInfo = (NAV_META.years && NAV_META.years[yk]) || {{}};
        var yb = makeEl('button', 'cal-period-cell' + (curMode === 'year' && curKey === yk ? ' is-sel' : ''));
        yb.type = 'button';
        yb.appendChild(makeEl('span', 'cal-p-lbl', yk));
        yb.appendChild(makeEl('span', 'cal-p-cnt', (yInfo.count || 0) + ' papers'));
        yb.addEventListener('click', function() {{
          calPop.hidden = true;
          location.hash = '#rollup/year/' + yk;
        }});
        yGrid.appendChild(yb);
      }});
      calPop.appendChild(yGrid);
      return;
    }}

    var allDates = DATA.dates || [];
    var minDay = allDates.length ? allDates[allDates.length - 1] : '';
    var maxDay = allDates.length ? allDates[0] : '';

    if (calTab === 'month') {{
      var mHead = makeEl('div', 'cal-head');
      var prevY = makeStepBtn(-1, 'Previous year');
      var nextY = makeStepBtn(1, 'Next year');
      var minY = minDay ? parseInt(minDay.slice(0, 4), 10) : viewYear;
      var maxY = maxDay ? parseInt(maxDay.slice(0, 4), 10) : viewYear;
      prevY.disabled = viewYear <= minY;
      nextY.disabled = viewYear >= maxY;
      prevY.addEventListener('click', function(e) {{ e.stopPropagation(); viewYear -= 1; renderPopover(); }});
      nextY.addEventListener('click', function(e) {{ e.stopPropagation(); viewYear += 1; renderPopover(); }});
      mHead.appendChild(prevY);
      mHead.appendChild(makeEl('span', 'cal-head-title', String(viewYear)));
      mHead.appendChild(nextY);
      calPop.appendChild(mHead);

      var mGrid = makeEl('div', 'cal-months-grid');
      for (var mi = 0; mi < 12; mi += 1) {{
        var mk = viewYear + '-' + pad2(mi + 1);
        if (monthSet[mk]) {{
          var mInfo = (NAV_META.months && NAV_META.months[mk]) || {{}};
          var mb = makeEl('button', 'cal-period-cell' + (curMode === 'month' && curKey === mk ? ' is-sel' : ''));
          mb.type = 'button';
          mb.appendChild(makeEl('span', 'cal-p-lbl', MONTHS[mi]));
          mb.appendChild(makeEl('span', 'cal-p-cnt', String(mInfo.count || 0)));
          (function(targetM) {{
            mb.addEventListener('click', function() {{
              calPop.hidden = true;
              location.hash = '#rollup/month/' + targetM;
            }});
          }})(mk);
          mGrid.appendChild(mb);
        }} else {{
          var ms = makeEl('span', 'cal-period-cell is-disabled');
          ms.appendChild(makeEl('span', 'cal-p-lbl', MONTHS[mi]));
          ms.appendChild(makeEl('span', 'cal-p-cnt', '·'));
          mGrid.appendChild(ms);
        }}
      }}
      calPop.appendChild(mGrid);
      return;
    }}

    if (calTab === 'day') {{
      var jumpForm = makeEl('form', 'cal-jump-row');
      var jumpInput = makeEl('input', 'cal-jump-input');
      jumpInput.type = 'date';
      jumpInput.value = (curMode === 'day' && curKey) ? curKey : (maxDay || '');
      if (minDay) jumpInput.min = minDay;
      if (maxDay) jumpInput.max = maxDay;
      jumpInput.setAttribute('aria-label', 'Jump to archived digest date');
      var jumpBtn = makeEl('button', 'cal-jump-btn', 'Go');
      jumpBtn.type = 'submit';
      var jumpMsg = makeEl('span', 'cal-jump-msg');
      jumpForm.appendChild(jumpInput);
      jumpForm.appendChild(jumpBtn);
      jumpForm.addEventListener('submit', function(e) {{
        e.preventDefault();
        var targetDay = String(jumpInput.value || '').trim();
        if (!targetDay) return;
        if (!dateSet[targetDay]) {{
          jumpMsg.textContent = 'No archived digest on ' + targetDay;
          jumpMsg.hidden = false;
          return;
        }}
        calPop.hidden = true;
        if (calTrig) calTrig.setAttribute('aria-expanded', 'false');
        location.hash = '#day/' + targetDay;
      }});
      calPop.appendChild(jumpForm);
      jumpMsg.hidden = true;
      calPop.appendChild(jumpMsg);
    }}

    var head = makeEl('div', 'cal-head');
    var prevM = makeStepBtn(-1, 'Previous month');
    var nextM = makeStepBtn(1, 'Next month');
    var curYM = viewYear * 12 + viewMonth;
    var minYM = minDay ? parseInt(minDay.slice(0, 4), 10) * 12 + parseInt(minDay.slice(5, 7), 10) - 1 : 0;
    var maxYM = maxDay ? parseInt(maxDay.slice(0, 4), 10) * 12 + parseInt(maxDay.slice(5, 7), 10) - 1 : 999999;
    prevM.disabled = minDay && curYM <= minYM;
    nextM.disabled = maxDay && curYM >= maxYM;
    prevM.addEventListener('click', function(e) {{
      e.stopPropagation();
      if (viewMonth === 0) {{ viewMonth = 11; viewYear -= 1; }} else viewMonth -= 1;
      renderPopover();
    }});
    nextM.addEventListener('click', function(e) {{
      e.stopPropagation();
      if (viewMonth === 11) {{ viewMonth = 0; viewYear += 1; }} else viewMonth += 1;
      renderPopover();
    }});
    head.appendChild(prevM);
    head.appendChild(makeEl('span', 'cal-head-title', MONTHS[viewMonth] + ' ' + viewYear));
    head.appendChild(nextM);
    calPop.appendChild(head);

    var grid = makeEl('div', 'cal-grid');
    grid.appendChild(makeEl('span', 'cal-wd', 'Wk'));
    WDAYS.forEach(function(w) {{ grid.appendChild(makeEl('span', 'cal-wd', w)); }});
    var first = new Date(Date.UTC(viewYear, viewMonth, 1));
    var last = new Date(Date.UTC(viewYear, viewMonth + 1, 0));
    var offset = (first.getUTCDay() + 6) % 7;
    var cursor = new Date(first);
    cursor.setUTCDate(first.getUTCDate() - offset);
    for (var row = 0; row < 6; row += 1) {{
      var monday = new Date(cursor);
      monday.setUTCDate(cursor.getUTCDate() + row * 7);
      if (monday > last) break;
      var wkKey = isoWeekUTC(monday);
      if (weekSet[wkKey]) {{
        var wb = makeEl('button', 'cal-wk has-data' + (curMode === 'week' && curKey === wkKey ? ' is-sel' : ''), wkKey.split('-')[1]);
        wb.type = 'button';
        (function(tw) {{
          wb.addEventListener('click', function() {{ calPop.hidden = true; location.hash = '#rollup/week/' + tw; }});
        }})(wkKey);
        grid.appendChild(wb);
      }} else {{
        grid.appendChild(makeEl('span', 'cal-wk is-empty', wkKey.split('-')[1]));
      }}
      for (var col = 0; col < 7; col += 1) {{
        var cd = new Date(monday);
        cd.setUTCDate(monday.getUTCDate() + col);
        var dStr = isoDateUTC(cd);
        var isOut = cd.getUTCMonth() !== viewMonth;
        var inWk = curMode === 'week' && curKey === wkKey;
        var isSelD = curMode === 'day' && curKey === dStr;
        if (dateSet[dStr]) {{
          var db = makeEl('button', 'cal-day has-report' + (isOut ? ' is-out' : '') + (isSelD ? ' is-sel' : '') + (inWk ? ' is-week-hi' : ''), String(cd.getUTCDate()));
          db.type = 'button';
          (function(td, twk) {{
            db.addEventListener('click', function() {{
              calPop.hidden = true;
              location.hash = (calTab === 'week' && weekSet[twk]) ? '#rollup/week/' + twk : '#day/' + td;
            }});
          }})(dStr, wkKey);
          grid.appendChild(db);
        }} else {{
          grid.appendChild(makeEl('span', 'cal-day is-empty' + (isOut ? ' is-out' : '') + (inWk ? ' is-week-hi' : ''), String(cd.getUTCDate())));
        }}
      }}
    }}
    calPop.appendChild(grid);
  }}

  function stepPeriod(delta) {{
    var seq = [];
    var prefix = '';
    if (curMode === 'day') {{
      seq = DATA.dates || [];
      prefix = '#day/';
    }} else if (curMode === 'week' || curMode === 'month' || curMode === 'year') {{
      seq = (DATA.periods && DATA.periods[curMode + 's']) || [];
      prefix = '#rollup/' + curMode + '/';
    }}
    var idx = seq.indexOf(curKey);
    if (idx === -1) return;
    var nextIdx = idx + delta;
    if (nextIdx >= 0 && nextIdx < seq.length) location.hash = prefix + seq[nextIdx];
  }}

  function updateSubbarUi() {{
    document.querySelectorAll('.dim-tab').forEach(function(b) {{
      b.classList.toggle('is-active', b.dataset.dim === curMode);
    }});
    document.querySelectorAll('.topbar-pill[data-view]').forEach(function(b) {{
      b.classList.toggle('is-active', b.dataset.view === curMode);
    }});
    if (sbForm && sbForm.classList) {{
      sbForm.classList.toggle('is-active', curMode === 'search' || curMode === 'similar');
    }}

    var isPeriod = curMode === 'day' || curMode === 'week' || curMode === 'month' || curMode === 'year';
    var lbl = curKey || 'Archive';
    var sub = '';
    if (curMode === 'day') {{
      lbl = curKey || 'No reports yet';
      sub = (NAV_META.days && NAV_META.days[curKey] && NAV_META.days[curKey].sub) || '';
    }} else if (curMode === 'week') {{
      lbl = (NAV_META.weeks && NAV_META.weeks[curKey] && NAV_META.weeks[curKey].label) || curKey || 'Week';
    }} else if (curMode === 'month') {{
      lbl = (NAV_META.months && NAV_META.months[curKey] && NAV_META.months[curKey].label) || curKey || 'Month';
    }} else if (curMode === 'year') {{
      lbl = curKey || 'Year';
    }} else if (curMode === 'search') {{
      lbl = 'Search Corpus';
    }} else if (curMode === 'similar') {{
      lbl = 'Similar Papers';
    }} else if (curMode === 'starred') {{
      lbl = 'Starred Papers';
    }}
    if (calLbl) calLbl.textContent = lbl;
    if (calSep) calSep.hidden = !sub;
    if (calSub) {{ calSub.textContent = sub; calSub.hidden = !sub; }}

    var seq = curMode === 'day' ? (DATA.dates || []) : ((DATA.periods && DATA.periods[curMode + 's']) || []);
    var idx = isPeriod ? seq.indexOf(curKey) : -1;
    if (calPrev) {{
      calPrev.hidden = !isPeriod;
      calPrev.disabled = !isPeriod || idx === -1 || idx >= seq.length - 1;
    }}
    if (calNext) {{
      calNext.hidden = !isPeriod;
      calNext.disabled = !isPeriod || idx <= 0;
    }}
    if (navLatest) {{
      var latestKey = seq.length ? seq[0] : '';
      if (isPeriod && latestKey && curKey !== latestKey) {{
        navLatest.hidden = false;
        navLatest.href = (curMode === 'day' ? '#day/' : '#rollup/' + curMode + '/') + latestKey;
      }} else {{
        navLatest.hidden = true;
      }}
    }}
    if (navStandalone) {{
      if (curMode === 'day' && curKey) {{
        navStandalone.hidden = false;
        navStandalone.href = 'arXiv_astro_ph_HE_daily_report_' + curKey + '.html';
      }} else if ((curMode === 'week' || curMode === 'month' || curMode === 'year') && curKey) {{
        navStandalone.hidden = false;
        navStandalone.href = 'rollups/' + curMode + '-' + curKey + '.html';
      }} else if (curMode === 'starred') {{
        navStandalone.hidden = false;
        navStandalone.href = DATA.starred || 'starred.html';
      }} else {{
        navStandalone.hidden = true;
      }}
    }}
  }}

  function loadIndex(cb) {{
    if (indexCache) return cb(indexCache);
    fetch('search_index.json').then(function(r) {{ return r.json(); }}).then(function(arr) {{
      indexCache = arr || [];
      cb(indexCache);
    }}).catch(function() {{ cb([]); }});
  }}

  function tokenize(s) {{
    return String(s || '').toLowerCase().trim().split(/\\s+/).filter(Boolean);
  }}

  function itemDigestBlob(it) {{
    return [it.q, it.qe, it.m, it.me, it.r, it.re, it.c, it.ce, it.sum].filter(Boolean).join(' ').toLowerCase();
  }}

  function scoreSearch(item, tokens) {{
    if (!tokens.length) return 1;
    var pid = (item.pid || '').toLowerCase();
    var aid = (item.arxiv_id || '').toLowerCase();
    var tEn = (item.title || '').toLowerCase();
    var tZh = (item.title_zh || '').toLowerCase();
    var auth = (item.authors || '').toLowerCase();
    var objs = (item.objects || []).join(' ').toLowerCase();
    var body = itemDigestBlob(item);
    var hits = 0;
    var score = 0;
    tokens.forEach(function(tok) {{
      var s = 0;
      if (tok === pid || tok === aid) s += 100;
      if (objs.indexOf(tok) !== -1) s += 40;
      if (tEn.indexOf(tok) !== -1 || tZh.indexOf(tok) !== -1) s += 20;
      if (auth.indexOf(tok) !== -1) s += 12;
      if (body.indexOf(tok) !== -1) s += 6;
      if (s > 0) {{ hits += 1; score += s; }}
    }});
    return hits === tokens.length ? score : (hits > 0 ? score * 0.4 : 0);
  }}

  function cutoffDate(days) {{
    var n = parseInt(days, 10) || 0;
    if (n <= 0) return '';
    var anchor = (DATA.dates && DATA.dates[0]) ? new Date(DATA.dates[0] + 'T00:00:00Z') : new Date();
    anchor.setUTCDate(anchor.getUTCDate() - n);
    return isoDateUTC(anchor);
  }}

  function isLocalStarred(item) {{
    try {{
      var aid = item.arxiv_id || item.pid || '';
      var key = 'arxiv-report:' + (item.date || 'corpus') + ':' + aid + ':starred';
      return localStorage.getItem(key) === '1';
    }} catch (_e) {{ return false; }}
  }}

  function formatMarkdown(d) {{
    var lines = [d.titleEn || 'Unknown', '', '[arXiv:' + (d.arxivId || 'Unknown') + '](' + (d.url || '') + ')', '', '**作者：** ' + (d.authors || 'Unknown'), ''];
    var parts = [];
    if (d.question) parts.push('**研究问题：** ' + d.question);
    if (d.method) parts.push('**研究方法：** ' + (d.methodTag ? '[' + d.methodTag + '] ' : '') + d.method);
    if (d.result) parts.push('**研究结果：** ' + d.result);
    if (d.caveat) parts.push('**潜在不足与延伸方向：** ' + d.caveat);
    if (parts.length) lines.push(parts.join('\\n'));
    return lines.join('\\n') + '\\n';
  }}

  function cardHtml(item, simPct, rankIdx, sharedTerms) {{
    var dayHash = '#day/' + esc(item.date) + (item.number ? '/p' + item.number : '');
    var simHash = '#similar/' + encodeURIComponent(item.pid);
    var topicMeta = {{}};
    (DATA.topics || []).forEach(function(t) {{ topicMeta[t.slug] = t.short; }});
    var tHtml = (item.topics || []).map(function(s) {{
      return '<a class="card-topic-pill" data-topic="' + esc(s) + '" href="#search/' + encodeURIComponent('topic:' + s) + '">' + esc(topicMeta[s] || s) + '</a>';
    }}).join('');
    var oHtml = (item.objects || []).map(function(o) {{
      return '<a class="obj-tag" href="#search/' + encodeURIComponent(o) + '">' + esc(o) + '</a>';
    }}).join('');
    var citeHtml = item.citation_count > 0
      ? '<a class="scix-tag is-cited" href="' + esc(item.scix_url) + '" target="_blank" rel="noopener noreferrer" title="Cited ' + item.citation_count + ' times · Open in NASA SciX"><span>SciX</span><span class="ui-sep" aria-hidden="true"></span><span>' + item.citation_count + '</span></a>'
      : '<a class="scix-tag" href="' + esc(item.scix_url) + '" target="_blank" rel="noopener noreferrer" title="Open in NASA SciX / ADS">SciX</a>';

    var starred = isLocalStarred(item);
    var payload = esc(JSON.stringify({{
      url: item.url || '',
      arxivId: item.arxiv_id || item.pid || '',
      titleEn: item.title || '',
      titleZh: item.title_zh || '',
      authors: item.authors || '',
      question: item.q || '',
      questionEn: item.qe || '',
      method: item.m || '',
      methodEn: item.me || '',
      methodTag: item.method || '',
      result: item.r || '',
      resultEn: item.re || '',
      caveat: item.c || '',
      caveatEn: item.ce || '',
      status: item.status || 'submitted',
      statusLabel: item.status_label || '',
      reportDate: item.date || '',
      reportHref: item.date ? ('index.html#day/' + item.date + (item.number ? '/p' + item.number : '')) : '',
      number: item.number ? String(item.number) : '',
      topics: Array.isArray(item.topics) ? item.topics : [],
      objects: Array.isArray(item.objects) ? item.objects : [],
      scixUrl: item.scix_url || '',
      citationCount: Number(item.citation_count || 0),
      citeSource: 'scix'
    }}));

    var ledger = '';
    if (rankIdx) ledger += '<span class="rank-badge">#' + rankIdx + '</span>';
    if (simPct !== null && simPct !== undefined) {{
      ledger += '<span class="sim-badge" title="Text similarity to seed paper">' + simPct + '% match</span>';
    }}
    if (item.date && item.number) {{
      ledger += '<a class="ledger-link" href="' + dayHash + '">' + esc(item.date) + ' #' + item.number + '</a><span class="ui-sep" aria-hidden="true"></span>';
    }} else if (item.date) {{
      ledger += '<span class="ledger-text">' + esc(item.date) + '</span><span class="ui-sep" aria-hidden="true"></span>';
    }}
    ledger += '<a class="ledger-arxiv" href="' + esc(item.url) + '" target="_blank" rel="noopener noreferrer">' + esc(item.arxiv_id) + '</a>';
    if (item.status_label && item.status && item.status !== 'submitted') {{
      ledger += '<span class="ledger-status status-' + esc(item.status) + '">' + esc(item.status_label) + '</span>';
    }}
    if (item.is_highlight) {{
      ledger += '<span class="ledger-highlight">★ Highlight</span>';
    }}

    var hasTitlePair = Boolean(item.title_zh && item.title);
    var hasDigest = Boolean(item.q || item.qe || item.m || item.me || item.r || item.re || item.c || item.ce);
    var hasEnDigest = Boolean(item.qe || item.me || item.re || item.ce);
    var useEnFallback = Boolean(hasDigest && !hasEnDigest && item.sum);
    var mBadge = item.method ? '<span class="ledger-method">[' + esc(item.method) + ']</span>' : '';
    var fields = '';
    if (hasDigest) {{
      var rows = [
        [item.q, item.qe, '研究问题：', 'Research Question', ''],
        [item.m, item.me, '研究方法：', 'Method', mBadge],
        [item.r, item.re, '研究结果：', 'Results', ''],
        [item.c, item.ce, '潜在不足与延伸方向：', 'Limitations & Next Steps', '']
      ];
      rows.forEach(function(row) {{
        if (row[0]) {{
          fields += '<p class="corpus-field corpus-lang-zh' + ((row[1] || useEnFallback) ? ' has-en-pair' : '') + '"><strong data-en-label="' + esc(row[3]) + '">' + row[2] + '</strong>' + row[4] + esc(row[0]) + '</p>';
        }}
        if (row[1]) {{
          fields += '<p class="corpus-field corpus-lang-en' + (row[0] ? ' has-zh-pair' : '') + '"><strong>' + esc(row[3]) + ':</strong> ' + row[4] + esc(row[1]) + '</p>';
        }}
      }});
      if (useEnFallback) {{
        fields += '<p class="corpus-field corpus-lang-en has-zh-pair"><strong>Abstract:</strong> ' + esc(item.sum) + '</p>';
      }}
      fields = '<div class="corpus-fields">' + fields + '</div>';
    }} else if (item.sum) {{
      fields = '<div class="corpus-fields"><p class="corpus-field"><strong>Abstract:</strong> ' + esc(item.sum) + '</p></div>';
    }}

    var sharedHtml = '';
    if (sharedTerms && sharedTerms.length) {{
      var termHtml = sharedTerms.map(function(t) {{ return '<span>' + esc(t) + '</span>'; }}).join('<span class="ui-sep" aria-hidden="true"></span>');
      sharedHtml = '<div class="rec-reason"><span class="rec-reason-kicker">Shared</span><span class="rec-reason-text">' + termHtml + '</span></div>';
    }}

    return '<article class="corpus-card' + (starred ? ' is-starred' : '') + '" data-paper="' + payload + '">'
      + '<header class="corpus-card-head">'
      + '<div class="corpus-card-ledger">' + ledger + '</div>'
      + '<div class="corpus-card-actions">'
      + '<button type="button" class="corpus-action-btn corpus-star-btn star-toggle-btn' + (starred ? ' is-active' : '') + '" title="' + (starred ? 'Remove star' : 'Mark as starred') + '" aria-label="' + (starred ? 'Remove star' : 'Mark as starred') + '">' + (starred ? CARD_ICONS.starFilled : CARD_ICONS.star) + '</button>'
      + '<button type="button" class="corpus-action-btn corpus-copy-btn" title="Copy Markdown" aria-label="Copy Markdown">' + CARD_ICONS.copy + '</button>'
      + '<a class="corpus-action-btn" href="' + simHash + '" title="Find similar papers" aria-label="Find similar papers">' + CARD_ICONS.similar + '</a>'
      + '</div>'
      + '</header>'
      + (item.title_zh ? '<h3 class="corpus-title-zh corpus-lang-zh' + (hasTitlePair ? ' has-en-pair' : '') + '">' + esc(item.title_zh) + '</h3>' : '')
      + (item.title ? '<p class="corpus-title-en corpus-lang-en' + (hasTitlePair ? ' has-zh-pair' : '') + '">' + esc(item.title) + '</p>' : '')
      + (item.authors ? '<p class="corpus-authors">' + esc(item.authors) + '</p>' : '')
      + fields
      + sharedHtml
      + '<div class="corpus-tags">' + tHtml + oHtml + citeHtml + '</div>'
      + '</article>';
  }}

  function runSearch() {{
    var t0 = Date.now();
    if (cvFilters) cvFilters.style.display = 'flex';
    if (cvSeed) {{ cvSeed.hidden = true; cvSeed.innerHTML = ''; }}
    if (cvIcon) cvIcon.innerHTML = ICON_SEARCH;
    loadIndex(function(items) {{
      var q = cvQ ? cvQ.value.trim() : '';
      var wantDays = cvDays ? (parseInt(cvDays.value, 10) || 0) : 0;
      var wantTopic = cvTopic ? cvTopic.value : '';
      var wantMethod = cvMethod ? cvMethod.value : '';
      var wantStatus = cvStatus ? cvStatus.value : '';
      var sortBy = cvSort ? cvSort.value : 'relevance';
      if (q.indexOf('topic:') === 0) {{
        wantTopic = q.slice(6).trim();
        if (cvTopic) cvTopic.value = wantTopic;
        q = '';
      }} else if (q.indexOf('method:') === 0) {{
        wantMethod = q.slice(7).trim();
        if (cvMethod) cvMethod.value = wantMethod;
        q = '';
      }}
      var minDate = cutoffDate(wantDays);
      var tokens = tokenize(q);
      var out = [];
      items.forEach(function(it) {{
        if (minDate && it.date && it.date < minDate) return;
        if (wantTopic && (it.topics || []).indexOf(wantTopic) === -1) return;
        if (wantMethod && (it.method || '').toLowerCase() !== wantMethod.toLowerCase()) return;
        if (wantStatus && (it.status || '').toLowerCase() !== wantStatus.toLowerCase()) return;
        var sc = scoreSearch(it, tokens);
        if (tokens.length && sc <= 0) return;
        out.push({{ item: it, score: sc }});
      }});
      out.sort(function(a, b) {{
        if (sortBy === 'citations') return (b.item.citation_count || 0) - (a.item.citation_count || 0) || b.score - a.score;
        if (sortBy === 'date') return (b.item.date || '').localeCompare(a.item.date || '') || b.score - a.score;
        return b.score - a.score || (b.item.date || '').localeCompare(a.item.date || '');
      }});
      var elapsed = Math.max(1, Date.now() - t0);
      if (cvTitle) cvTitle.textContent = 'Search Corpus';
      if (cvDesc) cvDesc.textContent = 'Cross-day bilingual archive';
      if (cvSub) cvSub.innerHTML = '<span>' + out.length + ' matches</span><span class="ui-sep" aria-hidden="true"></span><span>' + elapsed + ' ms</span>';
      if (cvResults) {{
        cvResults.innerHTML = out.length
          ? '<div class="corpus-list">' + out.slice(0, 80).map(function(p, idx) {{ return cardHtml(p.item, null, idx + 1); }}).join('') + '</div>'
          : '<div class="corpus-empty"><p>No matching papers found.</p></div>';
      }}
    }});
  }}

  function runSimilar(pid, daysWindow) {{
    curSimPid = pid;
    curSimDays = parseInt(daysWindow, 10) || 0;
    if (cvFilters) cvFilters.style.display = 'none';
    if (cvIcon) cvIcon.innerHTML = ICON_SIMILAR;
    loadIndex(function(items) {{
      var seed = items.filter(function(it) {{ return it.pid === pid || it.arxiv_id === pid; }})[0];
      if (!seed) {{
        if (cvTitle) cvTitle.textContent = 'Similar Papers';
        if (cvDesc) cvDesc.textContent = 'arXiv:' + pid;
        if (cvSub) cvSub.textContent = '0 similar papers';
        if (cvSeed) {{ cvSeed.hidden = true; cvSeed.innerHTML = ''; }}
        if (cvResults) cvResults.innerHTML = '<div class="corpus-empty"><p><code>' + esc(pid) + '</code> was not found in the corpus.</p><p><a href="#search">Browse corpus search &rarr;</a></p></div>';
        return;
      }}
      var seedWords = tokenize((seed.title || '') + ' ' + (seed.title_zh || '') + ' ' + itemDigestBlob(seed));
      var seedSet = {{}};
      seedWords.forEach(function(w) {{ if (w.length > 2) seedSet[w] = true; }});
      var topicShortMap = {{}};
      (DATA.topics || []).forEach(function(t) {{ topicShortMap[t.slug] = t.short; }});
      var seedTopics = seed.topics || [];
      var seedObjs = seed.objects || [];
      var minDate = cutoffDate(curSimDays);
      var scored = [];
      items.forEach(function(it) {{
        if (it.pid === seed.pid) return;
        if (minDate && it.date && it.date < minDate) return;
        var sc = 0;
        var shared = [];
        (it.topics || []).forEach(function(t) {{
          if (seedTopics.indexOf(t) !== -1) {{
            sc += 3;
            shared.push(topicShortMap[t] || t);
          }}
        }});
        (it.objects || []).forEach(function(o) {{
          if (seedObjs.indexOf(o) !== -1) {{
            sc += 5;
            shared.push(o);
          }}
        }});
        if (seed.method && it.method === seed.method) {{
          sc += 1;
          shared.push(it.method);
        }}
        var seenW = {{}};
        tokenize((it.title || '') + ' ' + (it.title_zh || '') + ' ' + itemDigestBlob(it)).forEach(function(w) {{
          if (seedSet[w] && !seenW[w]) {{ seenW[w] = true; sc += 1; }}
        }});
        if (sc > 0) scored.push({{ item: it, score: sc, shared: shared.slice(0, 6) }});
      }});
      scored.sort(function(a, b) {{ return b.score - a.score; }});
      var topScore = scored.length ? scored[0].score : 1;
      var shownCount = Math.min(40, scored.length);
      if (cvTitle) cvTitle.textContent = 'Similar Papers';
      if (cvDesc) cvDesc.textContent = 'arXiv:' + seed.pid;
      if (cvSub) cvSub.textContent = shownCount + ' similar papers';
      if (cvSeed) {{
        var hasPair = Boolean(seed.title_zh && seed.title);
        var hasResPair = Boolean(seed.r && (seed.re || seed.sum));
        var seedHref = seed.date ? ('#day/' + esc(seed.date) + (seed.number ? '/p' + seed.number : '')) : '';
        var seedHead = seedHref && seed.number
          ? '<a class="meta-pill meta-report-link" href="' + seedHref + '">' + esc(seed.date) + ' #' + seed.number + '</a>'
          : (seed.date ? '<span class="meta-pill">' + esc(seed.date) + '</span>' : '');
        var seedResHtml = '';
        if (seed.r) seedResHtml += '<p class="corpus-summary corpus-lang-zh' + (hasResPair ? ' has-en-pair' : '') + '"><strong>研究结果：</strong>' + esc(seed.r) + '</p>';
        if (seed.re) seedResHtml += '<p class="corpus-summary corpus-lang-en' + (seed.r ? ' has-zh-pair' : '') + '"><strong>Results:</strong> ' + esc(seed.re) + '</p>';
        else if (seed.r && seed.sum) seedResHtml += '<p class="corpus-summary corpus-lang-en has-zh-pair"><strong>Abstract:</strong> ' + esc(seed.sum.slice(0, 340)) + (seed.sum.length > 340 ? '...' : '') + '</p>';
        var winTabs = [[0, 'All dates'], [30, 'Last 30d'], [90, 'Last 90d'], [180, 'Last 180d']].map(function(pair) {{
          return '<button type="button" class="pill-tab' + (curSimDays === pair[0] ? ' is-active' : '') + '" data-sim-days="' + pair[0] + '">' + pair[1] + '</button>';
        }}).join('');
        cvSeed.innerHTML = '<div class="seed-box">'
          + '<div class="seed-label">Seed paper</div>'
          + '<div class="seed-head">' + seedHead + '<a class="meta-arxiv-id" href="' + esc(seed.url) + '" target="_blank" rel="noopener noreferrer">arXiv:' + esc(seed.arxiv_id) + '</a></div>'
          + (seed.title_zh ? '<h3 class="corpus-lang-zh' + (hasPair ? ' has-en-pair' : '') + '">' + esc(seed.title_zh) + '</h3>' : '')
          + (seed.title ? '<p class="corpus-title-en corpus-lang-en' + (hasPair ? ' has-zh-pair' : '') + '">' + esc(seed.title) + '</p>' : '')
          + seedResHtml
          + '</div>'
          + '<div class="pill-tabs" aria-label="Time window">' + winTabs + '</div>';
        cvSeed.hidden = false;
      }}
      if (cvResults) {{
        cvResults.innerHTML = scored.length
          ? '<div class="corpus-list">' + scored.slice(0, 40).map(function(x, idx) {{
              var pct = Math.max(10, Math.min(99, Math.round((x.score / Math.max(topScore, 1)) * 95)));
              return cardHtml(x.item, pct, idx + 1, x.shared);
            }}).join('') + '</div>'
          : '<div class="corpus-empty"><p>No similar papers found.</p></div>';
      }}
    }});
  }}

  function route() {{
    var h = (location.hash || '').replace(/^#/, '');
    if ((!h || h === 'latest') && (DATA.dates || []).length) h = 'day/' + DATA.dates[0];
    pendingTarget = '';
    if (corpusView) corpusView.classList.remove('is-visible');
    if (viewer) viewer.style.display = 'block';

    if (h.indexOf('day/') === 0) {{
      var parts = h.slice(4).split('/');
      curMode = 'day';
      curKey = parts[0];
      pendingTarget = parts[1] || '';
      var frag = pendingTarget ? ('#' + pendingTarget) : '';
      syncCalendarAnchor();
      updateSubbarUi();
      viewer.src = 'arXiv_astro_ph_HE_daily_report_' + curKey + '.html' + frag;
      if (pendingTarget && viewer.contentWindow) {{
        try {{
          viewer.contentWindow.postMessage({{type: 'arxiv-scroll-target', targetId: pendingTarget}}, '*');
        }} catch (_e) {{}}
      }}
      return;
    }}
    if (h.indexOf('rollup/') === 0) {{
      var rParts = h.slice(7).split('/');
      curMode = rParts[0] || 'month';
      curKey = rParts[1] || ((DATA.periods[curMode + 's'] || [])[0] || '');
      syncCalendarAnchor();
      updateSubbarUi();
      if (curKey) viewer.src = 'rollups/' + curMode + '-' + curKey + '.html';
      return;
    }}
    if (h === 'starred') {{
      curMode = 'starred';
      curKey = 'Starred';
      updateSubbarUi();
      viewer.src = DATA.starred || 'starred.html';
      return;
    }}
    if (h.indexOf('similar/') === 0) {{
      curMode = 'similar';
      curKey = 'Similar';
      updateSubbarUi();
      viewer.style.display = 'none';
      corpusView.classList.add('is-visible');
      runSimilar(decodeURIComponent(h.slice(8)), 0);
      return;
    }}
    if (h === 'search' || h.indexOf('search/') === 0) {{
      curMode = 'search';
      curKey = 'Search';
      updateSubbarUi();
      viewer.style.display = 'none';
      corpusView.classList.add('is-visible');
      var tail = h.indexOf('search/') === 0 ? h.slice(7) : '';
      if (tail.indexOf('?') === 0) {{
        var params = tail.slice(1).split('&');
        if (cvQ) cvQ.value = '';
        params.forEach(function(pair) {{
          var kv = pair.split('=');
          var k = decodeURIComponent(kv[0] || '');
          var v = decodeURIComponent(kv[1] || '');
          if (k === 'sort' && cvSort) cvSort.value = v;
          if (k === 'topic' && cvTopic) cvTopic.value = v;
          if (k === 'method' && cvMethod) cvMethod.value = v;
          if (k === 'status' && cvStatus) cvStatus.value = v;
          if (k === 'days' && cvDays) cvDays.value = v;
          if (k === 'q' && cvQ) cvQ.value = v;
        }});
      }} else if (tail) {{
        if (cvQ) cvQ.value = decodeURIComponent(tail);
      }}
      runSearch();
    }}
  }}

  applyLang(curLang(), false);
  if (langBtn) {{
    langBtn.addEventListener('click', function() {{
      applyLang(curLang() === 'en' ? 'zh' : 'en', true);
    }});
  }}
  window.addEventListener('storage', function(e) {{
    if (e && e.key === LANG_KEY && (e.newValue === 'zh' || e.newValue === 'en')) {{
      applyLang(e.newValue, false);
    }}
  }});
  applyTheme(curTheme(), false);
  if (themeBtn) {{
    themeBtn.addEventListener('click', function() {{
      applyTheme(curTheme() === 'dark' ? 'light' : 'dark', true);
    }});
  }}
  if (window.matchMedia) {{
    var mql = window.matchMedia('(prefers-color-scheme: dark)');
    if (mql && typeof mql.addEventListener === 'function') {{
      mql.addEventListener('change', function(ev) {{
        if (!storedTheme()) applyTheme(ev.matches ? 'dark' : 'light', false);
      }});
    }}
  }}
  if (viewer) {{
    viewer.addEventListener('load', function() {{
      broadcastTheme(curTheme());
      broadcastLang(curLang());
      if (pendingTarget && viewer.contentWindow) {{
        try {{
          viewer.contentWindow.postMessage({{type: 'arxiv-scroll-target', targetId: pendingTarget}}, '*');
        }} catch (_e) {{}}
      }}
    }});
  }}

  if (sbForm) {{
    sbForm.addEventListener('submit', function(e) {{
      e.preventDefault();
      var qv = sbQ ? sbQ.value.trim() : '';
      location.hash = qv ? ('#search/' + encodeURIComponent(qv)) : '#search';
    }});
  }}
  if (cvFilters) {{
    cvFilters.addEventListener('submit', function(e) {{
      e.preventDefault();
      runSearch();
    }});
  }}
  if (cvReset) {{
    cvReset.addEventListener('click', function(e) {{
      e.preventDefault();
      if (cvQ) cvQ.value = '';
      if (cvDays) cvDays.value = '0';
      if (cvTopic) cvTopic.value = '';
      if (cvMethod) cvMethod.value = '';
      if (cvStatus) cvStatus.value = '';
      if (cvSort) cvSort.value = 'relevance';
      location.hash = '#search';
      runSearch();
    }});
  }}
  document.querySelectorAll('.dim-tab').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      var dim = btn.dataset.dim;
      if (dim === 'day' && (DATA.dates || []).length) location.hash = '#day/' + DATA.dates[0];
      else if (dim && (DATA.periods[dim + 's'] || []).length) location.hash = '#rollup/' + dim + '/' + DATA.periods[dim + 's'][0];
    }});
  }});
  document.querySelectorAll('[data-view]').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      var v = btn.dataset.view;
      if (v === 'search') location.hash = '#search';
      else if (v === 'starred') location.hash = '#starred';
    }});
  }});
  if (calPrev) calPrev.addEventListener('click', function() {{ stepPeriod(1); }});
  if (calNext) calNext.addEventListener('click', function() {{ stepPeriod(-1); }});
  function alignCalPop() {{
    if (!calTrig || typeof calTrig.getBoundingClientRect !== 'function' || !calPop.style) return;
    var r = calTrig.getBoundingClientRect();
    var vw = window.innerWidth || 1024;
    if (r.left + 310 > vw - 12 && r.right > 310) {{
      calPop.style.left = 'auto';
      calPop.style.right = '0';
      if (calPop.style.setProperty) calPop.style.setProperty('--pop-origin', 'top right');
    }} else {{
      calPop.style.left = '0';
      calPop.style.right = 'auto';
      if (calPop.style.setProperty) calPop.style.setProperty('--pop-origin', 'top left');
    }}
  }}
  if (calTrig) {{
    calTrig.addEventListener('click', function(e) {{
      e.stopPropagation();
      var open = calPop.hidden;
      if (open) {{ renderPopover(); alignCalPop(); calPop.hidden = false; calTrig.setAttribute('aria-expanded', 'true'); }}
      else {{ calPop.hidden = true; calTrig.setAttribute('aria-expanded', 'false'); }}
    }});
  }}
  if (calPop) calPop.addEventListener('click', function(e) {{ e.stopPropagation(); }});
  document.addEventListener('click', function(e) {{
    if (calPop && !calPop.hidden && calWrap && !calWrap.contains(e.target)) {{
      calPop.hidden = true;
      if (calTrig) calTrig.setAttribute('aria-expanded', 'false');
    }}
  }});
  document.addEventListener('keydown', function(e) {{
    if (e.key === 'Escape' && calPop && !calPop.hidden) {{
      calPop.hidden = true;
      if (calTrig) {{
        calTrig.setAttribute('aria-expanded', 'false');
        if (typeof calTrig.focus === 'function') calTrig.focus();
      }}
      return;
    }}
    if (!e.metaKey && !e.ctrlKey && !e.altKey && !e.shiftKey && (e.key === '/' || e.code === 'Slash')) {{
      var act = document.activeElement;
      var tag = act ? act.tagName : '';
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (act && act.isContentEditable)) return;
      if (sbQ) {{ e.preventDefault(); if (typeof window.focus === 'function') window.focus(); sbQ.focus(); sbQ.select(); }}
    }}
  }});
  window.addEventListener('message', function(e) {{
    var msg = e && e.data;
    if (msg && msg.type === 'arxiv-focus-search' && sbQ) {{
      if (typeof window.focus === 'function') window.focus();
      sbQ.focus();
      sbQ.select();
    }}
  }});
  [cvQ, cvDays, cvTopic, cvMethod, cvStatus, cvSort].forEach(function(el) {{
    if (!el) return;
    el.addEventListener('input', runSearch);
    el.addEventListener('change', runSearch);
  }});
  if (cvSeed) {{
    cvSeed.addEventListener('click', function(e) {{
      var btn = e.target.closest ? e.target.closest('[data-sim-days]') : null;
      if (btn && curSimPid) {{
        runSimilar(curSimPid, parseInt(btn.dataset.simDays, 10) || 0);
      }}
    }});
  }}
  if (cvResults) {{
    cvResults.addEventListener('click', function(e) {{
      var starBtn = e.target.closest ? e.target.closest('.corpus-star-btn') : null;
      if (starBtn) {{
        var card = starBtn.closest('.corpus-card');
        if (card) {{
          try {{
            var d = JSON.parse(card.dataset.paper || '{{}}');
            var base = 'arxiv-report:' + (d.reportDate || 'corpus') + ':' + (d.arxivId || 'paper');
            var nowStar = localStorage.getItem(base + ':starred') === '1';
            if (nowStar) {{ localStorage.removeItem(base + ':starred'); }}
            else {{
              localStorage.setItem(base + ':starred', '1');
              localStorage.setItem(base + ':paper', JSON.stringify(d));
            }}
            card.classList.toggle('is-starred', !nowStar);
            starBtn.classList.toggle('is-active', !nowStar);
            starBtn.innerHTML = !nowStar ? CARD_ICONS.starFilled : CARD_ICONS.star;
            starBtn.title = !nowStar ? 'Remove star' : 'Mark as starred';
          }} catch (_e) {{}}
        }}
        return;
      }}
      var copyBtn = e.target.closest ? e.target.closest('.corpus-copy-btn') : null;
      if (copyBtn) {{
        var cCard = copyBtn.closest('.corpus-card');
        if (cCard) {{
          try {{
            var cd = JSON.parse(cCard.dataset.paper || '{{}}');
            var md = formatMarkdown(cd);
            var oldHtml = copyBtn.innerHTML;
            function done() {{
              copyBtn.innerHTML = CARD_ICONS.check;
              showToast('Copied Markdown');
              setTimeout(function() {{ copyBtn.innerHTML = oldHtml; }}, 1400);
            }}
            if (navigator.clipboard && window.isSecureContext) {{
              navigator.clipboard.writeText(md).then(done);
            }} else {{
              var ta = document.createElement('textarea');
              ta.value = md;
              document.body.appendChild(ta);
              ta.select();
              document.execCommand('copy');
              ta.remove();
              done();
            }}
          }} catch (_e) {{}}
        }}
        return;
      }}
    }});
  }}
  window.addEventListener('hashchange', route);
  route();
}})();
</script>
</body>
</html>"""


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
    _export_style_css(target_out)
    dates = _export_daily_reports(reports_dir, target_out, resolved_db)
    _export_starred_page(target_out)
    periods = _export_rollups(target_out, resolved_db, resolved_title)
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
