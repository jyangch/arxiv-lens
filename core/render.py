"""HTML rendering: wrap the LLM-generated body content in a styled standalone document."""

from contextlib import suppress
import datetime
from html import escape as _html_escape
import json
import os
import re
import sqlite3
from urllib.parse import quote_plus
import warnings

from core import config, topics
from core.citations import build_citation_url, get_citation_map
from core.corpus import get_status_map
from core.fragments import (
    extract_bare_arxiv_id,
    extract_fragment_from_report_html,
    finalize_fragment,
    hash_digest_revision,
    iter_paper_item_spans,
    load_fragment,
    parse_fragment,
    save_fragment,
    strip_paper_tags,
    sync_card_status_badge,
)
from core.io_utils import (
    atomic_write_text,
    build_report_path,
    get_cache_namespace_prefix,
    list_report_dates,
    parse_iso_date,
    resolve_db_path,
    safe_inline_json,
)
from core.objects import extract_objects
from core.pub_status import normalize_status_label
from core.ui_assets import (
    FONT_DISPLAY,
    FONT_MONO,
    FONT_SANS,
    FONT_SERIF,
    GOOGLE_FONTS_HREF,
    render_shared_polish_css,
    render_topic_chip_css,
    render_ui_overlay_css,
    render_ui_overlay_js,
)

# LLM sometimes splits the tag, e.g. `[Theory</span><span class="method-tag">]</span>`
_METHOD_TAG_RE = re.compile(
    r'<span class="method-tag">\s*\[?\s*([A-Za-z]+)\s*\]?\s*</span>'
    r'(?:\s*<span class="method-tag">\s*\]\s*</span>|\])?'
)
_EXTERNAL_ANCHOR_RE = re.compile(
    r'<a\b(?P<attrs>[^>]*?\bhref=(?P<q>["\'])(?P<href>https?://[^"\']+)(?P=q)[^>]*)>',
    re.IGNORECASE,
)
_HTTP_ARXIV_RE = re.compile(r'^http://(?:export\.)?arxiv\.org/', re.IGNORECASE)
_HAS_TARGET_RE = re.compile(r'\btarget\s*=', re.IGNORECASE)
_HAS_REL_RE = re.compile(r'\brel\s*=', re.IGNORECASE)


def normalize_method_tags(html: str) -> str:
    """Rewrite method tags into canonical ``<span class="method-tag">[Tag]</span>``."""
    return _METHOD_TAG_RE.sub(r'<span class="method-tag">[\1]</span>', html)


def _normalize_external_links(fragment_html: str) -> str:
    """Upgrade arXiv HTTP links to HTTPS and ensure external links open in a new tab.

    Prevents ``arxiv.org`` and other external hosts from navigating inside the
    embedded report ``<iframe>``, where ``X-Frame-Options`` blocks loading.
    """

    def _rewrite(match: re.Match[str]) -> str:
        attrs = match.group('attrs')
        href = match.group('href')
        upgraded = _HTTP_ARXIV_RE.sub('https://arxiv.org/', href)
        if upgraded != href:
            attrs = attrs.replace(href, upgraded, 1)
        if not _HAS_TARGET_RE.search(attrs):
            attrs += ' target="_blank"'
        if not _HAS_REL_RE.search(attrs):
            attrs += ' rel="noopener noreferrer"'
        return f'<a{attrs}>'

    return _EXTERNAL_ANCHOR_RE.sub(_rewrite, fragment_html)


def _sanitize_html_comment(value: str) -> str:
    """Strip comment-terminating dashes before embedding text in an HTML comment."""
    return str(value or '').replace('--', '-').replace('>', '').strip()


def _render_head_init_script() -> str:
    """Return a synchronous ``<head>`` init script to prevent theme/lang/frame FOUC."""
    baked_lang = 'en' if config.DEFAULT_LANG == 'en' else 'zh'
    return (
        '<script data-role="head-init">'
        '(function(){'
        'var r=document.documentElement;'
        f'var d=(window.__ARXIV_DEFAULT_LANG__==="en"||window.__ARXIV_DEFAULT_LANG__==="zh")'
        f'?window.__ARXIV_DEFAULT_LANG__:"{baked_lang}";'
        'window.__ARXIV_DEFAULT_LANG__=d;'
        'r.setAttribute("data-lang",d);'
        'r.lang=d==="en"?"en":"zh-CN";'
        'try{'
        'if(window.self!==window.top)r.classList.add("in-frame");'
        'var t=localStorage.getItem("arxiv-report:theme");'
        'if(t==="light"||t==="dark"){'
        'r.setAttribute("data-theme",t);'
        'var m=document.querySelector(\'meta[name="color-scheme"]\');'
        'if(m)m.setAttribute("content",t);'
        '}'
        'var l=localStorage.getItem("arxiv-report:lang");'
        'if(l==="en"||l==="zh"){'
        'r.setAttribute("data-lang",l);'
        'r.lang=l==="en"?"en":"zh-CN";'
        '}'
        '}catch(_e){}'
        '})();'
        '</script>'
    )


def _render_theme_tokens_css() -> str:
    """Return shared light and dark CSS custom property definitions."""
    dark_tokens = (
        '    color-scheme: dark;\n'
        '    --bg: #0b0d11;\n'
        '    --surface: #14171f;\n'
        '    --surface-alt: #1c202b;\n'
        '    --text: #dde2ea;\n'
        '    --text-bright: #f4f6fa;\n'
        '    --text-muted: #9aa4b4;\n'
        '    --text-dim: #8893a5;\n'
        '    --title-en: #cbd4e1;\n'
        '    --primary: #68a6f8;\n'
        '    --primary-soft: rgba(104, 166, 248, 0.14);\n'
        '    --highlight: #fbbf24;\n'
        '    --highlight-bg: rgba(251, 191, 36, 0.06);\n'
        '    --highlight-pill: rgba(251, 191, 36, 0.16);\n'
        '    --highlight-border: rgba(251, 191, 36, 0.28);\n'
        '    --obsidian-bg: rgba(139, 92, 246, 0.16);\n'
        '    --obsidian-fg: #c4b5fd;\n'
        '    --obsidian-border: rgba(196, 181, 253, 0.35);\n'
        '    --accent: #6ee7a3;\n'
        '    --danger: #f87171;\n'
        '    --status-published-bg: rgba(110, 231, 163, 0.15);\n'
        '    --status-published-fg: #6ee7a3;\n'
        '    --status-accepted-bg: rgba(104, 166, 248, 0.16);\n'
        '    --status-accepted-fg: #68a6f8;\n'
        '    --status-submitted-bg: rgba(140, 150, 165, 0.16);\n'
        '    --status-submitted-fg: #a1a8b0;\n'
        '    --border: rgba(255, 255, 255, 0.08);\n'
        '    --border-strong: rgba(255, 255, 255, 0.16);\n'
        '    --card-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.04), 0 4px 18px rgba(0, 0, 0, 0.28);\n'
        '    --card-shadow-hover: inset 0 1px 0 rgba(255, 255, 255, 0.06), 0 8px 28px rgba(0, 0, 0, 0.4);\n'
        '    --link: #79b8ff;\n'
        '    --scrollbar-thumb: #6f798a;\n'
    )
    media_dark = '\n'.join(f'    {line}' for line in dark_tokens.splitlines())
    return (
        ':root {\n'
        '    color-scheme: light dark;\n'
        '    --bg: #f5f5f7;\n'
        '    --surface: #ffffff;\n'
        '    --surface-alt: #f0f1f4;\n'
        '    --text: #22262e;\n'
        '    --text-bright: #111318;\n'
        '    --text-muted: #525965;\n'
        '    --text-dim: #606874;\n'
        '    --title-en: #333c4a;\n'
        '    --primary: #1858a8;\n'
        '    --primary-soft: rgba(24, 88, 168, 0.09);\n'
        '    --highlight: #92400e;\n'
        '    --highlight-bg: #fbf9f3;\n'
        '    --highlight-pill: rgba(217, 119, 6, 0.13);\n'
        '    --highlight-border: rgba(180, 83, 9, 0.22);\n'
        '    --obsidian-bg: #f4f0ff;\n'
        '    --obsidian-fg: #6d28d9;\n'
        '    --obsidian-border: #d7c7fd;\n'
        '    --accent: #166534;\n'
        '    --danger: #dc2626;\n'
        '    --status-published-bg: rgba(22, 101, 52, 0.10);\n'
        '    --status-published-fg: #166534;\n'
        '    --status-accepted-bg: rgba(24, 88, 168, 0.10);\n'
        '    --status-accepted-fg: #1858a8;\n'
        '    --status-submitted-bg: var(--surface-alt);\n'
        '    --status-submitted-fg: #525965;\n'
        '    --border: rgba(15, 23, 42, 0.08);\n'
        '    --border-strong: rgba(15, 23, 42, 0.15);\n'
        '    --card-shadow: 0 1px 2px rgba(15, 23, 42, 0.04), 0 6px 20px rgba(15, 23, 42, 0.03);\n'
        '    --card-shadow-hover: 0 2px 6px rgba(15, 23, 42, 0.05), 0 10px 28px rgba(15, 23, 42, 0.055);\n'
        '    --link: #1858a8;\n'
        '    --scrollbar-thumb: #7b8391;\n'
        '    --ease-out: cubic-bezier(0.23, 1, 0.32, 1);\n'
        '    --dur-press: 140ms;\n'
        '    --dur-popover: 170ms;\n'
        '    --dur-popover-out: 120ms;\n'
        '}\n'
        ':root[data-theme="light"] {\n'
        '    color-scheme: light;\n'
        '}\n'
        ':root[data-theme="dark"] {\n'
        f'{dark_tokens}'
        '}\n'
        '@media (prefers-color-scheme: dark) {\n'
        '    :root:not([data-theme="light"]) {\n'
        f'{media_dark}\n'
        '    }\n'
        '}'
    )


def _render_shared_card_js() -> str:
    """Return shared JS helpers used by both daily reports and ``starred.html``."""
    return r"""function normalizeText(value) {
    return (value || '').toLowerCase().replace(/\s+/g, ' ').trim();
}

function escapeRegExp(value) {
    return String(value || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function isSafeHref(href) {
    const clean = String(href || '').trim();
    if (!clean) return false;
    return /^(?:https?:\/\/|\/|#|index\.html#)/i.test(clean);
}

function getPostMessageOrigin() {
    if (typeof window !== 'undefined' && window.location && window.location.origin && window.location.origin !== 'null') {
        return window.location.origin;
    }
    return '*';
}

function isTrustedMessageOrigin(event) {
    if (!event) return false;
    if (typeof window === 'undefined' || !window.location) return true;
    const own = window.location.origin;
    if (!own || own === 'null') {
        return !event.origin || event.origin === 'null';
    }
    return event.origin === own;
}

function normalizeStatusLabel(label) {
    const s = String(label || '').trim();
    if (!s) return '';
    if (s.includes('Published') || s.includes('Accepted') || s.includes('Submitted')) return s;
    const mPub = s.match(/^(.+?)\s*已发表$/);
    if (mPub) return 'Published (' + mPub[1].trim() + ')';
    const mAcc = s.match(/^(.+?)\s*已接收$/);
    if (mAcc) return 'Accepted (' + mAcc[1].trim() + ')';
    const mSub = s.match(/^(.+?)\s*已投稿$/);
    if (mSub) return 'Submitted (' + mSub[1].trim() + ')';
    if (s === '已发表') return 'Published';
    if (s === '已接收') return 'Accepted';
    if (s === '已投稿') return 'Submitted';
    return s;
}

function iconSvg(name) {
    const icons = {
        star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
        'star-filled': '<svg class="is-filled" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
        bookmark: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5h10a1 1 0 0 1 1 1v15l-6-3.3-6 3.3v-15a1 1 0 0 1 1-1z"/></svg>',
        'bookmark-filled': '<svg class="is-filled" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5h10a1 1 0 0 1 1 1v15l-6-3.3-6 3.3v-15a1 1 0 0 1 1-1z"/></svg>',
        copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1"/></svg>',
        check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 13l4 4L19 7"/></svg>',
        similar: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 10.9l7.4-3.8"/><path d="M8.3 13.1l7.4 3.8"/></svg>'
    };
    return icons[name] || '';
}

function setButtonIcon(btn, name) {
    btn.innerHTML = iconSvg(name);
}

function extractMethodParts(method, methodTag) {
    const rawMethod = String(method || '').trim();
    const rawTag = String(methodTag || '').trim().replace(/^\[|\]$/g, '').trim();
    const m = rawMethod.match(/^\s*\[([A-Za-z][A-Za-z0-9_-]*)\]\s*/);
    if (m) {
        const extracted = m[1];
        let rest = rawMethod.slice(m[0].length).trim();
        const dup = rest.match(/^\s*\[([A-Za-z][A-Za-z0-9_-]*)\]\s*/);
        if (dup && dup[1].toLowerCase() === extracted.toLowerCase()) {
            rest = rest.slice(dup[0].length).trim();
        }
        const finalTag = rawTag || extracted;
        return {tag: finalTag, body: rest ? '[' + finalTag + '] ' + rest : '[' + finalTag + ']'};
    }
    if (rawTag && rawMethod) return {tag: rawTag, body: '[' + rawTag + '] ' + rawMethod};
    return {tag: rawTag, body: rawMethod};
}

function buildObsidianMarkdownFromData(data, note) {
    const isEn = typeof currentReportLang === 'function' && currentReportLang() === 'en';
    const arxivId = String(data.arxivId || '').trim();
    const url = String(data.url || '').trim();
    const titleEn = String(data.titleEn || data.titleZh || '').trim() || 'Unknown';
    const authorsRaw = String(data.authors || '').trim();
    const qText = isEn ? (data.questionEn || data.question || '') : (data.question || data.questionEn || '');
    const mRaw = isEn ? (data.methodEn || data.method || '') : (data.method || data.methodEn || '');
    const rText = isEn ? (data.resultEn || data.result || '') : (data.result || data.resultEn || '');
    const cText = isEn ? (data.caveatEn || data.caveat || '') : (data.caveat || data.caveatEn || '');
    const summaryText = String(data.summary || '').trim();
    const methodParts = extractMethodParts(mRaw, data.methodTag);
    const noteText = String(note || '').trim();

    const lines = [
        titleEn,
        '',
        '[arXiv:' + (arxivId || 'Unknown') + '](' + url + ')',
        '',
        (isEn ? '**Authors:** ' : '**作者：** ') + (authorsRaw || 'Unknown'),
        ''
    ];
    const analysis = [];
    if (qText) analysis.push((isEn ? '**Research Question:** ' : '**研究问题：** ') + qText);
    if (methodParts.body) analysis.push((isEn ? '**Method:** ' : '**研究方法：** ') + methodParts.body);
    if (rText) analysis.push((isEn ? '**Results:** ' : '**研究结果：** ') + rText);
    if (cText) analysis.push((isEn ? '**Limitations & Next Steps:** ' : '**潜在不足与延伸方向：** ') + cText);
    if (!analysis.length && summaryText) {
        analysis.push((isEn ? '**Abstract:** ' : '**摘要：** ') + summaryText);
    }
    if (analysis.length) lines.push(analysis.join('\n'));
    if (noteText) lines.push('', '---', '', (isEn ? '**Personal Note:** ' : '**个人备注：** ') + noteText);
    return lines.join('\n') + '\n';
}

function fallbackCopyText(value) {
    const area = document.createElement('textarea');
    area.value = value;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.left = '-9999px';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    if (!ok) throw new Error('copy command failed');
}

function copyText(value, btn) {
    const done = function() {
        const old = btn.innerHTML;
        setButtonIcon(btn, 'check');
        if (typeof window !== 'undefined' && window.ArxivUI) {
            window.ArxivUI.toast('Copied Markdown', { kind: 'success' });
        }
        setTimeout(function() { btn.innerHTML = old; }, 1500);
    };
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(value).then(done).catch(function() {
            fallbackCopyText(value);
            done();
        });
    } else {
        fallbackCopyText(value);
        done();
    }
}"""


def _format_report_date_label(date_str: str) -> str:
    """Format an ISO ``YYYY-MM-DD`` report date as ``Dec 14, 2026``."""
    try:
        dt = datetime.date.fromisoformat(date_str)
        return f'{dt:%b} {dt.day}, {dt:%Y}'
    except ValueError:
        return date_str


def _render_lang_toggle_button_html() -> str:
    """Return the standalone content-language toggle button markup."""
    return (
        '<button id="standalone-lang-toggle" type="button" '
        'class="lang-toggle-btn standalone-lang-btn" '
        'title="Switch content language (中文 / EN)" '
        'aria-label="Switch content language">'
        '<span class="lang-opt" data-lang-opt="zh">中</span>'
        '<span class="lang-opt" data-lang-opt="en">EN</span>'
        '</button>'
    )


def _render_theme_toggle_button_html() -> str:
    """Return the standalone light/dark theme toggle button markup."""
    return (
        '<button id="standalone-theme-toggle" type="button" '
        'class="theme-toggle-btn standalone-theme-btn" '
        'title="Toggle theme" aria-label="Toggle color theme">'
        '<svg class="ico-sun" viewBox="0 0 24 24" fill="none" aria-hidden="true">'
        '<circle cx="12" cy="12" r="4" stroke="currentColor" stroke-width="1.8" />'
        '<path d="M12 2.5v2.2M12 19.3v2.2M4.7 4.7l1.6 1.6M17.7 17.7l1.6 1.6'
        'M2.5 12h2.2M19.3 12h2.2M4.7 19.3l1.6-1.6M17.7 6.3l1.6-1.6" '
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />'
        '</svg>'
        '<svg class="ico-moon" viewBox="0 0 24 24" fill="none" aria-hidden="true">'
        '<path d="M20.2 14.5A8.5 8.5 0 0 1 9.5 3.8a8.5 8.5 0 1 0 10.7 10.7z" '
        'stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" />'
        '</svg>'
        '</button>'
    )


def _render_bilingual_report_css(*, include_highlights: bool = True) -> str:
    """Return pair-aware bilingual display CSS for rendered reports and starred pages."""
    hl_css = ''
    if include_highlights:
        hl_css = (
            ':root:not([data-lang="en"]) .highlight-box p.hl-en.has-hl-pair { display: none; }\n'
            ':root[data-lang="en"] .highlight-box p.hl-zh.has-hl-pair { display: none; }\n'
        )
    return (
        '.standalone-lang-btn {\n'
        '    display: inline-flex;\n'
        '    align-items: center;\n'
        '    height: 32px;\n'
        '    padding: 2px;\n'
        '    gap: 2px;\n'
        '    border: 1px solid var(--border);\n'
        '    border-radius: 8px;\n'
        '    background: var(--surface);\n'
        '    color: var(--text-muted);\n'
        '    cursor: pointer;\n'
        '    font-family: inherit;\n'
        '    font-size: 0.74rem;\n'
        '    font-weight: 600;\n'
        '    line-height: 1;\n'
        '    transition: border-color 0.15s, background 0.15s;\n'
        '}\n'
        '.standalone-lang-btn:hover { border-color: var(--primary); }\n'
        '.standalone-lang-btn .lang-opt {\n'
        '    display: inline-flex;\n'
        '    align-items: center;\n'
        '    justify-content: center;\n'
        '    height: 26px;\n'
        '    padding: 0 7px;\n'
        '    border-radius: 6px;\n'
        '    color: var(--text-muted);\n'
        '    transition: background 0.15s, color 0.15s;\n'
        '}\n'
        ':root:not([data-lang="en"]) .standalone-lang-btn .lang-opt[data-lang-opt="zh"],\n'
        ':root[data-lang="en"] .standalone-lang-btn .lang-opt[data-lang-opt="en"] {\n'
        '    background: var(--primary-soft);\n'
        '    color: var(--primary);\n'
        '    font-weight: 700;\n'
        '}\n'
        '.standalone-theme-btn {\n'
        '    display: inline-flex;\n'
        '    align-items: center;\n'
        '    justify-content: center;\n'
        '    width: 32px;\n'
        '    height: 32px;\n'
        '    padding: 0;\n'
        '    border: 1px solid var(--border);\n'
        '    border-radius: 8px;\n'
        '    background: var(--surface);\n'
        '    color: var(--text-muted);\n'
        '    cursor: pointer;\n'
        '    transition: border-color 0.15s, color 0.15s, background 0.15s;\n'
        '}\n'
        '.standalone-theme-btn:hover {\n'
        '    border-color: var(--primary);\n'
        '    color: var(--primary);\n'
        '    background: var(--primary-soft);\n'
        '}\n'
        '.standalone-theme-btn svg { width: 16px; height: 16px; display: block; }\n'
        '.standalone-theme-btn .ico-sun { display: none; }\n'
        '.standalone-theme-btn .ico-moon { display: block; }\n'
        ':root[data-theme="dark"] .standalone-theme-btn .ico-sun { display: block; }\n'
        ':root[data-theme="dark"] .standalone-theme-btn .ico-moon { display: none; }\n'
        '@media (prefers-color-scheme: dark) {\n'
        '    :root:not([data-theme="light"]) .standalone-theme-btn .ico-sun { display: block; }\n'
        '    :root:not([data-theme="light"]) .standalone-theme-btn .ico-moon { display: none; }\n'
        '}\n'
        'html.in-frame .standalone-lang-btn, html.in-frame .standalone-theme-btn { display: none; }\n'
        '@media print { .standalone-lang-btn, .standalone-theme-btn { display: none; } }\n'
        f'{hl_css}'
        ':root:not([data-lang="en"]) .paper-item.has-title-pair p.p-title-en { display: none; }\n'
        ':root[data-lang="en"] .paper-item.has-title-pair p.p-title-zh { display: none; }\n'
        ':root[data-lang="en"] .paper-item p.p-title-en {\n'
        '    margin: 4px 0 8px;\n'
        '    font-size: 1.20em;\n'
        '    font-weight: 600;\n'
        '    line-height: 1.38;\n'
        '    color: var(--text-bright);\n'
        '}\n'
        ':root:not([data-lang="en"]) .paper-item p.p-field-en.has-zh-pair { display: none; }\n'
        ':root[data-lang="en"] .paper-item p.has-en-pair { display: none; }\n'
        '.paper-item .method-tag-en { margin: 0 2px 0 6px; }\n'
        ':root[data-lang="en"] .paper-item p:not(.has-en-pair) > strong[data-en-label]:not(.sr-only-label) {\n'
        '    font-size: 0;\n'
        '}\n'
        ':root[data-lang="en"] .paper-item p:not(.has-en-pair) > strong[data-en-label]:not(.sr-only-label)::before {\n'
        '    content: attr(data-en-label) ": ";\n'
        '    font-size: 1rem;\n'
        '    font-weight: 700;\n'
        '}'
    )


def _render_bilingual_report_js() -> str:
    """Return JS helpers syncing bilingual language across standalone and iframe views."""
    return """\
function currentReportLang() {
    try {
        const saved = localStorage.getItem('arxiv-report:lang');
        if (saved === 'en' || saved === 'zh') return saved;
    } catch (err) {}
    if (typeof document !== 'undefined' && document.documentElement && document.documentElement.getAttribute) {
        const attr = document.documentElement.getAttribute('data-lang');
        if (attr === 'en' || attr === 'zh') return attr;
    }
    if (typeof window !== 'undefined' && (window.__ARXIV_DEFAULT_LANG__ === 'en' || window.__ARXIV_DEFAULT_LANG__ === 'zh')) {
        return window.__ARXIV_DEFAULT_LANG__;
    }
    return 'zh';
}
function syncReportLangUi(lang) {
    if (typeof document === 'undefined') return;
    if (document.querySelectorAll) {
        document.querySelectorAll('.highlight-box h3').forEach(function(h) {
            const role = h.getAttribute ? h.getAttribute('data-lang-role') : '';
            const txt = (h.textContent || '').trim();
            if (role === 'hl-heading' || txt === '今日重点' || txt === "Today's Highlights") {
                if (h.setAttribute) h.setAttribute('data-lang-role', 'hl-heading');
                h.textContent = lang === 'en' ? "Today's Highlights" : '今日重点';
            }
        });
    }
    const btn = document.getElementById ? document.getElementById('standalone-lang-toggle') : null;
    if (btn) {
        btn.classList.toggle('is-en', lang === 'en');
        if (btn.setAttribute) {
            btn.setAttribute('aria-pressed', lang === 'en' ? 'true' : 'false');
            btn.title = lang === 'en'
                ? 'Switch content language to Chinese (中文)'
                : 'Switch content language to English (EN)';
        }
    }
}
function applyReportLang(lang, persist) {
    const norm = lang === 'en' ? 'en' : 'zh';
    if (typeof document !== 'undefined' && document.documentElement && document.documentElement.setAttribute) {
        document.documentElement.setAttribute('data-lang', norm);
        document.documentElement.lang = norm === 'en' ? 'en' : 'zh-CN';
    }
    if (persist) {
        try { localStorage.setItem('arxiv-report:lang', norm); } catch (err) {}
    }
    syncReportLangUi(norm);
}
function currentReportTheme() {
    try {
        const saved = localStorage.getItem('arxiv-report:theme');
        if (saved === 'light' || saved === 'dark') return saved;
    } catch (err) {}
    if (typeof document !== 'undefined' && document.documentElement && document.documentElement.getAttribute) {
        const attr = document.documentElement.getAttribute('data-theme');
        if (attr === 'light' || attr === 'dark') return attr;
    }
    if (typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
        return 'dark';
    }
    return 'light';
}
function syncReportThemeButton() {
    const tbtn = (typeof document !== 'undefined' && document.getElementById)
        ? document.getElementById('standalone-theme-toggle')
        : null;
    if (tbtn && tbtn.setAttribute) {
        const effective = currentReportTheme();
        tbtn.setAttribute('aria-pressed', effective === 'dark' ? 'true' : 'false');
        tbtn.title = effective === 'dark' ? 'Switch to Light Theme' : 'Switch to Dark Theme';
    }
}
function applyReportTheme(theme, persist) {
    const explicit = theme === 'dark' || theme === 'light' ? theme : '';
    if (typeof document !== 'undefined' && document.documentElement) {
        if (explicit && document.documentElement.setAttribute) {
            document.documentElement.setAttribute('data-theme', explicit);
        } else if (!explicit && document.documentElement.removeAttribute) {
            document.documentElement.removeAttribute('data-theme');
        }
    }
    const meta = (typeof document !== 'undefined' && document.querySelector)
        ? document.querySelector('meta[name="color-scheme"]')
        : null;
    if (meta && meta.setAttribute) meta.setAttribute('content', explicit || 'light dark');
    if (persist) {
        try {
            if (explicit) localStorage.setItem('arxiv-report:theme', explicit);
            else localStorage.removeItem('arxiv-report:theme');
        } catch (err) {}
    }
    syncReportThemeButton();
}
function initStandaloneLangUi() {
    applyReportLang(currentReportLang(), false);
    syncReportThemeButton();
    const btn = (typeof document !== 'undefined' && document.getElementById)
        ? document.getElementById('standalone-lang-toggle')
        : null;
    if (btn && btn.addEventListener && !(btn.dataset && btn.dataset.langBound === '1')) {
        if (btn.dataset) btn.dataset.langBound = '1';
        btn.addEventListener('click', function() {
            applyReportLang(currentReportLang() === 'en' ? 'zh' : 'en', true);
        });
    }
    const tbtn = (typeof document !== 'undefined' && document.getElementById)
        ? document.getElementById('standalone-theme-toggle')
        : null;
    if (tbtn && tbtn.addEventListener && !(tbtn.dataset && tbtn.dataset.themeBound === '1')) {
        if (tbtn.dataset) tbtn.dataset.themeBound = '1';
        syncReportThemeButton();
        tbtn.addEventListener('click', function() {
            applyReportTheme(currentReportTheme() === 'dark' ? 'light' : 'dark', true);
        });
    }
    if (typeof window !== 'undefined' && window.addEventListener && !window.__arxivLangStorageBound) {
        window.__arxivLangStorageBound = true;
        window.addEventListener('storage', function(e) {
            if (e && e.key === 'arxiv-report:lang') {
                applyReportLang(e.newValue === 'en' ? 'en' : 'zh', false);
            }
            if (e && e.key === 'arxiv-report:theme') {
                applyReportTheme(e.newValue === 'light' || e.newValue === 'dark' ? e.newValue : '', false);
            }
        });
        if (window.matchMedia) {
            const mq = window.matchMedia('(prefers-color-scheme: dark)');
            if (mq && mq.addEventListener) {
                mq.addEventListener('change', function() { syncReportThemeButton(); });
            }
        }
    }
}"""


def _render_search_highlight_css() -> str:
    """Return light and dark highlight styles for in-page search matches."""
    return (
        '::highlight(report-search) {\n'
        '    background-color: rgba(250, 204, 21, 0.42);\n'
        '    color: inherit;\n'
        '}\n'
        ':root[data-theme="dark"] ::highlight(report-search) {\n'
        '    background-color: rgba(250, 204, 21, 0.30);\n'
        '    color: inherit;\n'
        '}\n'
        '@media (prefers-color-scheme: dark) {\n'
        '    :root:not([data-theme="light"]) ::highlight(report-search) {\n'
        '        background-color: rgba(250, 204, 21, 0.30);\n'
        '        color: inherit;\n'
        '    }\n'
        '}\n'
        'mark.search-hit {\n'
        '    background: rgba(250, 204, 21, 0.42);\n'
        '    color: inherit;\n'
        '    padding: 0 1px;\n'
        '    border-radius: 3px;\n'
        '}\n'
        ':root[data-theme="dark"] mark.search-hit {\n'
        '    background: rgba(250, 204, 21, 0.30);\n'
        '}\n'
        '@media (prefers-color-scheme: dark) {\n'
        '    :root:not([data-theme="light"]) mark.search-hit {\n'
        '        background: rgba(250, 204, 21, 0.30);\n'
        '    }\n'
        '}'
    )


def _render_search_highlight_js() -> str:
    """Return zero-DOM-mutation search keyword highlighting helper with mark fallback."""
    return r"""function clearFallbackMarks() {
    if (typeof document === 'undefined' || !document.querySelectorAll) return;
    const marks = document.querySelectorAll('mark.search-hit');
    if (!marks.length) return;
    const parents = new Set();
    marks.forEach(function(mark) {
        const parent = mark.parentNode;
        if (!parent) return;
        parent.replaceChild(document.createTextNode(mark.textContent || ''), mark);
        parents.add(parent);
    });
    parents.forEach(function(p) {
        if (p.normalize) p.normalize();
    });
}
function updateSearchHighlights(rawQuery) {
    const hasCssHighlights = typeof CSS !== 'undefined'
        && CSS
        && CSS.highlights
        && typeof Highlight === 'function';
    if (hasCssHighlights) {
        CSS.highlights.delete('report-search');
    } else {
        clearFallbackMarks();
    }
    if (typeof document === 'undefined' || !document.createTreeWalker) return;
    const q = String(rawQuery || '').toLowerCase().replace(/\s+/g, ' ').trim();
    if (!q) return;
    const escaped = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&').replace(/\s+/g, '\\s+');
    let rx;
    try {
        rx = new RegExp(escaped, 'gi');
    } catch (_err) {
        return;
    }
    const roots = [];
    document.querySelectorAll('.highlight-box, .paper-item:not(.is-hidden)').forEach(function(el) {
        roots.push(el);
    });
    const showText = typeof NodeFilter !== 'undefined' ? NodeFilter.SHOW_TEXT : 4;
    if (hasCssHighlights && document.createRange) {
        const ranges = [];
        roots.forEach(function(root) {
            const walker = document.createTreeWalker(root, showText);
            let node;
            while ((node = walker.nextNode())) {
                const parent = node.parentElement;
                if (!parent) continue;
                if (parent.closest && parent.closest('.paper-actions, .sr-only-label, script, style, svg')) {
                    continue;
                }
                const text = node.nodeValue || '';
                if (!text.trim()) continue;
                rx.lastIndex = 0;
                let m;
                while ((m = rx.exec(text)) !== null) {
                    if (!m[0]) break;
                    const range = document.createRange();
                    range.setStart(node, m.index);
                    range.setEnd(node, m.index + m[0].length);
                    ranges.push(range);
                }
            }
        });
        if (ranges.length) {
            CSS.highlights.set('report-search', new Highlight(...ranges));
        }
        return;
    }
    roots.forEach(function(root) {
        const walker = document.createTreeWalker(root, showText);
        const nodes = [];
        let node;
        while ((node = walker.nextNode())) {
            const parent = node.parentElement;
            if (!parent) continue;
            if (parent.closest && parent.closest('.paper-actions, .sr-only-label, script, style, svg, mark.search-hit')) {
                continue;
            }
            const text = node.nodeValue || '';
            rx.lastIndex = 0;
            if (text.trim() && rx.test(text)) nodes.push(node);
        }
        nodes.forEach(function(textNode) {
            const text = textNode.nodeValue || '';
            const frag = document.createDocumentFragment();
            let last = 0;
            rx.lastIndex = 0;
            let m;
            while ((m = rx.exec(text)) !== null) {
                if (!m[0]) break;
                if (m.index > last) {
                    frag.appendChild(document.createTextNode(text.slice(last, m.index)));
                }
                const mark = document.createElement('mark');
                mark.className = 'search-hit';
                mark.textContent = m[0];
                frag.appendChild(mark);
                last = m.index + m[0].length;
            }
            if (last < text.length) {
                frag.appendChild(document.createTextNode(text.slice(last)));
            }
            if (textNode.parentNode) {
                textNode.parentNode.replaceChild(frag, textNode);
            }
        });
    });
}"""


def _render_frame_shortcuts_js() -> str:
    """Return iframe keyboard shortcut forwarder for global search focus."""
    return r"""function initFrameShortcuts() {
    if (typeof document === 'undefined' || !document.addEventListener) return;
    if (typeof window !== 'undefined' && window.__arxivFrameShortcutsBound) return;
    if (typeof window !== 'undefined') window.__arxivFrameShortcutsBound = true;
    document.addEventListener('keydown', function(e) {
        if (!e || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
        if (e.key !== '/' && e.code !== 'Slash') return;
        const active = document.activeElement;
        const tag = active ? active.tagName : '';
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (active && active.isContentEditable)) {
            return;
        }
        if (typeof window !== 'undefined' && window.self !== window.top && window.parent && window.parent.postMessage) {
            if (typeof e.preventDefault === 'function') e.preventDefault();
            window.parent.postMessage({type: 'arxiv-focus-search'}, getPostMessageOrigin());
        }
    });
}"""


def render_starred_html(provider: str = 'local') -> str:
    """Render the standalone ``localStorage``-backed starred paper list HTML.

    Args:
        provider: Generation provenance tag embedded as an HTML comment.

    Returns:
        Complete UTF-8 standalone HTML document string.
    """
    site_title_html = _html_escape(config.SITE_TITLE)
    safe_provider_comment = _sanitize_html_comment(provider)
    head_init_script = _render_head_init_script()
    theme_tokens_css = _render_theme_tokens_css()
    shared_card_js = _render_shared_card_js()
    starred_bilingual_css = _render_bilingual_report_css(include_highlights=False)
    starred_lang_btn_html = _render_lang_toggle_button_html()
    starred_theme_btn_html = _render_theme_toggle_button_html()
    starred_bilingual_js = _render_bilingual_report_js()
    starred_citations_enabled = 'true' if config.get_citation_mode() != 'off' else 'false'
    starred_objects_enabled = 'true' if config.is_astro_objects_enabled() else 'false'
    starred_topic_catalog_json = safe_inline_json(
        [
            {'slug': topic.slug, 'short': topic.short, 'label': topic.label_en}
            for topic in topics.get_topics()
        ]
    )
    starred_topic_css = render_topic_chip_css(include_scroll_fade=False)
    starred_shared_css = render_shared_polish_css(include_scroll_fade=False)
    starred_search_hl_css = _render_search_highlight_css()
    starred_search_hl_js = _render_search_highlight_js()
    starred_shortcuts_js = _render_frame_shortcuts_js()
    starred_overlay_css = render_ui_overlay_css()
    starred_overlay_js = render_ui_overlay_js()
    html = f"""\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="light dark">
<title>Starred Papers \u00b7 {site_title_html}</title>
{head_init_script}
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{GOOGLE_FONTS_HREF}">
<style>
{theme_tokens_css}
* {{ box-sizing: border-box; }}
html {{ overflow-y: scroll; scrollbar-gutter: stable; }}
body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: {FONT_SANS};
    line-height: 1.65;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    font-feature-settings: "kern", "liga", "palt";
}}
.container {{ max-width: 1076px; margin: 0 auto; padding: 24px 28px 64px; }}
html.in-frame .container {{ padding-top: 24px; }}
html:not(.in-frame) .report-tools {{ display: none; }}
html:not(.in-frame) .paper-item {{ scroll-margin-top: 24px; }}
@media print {{ .report-tools {{ display: none; }} }}
.header {{
    position: relative;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 14px;
    align-items: center;
    margin-bottom: 18px;
    padding: 0 0 14px;
    border-bottom: 1px solid var(--border);
}}
.header::after {{
    content: '';
    position: absolute;
    left: 0;
    bottom: -1px;
    width: 44px;
    height: 2px;
    border-radius: 2px;
    background: var(--primary);
}}
.page-heading {{
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
    flex-wrap: wrap;
}}
.page-head-icon {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 34px;
    height: 34px;
    flex-shrink: 0;
    border-radius: 9px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--primary);
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}}
.page-head-icon svg {{
    width: 17px;
    height: 17px;
    display: block;
}}
.page-head-titles {{
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 6px 12px;
    min-width: 0;
}}
h1 {{
    margin: 0;
    font-family: {FONT_DISPLAY};
    font-size: 1.5rem;
    font-weight: 580;
    letter-spacing: -0.022em;
    line-height: 1.15;
    color: var(--text-bright);
    font-variant-numeric: lining-nums proportional-nums;
}}
.page-head-sep {{
    width: 1.5px;
    height: 18px;
    border-radius: 1px;
    background: var(--border-strong);
    align-self: center;
    flex-shrink: 0;
}}
.page-head-sub {{
    margin: 0;
    font-family: {FONT_DISPLAY};
    font-size: 1.4rem;
    font-weight: 400;
    letter-spacing: -0.016em;
    line-height: 1.15;
    color: var(--text-muted);
    font-variant-numeric: lining-nums proportional-nums;
}}
.meta {{
    display: inline-flex;
    align-items: center;
    height: 28px;
    margin: 0;
    padding: 0 11px;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--surface);
    color: var(--text-muted);
    font-size: 0.76rem;
    font-weight: 500;
    line-height: 1;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
}}
.header-right {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
}}
{starred_bilingual_css}
.report-tools {{
    position: sticky;
    top: 10px;
    z-index: 20;
    margin: 0 0 20px;
    padding: 10px 14px;
    border: 1px solid var(--border);
    border-radius: 14px;
    background: color-mix(in srgb, var(--surface) 84%, transparent);
    box-shadow: 0 4px 18px rgba(15, 23, 42, 0.06), 0 1px 2px rgba(15, 23, 42, 0.04);
    backdrop-filter: blur(22px) saturate(180%);
    -webkit-backdrop-filter: blur(22px) saturate(180%);
}}
@media (prefers-reduced-transparency: reduce) {{
    .report-tools {{
        background: var(--surface) !important;
        backdrop-filter: none !important;
        -webkit-backdrop-filter: none !important;
    }}
}}
.tool-row {{
    display: grid;
    grid-template-columns: minmax(220px, 1fr) 132px 152px auto minmax(116px, auto);
    gap: 8px;
    align-items: center;
}}
.report-tools input,
.report-tools select {{
    width: 100%;
    min-height: 33px;
    border: 1px solid transparent;
    border-radius: 8px;
    background-color: var(--surface-alt);
    color: var(--text-bright);
    padding: 6px 10px;
    font: inherit;
    font-size: 0.84em;
    transition: border-color 140ms var(--ease-out), background-color 140ms var(--ease-out), box-shadow 140ms var(--ease-out);
}}
.report-tools select {{
    padding-right: 30px;
}}
.report-tools input:hover,
.report-tools select:hover {{
    border-color: var(--primary);
}}
.report-tools input:focus,
.report-tools select:focus {{
    outline: 0;
    background-color: var(--surface);
    border-color: var(--primary);
    box-shadow: 0 0 0 3px var(--primary-soft);
}}
.tool-btn {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    align-self: stretch;
    min-height: 33px;
    padding: 0 12px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface);
    color: var(--text);
    cursor: pointer;
    font: inherit;
    font-size: 0.8em;
    font-weight: 600;
    line-height: 1;
    white-space: nowrap;
    box-shadow: 0 1px 1px rgba(15, 23, 42, 0.03);
    transition: background-color 140ms var(--ease-out), color 140ms var(--ease-out), border-color 140ms var(--ease-out);
}}
.tool-btn.is-active {{
    border-color: var(--border-strong);
    color: var(--text-bright);
}}
.tool-btn:hover {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
}}
.visible-count {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    height: 28px;
    padding: 0 11px;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--surface);
    color: var(--text-muted);
    font-family: inherit;
    font-size: 0.76rem;
    font-weight: 500;
    line-height: 1;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    transition: background-color 140ms var(--ease-out), border-color 140ms var(--ease-out), color 140ms var(--ease-out);
}}
.visible-count .vc-num {{
    color: var(--text-bright);
    font-weight: 600;
}}
.visible-count .vc-sep {{
    color: var(--text-dim);
}}
.visible-count.is-filtered {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
}}
.visible-count.is-filtered .vc-num,
.visible-count.is-filtered .vc-sep {{
    color: var(--primary);
}}
.visible-count.is-filtered .vc-sep {{
    opacity: 0.55;
}}
.mini-index {{
    display: flex;
    gap: 3px;
    overflow-x: auto;
    padding-top: 8px;
    margin-top: 6px;
    border-top: 1px solid color-mix(in srgb, var(--border) 65%, transparent);
    scrollbar-width: none;
}}
.mini-index::-webkit-scrollbar {{ display: none; }}
.mini-index:empty {{ display: none; }}
.mini-index a {{
    flex: 0 0 auto;
    min-width: 26px;
    padding: 3px 6px;
    border: 1px solid transparent;
    border-radius: 7px;
    background: transparent;
    color: var(--text-dim);
    text-align: center;
    font-size: 0.74em;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    text-decoration: none;
    transition: background-color 140ms var(--ease-out), color 140ms var(--ease-out);
}}
.mini-index a:hover,
.mini-index a.is-active {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
    text-decoration: none;
}}
.empty-filter {{
    display: none;
    margin: 16px 0;
    padding: 14px 16px;
    border: 1px solid var(--border);
    border-radius: 12px;
    color: var(--text-muted);
    background: var(--surface);
    font-size: 0.9em;
}}
.empty-filter.is-visible {{ display: block; }}
.paper-list {{ display: flex; flex-direction: column; gap: 16px; }}
.paper-item {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 22px 26px;
    margin: 0;
    box-shadow: var(--card-shadow);
    scroll-margin-top: 120px;
    transition: border-color 180ms var(--ease-out), box-shadow 180ms var(--ease-out);
}}
.paper-item:hover {{
    border-color: var(--border-strong);
    box-shadow: var(--card-shadow-hover);
}}
.paper-item.is-starred {{
    border-color: var(--highlight-border);
    box-shadow: var(--card-shadow), 0 0 0 2px rgba(217, 119, 6, 0.12);
}}
.paper-item.is-obsidian {{
    border-color: color-mix(in srgb, var(--obsidian-border) 65%, var(--border));
}}
.paper-item:target,
.paper-item.is-target {{
    border-color: var(--primary);
    box-shadow: var(--card-shadow), 0 0 0 3px var(--primary-soft);
}}
.paper-item.is-hidden {{ display: none; }}
.paper-item h3 {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin: 0 0 8px;
    padding: 0;
    color: var(--text-muted);
    font-size: 0.76rem;
    font-weight: 500;
    line-height: 1.4;
    font-variant-numeric: tabular-nums;
}}
.card-ledger {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 7px;
    min-width: 0;
}}
.rank-badge {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-width: 24px;
    height: 20px;
    padding: 0 6px;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: var(--surface-alt);
    color: var(--text-muted);
    font-size: 0.72rem;
    font-weight: 600;
    line-height: 1;
    font-variant-numeric: tabular-nums;
}}
.ledger-link,
.ledger-arxiv,
.ledger-text {{
    font-weight: 500;
    color: var(--text-muted);
    text-decoration: none;
}}
.paper-item a {{ color: var(--link); text-decoration: none; }}
.paper-item h3 a {{ color: var(--text-muted); transition: color 140ms var(--ease-out); }}
.paper-item h3 a:hover {{ color: var(--primary); text-decoration: underline; }}
.paper-item a:hover {{ text-decoration: underline; }}
.paper-item p {{ margin: 7px 0; line-height: 1.68; }}
.paper-item p > strong {{ color: var(--text-muted); font-weight: 600; }}
.paper-item p.p-field-en {{
    margin: 7px 0;
    color: var(--text);
}}
.paper-item p.p-title-zh {{
    margin: 4px 0 4px;
    font-size: 1.22em;
    font-weight: 700;
    letter-spacing: -0.015em;
    line-height: 1.44;
    color: var(--text-bright);
}}
.paper-item p.p-title-en {{
    margin: 0 0 8px;
    font-family: {FONT_SERIF};
    font-size: 1.12em;
    font-weight: 500;
    line-height: 1.42;
    color: var(--title-en);
}}
.paper-item p.p-authors {{
    margin: 0 0 14px;
    padding-bottom: 12px;
    border-bottom: 1px solid color-mix(in srgb, var(--border) 70%, transparent);
    font-size: 0.83em;
    color: var(--text-muted);
}}
.sr-only-label {{
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
}}
strong {{ color: var(--text-bright); font-weight: 600; }}
.paper-actions {{
    flex: 0 0 auto;
    display: inline-flex;
    align-items: center;
    gap: 2px;
}}
.paper-action-btn {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 30px;
    height: 30px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: 8px;
    background: transparent;
    color: var(--text-dim);
    cursor: pointer;
    transition: background-color 140ms var(--ease-out), color 140ms var(--ease-out), border-color 140ms var(--ease-out), transform var(--dur-press) var(--ease-out);
}}
.paper-action-btn:hover {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
}}
.paper-action-btn.is-active {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
}}
.star-toggle-btn.is-active {{
    background: var(--highlight-pill);
    border-color: var(--highlight-border);
    color: var(--highlight);
}}
.obsidian-save-btn.is-active {{
    background: var(--obsidian-bg);
    border-color: var(--obsidian-border);
    color: var(--obsidian-fg);
}}
.paper-action-btn svg {{
    width: 16px;
    height: 16px;
    display: block;
    stroke: currentColor;
    fill: none;
    stroke-width: 1.85;
    stroke-linecap: round;
    stroke-linejoin: round;
}}
.paper-action-btn svg.is-filled {{
    fill: currentColor;
}}
.status-tag {{
    display: inline-flex;
    align-items: center;
    padding: 1px 8px;
    border-radius: 999px;
    font-family: {FONT_SANS};
    font-size: 0.7rem;
    font-weight: 500;
    line-height: 1.35;
}}
.status-published {{ background: var(--status-published-bg); color: var(--status-published-fg); }}
.status-accepted {{ background: var(--status-accepted-bg); color: var(--status-accepted-fg); }}
.status-submitted {{ background: var(--status-submitted-bg); color: var(--status-submitted-fg); }}
.status-withdrawn {{ background: color-mix(in srgb, var(--danger) 14%, transparent); color: var(--danger); }}
.version-update-tag {{
    display: inline-flex;
    align-items: center;
    padding: 1px 7px;
    border-radius: 999px;
    border: 1px solid color-mix(in srgb, var(--primary) 30%, var(--border));
    background: var(--primary-soft);
    color: var(--primary) !important;
    font-family: {FONT_SANS};
    font-size: 0.69rem;
    font-weight: 600;
    line-height: 1.35;
    text-decoration: none;
}}
.version-update-tag:hover {{
    border-color: var(--primary);
    text-decoration: none !important;
}}
.method-tag {{
    display: inline-block;
    background: var(--surface-alt);
    color: var(--text-muted);
    border: 1px solid var(--border);
    padding: 1px 8px;
    border-radius: 999px;
    font-size: 0.8em;
    font-weight: 500;
    margin-right: 6px;
}}
.empty-state {{
    margin: 20px 0;
    padding: 36px 24px;
    border: 1px dashed var(--border-strong);
    border-radius: 14px;
    background: var(--surface);
    color: var(--text-muted);
    text-align: center;
}}
.empty-state strong {{
    display: block;
    margin-bottom: 6px;
    font-size: 1rem;
    color: var(--text-bright);
}}
.empty-state p {{
    margin: 0;
    font-size: 0.88rem;
}}
{starred_topic_css}
{starred_shared_css}
{starred_search_hl_css}
{starred_overlay_css}
@media (max-width: 820px) {{
    .container {{ padding: 18px 14px 48px; }}
    html.in-frame .container {{ padding-top: 18px; }}
    h1 {{ font-size: 1.34rem; }}
    .page-head-sub {{ font-size: 1.12rem; }}
    .page-head-sep {{ display: none; }}
}}
@media (max-width: 600px) {{
    .container {{ padding: 16px 12px 40px; }}
    .header {{ align-items: flex-start; }}
    h1 {{ font-size: 1.42rem; }}
    .tool-row {{ grid-template-columns: 1fr; }}
    .visible-count {{ justify-self: start; }}
    .paper-item h3 {{
        flex-wrap: wrap;
        gap: 8px;
    }}
    .paper-item {{ padding: 14px 16px; }}
}}
</style>
</head>
<body>
<!-- source: {safe_provider_comment} -->
<div class="container">
    <header class="header">
        <div class="page-heading">
            <span class="page-head-icon" aria-hidden="true">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M12 3.2l2.6 5.4 5.9.9-4.3 4.2 1 5.9-5.2-2.8-5.2 2.8 1-5.9-4.3-4.2 5.9-.9z"/></svg>
            </span>
            <div class="page-head-titles">
                <h1>Starred Papers</h1>
                <span class="page-head-sep" aria-hidden="true"></span>
                <p class="page-head-sub">Saved reading list</p>
            </div>
        </div>
        <div class="header-right">
            <p id="meta" class="meta"></p>
            {starred_lang_btn_html}
            {starred_theme_btn_html}
        </div>
    </header>
    <section class="report-tools" aria-label="Starred paper tools">
        <div class="tool-row">
            <input id="report-search" type="search" placeholder="Search title, author, method, result..." autocomplete="off" />
            <select id="status-filter" aria-label="Filter by status">
                <option value="all">All statuses</option>
                <option value="accepted">Accepted</option>
                <option value="published">Published</option>
                <option value="submitted">Submitted</option>
                <option value="withdrawn">Withdrawn</option>
            </select>
            <select id="method-filter" aria-label="Filter by method">
                <option value="all">All methods</option>
            </select>
            <button id="clear-filters" class="tool-btn" type="button">Clear</button>
            <span id="visible-count" class="visible-count"><strong class="vc-num">0</strong><span class="vc-sep">/</span><span>0 shown</span></span>
        </div>
        <div id="topic-chips" class="topic-chips-bar" aria-label="Filter by topic"></div>
        <nav id="paper-mini-index" class="mini-index" aria-label="Starred paper index"></nav>
    </section>
    <div id="empty-filter" class="empty-filter">No papers match the current filters.</div>
    <main id="list" class="paper-list"></main>
</div>
<script>
const UNMARKED_PREFIX = 'arxiv-report-obsidian-unmarked:';
const CITATIONS_ENABLED = {starred_citations_enabled};
const OBJECTS_ENABLED = {starred_objects_enabled};
const TOPIC_CATALOG = {starred_topic_catalog_json};
const TOPIC_BY_SLUG = Object.create(null);
TOPIC_CATALOG.forEach(function(spec) {{ TOPIC_BY_SLUG[spec.slug] = spec; }});
let activeStarredTopic = 'all';
let starredCardTopicHandler = null;
let starredTopicClickBound = false;

{shared_card_js}

function savedObsidianIds() {{
    return Array.isArray(window.__OBSIDIAN_SAVED_IDS__)
        ? new Set(window.__OBSIDIAN_SAVED_IDS__)
        : new Set();
}}

function stateEntries(kind) {{
    const rows = [];
    const savedIds = savedObsidianIds();
    for (let i = 0; i < localStorage.length; i += 1) {{
        const key = localStorage.key(i);
        if (!key || !key.startsWith('arxiv-report:') || !key.endsWith(':' + kind)) continue;
        if (localStorage.getItem(key) !== '1') continue;
        const base = key.slice(0, -1 * (kind.length + 1));
        const raw = localStorage.getItem(base + ':paper');
        if (!raw) continue;
        try {{
            const data = JSON.parse(raw);
            data.stateBase = base;
            data.starred = localStorage.getItem(base + ':starred') === '1';
            const id = String(data.arxivId || '').trim();
            const unmarked = id && localStorage.getItem(UNMARKED_PREFIX + id) === '1';
            data.obsidian = localStorage.getItem(base + ':obsidian') === '1'
                || localStorage.getItem(base + ':crafted') === '1'
                || (!unmarked && Boolean(id) && savedIds.has(id));
            rows.push(data);
        }} catch (_err) {{}}
    }}
    rows.sort(function(a, b) {{
        const dateCmp = String(b.reportDate || '').localeCompare(String(a.reportDate || ''));
        if (dateCmp !== 0) return dateCmp;
        const numA = parseInt(String(a.number || ''), 10);
        const numB = parseInt(String(b.number || ''), 10);
        if (!Number.isNaN(numA) && !Number.isNaN(numB) && numA !== numB) {{
            return numA - numB;
        }}
        return String(a.number || '').localeCompare(String(b.number || ''));
    }});
    return rows;
}}

function text(value) {{
    return value || 'Unknown';
}}

function arxivUrl(data) {{
    const rawUrl = String(data.url || '').trim();
    if (/^(?:https?:)?\\/\\/(?:export\\.)?arxiv\\.org\\//i.test(rawUrl)) {{
        return rawUrl.replace(/^http:\\/\\//i, 'https://').replace(/^\\/\\//, 'https://');
    }}
    const id = String(data.arxivId || '').trim().replace(/^arXiv:/i, '');
    if (id && id !== 'Unknown' && id !== '未记录') {{
        return 'https://arxiv.org/abs/' + id;
    }}
    if (isSafeHref(rawUrl)) return rawUrl;
    if (isSafeHref(data.reportHref)) return String(data.reportHref).trim();
    return '#';
}}

function rowStatus(data) {{
    const meta = rowMeta(data);
    return (meta && meta.status) || data.status || 'submitted';
}}

function rowMethod(data) {{
    return data.methodTag || '';
}}

function normalizeBarePid(raw) {{
    return String(raw || '')
        .trim()
        .replace(/^arXiv:/i, '')
        .replace(/v\\d+$/i, '');
}}

function rowMeta(data) {{
    const bare = normalizeBarePid(data && data.arxivId);
    if (!bare || typeof window === 'undefined' || !window.__ARXIV_STARRED_META__) {{
        return null;
    }}
    return window.__ARXIV_STARRED_META__[bare] || null;
}}

function rowTopics(data) {{
    let raw = [];
    if (Array.isArray(data && data.topics)) {{
        raw = data.topics;
    }} else if (typeof (data && data.topics) === 'string' && data.topics.trim()) {{
        raw = data.topics.split(',');
    }}
    if (!raw.length) {{
        const meta = rowMeta(data);
        if (meta && Array.isArray(meta.topics)) raw = meta.topics;
    }}
    const seen = new Set();
    raw.forEach(function(slug) {{
        const clean = String(slug || '').trim();
        if (clean && TOPIC_BY_SLUG[clean]) seen.add(clean);
    }});
    return TOPIC_CATALOG.map(function(spec) {{ return spec.slug; }}).filter(function(slug) {{
        return seen.has(slug);
    }});
}}

function rowObjects(data) {{
    if (!OBJECTS_ENABLED) return [];
    let raw = [];
    if (Array.isArray(data && data.objects) && data.objects.length) {{
        raw = data.objects;
    }} else {{
        const meta = rowMeta(data);
        if (meta && Array.isArray(meta.objects)) raw = meta.objects;
    }}
    const out = [];
    const seen = new Set();
    raw.forEach(function(obj) {{
        const clean = String(obj || '').trim();
        if (!clean || seen.has(clean)) return;
        seen.add(clean);
        out.push(clean);
    }});
    return out;
}}

function rowCitation(data) {{
    if (!CITATIONS_ENABLED) {{
        return {{scixUrl: '', citationCount: 0, source: 'SCIX', badgeLabel: 'SciX', providerName: 'NASA SciX'}};
    }}
    const meta = rowMeta(data);
    const bare = normalizeBarePid(data && data.arxivId);
    const rawSource = String(
        (meta && meta.cite_source)
        || (data && data.citeSource)
        || 'scix'
    ).trim().toLowerCase();
    const isInspire = rawSource === 'inspire';
    const fallbackUrl = (bare && bare !== 'Unknown' && bare !== '未记录')
        ? (isInspire
            ? 'https://inspirehep.net/literature?q=' + encodeURIComponent('find eprint ' + bare)
            : 'https://scixplorer.org/abs/arXiv:' + encodeURIComponent(bare) + '/abstract')
        : '';
    const candidateUrl = String(
        (meta && meta.scix_url)
        || (data && data.scixUrl)
        || fallbackUrl
    ).trim();
    const scixUrl = /^https?:\\/\\//i.test(candidateUrl) ? candidateUrl : '';
    const countVal = Number(
        (meta && meta.citation_count != null)
            ? meta.citation_count
            : ((data && data.citationCount != null) ? data.citationCount : 0)
    );
    return {{
        scixUrl: scixUrl,
        citationCount: Number.isFinite(countVal) && countVal > 0 ? Math.floor(countVal) : 0,
        source: isInspire ? 'INSPIRE' : 'SCIX',
        badgeLabel: isInspire ? 'INSPIRE' : 'SciX',
        providerName: isInspire ? 'INSPIRE-HEP' : 'NASA SciX'
    }};
}}

function rowSearchText(data) {{
    const meta = rowMeta(data);
    const topicLabels = rowTopics(data).map(function(slug) {{
        const spec = TOPIC_BY_SLUG[slug];
        return spec ? spec.short + ' ' + spec.label : slug;
    }});
    return normalizeText([
        data.arxivId,
        meta && meta.latest_arxiv_id,
        data.titleEn,
        data.titleZh,
        data.authors,
        data.question,
        data.questionEn,
        data.method,
        data.methodEn,
        data.result,
        data.resultEn,
        data.caveat,
        data.caveatEn,
        data.summary,
        (meta && meta.status_label) || data.statusLabel,
        meta && meta.journal_ref,
        data.reportDate
    ].concat(topicLabels, rowObjects(data)).join(' '));
}}

{starred_overlay_js}

function field(label, value, enLabel, pClass, hideLabel) {{
    const p = document.createElement('p');
    p.className = pClass || 'field';
    const strong = document.createElement('strong');
    strong.textContent = label;
    if (hideLabel) strong.className = 'sr-only-label';
    if (enLabel) strong.setAttribute('data-en-label', enLabel);
    p.appendChild(strong);
    p.appendChild(document.createTextNode(text(value)));
    return p;
}}

function enPairField(enLabel, value, methodTag, hasZhPair) {{
    const p = document.createElement('p');
    p.className = hasZhPair ? 'p-field-en has-zh-pair' : 'p-field-en';
    const strong = document.createElement('strong');
    strong.textContent = enLabel + ': ';
    p.appendChild(strong);
    if (methodTag) {{
        const tag = document.createElement('span');
        tag.className = 'method-tag method-tag-en';
        tag.textContent = '[' + methodTag + ']';
        p.appendChild(tag);
    }}
    let body = text(value);
    if (methodTag) {{
        body = body.replace(new RegExp('^\\\\s*\\\\[?' + escapeRegExp(methodTag) + '\\\\]?\\\\s*'), '');
    }}
    p.appendChild(document.createTextNode(body));
    return p;
}}

function methodField(data) {{
    const p = document.createElement('p');
    const strong = document.createElement('strong');
    strong.textContent = '研究方法：';
    strong.setAttribute('data-en-label', 'Method');
    p.appendChild(strong);
    if (data.methodTag) {{
        const methodTag = document.createElement('span');
        methodTag.className = 'method-tag';
        methodTag.textContent = '[' + data.methodTag + ']';
        p.appendChild(methodTag);
    }}
    let methodText = text(data.method);
    if (data.methodTag) {{
        methodText = methodText.replace(new RegExp('^\\\\s*\\\\[?' + escapeRegExp(data.methodTag) + '\\\\]?\\\\s*'), '');
    }}
    p.appendChild(document.createTextNode(methodText));
    return p;
}}

function stateKey(data, kind) {{
    return data.stateBase + ':' + kind;
}}

function writeState(data, kind, value) {{
    if (value) {{
        localStorage.setItem(stateKey(data, kind), value);
    }} else {{
        localStorage.removeItem(stateKey(data, kind));
    }}
}}

function prunePaperSnapshotIfUnused(data) {{
    const hasAny = localStorage.getItem(stateKey(data, 'starred')) === '1'
        || localStorage.getItem(stateKey(data, 'obsidian')) === '1'
        || localStorage.getItem(stateKey(data, 'crafted')) === '1';
    if (!hasAny) {{
        localStorage.removeItem(stateKey(data, 'paper'));
    }}
}}

function buildObsidianMarkdown(data, note) {{
    return buildObsidianMarkdownFromData(data, note);
}}

function toggleStarred(data) {{
    writeState(data, 'starred', '');
    prunePaperSnapshotIfUnused(data);
    render();
}}

function toggleObsidian(data, btn) {{
    const id = String(data.arxivId || '').trim();
    if (data.obsidian) {{
        writeState(data, 'obsidian', '');
        writeState(data, 'crafted', '');
        if (id) localStorage.setItem(UNMARKED_PREFIX + id, '1');
        prunePaperSnapshotIfUnused(data);
        render();
        if (typeof window !== 'undefined' && window.ArxivUI) {{
            window.ArxivUI.toast('Removed Obsidian mark', {{ kind: 'info' }});
        }}
        return;
    }}
    const runSave = function(note) {{
        fetch('/api/obsidian/save', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/json'}},
            body: JSON.stringify({{
                arxiv_id: id,
                url: data.url || '',
                title_en: data.titleEn || '',
                title_zh: data.titleZh || '',
                authors: data.authors || '',
                question: data.question || '',
                method: data.method || '',
                method_tag: data.methodTag || '',
                result: data.result || '',
                caveat: data.caveat || '',
                paper_status: data.status || 'submitted',
                report_date: data.reportDate || '',
                note: note || ''
            }})
        }}).then(function(resp) {{
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            return resp.json();
        }}).then(function() {{
            if (id) {{
                localStorage.removeItem(UNMARKED_PREFIX + id);
                if (Array.isArray(window.__OBSIDIAN_SAVED_IDS__) && window.__OBSIDIAN_SAVED_IDS__.indexOf(id) === -1) {{
                    window.__OBSIDIAN_SAVED_IDS__.push(id);
                }}
            }}
            writeState(data, 'obsidian', '1');
            data.obsidian = true;
            btn.classList.add('is-active');
            btn.title = 'Remove Obsidian mark';
            btn.setAttribute('aria-label', btn.title);
            setButtonIcon(btn, 'check');
            if (typeof window !== 'undefined' && window.ArxivUI) {{
                window.ArxivUI.toast('Saved to Obsidian', {{ kind: 'success' }});
            }}
            setTimeout(function() {{ render(); }}, 900);
        }}).catch(function(err) {{
            console.error('Failed to save Obsidian note', err);
            if (typeof window !== 'undefined' && window.ArxivUI) {{
                window.ArxivUI.toast('Failed to save to Obsidian: ' + err.message, {{ kind: 'error' }});
            }}
        }});
    }};
    if (typeof window !== 'undefined' && window.ArxivUI && typeof window.ArxivUI.openNotePopover === 'function') {{
        window.ArxivUI.openNotePopover(btn, {{
            title: 'Save to Obsidian',
            submitLabel: 'Save',
            secondaryLabel: 'Copy w/ note',
            onSubmit: runSave,
            onSecondary: function(note) {{ copyText(buildObsidianMarkdown(data, note), btn); }}
        }});
    }} else {{
        runSave('');
    }}
}}

function initStarredTools(rows) {{
    const search = document.getElementById('report-search');
    const status = document.getElementById('status-filter');
    const method = document.getElementById('method-filter');
    const clear = document.getElementById('clear-filters');
    const count = document.getElementById('visible-count');
    const index = document.getElementById('paper-mini-index');
    const chipsBar = document.getElementById('topic-chips');
    const empty = document.getElementById('empty-filter');
    const papers = Array.from(document.querySelectorAll('.paper-item'));
    if (!search || !status || !method || !clear || !count || !index) return;

    const previousMethod = method.value || 'all';
    method.innerHTML = '<option value="all">All methods</option>';
    const methods = Array.from(new Set(rows.map(rowMethod).filter(Boolean))).sort();
    methods.forEach(function(name) {{
        const option = document.createElement('option');
        option.value = name;
        option.textContent = name;
        method.appendChild(option);
    }});
    method.value = methods.includes(previousMethod) ? previousMethod : 'all';

    index.innerHTML = '';
    const links = new Map();
    const topicCounts = new Map();
    papers.forEach(function(item, i) {{
        const data = rows[i];
        const topics = rowTopics(data);
        item.id = 'p' + (i + 1);
        item.dataset.searchText = rowSearchText(data);
        item.dataset.status = rowStatus(data);
        item.dataset.method = rowMethod(data);
        item.dataset.topics = topics.join(',');
        topics.forEach(function(slug) {{
            topicCounts.set(slug, (topicCounts.get(slug) || 0) + 1);
        }});
        const a = document.createElement('a');
        a.href = '#' + item.id;
        a.dataset.targetId = item.id;
        a.textContent = String(i + 1);
        a.title = data.arxivId ? '[' + String(i + 1) + '] ' + data.arxivId : a.textContent;
        index.appendChild(a);
        links.set(item.id, a);
    }});

    if (activeStarredTopic !== 'all' && !topicCounts.get(activeStarredTopic)) {{
        activeStarredTopic = 'all';
    }}
    const topicButtons = new Map();
    function syncTopicChipUi() {{
        topicButtons.forEach(function(btn, slug) {{
            btn.classList.toggle('is-active', slug === activeStarredTopic);
        }});
    }}
    if (chipsBar) {{
        chipsBar.innerHTML = '';
        if (topicCounts.size > 0) {{
            const allBtn = document.createElement('button');
            allBtn.type = 'button';
            allBtn.className = 'topic-chip' + (activeStarredTopic === 'all' ? ' is-active' : '');
            allBtn.dataset.topic = 'all';
            allBtn.innerHTML = '<span>All</span><span class="chip-count">' + papers.length + '</span>';
            allBtn.addEventListener('click', function() {{
                activeStarredTopic = 'all';
                syncTopicChipUi();
                applyFilters();
            }});
            chipsBar.appendChild(allBtn);
            topicButtons.set('all', allBtn);

            TOPIC_CATALOG.forEach(function(spec) {{
                const cnt = topicCounts.get(spec.slug) || 0;
                if (!cnt) return;
                const chip = document.createElement('button');
                chip.type = 'button';
                chip.className = 'topic-chip' + (activeStarredTopic === spec.slug ? ' is-active' : '');
                chip.dataset.topic = spec.slug;
                chip.title = spec.label;
                const labelSpan = document.createElement('span');
                labelSpan.textContent = spec.short;
                const countSpan = document.createElement('span');
                countSpan.className = 'chip-count';
                countSpan.textContent = String(cnt);
                chip.appendChild(labelSpan);
                chip.appendChild(countSpan);
                chip.addEventListener('click', function() {{
                    activeStarredTopic = activeStarredTopic === spec.slug ? 'all' : spec.slug;
                    syncTopicChipUi();
                    applyFilters();
                }});
                chipsBar.appendChild(chip);
                topicButtons.set(spec.slug, chip);
            }});
        }}
    }}

    function applyFilters() {{
        const q = normalizeText(search.value);
        const wantedStatus = status.value;
        const wantedMethod = method.value;
        let visible = 0;
        papers.forEach(function(item) {{
            const okSearch = !q || item.dataset.searchText.includes(q);
            const okStatus = wantedStatus === 'all' || item.dataset.status === wantedStatus;
            const okMethod = wantedMethod === 'all' || item.dataset.method === wantedMethod;
            const itemTopics = item.dataset.topics ? item.dataset.topics.split(',') : [];
            const okTopic = activeStarredTopic === 'all' || itemTopics.indexOf(activeStarredTopic) !== -1;
            const show = okSearch && okStatus && okMethod && okTopic;
            item.classList.toggle('is-hidden', !show);
            const link = links.get(item.id);
            if (link) link.hidden = !show;
            if (show) visible += 1;
        }});
        const isFiltered = Boolean(
            q
            || (wantedStatus && wantedStatus !== 'all')
            || (wantedMethod && wantedMethod !== 'all')
            || (activeStarredTopic && activeStarredTopic !== 'all')
        );
        count.innerHTML = '<strong class="vc-num">' + visible + '</strong><span class="vc-sep">/</span><span>' + papers.length + ' shown</span>';
        if (count.classList) count.classList.toggle('is-filtered', isFiltered);
        if (clear.classList) clear.classList.toggle('is-active', isFiltered);
        if (empty) empty.classList.toggle('is-visible', visible === 0 && papers.length > 0);
        updateSearchHighlights(search.value);
    }}

    starredCardTopicHandler = function(slug) {{
        activeStarredTopic = activeStarredTopic === slug ? 'all' : slug;
        syncTopicChipUi();
        applyFilters();
    }};
    if (!starredTopicClickBound && document.addEventListener) {{
        starredTopicClickBound = true;
        document.addEventListener('click', function(e) {{
            const pill = e && e.target && e.target.closest ? e.target.closest('.card-topic-pill') : null;
            if (!pill || !pill.dataset || !pill.dataset.topic || !starredCardTopicHandler) return;
            starredCardTopicHandler(pill.dataset.topic);
        }});
    }}

    search.oninput = applyFilters;
    status.onchange = applyFilters;
    method.onchange = applyFilters;
    clear.onclick = function() {{
        search.value = '';
        status.value = 'all';
        method.value = 'all';
        activeStarredTopic = 'all';
        syncTopicChipUi();
        applyFilters();
    }};
    applyFilters();
}}

function reportLinkHref(data) {{
    if (typeof window !== 'undefined' && window.__ARXIV_STATIC_SITE__ && data.reportDate) {{
        const anchor = data.number ? '/p' + data.number : '';
        return 'index.html#day/' + data.reportDate + anchor;
    }}
    let href = String(data.reportHref || '').trim();
    const legacy = href.match(/arXiv_[A-Za-z0-9_]+_daily_report_(\\d{{4}}-\\d{{2}}-\\d{{2}})\\.html(#p\\d+)?$/);
    if (legacy) {{
        href = '/r/' + legacy[1] + (legacy[2] || '');
    }} else if (!href && data.reportDate) {{
        href = '/r/' + data.reportDate + (data.number ? '#p' + data.number : '');
    }}
    return isSafeHref(href) ? href : '';
}}

function render() {{
    const list = document.getElementById('list');
    const meta = document.getElementById('meta');
    const rows = stateEntries('starred');
    list.innerHTML = '';
    meta.textContent = rows.length + (rows.length === 1 ? ' starred paper' : ' starred papers');
    if (!rows.length) {{
        const emptyBox = document.createElement('div');
        emptyBox.className = 'empty-state';
        const heading = document.createElement('strong');
        heading.textContent = 'No starred papers yet';
        const hint = document.createElement('p');
        hint.textContent = 'Click the star icon on any paper card in daily reports or search results to save it here.';
        emptyBox.appendChild(heading);
        emptyBox.appendChild(hint);
        list.appendChild(emptyBox);
        initStarredTools(rows);
        return;
    }}
    rows.forEach(function(data, index) {{
        const item = document.createElement('article');
        item.className = 'paper-item'
            + (data.starred ? ' is-starred' : '')
            + (data.obsidian ? ' is-obsidian' : '');

        const h3 = document.createElement('h3');
        const actions = document.createElement('span');
        actions.className = 'paper-actions';
        const starBtn = document.createElement('button');
        starBtn.type = 'button';
        starBtn.className = 'paper-action-btn star-toggle-btn is-active';
        starBtn.title = 'Remove star';
        starBtn.setAttribute('aria-label', 'Remove star');
        setButtonIcon(starBtn, 'star-filled');
        starBtn.addEventListener('click', function() {{ toggleStarred(data); }});

        const obsidianBtn = document.createElement('button');
        obsidianBtn.type = 'button';
        obsidianBtn.className = 'paper-action-btn obsidian-save-btn' + (data.obsidian ? ' is-active' : '');
        obsidianBtn.title = data.obsidian ? 'Remove Obsidian mark' : 'Save to Obsidian';
        obsidianBtn.setAttribute('aria-label', obsidianBtn.title);
        setButtonIcon(obsidianBtn, data.obsidian ? 'bookmark-filled' : 'bookmark');
        obsidianBtn.addEventListener('click', function() {{ toggleObsidian(data, obsidianBtn); }});
        if (typeof window !== 'undefined' && window.__ARXIV_CAN_WRITE__ === false) {{
            obsidianBtn.style.display = 'none';
        }}

        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'paper-action-btn';
        copyBtn.title = 'Copy Markdown';
        copyBtn.setAttribute('aria-label', 'Copy Markdown');
        setButtonIcon(copyBtn, 'copy');
        copyBtn.addEventListener('click', function() {{
            copyText(buildObsidianMarkdown(data, ''), copyBtn);
        }});

        const similarBtn = document.createElement('button');
        similarBtn.type = 'button';
        similarBtn.className = 'paper-action-btn similar-link-btn';
        similarBtn.title = 'Find similar papers';
        similarBtn.setAttribute('aria-label', 'Find similar papers');
        setButtonIcon(similarBtn, 'similar');
        similarBtn.addEventListener('click', function() {{
            const bare = String(data.arxivId || '')
                .trim()
                .replace(/^arXiv:/i, '')
                .replace(/v\\d+$/i, '');
            if (bare) {{
                window.top.location.href = window.__ARXIV_STATIC_SITE__
                    ? 'index.html#similar/' + encodeURIComponent(bare)
                    : '/similar/' + encodeURIComponent(bare);
            }}
        }});

        actions.appendChild(starBtn);
        actions.appendChild(obsidianBtn);
        actions.appendChild(copyBtn);
        actions.appendChild(similarBtn);

        const ledger = document.createElement('span');
        ledger.className = 'card-ledger';
        const rankBadge = document.createElement('span');
        rankBadge.className = 'rank-badge';
        rankBadge.textContent = '#' + String(index + 1);
        ledger.appendChild(rankBadge);

        const repDate = String(data.reportDate || '').trim();
        const repNum = String(data.number || '').trim();
        const repHref = reportLinkHref(data);
        if (repDate) {{
            const repText = repNum ? repDate + ' #' + repNum : repDate;
            if (repHref) {{
                const repLink = document.createElement('a');
                repLink.className = 'ledger-link';
                repLink.href = repHref;
                repLink.target = '_top';
                repLink.title = 'Open in daily report';
                repLink.textContent = repText;
                ledger.appendChild(repLink);
            }} else {{
                const repSpan = document.createElement('span');
                repSpan.className = 'ledger-text';
                repSpan.textContent = repText;
                ledger.appendChild(repSpan);
            }}
            const sep = document.createElement('span');
            sep.className = 'ui-sep';
            sep.setAttribute('aria-hidden', 'true');
            ledger.appendChild(sep);
        }}

        const link = document.createElement('a');
        link.className = 'ledger-arxiv';
        const href = arxivUrl(data);
        link.href = href;
        if (/^https?:\\/\\//i.test(href)) {{
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
        }} else if (href !== '#') {{
            link.target = '_top';
        }}
        link.textContent = text(data.arxivId);
        ledger.appendChild(link);
        const statusMeta = rowMeta(data);
        const digestedVerMatch = String(data.arxivId || '').match(/v(\\d+)$/i);
        const digestedVer = digestedVerMatch ? parseInt(digestedVerMatch[1], 10) : 1;
        const latestVer = statusMeta && Number(statusMeta.latest_version || 0);
        if (latestVer > digestedVer) {{
            const updLink = document.createElement('a');
            updLink.className = 'version-update-tag';
            const rawLatestId = String(statusMeta.latest_arxiv_id || '').trim()
                || (normalizeBarePid(data.arxivId) + 'v' + latestVer);
            const safeLatestId = /^(?:\\d{{4}}\\.\\d{{4,5}}|[a-z-]+(?:\\.[a-z-]+)?\\/\\d{{7}})(?:v\\d+)?$/i.test(rawLatestId)
                ? rawLatestId
                : (normalizeBarePid(data.arxivId) + 'v' + latestVer);
            updLink.href = 'https://arxiv.org/abs/' + encodeURIComponent(safeLatestId).replace(/%2F/gi, '/');
            updLink.target = '_blank';
            updLink.rel = 'noopener noreferrer';
            updLink.title = 'Digested v' + digestedVer + '; newer v' + latestVer + ' available on arXiv';
            updLink.textContent = 'v' + digestedVer + ' \u2192 v' + latestVer;
            ledger.appendChild(updLink);
        }}
        const effStatus = (statusMeta && statusMeta.status) || data.status || 'submitted';
        const hasMetaStatus = Boolean(statusMeta && statusMeta.status_label !== undefined);
        const normStatus = hasMetaStatus
            ? String(statusMeta.status_label || '')
            : normalizeStatusLabel(data.statusLabel);
        const showStatus = Boolean(normStatus && normStatus !== 'Submitted');
        if (showStatus) {{
            const status = document.createElement('span');
            status.className = 'status-tag status-' + effStatus;
            status.textContent = normStatus || data.statusLabel;
            ledger.appendChild(status);
        }}

        h3.appendChild(ledger);
        h3.appendChild(actions);

        item.appendChild(h3);
        if (data.titleZh) item.appendChild(field('中文标题：', data.titleZh, 'Title (ZH)', 'p-title-zh', true));
        if (data.titleEn) item.appendChild(field('英文标题：', data.titleEn, 'Title (EN)', 'p-title-en', true));
        if (data.titleZh && data.titleEn) item.classList.add('has-title-pair');
        if (data.authors) item.appendChild(field('作者：', data.authors, 'Authors', 'p-authors', true));
        if (data.question) {{
            const qP = field('研究问题：', data.question, 'Research Question');
            if (data.questionEn) qP.classList.add('has-en-pair');
            item.appendChild(qP);
        }}
        if (data.questionEn) item.appendChild(enPairField('Research Question', data.questionEn, '', Boolean(data.question)));
        if (data.method) {{
            const mP = methodField(data);
            if (data.methodEn) mP.classList.add('has-en-pair');
            item.appendChild(mP);
            if (data.methodEn) item.appendChild(enPairField('Method', data.methodEn, data.methodTag, true));
        }} else if (data.methodEn) {{
            item.appendChild(enPairField('Method', data.methodEn, data.methodTag, false));
        }}
        if (data.result) {{
            const rP = field('研究结果：', data.result, 'Results');
            if (data.resultEn) rP.classList.add('has-en-pair');
            item.appendChild(rP);
        }}
        if (data.resultEn) item.appendChild(enPairField('Results', data.resultEn, '', Boolean(data.result)));
        if (data.caveat) {{
            const cP = field('潜在不足与延伸方向：', data.caveat, 'Limitations & Next Steps');
            if (data.caveatEn) cP.classList.add('has-en-pair');
            item.appendChild(cP);
            if (data.caveatEn) item.appendChild(enPairField('Limitations & Next Steps', data.caveatEn, '', true));
        }} else if (data.caveatEn) {{
            item.appendChild(enPairField('Limitations & Next Steps', data.caveatEn, '', false));
        }}
        if (!data.question && !data.questionEn && !data.method && !data.methodEn && !data.result && !data.resultEn && data.summary) {{
            item.appendChild(field('摘要：', data.summary, 'Abstract'));
        }}
        const topics = rowTopics(data);
        const objects = rowObjects(data);
        const cite = rowCitation(data);
        if (topics.length || objects.length || cite.scixUrl) {{
            const tagsDiv = document.createElement('div');
            tagsDiv.className = 'paper-tags';
            topics.forEach(function(slug) {{
                const spec = TOPIC_BY_SLUG[slug];
                if (!spec) return;
                const pill = document.createElement('button');
                pill.type = 'button';
                pill.className = 'card-topic-pill';
                pill.dataset.topic = spec.slug;
                pill.title = 'Filter by ' + spec.label;
                pill.textContent = spec.short;
                tagsDiv.appendChild(pill);
            }});
            objects.forEach(function(obj) {{
                const tag = document.createElement('a');
                tag.className = 'obj-tag';
                tag.dataset.obj = obj;
                tag.href = (typeof window !== 'undefined' && window.__ARXIV_STATIC_SITE__)
                    ? 'index.html#search/' + encodeURIComponent(obj)
                    : '/search?q=' + encodeURIComponent(obj);
                tag.target = '_top';
                tag.title = 'Search ' + obj + ' across corpus';
                tag.textContent = obj;
                tagsDiv.appendChild(tag);
            }});
            if (cite.scixUrl) {{
                const scix = document.createElement('a');
                scix.className = cite.citationCount > 0 ? 'scix-tag is-cited' : 'scix-tag';
                scix.href = cite.scixUrl;
                scix.target = '_blank';
                scix.rel = 'noopener noreferrer';
                const timesWord = cite.citationCount === 1 ? 'time' : 'times';
                scix.title = cite.citationCount > 0
                    ? 'Cited ' + cite.citationCount + ' ' + timesWord + ' (' + cite.source + ') \u00b7 Open in ' + cite.providerName
                    : 'Open in ' + cite.providerName;
                if (cite.citationCount > 0) {{
                    const lbl = document.createElement('span');
                    lbl.textContent = cite.badgeLabel;
                    const sep = document.createElement('span');
                    sep.className = 'ui-sep';
                    sep.setAttribute('aria-hidden', 'true');
                    const num = document.createElement('span');
                    num.textContent = String(cite.citationCount);
                    scix.appendChild(lbl);
                    scix.appendChild(sep);
                    scix.appendChild(num);
                }} else {{
                    scix.textContent = cite.badgeLabel;
                }}
                tagsDiv.appendChild(scix);
            }}
            if (tagsDiv.children.length) item.appendChild(tagsDiv);
        }}
        list.appendChild(item);
    }});
    initStarredTools(rows);
}}
{starred_bilingual_js}
{starred_search_hl_js}
{starred_shortcuts_js}
if (typeof document !== 'undefined' && document.documentElement) {{
    try {{
        if (window.self !== window.top) {{
            document.documentElement.classList.add('in-frame');
        }}
        const savedTheme = localStorage.getItem('arxiv-report:theme');
        if (savedTheme === 'light' || savedTheme === 'dark') {{
            document.documentElement.setAttribute('data-theme', savedTheme);
        }}
    }} catch (err) {{}}
    initStandaloneLangUi();
    initFrameShortcuts();
    if (typeof window !== 'undefined' && window.addEventListener) {{
        window.addEventListener('message', function(e) {{
            if (!isTrustedMessageOrigin(e)) return;
            const msg = e && e.data;
            if (!msg) return;
            if (msg.type === 'arxiv-lang-change') {{
                applyReportLang(msg.lang, false);
                return;
            }}
            if (msg.type !== 'arxiv-theme-change') return;
            applyReportTheme(msg.theme === 'light' || msg.theme === 'dark' ? msg.theme : '', false);
        }});
    }}
    if (document.addEventListener) {{
        document.addEventListener('paper-state-change', function() {{ render(); }});
    }}
}}
render();
</script>
</body>
</html>"""

    return html


def write_starred_html(
    provider: str,
    *,
    reports_dir: str | None = None,
) -> str:
    """Write the standalone ``localStorage``-backed starred paper list to disk.

    Args:
        provider: Generation provenance tag embedded as an HTML comment.
        reports_dir: Optional target directory; defaults to ``config.REPORTS_DIR``.

    Returns:
        Path to the written ``starred.html`` file.
    """
    html = render_starred_html(provider)
    target_dir = reports_dir or config.REPORTS_DIR
    filename = os.path.join(target_dir, config.STARRED_REPORT)
    atomic_write_text(filename, html, encoding='utf-8-sig')
    return filename


def _resolve_existing_db_path(
    db_path: str | None,
    reports_dir: str | None = None,
) -> str | None:
    """Return an existing SQLite corpus path for ``reports_dir``, or ``None``."""
    candidate = resolve_db_path(reports_dir or config.REPORTS_DIR, db_path)
    return candidate if os.path.exists(candidate) else None


def _decorate_fragment_cards(
    fragment_html: str,
    db_path: str | None = None,
    *,
    reports_dir: str | None = None,
) -> str:
    """Attach topic attributes and clickable topic, object, and citation badges onto cards."""
    clean = _normalize_external_links(strip_paper_tags(fragment_html))
    parsed = parse_fragment(clean)
    spans = iter_paper_item_spans(clean)
    if not spans:
        return clean

    topic_by_slug = topics.get_topic_by_slug()
    citation_mode = config.get_citation_mode()
    citations_enabled = citation_mode != 'off'
    objects_enabled = config.is_astro_objects_enabled()
    resolved_db = _resolve_existing_db_path(db_path, reports_dir=reports_dir)
    pids = [item.get('pid', '') for item in parsed['items'].values() if item.get('pid')]
    cite_map = (
        get_citation_map(pids, db_path=resolved_db)
        if resolved_db and pids and citations_enabled
        else {}
    )
    status_map = get_status_map(pids, db_path=resolved_db) if resolved_db and pids else {}

    out: list[str] = []
    cursor = 0
    for num, start, end in spans:
        out.append(clean[cursor:start])
        card = clean[start:end]
        item = parsed['items'].get(num, {})
        slugs: list[str] = item.get('topic_slugs') or []
        pid = item.get('pid') or ''
        if pid and pid in status_map:
            db_status, db_label = status_map[pid]
            card = sync_card_status_badge(
                card,
                'preprint' if not db_label else db_status,
                db_label,
            )
        elif item.get('status_label'):
            card = sync_card_status_badge(
                card,
                item.get('status') or 'submitted',
                normalize_status_label(item.get('status_label') or ''),
            )
        if objects_enabled:
            obj_text = '\n'.join(
                part
                for part in (
                    item.get('title_en', ''),
                    item.get('title_zh', ''),
                    item.get('question_zh', ''),
                    item.get('question_en', ''),
                    item.get('result_zh', ''),
                    item.get('result_en', ''),
                )
                if part
            )
            objs = extract_objects(obj_text)
        else:
            objs = []
        if slugs:
            attr = f' data-topics="{_html_escape(",".join(slugs))}"'
            gt_pos = card.find('>')
            if gt_pos != -1:
                card = card[:gt_pos] + attr + card[gt_pos:]

        badges: list[str] = []
        for slug in slugs:
            spec = topic_by_slug.get(slug)
            if spec:
                badges.append(
                    f'<button type="button" class="card-topic-pill" data-topic="{spec.slug}" '
                    f'title="{_html_escape(spec.label_en)}">{_html_escape(spec.short)}</button>'
                )
        for obj in objs:
            href = f'/search?q={quote_plus(obj)}'
            badges.append(
                f'<a class="obj-tag" href="{href}" target="_top" data-obj="{_html_escape(obj)}" '
                f'title="Search {_html_escape(obj)} across corpus">{_html_escape(obj)}</a>'
            )
        if pid and citations_enabled:
            cinfo = cite_map.get(pid)
            default_src = 'inspire' if citation_mode == 'inspire' else 'scix'
            raw_src = str(cinfo['source'] if cinfo else default_src).strip().lower()
            is_inspire = raw_src == 'inspire'
            c_url = (
                cinfo['scix_url']
                if cinfo and cinfo.get('scix_url')
                else build_citation_url(pid, '', source=raw_src)
            )
            c_count = int(cinfo['citation_count']) if cinfo else 0
            badge_label = 'INSPIRE' if is_inspire else 'SciX'
            provider_name = 'INSPIRE-HEP' if is_inspire else 'NASA SciX'
            src_code = 'INSPIRE' if is_inspire else 'SCIX'
            if c_count > 0:
                times_word = 'time' if c_count == 1 else 'times'
                badges.append(
                    f'<a class="scix-tag is-cited" href="{_html_escape(c_url)}" target="_blank" '
                    f'rel="noopener noreferrer" data-cite-source="{_html_escape(raw_src)}" '
                    f'title="Cited {c_count} {times_word} ({src_code}) \u00b7 Open in {provider_name}">'
                    f'<span>{badge_label}</span><span class="ui-sep" aria-hidden="true"></span>'
                    f'<span>{c_count}</span></a>'
                )
            else:
                badges.append(
                    f'<a class="scix-tag" href="{_html_escape(c_url)}" target="_blank" '
                    f'rel="noopener noreferrer" data-cite-source="{_html_escape(raw_src)}" '
                    f'title="Open in {provider_name}">{badge_label}</a>'
                )

        if badges and card.endswith('</div>'):
            tags_div = f'<div class="paper-tags">{"".join(badges)}</div>\n</div>'
            card = card[:-6].rstrip() + '\n' + tags_div
        out.append(card)
        cursor = end

    out.append(clean[cursor:])
    return ''.join(out)


def render_report_html(
    date_str: str,
    paper_count: int,
    provider: str,
    body_content: str,
    db_path: str | None = None,
    *,
    reports_dir: str | None = None,
) -> str:
    """Wrap a finalized report body fragment in the full standalone HTML document.

    Args:
        date_str: Report date formatted as ``YYYY-MM-DD``.
        paper_count: Total number of papers in the daily report.
        provider: Provider slug shown in the header badge.
        body_content: Clean body fragment (index box, optional highlights, cards).
        db_path: Optional SQLite database path override for citation lookup.
        reports_dir: Optional reports root directory for default DB lookup.

    Returns:
        Complete UTF-8 standalone HTML document string.
    """
    decorated_body = _decorate_fragment_cards(
        body_content,
        db_path=db_path,
        reports_dir=reports_dir,
    )
    topic_catalog_json = safe_inline_json(
        [
            {'slug': topic.slug, 'short': topic.short, 'label': topic.label_en}
            for topic in topics.get_topics()
        ]
    )
    safe_site_title = _html_escape(config.SITE_TITLE)
    safe_date_html = _html_escape(date_str)
    safe_provider_html = _html_escape(provider)
    report_date_json = safe_inline_json(date_str)
    paper_count_label = f'{paper_count} {"paper" if paper_count == 1 else "papers"}'
    head_init_script = _render_head_init_script()
    theme_tokens_css = _render_theme_tokens_css()
    shared_card_js = _render_shared_card_js()
    extra_chip_css = render_topic_chip_css()
    report_date_label = _html_escape(_format_report_date_label(date_str))
    report_bilingual_css = _render_bilingual_report_css(include_highlights=True)
    report_lang_btn_html = _render_lang_toggle_button_html()
    report_theme_btn_html = _render_theme_toggle_button_html()
    report_bilingual_js = _render_bilingual_report_js()
    report_shared_css = render_shared_polish_css(include_scroll_fade=True)
    report_search_hl_css = _render_search_highlight_css()
    report_search_hl_js = _render_search_highlight_js()
    report_shortcuts_js = _render_frame_shortcuts_js()
    report_overlay_css = render_ui_overlay_css()
    report_overlay_js = render_ui_overlay_js()
    html_layout = f"""\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="light dark">
<title>{safe_site_title} \u00b7 {safe_date_html}</title>
{head_init_script}
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{GOOGLE_FONTS_HREF}">
<style>
{theme_tokens_css}
* {{ box-sizing: border-box; }}
html {{ overflow-y: scroll; scrollbar-gutter: stable; margin: 0; padding: 0; }}
body {{
    margin: 0;
    padding: 0;
    font-family: {FONT_SANS};
    background: var(--bg);
    color: var(--text);
    line-height: 1.65;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    font-feature-settings: "kern", "liga", "palt";
}}
.container {{
    max-width: 1076px;
    margin: 0 auto;
    padding: 24px 28px 64px;
}}
html.in-frame .container {{ padding-top: 12px; }}
html.in-frame .report-header {{ display: none; }}
html.in-frame .report-tools {{ margin-top: 0; }}
html:not(.in-frame) .report-tools {{ display: none; }}
html:not(.in-frame) .paper-item {{ scroll-margin-top: 24px; }}
@media print {{ .report-tools {{ display: none; }} }}
a {{ color: var(--link); text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
code {{
    font-family: {FONT_MONO};
    font-size: 0.9em;
}}
.report-header {{
    position: relative;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 14px;
    margin: 0 0 18px;
    padding: 0 0 14px;
    border-bottom: 1px solid var(--border);
    text-align: left;
}}
.report-header::after {{
    content: '';
    position: absolute;
    left: 0;
    bottom: -1px;
    width: 44px;
    height: 2px;
    border-radius: 2px;
    background: var(--primary);
}}
.page-heading {{
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
    flex-wrap: wrap;
}}
.page-head-icon {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 34px;
    height: 34px;
    flex-shrink: 0;
    border-radius: 9px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--primary);
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}}
.page-head-icon svg {{
    width: 17px;
    height: 17px;
    display: block;
}}
.page-head-titles {{
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 6px 12px;
    min-width: 0;
}}
.report-header h1 {{
    margin: 0;
    font-family: {FONT_DISPLAY};
    font-size: 1.5rem;
    font-weight: 580;
    letter-spacing: -0.022em;
    line-height: 1.15;
    color: var(--text-bright);
    font-variant-numeric: lining-nums proportional-nums;
}}
.page-head-sep {{
    width: 1.5px;
    height: 18px;
    border-radius: 1px;
    background: var(--border-strong);
    align-self: center;
    flex-shrink: 0;
}}
.page-head-sub {{
    margin: 0;
    font-family: {FONT_DISPLAY};
    font-size: 1.4rem;
    font-weight: 400;
    letter-spacing: -0.016em;
    line-height: 1.15;
    color: var(--text-muted);
    font-variant-numeric: lining-nums proportional-nums;
}}
.header-right {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
}}
.meta {{
    display: inline-flex;
    align-items: center;
    height: 28px;
    margin: 0;
    padding: 0 11px;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--surface);
    color: var(--text-muted);
    font-size: 0.76rem;
    font-weight: 500;
    line-height: 1;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
}}
{report_bilingual_css}
.report-tools {{
    position: sticky;
    top: 10px;
    z-index: 20;
    margin: 0 0 22px;
    padding: 10px 14px;
    border: 1px solid var(--border);
    border-radius: 14px;
    background: color-mix(in srgb, var(--surface) 84%, transparent);
    box-shadow: 0 4px 18px rgba(15, 23, 42, 0.06), 0 1px 2px rgba(15, 23, 42, 0.04);
    backdrop-filter: blur(22px) saturate(180%);
    -webkit-backdrop-filter: blur(22px) saturate(180%);
}}
@media (prefers-reduced-transparency: reduce) {{
    .report-tools {{
        background: var(--surface) !important;
        backdrop-filter: none !important;
        -webkit-backdrop-filter: none !important;
    }}
}}
.tool-row {{
    display: grid;
    grid-template-columns: minmax(220px, 1fr) 132px 152px auto minmax(116px, auto);
    gap: 8px;
    align-items: center;
}}
.report-tools input,
.report-tools select {{
    width: 100%;
    min-height: 33px;
    border: 1px solid transparent;
    border-radius: 8px;
    background-color: var(--surface-alt);
    color: var(--text-bright);
    padding: 6px 10px;
    font: inherit;
    font-size: 0.84em;
    transition: border-color 140ms var(--ease-out), background-color 140ms var(--ease-out), box-shadow 140ms var(--ease-out);
}}
.report-tools select {{
    padding-right: 30px;
}}
.report-tools input:hover,
.report-tools select:hover {{
    border-color: var(--primary);
}}
.report-tools input:focus,
.report-tools select:focus {{
    outline: 0;
    background-color: var(--surface);
    border-color: var(--primary);
    box-shadow: 0 0 0 3px var(--primary-soft);
}}
.tool-btn {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    align-self: stretch;
    min-height: 33px;
    padding: 0 12px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface);
    color: var(--text);
    cursor: pointer;
    font: inherit;
    font-size: 0.8em;
    font-weight: 600;
    line-height: 1;
    white-space: nowrap;
    box-shadow: 0 1px 1px rgba(15, 23, 42, 0.03);
    transition: background-color 140ms var(--ease-out), color 140ms var(--ease-out), border-color 140ms var(--ease-out);
}}
.tool-btn.is-active {{
    border-color: var(--border-strong);
    color: var(--text-bright);
}}
.tool-btn:hover {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
}}
.visible-count {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    height: 28px;
    padding: 0 11px;
    border: 1px solid var(--border);
    border-radius: 999px;
    background: var(--surface);
    color: var(--text-muted);
    font-family: inherit;
    font-size: 0.76rem;
    font-weight: 500;
    line-height: 1;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    transition: background-color 140ms var(--ease-out), border-color 140ms var(--ease-out), color 140ms var(--ease-out);
}}
.visible-count .vc-num {{
    color: var(--text-bright);
    font-weight: 600;
}}
.visible-count .vc-sep {{
    color: var(--text-dim);
}}
.visible-count.is-filtered {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
}}
.visible-count.is-filtered .vc-num,
.visible-count.is-filtered .vc-sep {{
    color: var(--primary);
}}
.visible-count.is-filtered .vc-sep {{
    opacity: 0.55;
}}
.mini-index {{
    display: flex;
    gap: 3px;
    overflow-x: auto;
    padding-top: 8px;
    margin-top: 6px;
    border-top: 1px solid color-mix(in srgb, var(--border) 65%, transparent);
    scrollbar-width: none;
}}
.mini-index::-webkit-scrollbar {{ display: none; }}
.mini-index:empty {{ display: none; }}
.mini-index a {{
    flex: 0 0 auto;
    min-width: 26px;
    padding: 3px 6px;
    border: 1px solid transparent;
    border-radius: 7px;
    background: transparent;
    color: var(--text-dim);
    text-align: center;
    font-size: 0.74em;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    text-decoration: none;
    transition: background-color 140ms var(--ease-out), color 140ms var(--ease-out);
}}
.mini-index a:hover,
.mini-index a.is-active {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
    text-decoration: none;
}}
.mini-index a.is-starred {{
    background: var(--highlight-pill);
    color: var(--highlight);
    opacity: 1;
}}
.mini-index a.is-obsidian {{
    background: var(--obsidian-bg);
    color: var(--obsidian-fg);
}}
.empty-filter {{
    display: none;
    margin: 16px 0;
    padding: 14px 16px;
    border: 1px solid var(--border);
    border-radius: 12px;
    color: var(--text-muted);
    background: var(--surface);
    font-size: 0.9em;
}}
.empty-filter.is-visible {{ display: block; }}
.highlight-box {{
    position: relative;
    background: var(--highlight-bg);
    border: 1px solid var(--highlight-border);
    padding: 20px 24px;
    border-radius: 14px;
    margin: 22px 0;
    box-shadow: var(--card-shadow);
}}
.highlight-box::before {{
    content: '';
    position: absolute;
    left: 0;
    top: 18px;
    bottom: 18px;
    width: 3px;
    border-radius: 0 3px 3px 0;
    background: var(--highlight);
    opacity: 0.72;
}}
.highlight-box h3 {{
    margin: 0 0 12px;
    color: var(--highlight);
    font-family: {FONT_DISPLAY};
    font-size: 1.05rem;
    font-weight: 600;
    letter-spacing: -0.015em;
}}
.highlight-box p {{ margin: 8px 0; line-height: 1.68; }}
.highlight-box a {{
    display: inline-block;
    background: var(--highlight-pill);
    color: var(--highlight);
    padding: 1px 7px;
    margin-right: 6px;
    border-radius: 6px;
    font-size: 0.84em;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    transition: background-color 140ms var(--ease-out), color 140ms var(--ease-out);
}}
.highlight-box a:hover {{
    background: var(--highlight);
    color: #ffffff;
    text-decoration: none;
}}
.index-box {{ display: none !important; }}
.paper-item {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 22px 26px;
    margin: 16px 0;
    box-shadow: var(--card-shadow);
    scroll-margin-top: 136px;
    transition: border-color 180ms var(--ease-out), box-shadow 180ms var(--ease-out);
}}
.paper-item:hover {{
    border-color: var(--border-strong);
    box-shadow: var(--card-shadow-hover);
}}
.paper-item:target,
.paper-item.is-target {{
    border-color: var(--primary);
    box-shadow: var(--card-shadow), 0 0 0 3px var(--primary-soft);
}}
.paper-item p {{ margin: 7px 0; line-height: 1.68; }}
.paper-item p > strong {{ color: var(--text-muted); font-weight: 600; }}
.paper-item p.p-field-en {{
    margin: 7px 0;
    color: var(--text);
}}
.paper-item p.p-title-zh {{
    margin: 4px 0 4px;
    font-size: 1.22em;
    font-weight: 700;
    letter-spacing: -0.015em;
    line-height: 1.44;
    color: var(--text-bright);
}}
.paper-item p.p-title-en {{
    margin: 0 0 8px;
    font-family: {FONT_SERIF};
    font-size: 1.12em;
    font-weight: 500;
    line-height: 1.42;
    color: var(--title-en);
}}
.paper-item p.p-authors {{
    margin: 0 0 14px;
    padding-bottom: 12px;
    border-bottom: 1px solid color-mix(in srgb, var(--border) 70%, transparent);
    font-size: 0.83em;
    color: var(--text-muted);
}}
.sr-only-label {{
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
}}
.fallback-abstract {{
    margin-top: 12px;
    padding: 10px 0 2px;
    border: 0;
    border-top: 1px solid color-mix(in srgb, var(--border) 65%, transparent);
    border-radius: 0;
    background: transparent;
    font-size: 0.92em;
}}
.fallback-abstract summary {{
    list-style: none;
    display: flex;
    align-items: center;
    gap: 6px;
    cursor: pointer;
    color: var(--text-muted);
    font-size: 0.9em;
    font-weight: 500;
    transition: color 140ms var(--ease-out);
}}
.fallback-abstract summary:hover {{ color: var(--text-bright); }}
.fallback-abstract summary::-webkit-details-marker {{ display: none; }}
.fallback-abstract summary::before {{
    content: '';
    display: inline-block;
    width: 6px;
    height: 6px;
    flex-shrink: 0;
    border-right: 1.6px solid currentColor;
    border-bottom: 1.6px solid currentColor;
    transform: rotate(-45deg);
    margin-right: 2px;
    transition: transform 180ms var(--ease-out);
}}
.fallback-abstract[open] > summary::before {{ transform: rotate(45deg); }}
.fallback-abstract::details-content {{
    interpolate-size: allow-keywords;
    overflow: clip;
    contain: layout;
}}
.fallback-abstract:not([open])::details-content {{ block-size: 0; }}
@media (prefers-reduced-motion: no-preference) {{
    .fallback-abstract::details-content {{
        transition: block-size, content-visibility, display;
        transition-duration: 240ms;
        transition-timing-function: var(--ease-out);
        transition-behavior: allow-discrete;
    }}
}}
.paper-actions {{
    float: right;
    display: inline-flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 2px;
    max-width: min(100%, 176px);
    margin: -3px 0 0 12px;
}}
.paper-action-btn {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 30px;
    height: 30px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: 8px;
    background: transparent;
    color: var(--text-dim);
    cursor: pointer;
    white-space: nowrap;
    line-height: 1;
    transition: background-color 140ms var(--ease-out), color 140ms var(--ease-out), border-color 140ms var(--ease-out), transform var(--dur-press) var(--ease-out);
}}
.paper-action-btn:hover {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
}}
.paper-action-btn svg {{
    width: 16px;
    height: 16px;
    display: block;
    stroke: currentColor;
    fill: none;
    stroke-width: 1.85;
    stroke-linecap: round;
    stroke-linejoin: round;
}}
.paper-action-btn svg.is-filled {{
    fill: currentColor;
}}
.paper-action-btn.is-active {{
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary);
}}
.star-toggle-btn.is-active {{
    background: var(--highlight-pill);
    border-color: var(--highlight-border);
    color: var(--highlight);
}}
.obsidian-save-btn.is-active {{
    background: var(--obsidian-bg);
    border-color: var(--obsidian-border);
    color: var(--obsidian-fg);
}}
.paper-item.is-hidden {{ display: none; }}
.paper-item.is-starred {{
    border-color: var(--highlight-border);
    box-shadow: var(--card-shadow), 0 0 0 2px rgba(217, 119, 6, 0.12);
}}
.paper-item.is-obsidian {{
    border-color: color-mix(in srgb, var(--obsidian-border) 65%, var(--border));
}}
h3 {{
    color: var(--text-muted);
    margin: 0 0 10px;
    padding: 0;
    font-size: 0.85rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
}}
h3 a {{ color: var(--text-muted); transition: color 140ms var(--ease-out); }}
h3 a:hover {{ color: var(--primary); text-decoration: underline; }}
.status-tag {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-family: {FONT_SANS};
    font-size: 0.78em;
    font-weight: 600;
    margin-left: 8px;
    vertical-align: 1px;
}}
.status-published {{ background: var(--status-published-bg); color: var(--status-published-fg); }}
.status-accepted {{ background: var(--status-accepted-bg); color: var(--status-accepted-fg); }}
.status-submitted {{ background: var(--status-submitted-bg); color: var(--status-submitted-fg); }}
.method-tag {{
    display: inline-block;
    background: var(--surface-alt);
    color: var(--text-muted);
    border: 1px solid var(--border);
    padding: 1px 8px;
    border-radius: 999px;
    font-size: 0.8em;
    font-weight: 500;
    margin-right: 6px;
}}
.errbar {{
    display: inline-block;
    vertical-align: -0.45em;
    font-size: 0.72em;
    line-height: 1;
    margin: 0 2px;
    text-align: left;
}}
.errbar sup,
.errbar sub {{
    display: block;
    font-size: 1em;
    line-height: 1.05;
    vertical-align: baseline;
    position: static;
    top: auto;
    bottom: auto;
    margin: 0;
    padding: 0;
}}
strong {{ color: var(--text); font-weight: 600; }}
{extra_chip_css}
{report_shared_css}
{report_search_hl_css}
{report_overlay_css}
@media (max-width: 820px) {{
    .container {{ padding: 18px 14px 48px; }}
    .report-header h1 {{ font-size: 1.34rem; }}
    .page-head-sub {{ font-size: 1.12rem; }}
    .page-head-sep {{ display: none; }}
}}
@media (max-width: 600px) {{
    .container {{ padding: 16px 12px 40px; }}
    .report-header {{ align-items: flex-start; }}
    .report-tools {{ margin-top: 0; }}
    .tool-row {{ grid-template-columns: 1fr; }}
    .visible-count {{ justify-self: start; }}
    .paper-actions {{
        float: none;
        display: flex;
        justify-content: flex-start;
        margin: 8px 0 4px;
    }}
    .index-box, .paper-item {{ padding: 14px 16px; }}
}}
</style>
</head>
<body>
<div class="container">
    <header class="report-header" data-provider="{safe_provider_html}">
        <div class="page-heading">
            <span class="page-head-icon" aria-hidden="true">
                <svg viewBox="0 0 20 20" fill="none"><rect x="3" y="4.2" width="14" height="12.8" rx="2.2" stroke="currentColor" stroke-width="1.5" /><path d="M3 8.2h14M6.8 2.5v2.8M13.2 2.5v2.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" /></svg>
            </span>
            <div class="page-head-titles">
                <h1>{report_date_label}</h1>
                <span class="page-head-sep" aria-hidden="true"></span>
                <p class="page-head-sub">Daily digest</p>
            </div>
        </div>
        <div class="header-right">
            <p class="meta" title="{safe_date_html} \u00b7 Generated by {safe_provider_html}">{paper_count_label}</p>
            {report_lang_btn_html}
            {report_theme_btn_html}
        </div>
    </header>
    <section class="report-tools" aria-label="Report tools">
        <div class="tool-row">
            <input id="report-search" type="search" placeholder="Search title, author, method, result..." autocomplete="off" />
            <select id="status-filter" aria-label="Filter by status">
                <option value="all">All statuses</option>
                <option value="accepted">Accepted</option>
                <option value="published">Published</option>
                <option value="submitted">Submitted</option>
            </select>
            <select id="method-filter" aria-label="Filter by method">
                <option value="all">All methods</option>
            </select>
            <button id="clear-filters" class="tool-btn" type="button">Clear</button>
            <span id="visible-count" class="visible-count"><strong class="vc-num">{paper_count}</strong><span class="vc-sep">/</span><span>{paper_count} shown</span></span>
        </div>
        <div id="topic-chips" class="topic-chips-bar" aria-label="Filter by topic"></div>
        <nav id="paper-mini-index" class="mini-index" aria-label="Paper index"></nav>
    </section>
    <div id="empty-filter" class="empty-filter">No papers match the current filters.</div>
    {decorated_body}
</div>
<script>
{shared_card_js}
function focusPaperHash(raw) {{
    const id = String(raw || '').replace(/^#/, '');
    if (!/^p\\d+$/.test(id) || typeof document === 'undefined') return;
    let target = document.getElementById ? document.getElementById(id) : null;
    if (!target && document.querySelectorAll) {{
        document.querySelectorAll('.paper-item').forEach(function(item) {{
            if (item.id === id) target = item;
        }});
    }}
    if (!target) return;
    if (document.querySelectorAll) {{
        document.querySelectorAll('.paper-item').forEach(function(el) {{
            el.classList.remove('is-target');
        }});
    }}
    target.classList.add('is-target');
    if (target.scrollIntoView) {{
        target.scrollIntoView({{behavior: 'auto', block: 'center'}});
    }}
}}
{report_bilingual_js}
{report_search_hl_js}
{report_shortcuts_js}
if (typeof document !== 'undefined' && document.documentElement) {{
    try {{
        if (window.self !== window.top) {{
            document.documentElement.classList.add('in-frame');
        }}
        const savedTheme = localStorage.getItem('arxiv-report:theme');
        if (savedTheme === 'light' || savedTheme === 'dark') {{
            document.documentElement.setAttribute('data-theme', savedTheme);
        }}
    }} catch (err) {{}}
    initStandaloneLangUi();
    initFrameShortcuts();
    if (typeof window !== 'undefined' && window.addEventListener) {{
        window.addEventListener('message', function(e) {{
            if (!isTrustedMessageOrigin(e)) return;
            const msg = e && e.data;
            if (!msg) return;
            if (msg.type === 'arxiv-scroll-target') {{
                focusPaperHash(msg.targetId);
                return;
            }}
            if (msg.type === 'arxiv-lang-change') {{
                applyReportLang(msg.lang, false);
                return;
            }}
            if (msg.type !== 'arxiv-theme-change') return;
            applyReportTheme(msg.theme === 'light' || msg.theme === 'dark' ? msg.theme : '', false);
        }});
        window.addEventListener('hashchange', function() {{
            if (window.location && window.location.hash) {{
                focusPaperHash(window.location.hash);
            }}
        }});
    }}
}}
document.addEventListener('click', function(e) {{
    const link = e.target.closest('a[href^="#"]');
    if (!link) return;
    const id = link.getAttribute('href').slice(1);
    if (!id) return;
    const target = document.getElementById(id);
    if (!target) return;
    e.preventDefault();
    document.querySelectorAll('.is-target').forEach(el => el.classList.remove('is-target'));
    target.classList.add('is-target');
    target.scrollIntoView({{behavior: 'auto', block: 'center'}});
}});
</script>
<script>
const REPORT_DATE = {report_date_json};
const TOPIC_CATALOG = {topic_catalog_json};
const UNMARKED_PREFIX = 'arxiv-report-obsidian-unmarked:';

function paperField(item, label) {{
    const paras = item.querySelectorAll('p');
    for (const p of paras) {{
        const strong = p.querySelector('strong');
        if (strong && strong.textContent.trim() === label) {{
            let raw = p.textContent.slice(strong.textContent.length);
            const enTag = p.querySelector ? p.querySelector('.method-tag-en') : null;
            if (enTag && enTag.textContent) {{
                const tagStr = enTag.textContent;
                const idx = raw.indexOf(tagStr);
                if (idx === 0 || (idx > 0 && raw.slice(0, idx).trim() === '')) {{
                    raw = raw.slice(idx + tagStr.length);
                }}
            }}
            return raw.trim();
        }}
    }}
    return '';
}}

function paperFieldAny(item, labels) {{
    for (const lbl of labels) {{
        const val = paperField(item, lbl);
        if (val) return val;
    }}
    return '';
}}

function paperNumber(item) {{
    const id = item.id || '';
    const match = id.match(/p(\\d+)/);
    if (match) return match[1];
    const link = item.querySelector('h3 a');
    return link ? link.textContent.trim() : '';
}}

function paperStatus(item) {{
    const tag = item.querySelector('.status-tag');
    if (!tag) return 'submitted';
    if (tag.classList.contains('status-accepted')) return 'accepted';
    if (tag.classList.contains('status-published')) return 'published';
    return 'submitted';
}}

function paperStatusLabel(item) {{
    const tag = item.querySelector('.status-tag');
    return tag ? tag.textContent.trim() : '';
}}

function paperHasStatusTag(item) {{
    return Boolean(item.querySelector('.status-tag'));
}}

function paperMethod(item) {{
    const tag = item.querySelector('.method-tag');
    return tag ? tag.textContent.trim().replace(/^\\[(.*)\\]$/, '$1') : '';
}}

function paperTopics(item) {{
    return String((item && item.dataset && item.dataset.topics) || '')
        .split(',')
        .map(function(s) {{ return s.trim(); }})
        .filter(Boolean);
}}

function paperObjects(item) {{
    if (!item || !item.querySelectorAll) return [];
    const out = [];
    const seen = new Set();
    item.querySelectorAll('.obj-tag').forEach(function(el) {{
        const val = String((el.dataset && el.dataset.obj) || el.textContent || '').trim();
        if (!val || seen.has(val)) return;
        seen.add(val);
        out.push(val);
    }});
    return out;
}}

function paperCitation(item) {{
    const el = item && item.querySelector ? item.querySelector('.scix-tag') : null;
    if (!el) return {{scixUrl: '', citationCount: 0, citeSource: 'scix'}};
    const txt = String(el.textContent || '');
    const m = txt.match(/(?:SciX|INSPIRE)\\s*(?:[\\u00b7|]\\s*)?(\\d+)/i);
    const srcAttr = el.getAttribute ? (el.getAttribute('data-cite-source') || '') : '';
    const citeSource = srcAttr || (/inspire/i.test(txt) ? 'inspire' : 'scix');
    return {{
        scixUrl: String(el.href || (el.getAttribute && el.getAttribute('href')) || '').trim(),
        citationCount: m ? parseInt(m[1], 10) : 0,
        citeSource: citeSource
    }};
}}

function buildPaperData(item) {{
    const link = item.querySelector('h3 a');
    return {{
        url: link ? link.href : '',
        arxivId: link ? link.textContent.trim() : '',
        titleEn: paperField(item, '英文标题：'),
        titleZh: paperField(item, '中文标题：'),
        authors: paperField(item, '作者：'),
        question: paperField(item, '研究问题：'),
        questionEn: paperFieldAny(item, ['Research Question:', 'Research Question']),
        method: paperField(item, '研究方法：'),
        methodEn: paperFieldAny(item, ['Method:', 'Method']),
        methodTag: paperMethod(item),
        result: paperField(item, '研究结果：'),
        resultEn: paperFieldAny(item, ['Results:', 'Results']),
        caveat: paperField(item, '潜在不足与延伸方向：'),
        caveatEn: paperFieldAny(item, [
            'Limitations & Next Steps:',
            'Limitations & Next Steps',
            'Limitations and Next Steps:',
            'Limitations and Next Steps'
        ]),
        summary: paperFieldAny(item, ['摘要：', 'Abstract:', 'Abstract']),
        status: paperStatus(item),
        reportDate: REPORT_DATE
    }};
}}

function paperIdentity(item) {{
    const data = buildPaperData(item);
    return data.arxivId || item.id || 'paper';
}}

function paperStateBase(item) {{
    return 'arxiv-report:' + REPORT_DATE + ':' + paperIdentity(item);
}}

function paperStateKey(item, kind) {{
    return paperStateBase(item) + ':' + kind;
}}

function paperSnapshot(item) {{
    const data = buildPaperData(item);
    const cite = paperCitation(item);
    return Object.assign(data, {{
        reportDate: REPORT_DATE,
        reportHref: '/r/' + REPORT_DATE + '#' + item.id,
        number: paperNumber(item),
        status: paperStatus(item),
        statusLabel: paperStatusLabel(item),
        statusVisible: paperHasStatusTag(item),
        methodTag: paperMethod(item),
        topics: paperTopics(item),
        objects: paperObjects(item),
        scixUrl: cite.scixUrl,
        citationCount: cite.citationCount,
        citeSource: cite.citeSource
    }});
}}

function hasActivePaperState(item) {{
    return readPaperState(item, 'starred') === '1'
        || readPaperState(item, 'obsidian') === '1'
        || readPaperState(item, 'crafted') === '1';
}}

function writePaperSnapshot(item) {{
    try {{
        localStorage.setItem(paperStateBase(item) + ':paper', JSON.stringify(paperSnapshot(item)));
    }} catch (_err) {{
        // browsers may block localStorage in some embedded contexts
    }}
}}

function syncPaperSnapshot(item) {{
    if (hasActivePaperState(item)) {{
        writePaperSnapshot(item);
        return;
    }}
    try {{
        localStorage.removeItem(paperStateBase(item) + ':paper');
    }} catch (_err) {{}}
}}

function readPaperState(item, kind) {{
    try {{
        return window.localStorage.getItem(paperStateKey(item, kind)) || '';
    }} catch (_err) {{
        return '';
    }}
}}

function writePaperState(item, kind, value) {{
    try {{
        if (value) {{
            localStorage.setItem(paperStateKey(item, kind), value);
        }} else {{
            localStorage.removeItem(paperStateKey(item, kind));
        }}
    }} catch (_err) {{
        // browsers may block localStorage in some embedded contexts
    }}
}}

{report_overlay_js}

function readRawStorage(key) {{
    try {{
        return window.localStorage.getItem(key) || '';
    }} catch (_err) {{
        return '';
    }}
}}

function writeRawStorage(key, value) {{
    try {{
        if (value) {{
            window.localStorage.setItem(key, value);
        }} else {{
            window.localStorage.removeItem(key);
        }}
    }} catch (_err) {{}}
}}

function isPaperObsidianSaved(item) {{
    const id = paperIdentity(item);
    if (readPaperState(item, 'obsidian') === '1' || readPaperState(item, 'crafted') === '1') {{
        return true;
    }}
    if (!id || readRawStorage(UNMARKED_PREFIX + id) === '1') return false;
    const savedIds = Array.isArray(window.__OBSIDIAN_SAVED_IDS__) ? window.__OBSIDIAN_SAVED_IDS__ : [];
    return savedIds.indexOf(id) !== -1;
}}

function syncPaperState(item) {{
    const isStarred = readPaperState(item, 'starred') === '1';
    const isObsidian = isPaperObsidianSaved(item);
    item.dataset.starred = isStarred ? 'starred' : '';
    item.dataset.obsidian = isObsidian ? 'obsidian' : '';
    item.classList.toggle('is-starred', isStarred);
    item.classList.toggle('is-obsidian', isObsidian);

    const starBtn = item.querySelector('.star-toggle-btn');
    if (starBtn) {{
        setButtonIcon(starBtn, isStarred ? 'star-filled' : 'star');
        starBtn.classList.toggle('is-active', isStarred);
        starBtn.title = isStarred ? 'Remove star' : 'Mark as starred';
        starBtn.setAttribute('aria-label', starBtn.title);
    }}
    const obsidianBtn = item.querySelector('.obsidian-save-btn');
    if (obsidianBtn) {{
        setButtonIcon(obsidianBtn, isObsidian ? 'bookmark-filled' : 'bookmark');
        obsidianBtn.classList.toggle('is-active', isObsidian);
        obsidianBtn.title = isObsidian ? 'Remove Obsidian mark' : 'Save to Obsidian';
        obsidianBtn.setAttribute('aria-label', obsidianBtn.title);
    }}
    const indexLink = document.querySelector('#paper-mini-index a[data-target-id="' + item.id + '"]');
    if (indexLink) {{
        indexLink.classList.toggle('is-starred', isStarred);
        indexLink.classList.toggle('is-obsidian', isObsidian);
    }}
}}

function notifyPaperStateChanged() {{
    document.dispatchEvent(new CustomEvent('paper-state-change'));
}}

function buildObsidianMarkdown(item, note) {{
    return buildObsidianMarkdownFromData(buildPaperData(item), note);
}}

function toggleObsidianSave(item, btn, e) {{
    e.preventDefault();
    const data = buildPaperData(item);
    const id = String(data.arxivId || '').trim();
    if (isPaperObsidianSaved(item)) {{
        writePaperState(item, 'obsidian', '');
        writePaperState(item, 'crafted', '');
        if (id) writeRawStorage(UNMARKED_PREFIX + id, '1');
        syncPaperSnapshot(item);
        syncPaperState(item);
        notifyPaperStateChanged();
        if (typeof window !== 'undefined' && window.ArxivUI) {{
            window.ArxivUI.toast('Removed Obsidian mark', {{ kind: 'info' }});
        }}
        return;
    }}
    const runSave = function(note) {{
        fetch('/api/obsidian/save', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/json'}},
            body: JSON.stringify({{
                arxiv_id: id,
                url: data.url || '',
                title_en: data.titleEn || '',
                title_zh: data.titleZh || '',
                authors: data.authors || '',
                question: data.question || '',
                method: data.method || '',
                method_tag: data.methodTag || '',
                result: data.result || '',
                caveat: data.caveat || '',
                paper_status: data.status || 'submitted',
                report_date: data.reportDate || '',
                note: note || ''
            }})
        }}).then(function(resp) {{
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            return resp.json();
        }}).then(function() {{
            if (id) {{
                writeRawStorage(UNMARKED_PREFIX + id, '');
                if (Array.isArray(window.__OBSIDIAN_SAVED_IDS__) && window.__OBSIDIAN_SAVED_IDS__.indexOf(id) === -1) {{
                    window.__OBSIDIAN_SAVED_IDS__.push(id);
                }}
            }}
            writePaperState(item, 'obsidian', '1');
            writePaperSnapshot(item);
            syncPaperState(item);
            notifyPaperStateChanged();
            setButtonIcon(btn, 'check');
            btn.title = 'Saved to Obsidian';
            if (typeof window !== 'undefined' && window.ArxivUI) {{
                window.ArxivUI.toast('Saved to Obsidian', {{ kind: 'success' }});
            }}
            setTimeout(function() {{
                setButtonIcon(btn, 'bookmark');
                syncPaperState(item);
            }}, 1500);
        }}).catch(function(err) {{
            console.error('Failed to save Obsidian note', err);
            if (typeof window !== 'undefined' && window.ArxivUI) {{
                window.ArxivUI.toast('Failed to save to Obsidian: ' + err.message, {{ kind: 'error' }});
            }}
        }});
    }};
    if (typeof window !== 'undefined' && window.ArxivUI && typeof window.ArxivUI.openNotePopover === 'function') {{
        window.ArxivUI.openNotePopover(btn, {{
            title: 'Save to Obsidian',
            submitLabel: 'Save',
            secondaryLabel: 'Copy w/ note',
            onSubmit: runSave,
            onSecondary: function(note) {{ copyText(buildObsidianMarkdown(item, note), btn); }}
        }});
    }} else {{
        runSave('');
    }}
}}

function initPaperStateActions() {{
document.querySelectorAll('.paper-item').forEach(function(item) {{
    const h3 = item.querySelector('h3');
    if (!h3) return;
    if (h3.querySelector('.paper-actions')) return;
    const actions = document.createElement('span');
    actions.className = 'paper-actions';

    const starBtn = document.createElement('button');
    starBtn.type = 'button';
    starBtn.className = 'paper-action-btn star-toggle-btn';
    setButtonIcon(starBtn, 'star');
    starBtn.addEventListener('click', function() {{
        const next = readPaperState(item, 'starred') === '1' ? '' : '1';
        writePaperState(item, 'starred', next);
        syncPaperSnapshot(item);
        syncPaperState(item);
        notifyPaperStateChanged();
    }});

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'paper-action-btn obsidian-save-btn';
    setButtonIcon(btn, 'bookmark');
    btn.title = 'Save to Obsidian';
    btn.setAttribute('aria-label', 'Save to Obsidian');
    btn.addEventListener('click', function(e) {{
        toggleObsidianSave(item, btn, e);
    }});
    if (window.__ARXIV_CAN_WRITE__ === false) {{
        btn.style.display = 'none';
    }}

    const copyMd = document.createElement('button');
    copyMd.type = 'button';
    copyMd.className = 'paper-action-btn';
    setButtonIcon(copyMd, 'copy');
    copyMd.title = 'Copy Markdown';
    copyMd.setAttribute('aria-label', 'Copy Markdown');
    copyMd.addEventListener('click', function() {{
        copyText(buildObsidianMarkdown(item, ''), copyMd);
    }});

    const similarBtn = document.createElement('button');
    similarBtn.type = 'button';
    similarBtn.className = 'paper-action-btn similar-link-btn';
    setButtonIcon(similarBtn, 'similar');
    similarBtn.title = 'Find similar papers';
    similarBtn.setAttribute('aria-label', 'Find similar papers');
    similarBtn.addEventListener('click', function() {{
        const bare = String(paperIdentity(item) || '')
            .trim()
            .replace(/^arXiv:/i, '')
            .replace(/v\\d+$/i, '');
        if (bare) {{
            window.top.location.href = window.__ARXIV_STATIC_SITE__
                ? 'index.html#similar/' + encodeURIComponent(bare)
                : '/similar/' + encodeURIComponent(bare);
        }}
    }});

    actions.appendChild(starBtn);
    actions.appendChild(btn);
    actions.appendChild(copyMd);
    actions.appendChild(similarBtn);
    h3.appendChild(actions);
    syncPaperState(item);
}});
}}

function initReportTools() {{
    if (!document.getElementById) return;
    const papers = Array.from(document.querySelectorAll('.paper-item'));
    const search = document.getElementById('report-search');
    const status = document.getElementById('status-filter');
    const method = document.getElementById('method-filter');
    const clear = document.getElementById('clear-filters');
    const count = document.getElementById('visible-count');
    const index = document.getElementById('paper-mini-index');
    const chipsBar = document.getElementById('topic-chips');
    const empty = document.getElementById('empty-filter');
    if (!papers.length || !search || !status || !method || !clear || !count || !index) return;

    const methods = Array.from(new Set(papers.map(paperMethod).filter(Boolean))).sort();
    methods.forEach(function(name) {{
        const option = document.createElement('option');
        option.value = name;
        option.textContent = name;
        method.appendChild(option);
    }});

    document.querySelectorAll('.highlight-box h3').forEach(function(h) {{
        const txt = (h.textContent || '').trim();
        if (txt === '今日重点' || txt === "Today's Highlights") {{
            h.setAttribute('data-lang-role', 'hl-heading');
        }}
    }});
    const hlGroups = new Map();
    document.querySelectorAll('.highlight-box p').forEach(function(p) {{
        const attrLang = ((p.getAttribute && p.getAttribute('data-lang')) || '').toLowerCase();
        const isEn = attrLang === 'en'
            || p.classList.contains('hl-en')
            || (attrLang !== 'zh' && !p.classList.contains('hl-zh') && !/[\\u4e00-\\u9fff]/.test(p.textContent || ''));
        p.classList.add(isEn ? 'hl-en' : 'hl-zh');
        const link = p.querySelector ? p.querySelector('a') : null;
        const href = link && link.getAttribute ? link.getAttribute('href') : '';
        if (href && href.indexOf('#p') === 0) {{
            const entry = hlGroups.get(href) || {{zh: [], en: []}};
            entry[isEn ? 'en' : 'zh'].push(p);
            hlGroups.set(href, entry);
        }}
    }});
    hlGroups.forEach(function(entry) {{
        if (entry.zh.length && entry.en.length) {{
            entry.zh.forEach(function(p) {{ p.classList.add('has-hl-pair'); }});
            entry.en.forEach(function(p) {{ p.classList.add('has-hl-pair'); }});
        }}
    }});
    syncReportLangUi(currentReportLang());

    const topicCounts = {{}};
    const links = new Map();
    papers.forEach(function(item, i) {{
        item.querySelectorAll('.status-tag').forEach(function(tag) {{
            const norm = normalizeStatusLabel(tag.textContent);
            if (norm) tag.textContent = norm;
        }});
        if (!item.id) item.id = 'p' + (i + 1);
        item.dataset.searchText = normalizeText(item.textContent);
        item.dataset.status = paperStatus(item);
        item.dataset.method = paperMethod(item);
        const rawTopics = (item.dataset.topics || '').split(',').map(function(s) {{ return s.trim(); }}).filter(Boolean);
        rawTopics.forEach(function(slug) {{
            topicCounts[slug] = (topicCounts[slug] || 0) + 1;
        }});
        if (hasActivePaperState(item)) writePaperSnapshot(item);
        const a = document.createElement('a');
        a.href = '#' + item.id;
        a.dataset.targetId = item.id;
        a.textContent = paperNumber(item) || String(i + 1);
        a.title = item.querySelector('h3') ? item.querySelector('h3').textContent.trim() : a.textContent;
        index.appendChild(a);
        links.set(item.id, a);
        syncPaperState(item);
    }});

    let wantedTopic = 'all';
    const topicButtons = new Map();

    function syncTopicChipUi() {{
        topicButtons.forEach(function(chipBtn, slug) {{
            chipBtn.classList.toggle('is-active', slug === wantedTopic);
        }});
    }}

    if (chipsBar && Object.keys(topicCounts).length > 0) {{
        const allBtn = document.createElement('button');
        allBtn.type = 'button';
        allBtn.className = 'topic-chip is-active';
        allBtn.dataset.topic = 'all';
        allBtn.innerHTML = '<span>All</span><span class="chip-count">' + papers.length + '</span>';
        allBtn.addEventListener('click', function() {{
            wantedTopic = 'all';
            syncTopicChipUi();
            applyFilters();
        }});
        chipsBar.appendChild(allBtn);
        topicButtons.set('all', allBtn);

        TOPIC_CATALOG.forEach(function(spec) {{
            const cnt = topicCounts[spec.slug] || 0;
            if (!cnt) return;
            const chip = document.createElement('button');
            chip.type = 'button';
            chip.className = 'topic-chip';
            chip.dataset.topic = spec.slug;
            chip.title = spec.label;
            const labelSpan = document.createElement('span');
            labelSpan.textContent = spec.short;
            const countSpan = document.createElement('span');
            countSpan.className = 'chip-count';
            countSpan.textContent = String(cnt);
            chip.appendChild(labelSpan);
            chip.appendChild(countSpan);
            chip.addEventListener('click', function() {{
                wantedTopic = wantedTopic === spec.slug ? 'all' : spec.slug;
                syncTopicChipUi();
                applyFilters();
            }});
            chipsBar.appendChild(chip);
            topicButtons.set(spec.slug, chip);
        }});

        document.addEventListener('click', function(e) {{
            const pill = e.target.closest ? e.target.closest('.card-topic-pill') : null;
            if (!pill || !pill.dataset.topic) return;
            wantedTopic = wantedTopic === pill.dataset.topic ? 'all' : pill.dataset.topic;
            syncTopicChipUi();
            applyFilters();
        }});
    }}
    document.addEventListener('click', function(e) {{
        const objTag = e.target.closest ? e.target.closest('.obj-tag') : null;
        if (objTag && window.__ARXIV_STATIC_SITE__) {{
            const q = objTag.dataset.obj || (objTag.textContent || '').trim();
            if (q) {{
                e.preventDefault();
                window.top.location.href = 'index.html#search/' + encodeURIComponent(q);
            }}
        }}
    }});

    function applyFilters() {{
        const q = normalizeText(search.value);
        const wantedStatus = status.value;
        const wantedMethod = method.value;
        let visible = 0;
        papers.forEach(function(item) {{
            const okSearch = !q || item.dataset.searchText.includes(q);
            const okStatus = wantedStatus === 'all' || item.dataset.status === wantedStatus;
            const okMethod = wantedMethod === 'all' || item.dataset.method === wantedMethod;
            const itemTopics = item.dataset.topics ? item.dataset.topics.split(',') : [];
            const okTopic = wantedTopic === 'all' || itemTopics.indexOf(wantedTopic) !== -1;
            const show = okSearch && okStatus && okMethod && okTopic;
            item.classList.toggle('is-hidden', !show);
            const link = links.get(item.id);
            if (link) link.hidden = !show;
            if (show) visible += 1;
        }});
        const isFiltered = Boolean(
            q
            || (wantedStatus && wantedStatus !== 'all')
            || (wantedMethod && wantedMethod !== 'all')
            || (wantedTopic && wantedTopic !== 'all')
        );
        count.innerHTML = '<strong class="vc-num">' + visible + '</strong><span class="vc-sep">/</span><span>' + papers.length + ' shown</span>';
        if (count.classList) count.classList.toggle('is-filtered', isFiltered);
        if (clear.classList) clear.classList.toggle('is-active', isFiltered);
        if (empty) empty.classList.toggle('is-visible', visible === 0);
        updateSearchHighlights(search.value);
    }}

    search.addEventListener('input', applyFilters);
    status.addEventListener('change', applyFilters);
    method.addEventListener('change', applyFilters);
    document.addEventListener('paper-state-change', function() {{
        papers.forEach(syncPaperState);
        applyFilters();
    }});
    clear.addEventListener('click', function() {{
        search.value = '';
        status.value = 'all';
        method.value = 'all';
        wantedTopic = 'all';
        syncTopicChipUi();
        applyFilters();
    }});
    applyFilters();

    document.querySelectorAll('.index-box').forEach(function(box) {{
        box.hidden = true;
    }});

    const EN_LABELS = {{
        '研究问题：': 'Research Question',
        '研究方法：': 'Method',
        '研究结果：': 'Results',
        '潜在不足与延伸方向：': 'Limitations & Next Steps',
    }};

    papers.forEach(function(item) {{
        const h3 = item.querySelector('h3');
        if (!h3) return;
        let pZh = null;
        let pEn = null;
        let pAuth = null;
        const zhFieldMap = new Map();
        const enFieldMap = new Map();
        Array.from(item.querySelectorAll(':scope > p')).forEach(function(p) {{
            const st = p.querySelector('strong');
            if (!st) return;
            const lbl = st.textContent.trim();
            if (lbl === '中文标题：') pZh = p;
            else if (lbl === '英文标题：') pEn = p;
            else if (lbl === '作者：') pAuth = p;
            else if (EN_LABELS[lbl]) {{
                st.setAttribute('data-en-label', EN_LABELS[lbl]);
                zhFieldMap.set(lbl, p);
            }} else {{
                const cleanEn = lbl.replace(/[:：]\\s*$/, '');
                if (cleanEn === 'Research Question' || cleanEn === 'Method' || cleanEn === 'Results'
                    || cleanEn === 'Limitations & Next Steps' || cleanEn === 'Limitations and Next Steps') {{
                    p.classList.add('p-field-en');
                    const key = cleanEn === 'Limitations and Next Steps' ? 'Limitations & Next Steps' : cleanEn;
                    enFieldMap.set(key, p);
                }}
            }}
        }});
        if (pZh && pEn) item.classList.add('has-title-pair');
        const ordered = [pZh, pEn, pAuth].filter(Boolean);
        let anchor = h3;
        ordered.forEach(function(p) {{
            const st = p.querySelector('strong');
            if (st) st.classList.add('sr-only-label');
            if (p === pZh) p.classList.add('p-title-zh');
            else if (p === pEn) p.classList.add('p-title-en');
            else if (p === pAuth) p.classList.add('p-authors');
            anchor.insertAdjacentElement('afterend', p);
            anchor = p;
        }});
        const mTag = item.querySelector('.method-tag');
        Object.keys(EN_LABELS).forEach(function(zhKey) {{
            const zhP = zhFieldMap.get(zhKey);
            const enP = enFieldMap.get(EN_LABELS[zhKey]);
            if (zhP && enP) {{
                zhP.classList.add('has-en-pair');
                enP.classList.add('has-zh-pair');
                zhP.insertAdjacentElement('afterend', enP);
            }}
            if (zhKey === '研究方法：' && enP && mTag && !(enP.querySelector && enP.querySelector('.method-tag-en'))) {{
                const enStrong = enP.querySelector('strong');
                const tagCopy = document.createElement('span');
                tagCopy.className = 'method-tag method-tag-en';
                tagCopy.textContent = mTag.textContent.trim();
                if (enStrong) {{
                    enStrong.insertAdjacentElement('afterend', tagCopy);
                }} else {{
                    enP.appendChild(tagCopy);
                }}
            }}
        }});
    }});
}}

initPaperStateActions();
initReportTools();
if (typeof window !== 'undefined' && window.location && window.location.hash) {{
    focusPaperHash(window.location.hash);
}}
</script>
</body>
</html>"""
    return html_layout


def build_staged_report_path(date_str: str, reports_dir: str | None = None) -> str:
    """Return the staging file path for an unsynced or pending generated report."""
    target_dir = config.REPORTS_DIR if reports_dir is None else reports_dir
    ns = get_cache_namespace_prefix()
    return os.path.join(target_dir, '.cache', 'unsynced', f'{ns}{date_str}.json')


def stage_unsynced_report(
    date_str: str,
    body_content: str,
    provider: str,
    papers: list[dict],
    reports_dir: str | None = None,
    *,
    base_fragment_sha256: str = '',
) -> str:
    """Persist generated LLM output with CAS revision hashes for zero-LLM recovery."""
    path = build_staged_report_path(date_str, reports_dir)
    payload = {
        'date': date_str,
        'provider': provider,
        'fragment_sha256': hash_digest_revision(body_content),
        'base_fragment_sha256': str(base_fragment_sha256 or ''),
        'body_content': body_content,
        'papers': papers,
    }
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return path


def list_staged_unsynced_reports(reports_dir: str | None = None) -> list[str]:
    """Return sorted ISO report dates currently present in the unsynced staging dir."""
    target_dir = config.REPORTS_DIR if reports_dir is None else reports_dir
    stage_dir = os.path.join(target_dir, '.cache', 'unsynced')
    if not os.path.isdir(stage_dir):
        return []
    ns = get_cache_namespace_prefix()
    dates: list[str] = []
    for fname in sorted(os.listdir(stage_dir)):
        if not fname.startswith(ns) or not fname.endswith('.json'):
            continue
        candidate = fname[len(ns) : -5]
        if parse_iso_date(candidate) is not None:
            dates.append(candidate)
    return dates


def load_staged_unsynced_report(date_str: str, reports_dir: str | None = None) -> dict | None:
    """Load a staged report payload for ``date_str``, or ``None`` if absent/invalid."""
    path = build_staged_report_path(date_str, reports_dir)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if (
        not isinstance(data, dict)
        or data.get('date') != date_str
        or not isinstance(data.get('body_content'), str)
        or not isinstance(data.get('papers'), list)
    ):
        return None
    if not isinstance(data.get('fragment_sha256'), str) or not data.get('fragment_sha256'):
        data['fragment_sha256'] = hash_digest_revision(data['body_content'])
    if not isinstance(data.get('base_fragment_sha256'), str):
        data['base_fragment_sha256'] = ''
    return data


def clear_staged_unsynced_report(
    date_str: str,
    reports_dir: str | None = None,
    *,
    expected_sha256: str | None = None,
) -> bool:
    """Remove the staged artifact for ``date_str`` once its revision is published.

    When ``expected_sha256`` is supplied, only removes the staged file if its
    ``fragment_sha256`` matches so publishing an older live revision never
    deletes a newer unsynced/unpublished staged draft.
    """
    path = build_staged_report_path(date_str, reports_dir)
    if not os.path.isfile(path):
        return False
    if expected_sha256 is not None:
        staged = load_staged_unsynced_report(date_str, reports_dir)
        if staged is not None and staged.get('fragment_sha256') != expected_sha256:
            return False
    with suppress(FileNotFoundError):
        os.unlink(path)
        return True
    return False


def save_html(
    papers: list[dict],
    report: str,
    provider: str,
    as_of: datetime.datetime | None = None,
    *,
    strict_sync: bool = False,
) -> str:
    """Wrap the LLM-generated body in a styled HTML shell and write it to disk.

    Also stores the raw fragment under ``<reports_dir>/fragments/<date>.html``,
    runs fallback completion for any missing paper cards, writes
    ``starred.html``, and synchronizes the SQLite corpus when real arXiv IDs
    are present.

    When ``strict_sync=True``, SQLite sync runs BEFORE committing the live
    report HTML and fragment: if SQLite sync fails, the LLM output is staged
    under ``<reports_dir>/.cache/unsynced/`` so live ``reports/`` stays
    consistent and the next run can recover without re-calling an LLM.

    Args:
        papers: Original paper list for completeness checks and corpus syncing.
        report: HTML body fragment produced by ``generate_report``.
        provider: Provider slug shown in the report header.
        as_of: Reference timestamp for the filename and header date; defaults
            to the active arXiv announcement date in US Eastern Time.
        strict_sync: When True, stage to ``.cache/unsynced/`` and raise
            ``RuntimeError`` if SQLite corpus sync fails before committing live HTML.

    Returns:
        The path the file was written to.
    """
    if as_of is None:
        from core.fetcher import resolve_announcement_as_of

        as_of = resolve_announcement_as_of()
    date_str = as_of.strftime('%Y-%m-%d')
    body_content, fragment_warnings = finalize_fragment(report, papers, normalize_method_tags)
    for warning in fragment_warnings:
        print(f'[WARN] {warning}')

    target_dir = config.REPORTS_DIR
    os.makedirs(target_dir, exist_ok=True)
    has_real_pids = any(extract_bare_arxiv_id(paper.get('url', '')) for paper in papers)

    if strict_sync:
        existing_frag = load_fragment(date_str, target_dir)
        if existing_frag is not None:
            base_frag_sha = hash_digest_revision(existing_frag[0])
        else:
            existing_report_path = build_report_path(date_str, target_dir)
            base_frag_sha = ''
            if os.path.isfile(existing_report_path):
                try:
                    with open(existing_report_path, encoding='utf-8-sig') as f:
                        extracted, _ = extract_fragment_from_report_html(f.read())
                    base_frag_sha = hash_digest_revision(extracted)
                except (OSError, ValueError):
                    base_frag_sha = ''

        # persist staged draft BEFORE syncing/rendering so any failure leaves zero-LLM recovery intact
        stage_unsynced_report(
            date_str,
            body_content,
            provider,
            papers,
            target_dir,
            base_fragment_sha256=base_frag_sha,
        )
        if has_real_pids:
            try:
                from core import corpus

                custom_db = resolve_db_path(target_dir)
                corpus.sync_daily_report(date_str, papers, body_content, db_path=custom_db)
            except (sqlite3.Error, OSError) as exc:
                raise RuntimeError(f'SQLite corpus sync failed for {date_str}: {exc}') from exc

        html_layout = render_report_html(
            date_str=date_str,
            paper_count=len(papers),
            provider=provider,
            body_content=body_content,
            reports_dir=target_dir,
        )
        save_fragment(date_str, body_content, provider, reports_dir=target_dir)
        filename = build_report_path(date_str, target_dir)
        atomic_write_text(filename, html_layout, encoding='utf-8-sig')
        write_starred_html(provider, reports_dir=target_dir)
        print(f'[OK] Daily report generated: {filename}')
        return filename

    save_fragment(date_str, body_content, provider, reports_dir=target_dir)
    html_layout = render_report_html(
        date_str=date_str,
        paper_count=len(papers),
        provider=provider,
        body_content=body_content,
        reports_dir=target_dir,
    )
    filename = build_report_path(date_str, target_dir)
    atomic_write_text(filename, html_layout, encoding='utf-8-sig')
    write_starred_html(provider, reports_dir=target_dir)

    if has_real_pids:
        try:
            from core import corpus

            custom_db = resolve_db_path(target_dir)
            corpus.sync_daily_report(date_str, papers, body_content, db_path=custom_db)
        except (sqlite3.Error, OSError) as exc:
            warnings.warn(
                f'corpus sync failed for {date_str}: {exc}',
                UserWarning,
                stacklevel=2,
            )
    clear_staged_unsynced_report(date_str, target_dir)

    print(f'[OK] Daily report generated: {filename}')
    return filename


def rerender_report(
    date_str: str,
    reports_dir: str | None = None,
    db_path: str | None = None,
) -> str:
    """Re-render one daily report HTML from its stored fragment without an LLM.

    Args:
        date_str: Target date formatted as ``YYYY-MM-DD``.
        reports_dir: Root reports directory; defaults to ``config.REPORTS_DIR``.
        db_path: Optional SQLite database path override for citation lookup.

    Returns:
        Path to the rewritten report HTML file.

    Raises:
        FileNotFoundError: If neither fragment nor HTML report exists for ``date_str``.
        ValueError: If parsed card count mismatches the existing report HTML.
    """
    target_dir = reports_dir or config.REPORTS_DIR
    report_path = build_report_path(date_str, target_dir)
    loaded = load_fragment(date_str, target_dir)
    if loaded is None:
        if not os.path.exists(report_path):
            raise FileNotFoundError(f'Missing report and fragment for {date_str}')
        with open(report_path, encoding='utf-8-sig') as f:
            existing_html = f.read()
        fragment_html, provider = extract_fragment_from_report_html(existing_html)
        save_fragment(date_str, fragment_html, provider, target_dir)
    else:
        fragment_html, provider = loaded

    new_count = len(iter_paper_item_spans(fragment_html))
    if os.path.exists(report_path):
        with open(report_path, encoding='utf-8-sig') as f:
            old_html = f.read()
        old_count = len(iter_paper_item_spans(old_html))
        if old_count and new_count != old_count:
            raise ValueError(
                f'Paper count mismatch while rerendering {date_str}: {old_count} -> {new_count}'
            )

    html_layout = render_report_html(
        date_str=date_str,
        paper_count=new_count,
        provider=provider,
        body_content=fragment_html,
        db_path=db_path,
        reports_dir=target_dir,
    )
    atomic_write_text(report_path, html_layout, encoding='utf-8-sig')
    return report_path


def rerender_all_reports(
    reports_dir: str | None = None,
    db_path: str | None = None,
) -> int:
    """Re-render every existing daily report HTML and ``starred.html`` in place.

    Args:
        reports_dir: Root reports directory; defaults to ``config.REPORTS_DIR``.
        db_path: Optional SQLite corpus path override.

    Returns:
        Number of daily report HTML files re-rendered.
    """
    target_dir = reports_dir or config.REPORTS_DIR
    count = 0
    for date_str in reversed(list_report_dates(target_dir)):
        rerender_report(date_str, reports_dir=target_dir, db_path=db_path)
        count += 1
    write_starred_html('local', reports_dir=target_dir)
    return count
