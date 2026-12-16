"""Single-source UI assets: typography tokens, SVG brand mark, and shared CSS/JS."""

import hashlib
import os

from core import topics

_STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static')
_ASSET_VERSION_CACHE: dict[str, tuple[int, int, str]] = {}

GOOGLE_FONTS_HREF = (
    'https://fonts.googleapis.com/css2?family=Newsreader:ital,opsz,wght@0,6..72,400..600;1,6..72,400..600'
    '&family=Outfit:wght@400..600&display=swap'
)

FONT_SANS = (
    "-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', "
    "'Hiragino Sans GB', 'Microsoft YaHei', 'Noto Sans CJK SC', sans-serif"
)

FONT_DISPLAY = (
    "'Outfit', -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'PingFang SC', sans-serif"
)

FONT_SERIF = "'Newsreader', Georgia, 'Songti SC', serif"

FONT_MONO = "'SF Mono', ui-monospace, Menlo, Consolas, monospace"


def get_asset_version(filename: str) -> str:
    """Return an 8-char SHA-256 cache-busting token for a file in ``static/``.

    Args:
        filename: Bare asset filename inside the repository ``static/``
            directory (for example ``'style.css'`` or ``'favicon.svg'``).

    Returns:
        Lowercase 8-character hex digest of the file's current bytes.

    Raises:
        ValueError: If ``filename`` is empty or contains path separators.
        FileNotFoundError: If the requested static asset does not exist.
    """
    if (
        not filename
        or '/' in filename
        or '\\' in filename
        or os.path.basename(filename) != filename
        or filename in {'.', '..'}
    ):
        raise ValueError(f'asset filename must be a bare name inside static/, got {filename!r}')

    asset_path = os.path.join(_STATIC_DIR, filename)
    stat = os.stat(asset_path)
    cached = _ASSET_VERSION_CACHE.get(filename)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]

    with open(asset_path, 'rb') as f:
        digest = hashlib.sha256(f.read()).hexdigest()[:8]
    _ASSET_VERSION_CACHE[filename] = (stat.st_mtime_ns, stat.st_size, digest)

    return digest


def render_brand_icon_svg(*, cls: str = 'brand-icon', id_prefix: str = 'jet') -> str:
    """Return the optical-lens + black-hole relativistic-jet SVG brand mark.

    Args:
        cls: Optional CSS class attribute applied to the root ``<svg>``; omit
            to produce a standalone favicon document with ``xmlns``.
        id_prefix: Prefix for internal SVG gradient and clipPath IDs.

    Returns:
        Inline or standalone SVG markup string.
    """
    if cls:
        open_tag = f'<svg class="{cls}" viewBox="0 0 32 32" fill="none" aria-hidden="true">'
    else:
        open_tag = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" fill="none">'

    return (
        f'{open_tag}'
        '<defs>'
        f'<linearGradient id="{id_prefix}-bg" x1="3" y1="2" x2="29" y2="30" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#1b56b0"/>'
        '<stop offset="55%" stop-color="#103670"/>'
        '<stop offset="100%" stop-color="#081e45"/>'
        '</linearGradient>'
        f'<radialGradient id="{id_prefix}-glass" cx="12.5" cy="12.5" r="9.5" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#7dd3fc" stop-opacity="0.34"/>'
        '<stop offset="58%" stop-color="#38bdf8" stop-opacity="0.11"/>'
        '<stop offset="100%" stop-color="#081e45" stop-opacity="0.24"/>'
        '</radialGradient>'
        f'<radialGradient id="{id_prefix}-pr" cx="14.5" cy="14.5" r="3.9" gradientUnits="userSpaceOnUse">'
        '<stop offset="55%" stop-color="#bae6fd" stop-opacity="0.55"/>'
        '<stop offset="100%" stop-color="#38bdf8" stop-opacity="0"/>'
        '</radialGradient>'
        f'<linearGradient id="{id_prefix}-up" x1="14.5" y1="12.2" x2="14.5" y2="0.8" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#ffffff" stop-opacity="1"/>'
        '<stop offset="52%" stop-color="#bae6fd" stop-opacity="0.78"/>'
        '<stop offset="100%" stop-color="#38bdf8" stop-opacity="0.06"/>'
        '</linearGradient>'
        f'<linearGradient id="{id_prefix}-dn" x1="14.5" y1="16.8" x2="14.5" y2="28.2" gradientUnits="userSpaceOnUse">'
        '<stop offset="0%" stop-color="#e0f2fe" stop-opacity="0.88"/>'
        '<stop offset="52%" stop-color="#7dd3fc" stop-opacity="0.54"/>'
        '<stop offset="100%" stop-color="#38bdf8" stop-opacity="0.04"/>'
        '</linearGradient>'
        f'<clipPath id="{id_prefix}-clip"><rect x="1" y="1" width="30" height="30" rx="8.2"/></clipPath>'
        '</defs>'
        f'<rect x="1" y="1" width="30" height="30" rx="8.2" fill="url(#{id_prefix}-bg)"/>'
        '<rect x="1.5" y="1.5" width="29" height="29" rx="7.7" stroke="rgba(186,230,253,0.28)" stroke-width="1"/>'
        f'<g class="logo-mark" clip-path="url(#{id_prefix}-clip)">'
        '<path d="M6.0 4.0 L6.5 5.5 L8.0 6.0 L6.5 6.5 L6.0 8.0 L5.5 6.5 L4.0 6.0 L5.5 5.5 Z" fill="#e0f2fe" opacity="0.95"/>'
        f'<circle cx="14.5" cy="14.5" r="8.2" fill="url(#{id_prefix}-glass)"/>'
        '<circle cx="14.5" cy="14.5" r="8.2" stroke="#ffffff" stroke-width="1.85" opacity="0.96"/>'
        '<path d="M20.6 20.6 L26.2 26.2" stroke="#ffffff" stroke-width="2.55" stroke-linecap="round"/>'
        '<g transform="rotate(38 14.5 14.5)">'
        '<path d="M7.6 14.5 A6.9 2.15 0 0 1 21.4 14.5" stroke="rgba(186,230,253,0.46)" stroke-width="1.2" stroke-linecap="round"/>'
        f'<path d="M13.75 12.4 Q13.1 7.4 10.6 1.2 L18.4 1.2 Q15.9 7.4 15.25 12.4 Z" fill="url(#{id_prefix}-up)"/>'
        '<path d="M14.12 12.3 L13.25 2.4 L15.75 2.4 L14.88 12.3 Z" fill="#ffffff" opacity="0.62"/>'
        f'<path d="M13.75 16.6 Q13.1 21.6 10.6 27.8 L18.4 27.8 Q15.9 21.6 15.25 16.6 Z" fill="url(#{id_prefix}-dn)"/>'
        f'<circle cx="14.5" cy="14.5" r="3.9" fill="url(#{id_prefix}-pr)"/>'
        '<circle cx="14.5" cy="14.5" r="2.55" fill="#040914" stroke="#e0f2fe" stroke-width="0.72" stroke-opacity="0.92"/>'
        '<path d="M7.6 14.5 A6.9 2.15 0 0 0 21.4 14.5" stroke="#ffffff" stroke-width="1.45" stroke-linecap="round"/>'
        '</g>'
        '</g>'
        '</svg>'
    )


FAVICON_SVG = render_brand_icon_svg(cls='', id_prefix='jet')


def render_shell_topic_dot_css() -> str:
    """Generate dynamic ``--dot`` CSS rules for active profile topic pills in shell views.

    Returns:
        CSS rule string covering light, explicit dark, and system-dark themes.
    """
    light_rules: list[str] = []
    dark_rules: list[str] = []
    media_dark_rules: list[str] = []
    for topic in topics.get_topics():
        light_rules.append(
            f'.card-topic-pill[data-topic="{topic.slug}"] {{ --dot: {topic.light_fg}; }}'
        )
        dark_rules.append(
            f':root[data-theme="dark"] .card-topic-pill[data-topic="{topic.slug}"] '
            f'{{ --dot: {topic.dark_fg}; }}'
        )
        media_dark_rules.append(
            f'  :root:not([data-theme="light"]) .card-topic-pill[data-topic="{topic.slug}"] '
            f'{{ --dot: {topic.dark_fg}; }}'
        )
    return (
        '\n'.join(light_rules)
        + '\n'
        + '\n'.join(dark_rules)
        + '\n@media (prefers-color-scheme: dark) {\n'
        + '\n'.join(media_dark_rules)
        + '\n}'
    )


def render_topic_chip_css(include_scroll_fade: bool = True) -> str:
    """Generate CSS rules for topic filter chips and per-card topic pills.

    Args:
        include_scroll_fade: Include right-edge fade mask on horizontal chip
            overflow. Set to ``False`` for templates that avoid CSS gradients.

    Returns:
        Standalone CSS rule string for report and starred views.
    """
    light_rules = []
    dark_rules = []
    media_dark_rules = []
    for topic in topics.get_topics():
        light_rules.append(
            f'.topic-chip[data-topic="{topic.slug}"], .card-topic-pill[data-topic="{topic.slug}"] {{ '
            f'--chip-fg: {topic.light_fg}; --chip-bg: {topic.light_bg}; }}'
        )
        dark_rules.append(
            f':root[data-theme="dark"] .topic-chip[data-topic="{topic.slug}"], '
            f':root[data-theme="dark"] .card-topic-pill[data-topic="{topic.slug}"] {{ '
            f'--chip-fg: {topic.dark_fg}; --chip-bg: {topic.dark_bg}; }}'
        )
        media_dark_rules.append(
            f'    :root:not([data-theme="light"]) .topic-chip[data-topic="{topic.slug}"], '
            f':root:not([data-theme="light"]) .card-topic-pill[data-topic="{topic.slug}"] {{ '
            f'--chip-fg: {topic.dark_fg}; --chip-bg: {topic.dark_bg}; }}'
        )
    scroll_fade_css = (
        '    padding: 8px 22px 2px 0;\n'
        '    scrollbar-width: none;\n'
        '    -webkit-mask-image: linear-gradient(to right, #000 calc(100% - 24px), transparent 100%);\n'
        '    mask-image: linear-gradient(to right, #000 calc(100% - 24px), transparent 100%);\n'
        if include_scroll_fade
        else '    padding: 8px 0 2px;\n    scrollbar-width: none;\n'
    )
    return (
        '.topic-chips-bar {\n'
        '    display: flex;\n'
        '    flex-wrap: nowrap;\n'
        '    overflow-x: auto;\n'
        '    gap: 5px;\n'
        f'{scroll_fade_css}'
        '}\n'
        '.topic-chips-bar::-webkit-scrollbar { display: none; }\n'
        '.topic-chips-bar:empty { display: none; }\n'
        '.topic-chip, .card-topic-pill {\n'
        '    --chip-fg: var(--text-muted);\n'
        '    --chip-bg: var(--surface-alt);\n'
        '    flex: 0 0 auto;\n'
        '    display: inline-flex;\n'
        '    align-items: center;\n'
        '    gap: 5px;\n'
        '    height: 24px;\n'
        '    padding: 0 9px;\n'
        '    border: 1px solid var(--border);\n'
        '    border-radius: 999px;\n'
        '    background: var(--surface);\n'
        '    color: var(--text-muted);\n'
        '    font-family: inherit;\n'
        '    font-size: 0.75rem;\n'
        '    font-weight: 500;\n'
        '    line-height: 1;\n'
        '    font-variant-numeric: tabular-nums;\n'
        '    cursor: pointer;\n'
        '    transition: background-color 140ms var(--ease-out, ease), border-color 140ms var(--ease-out, ease), color 140ms var(--ease-out, ease), transform 140ms var(--ease-out, ease);\n'
        '}\n'
        '.topic-chip[data-topic]:not([data-topic="all"])::before,\n'
        '.card-topic-pill[data-topic]::before {\n'
        '    content: "";\n'
        '    width: 6px;\n'
        '    height: 6px;\n'
        '    border-radius: 50%;\n'
        '    background: var(--chip-fg);\n'
        '    flex-shrink: 0;\n'
        '}\n'
        '.topic-chip:hover, .card-topic-pill:hover {\n'
        '    border-color: var(--primary);\n'
        '    background: var(--primary-soft);\n'
        '    color: var(--primary);\n'
        '}\n'
        '.topic-chip.is-active {\n'
        '    background: var(--primary-soft);\n'
        '    color: var(--primary);\n'
        '    border-color: var(--primary);\n'
        '    font-weight: 600;\n'
        '}\n'
        '.topic-chip[data-topic="all"].is-active {\n'
        '    background: var(--primary-soft);\n'
        '    color: var(--primary);\n'
        '    border-color: var(--primary);\n'
        '    font-weight: 600;\n'
        '}\n'
        '.topic-chip .chip-count {\n'
        '    opacity: 0.65;\n'
        '    font-variant-numeric: tabular-nums;\n'
        '    font-weight: 500;\n'
        '}\n'
        '.paper-tags {\n'
        '    display: flex;\n'
        '    flex-wrap: wrap;\n'
        '    align-items: center;\n'
        '    gap: 6px;\n'
        '    margin-top: 14px;\n'
        '    padding-top: 12px;\n'
        '    border-top: 1px solid color-mix(in srgb, var(--border) 65%, transparent);\n'
        '}\n'
        '.obj-tag {\n'
        '    display: inline-flex;\n'
        '    align-items: center;\n'
        '    gap: 5px;\n'
        '    height: 24px;\n'
        '    padding: 0 9px;\n'
        '    border: 1px solid var(--border);\n'
        '    border-radius: 999px;\n'
        '    background: var(--surface);\n'
        '    color: var(--text-muted);\n'
        '    font-family: inherit;\n'
        '    font-size: 0.75rem;\n'
        '    font-weight: 500;\n'
        '    line-height: 1;\n'
        '    font-variant-numeric: tabular-nums;\n'
        '    text-decoration: none;\n'
        '    transition: background-color 140ms var(--ease-out, ease), border-color 140ms var(--ease-out, ease), color 140ms var(--ease-out, ease);\n'
        '}\n'
        '.obj-tag::before {\n'
        '    content: "";\n'
        '    width: 11px;\n'
        '    height: 11px;\n'
        '    flex-shrink: 0;\n'
        '    background: currentColor;\n'
        '    opacity: 0.72;\n'
        "    -webkit-mask: url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='black' stroke-width='1.5' stroke-linecap='round'%3E%3Ccircle cx='8' cy='8' r='4'/%3E%3Cpath d='M8 1.5v2.2M8 12.3v2.2M1.5 8h2.2M12.3 8h2.2'/%3E%3C/svg%3E\") center / contain no-repeat;\n"
        "    mask: url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='black' stroke-width='1.5' stroke-linecap='round'%3E%3Ccircle cx='8' cy='8' r='4'/%3E%3Cpath d='M8 1.5v2.2M8 12.3v2.2M1.5 8h2.2M12.3 8h2.2'/%3E%3C/svg%3E\") center / contain no-repeat;\n"
        '}\n'
        '.obj-tag:hover::before { opacity: 1; }\n'
        '.obj-tag.is-plain::before { display: none; }\n'
        '.obj-tag:hover {\n'
        '    border-color: var(--primary);\n'
        '    color: var(--primary);\n'
        '    background: var(--primary-soft);\n'
        '    text-decoration: none;\n'
        '}\n'
        '.scix-tag {\n'
        '    display: inline-flex;\n'
        '    align-items: center;\n'
        '    gap: 5px;\n'
        '    height: 24px;\n'
        '    padding: 0 9px;\n'
        '    border: 1px solid var(--border);\n'
        '    border-radius: 999px;\n'
        '    background: var(--surface);\n'
        '    color: var(--text-muted);\n'
        '    font-family: inherit;\n'
        '    font-size: 0.75rem;\n'
        '    font-weight: 500;\n'
        '    line-height: 1;\n'
        '    font-variant-numeric: tabular-nums;\n'
        '    text-decoration: none;\n'
        '    transition: background-color 140ms var(--ease-out, ease), border-color 140ms var(--ease-out, ease), color 140ms var(--ease-out, ease);\n'
        '}\n'
        '.ui-sep {\n'
        '    display: inline-block;\n'
        '    width: 1px;\n'
        '    height: 11px;\n'
        '    border-radius: 1px;\n'
        '    background: var(--border-strong);\n'
        '    vertical-align: middle;\n'
        '    align-self: center;\n'
        '    flex-shrink: 0;\n'
        '}\n'
        '.scix-tag:hover {\n'
        '    border-color: var(--primary);\n'
        '    color: var(--primary);\n'
        '    background: var(--primary-soft);\n'
        '    text-decoration: none;\n'
        '}\n'
        '.scix-tag:hover .ui-sep, .obj-tag:hover .ui-sep {\n'
        '    background: color-mix(in srgb, var(--primary) 35%, transparent);\n'
        '}\n'
        '.scix-tag.is-cited {\n'
        '    background: #fef7e3;\n'
        '    color: #92400e;\n'
        '    border-color: rgba(180, 83, 9, 0.22);\n'
        '    font-weight: 600;\n'
        '}\n'
        '.scix-tag.is-cited .ui-sep {\n'
        '    background: color-mix(in srgb, currentColor 35%, transparent);\n'
        '}\n'
        + '\n'.join(light_rules)
        + '\n:root[data-theme="dark"] .scix-tag.is-cited { background: rgba(251, 191, 36, 0.14); color: #fbbf24; border-color: rgba(251, 191, 36, 0.28); }\n'
        + '\n'.join(dark_rules)
        + '\n@media (prefers-color-scheme: dark) {\n'
        + '    :root:not([data-theme="light"]) .scix-tag.is-cited { background: rgba(251, 191, 36, 0.14); color: #fbbf24; border-color: rgba(251, 191, 36, 0.28); }\n'
        + '\n'.join(media_dark_rules)
        + '\n}'
    )


def render_shared_polish_css(*, include_scroll_fade: bool = True) -> str:
    """Return shared focus, press-feedback, scrollbar, a11y, and deferral CSS.

    Args:
        include_scroll_fade: Whether to include horizontal scroll mask fades
            (uses ``linear-gradient``; omit on pages constrained against it).

    Returns:
        CSS rules string ready for inline ``<style>`` blocks.
    """
    fade_css = ''
    if include_scroll_fade:
        fade_css = """
@property --fade-start {
    syntax: "<length>";
    inherits: false;
    initial-value: 0px;
}
@property --fade-end {
    syntax: "<length>";
    inherits: false;
    initial-value: 0px;
}
@supports (animation-timeline: scroll(self inline)) {
    .mini-index,
    .timeline-bars,
    .t-bars {
        --fade-size: 2rem;
        scroll-padding-inline: var(--fade-size);
        mask:
            linear-gradient(black, black) no-clip subtract,
            linear-gradient(to right, black, transparent) 0 0 / var(--fade-start) 100% no-repeat no-clip,
            linear-gradient(to right, transparent, black) 100% 0 / var(--fade-end) 100% no-repeat no-clip;
        animation: arxiv-fade-start linear both, arxiv-fade-end linear both;
        animation-timeline: scroll(self inline);
        animation-range: 0 var(--fade-size), calc(100% - var(--fade-size)) 100%;
    }
}
@keyframes arxiv-fade-start {
    to { --fade-start: var(--fade-size); }
}
@keyframes arxiv-fade-end {
    from { --fade-end: var(--fade-size); }
}"""

    return f"""
:where(a, button, input, select, textarea, summary, [tabindex]):focus-visible {{
    outline: 2px solid var(--primary);
    outline-offset: 2px;
}}
select {{
    -webkit-appearance: none;
    appearance: none;
    padding-right: 30px;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23606874' stroke-width='2.3' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 10px center;
    background-size: 13px 13px;
    cursor: pointer;
}}
:root[data-theme="dark"] select {{
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%239aa4b4' stroke-width='2.3' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'/%3E%3C/svg%3E");
}}
@media (prefers-color-scheme: dark) {{
    :root:not([data-theme="light"]) select {{
        background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%239aa4b4' stroke-width='2.3' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'/%3E%3C/svg%3E");
    }}
}}
:where(button, .tool-btn, .paper-action-btn, .topic-chip, .nav-btn, .nav-step, .cal-trigger, .dim-tab, .topbar-pill, .cal-day.has-report, .cal-wk.has-data, .cal-period-cell, .card-action-btn):not(:disabled):not(.is-disabled) {{
    transition-property: background-color, border-color, color, box-shadow, transform, opacity;
    transition-duration: var(--dur-press, 140ms);
    transition-timing-function: var(--ease-out, cubic-bezier(0.23, 1, 0.32, 1));
}}
@media (prefers-reduced-motion: no-preference) {{
    :where(button, .tool-btn, .paper-action-btn, .topic-chip, .nav-btn, .nav-step, .cal-trigger, .dim-tab, .topbar-pill, .cal-day.has-report, .cal-wk.has-data, .cal-period-cell, .card-action-btn):not(:disabled):not(.is-disabled):active {{
        transform: scale(0.97);
    }}
}}
.paper-item:nth-child(n+5),
.corpus-card:nth-child(n+5),
.s-card:nth-child(n+5) {{
    content-visibility: auto;
    contain-intrinsic-size: auto none auto 280px;
}}
html, body, .mini-index, .matrix-scroll, .timeline-bars, .t-bars {{
    scrollbar-width: thin;
    scrollbar-color: var(--scrollbar-thumb, #7b8391) transparent;
}}
@supports not (scrollbar-color: auto) {{
    html, body, .mini-index, .matrix-scroll, .timeline-bars, .t-bars {{
        scrollbar-width: auto;
    }}
    *::-webkit-scrollbar {{ width: 7px; height: 7px; }}
    *::-webkit-scrollbar-track {{ background: transparent; }}
    *::-webkit-scrollbar-thumb {{ background: var(--scrollbar-thumb, #7b8391); border-radius: 4px; }}
}}
{fade_css}
@media (prefers-reduced-motion: reduce) {{
    *, *::before, *::after {{
        scroll-behavior: auto !important;
    }}
    .ui-note-popover,
    .ui-toast,
    .ui-confirm-dialog {{
        transition-duration: 100ms !important;
        transform: none !important;
    }}
}}
@media (prefers-reduced-transparency: reduce) {{
    .report-tools,
    .ui-note-popover,
    .ui-toast {{
        background: var(--surface) !important;
        backdrop-filter: none !important;
        -webkit-backdrop-filter: none !important;
    }}
}}
@media (prefers-contrast: more) {{
    :root {{
        --border: #9ca3af;
        --border-strong: #4b5563;
        --scrollbar-thumb: #374151;
    }}
    :root[data-theme="dark"] {{
        --border: #64748b;
        --border-strong: #cbd5e1;
        --scrollbar-thumb: #cbd5e1;
    }}
    .report-tools,
    .ui-note-popover,
    .ui-toast {{
        background: var(--surface) !important;
        backdrop-filter: none !important;
        -webkit-backdrop-filter: none !important;
        border-width: 1.5px;
    }}
}}"""


def render_ui_overlay_css() -> str:
    """Return CSS for anchored note popovers, toast stack, and confirm dialogs."""
    return """
.ui-note-popover {
    position: fixed;
    inset: auto;
    margin: 0;
    z-index: 90;
    width: min(320px, calc(100vw - 24px));
    padding: 12px 13px;
    border: 1px solid var(--border-strong, var(--border));
    border-radius: 12px;
    background: color-mix(in srgb, var(--surface) 92%, transparent);
    backdrop-filter: blur(18px) saturate(160%);
    -webkit-backdrop-filter: blur(18px) saturate(160%);
    box-shadow: 0 14px 34px rgba(15, 23, 42, 0.16), 0 1px 2px rgba(15, 23, 42, 0.08);
    color: var(--text);
    transform-origin: var(--pop-origin, top right);
    opacity: 0;
    transform: scale(0.96);
    transition-property: opacity, transform, display, overlay;
    transition-duration: var(--dur-popover-out, 120ms);
    transition-timing-function: var(--ease-out, cubic-bezier(0.23, 1, 0.32, 1));
    transition-behavior: allow-discrete;
}
.ui-note-popover:not([popover]) {
    display: none;
}
.ui-note-popover:is(:popover-open, .is-open) {
    display: block;
    opacity: 1;
    transform: scale(1);
    transition-duration: var(--dur-popover, 170ms);
    @starting-style {
        opacity: 0;
        transform: scale(0.96);
    }
}
.ui-note-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 8px;
}
.ui-note-title {
    margin: 0;
    font-size: 0.82rem;
    font-weight: 700;
    color: var(--text-bright, var(--text));
}
.ui-note-close {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 24px;
    height: 24px;
    padding: 0;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--text-muted);
    cursor: pointer;
    font-size: 1rem;
    line-height: 1;
}
@media (hover: hover) and (pointer: fine) {
    .ui-note-close:hover {
        background: var(--surface-alt);
        color: var(--text-bright, var(--text));
    }
}
.ui-note-input {
    width: 100%;
    min-height: 34px;
    padding: 7px 10px;
    border: 1px solid var(--border-strong, var(--border));
    border-radius: 8px;
    background: var(--surface);
    color: var(--text-bright, var(--text));
    font: inherit;
    font-size: 0.84rem;
}
.ui-note-input:focus {
    outline: 2px solid var(--primary);
    outline-offset: -1px;
    border-color: var(--primary);
}
.ui-note-actions {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 6px;
    margin-top: 9px;
}
.ui-note-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 30px;
    padding: 4px 11px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface-alt);
    color: var(--text);
    font: inherit;
    font-size: 0.78rem;
    font-weight: 600;
    cursor: pointer;
}
.ui-note-btn-primary {
    border-color: var(--primary);
    background: var(--primary);
    color: #ffffff;
}
@media (hover: hover) and (pointer: fine) {
    .ui-note-btn:hover {
        border-color: var(--primary);
        color: var(--primary);
    }
    .ui-note-btn-primary:hover {
        color: #ffffff;
        filter: brightness(1.06);
    }
}
.ui-toast-stack {
    position: fixed;
    right: 18px;
    bottom: 18px;
    z-index: 100;
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 8px;
    max-width: min(360px, calc(100vw - 28px));
    pointer-events: none;
}
.ui-toast-stack[popover] {
    inset: auto 18px 18px auto;
    margin: 0;
    padding: 0;
    border: 0;
    background: transparent;
    overflow: visible;
}
.ui-toast {
    pointer-events: auto;
    display: inline-flex;
    align-items: center;
    gap: 9px;
    padding: 9px 12px 9px 14px;
    border: 1px solid var(--border-strong, var(--border));
    border-radius: 10px;
    background: color-mix(in srgb, var(--surface) 94%, transparent);
    backdrop-filter: blur(16px) saturate(160%);
    -webkit-backdrop-filter: blur(16px) saturate(160%);
    box-shadow: 0 10px 28px rgba(15, 23, 42, 0.16);
    color: var(--text-bright, var(--text));
    font-size: 0.82rem;
    font-weight: 500;
    line-height: 1.35;
    opacity: 1;
    transform: translateY(0);
    transition: opacity 180ms var(--ease-out, cubic-bezier(0.23, 1, 0.32, 1)),
                transform 220ms var(--ease-out, cubic-bezier(0.23, 1, 0.32, 1));
    @starting-style {
        opacity: 0;
        transform: translateY(10px);
    }
}
.ui-toast.is-leaving {
    opacity: 0;
    transform: translateY(6px);
    transition-duration: 140ms;
}
.ui-toast.is-success {
    border-color: color-mix(in srgb, var(--accent, #166534) 40%, var(--border));
}
.ui-toast.is-error {
    border-color: color-mix(in srgb, var(--danger, #dc2626) 45%, var(--border));
    color: var(--danger, #dc2626);
}
.ui-toast-close {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 22px;
    height: 22px;
    padding: 0;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--text-muted);
    cursor: pointer;
    font-size: 0.95rem;
    line-height: 1;
    flex-shrink: 0;
}
@media (hover: hover) and (pointer: fine) {
    .ui-toast-close:hover {
        background: var(--surface-alt);
        color: var(--text-bright, var(--text));
    }
}
.ui-sr-live {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
}"""


def render_ui_overlay_js() -> str:
    """Return compact zero-dependency vanilla JS for ``window.ArxivUI``."""
    return """\
(function() {
    if (typeof window === 'undefined' || typeof document === 'undefined') return;
    if (window.ArxivUI) return;

    function supportsPopover(el) {
        return Boolean(el && typeof el.showPopover === 'function' && typeof el.hidePopover === 'function');
    }

    var toastStack = null;
    var liveRegion = null;

    function ensureToastStack() {
        if (!document.body) return null;
        if (!toastStack) {
            toastStack = document.createElement('div');
            toastStack.className = 'ui-toast-stack';
            toastStack.setAttribute('role', 'region');
            toastStack.setAttribute('aria-label', 'Notifications');
            if (supportsPopover(toastStack)) {
                toastStack.setAttribute('popover', 'manual');
            }
            document.body.appendChild(toastStack);
        }
        if (!liveRegion) {
            liveRegion = document.createElement('div');
            liveRegion.className = 'ui-sr-live';
            liveRegion.setAttribute('aria-live', 'polite');
            liveRegion.setAttribute('aria-atomic', 'true');
            document.body.appendChild(liveRegion);
        }
        return toastStack;
    }

    function announce(msg, isError) {
        if (typeof document.ariaNotify === 'function') {
            try {
                document.ariaNotify(msg, { priority: isError ? 'high' : 'normal' });
                return;
            } catch (_e) {}
        }
        if (liveRegion) {
            liveRegion.setAttribute('aria-live', isError ? 'assertive' : 'polite');
            liveRegion.textContent = '';
            setTimeout(function() { if (liveRegion) liveRegion.textContent = msg; }, 20);
        }
    }

    function toast(message, opts) {
        var stack = ensureToastStack();
        if (!stack) return;
        opts = opts || {};
        var kind = opts.kind || 'info';
        var persistent = Boolean(opts.persistent || kind === 'error');
        var duration = typeof opts.duration === 'number' ? opts.duration : 2400;

        if (supportsPopover(stack)) {
            try { stack.showPopover(); } catch (_e) {}
        }

        var el = document.createElement('div');
        el.className = 'ui-toast' + (kind === 'success' ? ' is-success' : (kind === 'error' ? ' is-error' : ''));
        var txt = document.createElement('span');
        txt.textContent = String(message || '');
        var closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'ui-toast-close';
        closeBtn.setAttribute('aria-label', 'Dismiss notification');
        closeBtn.textContent = '\u00d7';

        var timer = null;
        var paused = false;
        function removeToast() {
            if (timer) clearTimeout(timer);
            el.classList.add('is-leaving');
            setTimeout(function() {
                if (el.parentNode) el.parentNode.removeChild(el);
                if (stack && !stack.children.length && supportsPopover(stack)) {
                    try { stack.hidePopover(); } catch (_e) {}
                }
            }, 150);
        }
        function armTimer() {
            if (persistent || paused) return;
            if (timer) clearTimeout(timer);
            timer = setTimeout(removeToast, duration);
        }

        closeBtn.addEventListener('click', removeToast);
        el.addEventListener('mouseenter', function() { paused = true; if (timer) clearTimeout(timer); });
        el.addEventListener('mouseleave', function() { paused = false; armTimer(); });
        el.addEventListener('focusin', function() { paused = true; if (timer) clearTimeout(timer); });
        el.addEventListener('focusout', function() { paused = false; armTimer(); });

        el.appendChild(txt);
        el.appendChild(closeBtn);
        stack.appendChild(el);
        announce(String(message || ''), kind === 'error');
        armTimer();
    }

    var activePop = null;
    var activeAnchor = null;

    function closeNotePopover(restoreFocus) {
        if (!activePop) return;
        var pop = activePop;
        var anchor = activeAnchor;
        activePop = null;
        activeAnchor = null;
        if (supportsPopover(pop)) {
            try { pop.hidePopover(); } catch (_e) {}
        }
        pop.classList.remove('is-open');
        setTimeout(function() {
            if (pop.parentNode) pop.parentNode.removeChild(pop);
        }, 160);
        if (restoreFocus && anchor && typeof anchor.focus === 'function') {
            try { anchor.focus(); } catch (_e) {}
        }
    }

    function positionPopover(pop, anchorEl) {
        if (!anchorEl || typeof anchorEl.getBoundingClientRect !== 'function') return;
        var rect = anchorEl.getBoundingClientRect();
        var vw = window.innerWidth || 1024;
        var vh = window.innerHeight || 768;
        var popW = Math.min(320, vw - 24);
        var popH = 132;
        var gap = 8;

        var openAbove = (vh - rect.bottom < popH + 16) && (rect.top > popH + 16);
        var top = openAbove ? Math.max(12, rect.top - popH - gap) : Math.min(vh - popH - 12, rect.bottom + gap);

        var alignRight = rect.right >= popW + 12;
        var left = alignRight ? Math.min(vw - popW - 12, Math.max(12, rect.right - popW)) : Math.max(12, Math.min(vw - popW - 12, rect.left));

        pop.style.top = Math.round(top) + 'px';
        pop.style.left = Math.round(left) + 'px';
        pop.style.setProperty('--pop-origin', (openAbove ? 'bottom ' : 'top ') + (alignRight ? 'right' : 'left'));
    }

    function openNotePopover(anchorEl, opts) {
        opts = opts || {};
        if (!document.body) {
            if (typeof opts.onSubmit === 'function') opts.onSubmit('');
            return;
        }
        if (activePop && activeAnchor === anchorEl) {
            closeNotePopover(true);
            return;
        }
        closeNotePopover(false);

        var pop = document.createElement('div');
        pop.className = 'ui-note-popover';
        pop.setAttribute('role', 'dialog');
        pop.setAttribute('aria-label', opts.title || 'Add personal note');
        var useNative = supportsPopover(pop);
        if (useNative) pop.setAttribute('popover', 'auto');

        var head = document.createElement('div');
        head.className = 'ui-note-head';
        var titleEl = document.createElement('p');
        titleEl.className = 'ui-note-title';
        titleEl.textContent = opts.title || 'Save to Obsidian';
        var closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'ui-note-close';
        closeBtn.setAttribute('aria-label', 'Cancel');
        closeBtn.textContent = '\u00d7';
        head.appendChild(titleEl);
        head.appendChild(closeBtn);

        var form = document.createElement('form');
        var input = document.createElement('input');
        input.type = 'text';
        input.className = 'ui-note-input';
        input.placeholder = opts.placeholder || 'Optional note (Enter to save)...';
        input.setAttribute('aria-label', 'Optional personal note');

        var actions = document.createElement('div');
        actions.className = 'ui-note-actions';
        if (opts.secondaryLabel && typeof opts.onSecondary === 'function') {
            var secBtn = document.createElement('button');
            secBtn.type = 'button';
            secBtn.className = 'ui-note-btn';
            secBtn.textContent = opts.secondaryLabel;
            secBtn.addEventListener('click', function() {
                var val = input.value;
                closeNotePopover(true);
                opts.onSecondary(val);
            });
            actions.appendChild(secBtn);
        }
        var subBtn = document.createElement('button');
        subBtn.type = 'submit';
        subBtn.className = 'ui-note-btn ui-note-btn-primary';
        subBtn.textContent = opts.submitLabel || 'Save';
        actions.appendChild(subBtn);

        form.appendChild(input);
        form.appendChild(actions);
        pop.appendChild(head);
        pop.appendChild(form);
        document.body.appendChild(pop);

        positionPopover(pop, anchorEl);
        activePop = pop;
        activeAnchor = anchorEl;

        if (useNative) {
            try { pop.showPopover(); } catch (_e) { pop.classList.add('is-open'); }
            pop.addEventListener('toggle', function(ev) {
                if (ev && ev.newState === 'closed' && activePop === pop) {
                    activePop = null;
                    var a = activeAnchor;
                    activeAnchor = null;
                    setTimeout(function() { if (pop.parentNode) pop.parentNode.removeChild(pop); }, 160);
                    if (a && typeof a.focus === 'function') {
                        try { a.focus(); } catch (_e) {}
                    }
                }
            });
        } else {
            pop.classList.add('is-open');
        }

        closeBtn.addEventListener('click', function() { closeNotePopover(true); });
        form.addEventListener('submit', function(e) {
            e.preventDefault();
            var val = input.value;
            closeNotePopover(true);
            if (typeof opts.onSubmit === 'function') opts.onSubmit(val);
        });
        pop.addEventListener('click', function(e) { e.stopPropagation(); });

        setTimeout(function() {
            try { input.focus(); } catch (_e) {}
        }, 20);
    }

    if (document.addEventListener) {
        document.addEventListener('click', function(e) {
            if (!activePop || supportsPopover(activePop)) return;
            if (!activePop.contains(e.target) && (!activeAnchor || !activeAnchor.contains(e.target))) {
                closeNotePopover(false);
            }
        });
        document.addEventListener('keydown', function(e) {
            if (e.key === 'Escape' && activePop) {
                closeNotePopover(true);
            }
        });
    }

    window.ArxivUI = {
        toast: toast,
        openNotePopover: openNotePopover,
        closeNotePopover: closeNotePopover
    };
})();"""
