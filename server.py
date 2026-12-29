"""FastAPI web UI for browsing, searching, and generating arXiv Lens digests.

Run with::

    uvicorn server:app --port 8080

Then open http://localhost:8080.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import datetime
import hashlib
import hmac
import html as _html
import ipaddress
import os
import re
import threading
import time
from urllib.parse import urlparse
import uuid

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError

from core import (
    citations,
    config as app_config,
    discovery,
    nav as nav_mod,
    obsidian,
    paper_state,
    paper_updates,
    publisher,
    rollups,
    topics,
)
from core.fetcher import (
    ARXIV_COOLDOWN_SECONDS,
    ARXIV_TZ,
    describe_empty_window,
    fetch_arxiv_papers,
    get_cooldown_remaining,
)
from core.io_utils import (
    acquire_file_lock,
    build_lock_path,
    build_report_path,
    list_report_dates,
    parse_iso_date,
    safe_inline_json,
)
from core.providers import generate_report
from core.render import render_starred_html, save_html
from core.ui_assets import (
    get_asset_version,
    render_brand_icon_svg,
    render_shell_topic_dot_css,
)

_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_NO_STORE_HEADERS = {
    'Cache-Control': 'no-store, max-age=0',
    'Pragma': 'no-cache',
    'Expires': '0',
}
_MAX_TASKS = 50
_UNLOCK_RATE_LIMIT_MAX = 5
_UNLOCK_RATE_LIMIT_WINDOW_S = 60.0

_tasks: dict[str, dict] = {}
_tasks_lock = threading.Lock()
_unlock_failures: dict[str, list[float]] = {}
_unlock_lock = threading.Lock()
_allowed_nets_cache: (
    tuple[
        tuple[str, ...],
        tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
    ]
    | None
) = None


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Validate configuration before serving any requests."""
    app_config.require_valid_config()
    yield


app = FastAPI(title='arXiv Lens', lifespan=_lifespan)
templates = Jinja2Templates(directory=os.path.join(_PROJECT_ROOT, 'templates'))
templates.env.globals['render_brand_icon_svg'] = render_brand_icon_svg
templates.env.globals['get_asset_version'] = get_asset_version
templates.env.globals['render_shell_topic_dot_css'] = render_shell_topic_dot_css
templates.env.globals['get_active_method_tags'] = topics.get_active_method_tags
templates.env.globals['is_astro_objects_enabled'] = app_config.is_astro_objects_enabled
templates.env.globals['is_citations_enabled'] = lambda: app_config.get_citation_mode() != 'off'
templates.env.globals['is_legacy_he_categories'] = app_config.is_legacy_he_categories
app.mount(
    '/static',
    StaticFiles(directory=os.path.join(_PROJECT_ROOT, 'static')),
    name='static',
)


# ---- Request schemas ----


class RecommendRequest(BaseModel):
    """Request payload for client-side positive-ID recommendations."""

    pids: list[str] = Field(default_factory=list, max_length=500)
    days: int = Field(default=30, ge=0)
    exclude_positives: bool = True
    limit: int = Field(default=30, ge=1, le=200)


class CitationRefreshRequest(BaseModel):
    """Parameters for owner-initiated citation refresh requests."""

    days: int = Field(default=30, ge=0)
    max_requests: int = Field(default=10, ge=0, le=50)
    provider: str = 'auto'


class PaperUpdatesRefreshRequest(BaseModel):
    """Parameters for owner-initiated saved-paper version/status refresh."""

    stale_days: float = Field(default=7.0, ge=0.0)
    max_requests: int = Field(default=10, ge=0, le=20)


class PaperStatePatch(BaseModel):
    """Represent one batch of ``localStorage`` writes mirrored from the browser."""

    set: dict[str, str] = Field(default_factory=dict)
    remove: list[str] = Field(default_factory=list)


class ObsidianSaveRequest(BaseModel):
    """Represent paper metadata submitted to create or append an Obsidian note."""

    arxiv_id: str
    url: str = ''
    title_en: str = ''
    title_zh: str = ''
    authors: str = ''
    question: str = ''
    method: str = ''
    method_tag: str = ''
    result: str = ''
    caveat: str = ''
    paper_status: str = 'submitted'
    report_date: str = ''
    note: str = ''


# ---- Access control & middleware ----


def _unwrap_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse an IP literal and unwrap IPv4-mapped IPv6 addresses."""
    addr = ipaddress.ip_address(host)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _get_parsed_allowed_nets(
    raw_nets: tuple[str, ...],
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Return cached parsed CIDR networks for ``raw_nets``."""
    global _allowed_nets_cache
    key = tuple(raw_nets)
    if _allowed_nets_cache is not None and _allowed_nets_cache[0] == key:
        return _allowed_nets_cache[1]
    parsed = tuple(ipaddress.ip_network(cidr, strict=False) for cidr in key)
    _allowed_nets_cache = (key, parsed)
    return parsed


def _derive_session_cookie(token: str) -> str:
    """Derive a domain-separated HMAC cookie digest from ``UI_TOKEN``."""
    return hmac.new(
        token.encode('utf-8'),
        b'arxiv-lens:ui-session:v1',
        hashlib.sha256,
    ).hexdigest()


def _is_local_owner_host(host: str) -> bool:
    """Return True if ``host`` resolves to the local loopback interface."""
    if host in ('127.0.0.1', '::1', 'localhost', 'testclient'):
        return True
    try:
        return _unwrap_ip(host).is_loopback
    except ValueError:
        return False


def _can_write(request: Request) -> bool:
    """Return True if this request holds owner write authority."""
    token = app_config.UI_TOKEN
    if token:
        header_token = request.headers.get('X-UI-Token', '')
        if header_token and hmac.compare_digest(header_token, token):
            return True
        cookie_val = request.cookies.get('ui_token', '')
        expected_cookie = _derive_session_cookie(token)
        return bool(cookie_val) and hmac.compare_digest(cookie_val, expected_cookie)
    host = request.client.host if request.client else ''
    return _is_local_owner_host(host)


def _require_same_origin(request: Request) -> None:
    """Reject cross-site browser mutations via Fetch Metadata and Origin/Referer."""
    sec_fetch_site = (request.headers.get('sec-fetch-site') or '').strip().lower()
    if sec_fetch_site == 'cross-site':
        raise HTTPException(status_code=403, detail='Cross-site requests are not allowed.')

    expected_host = (request.headers.get('host') or request.url.netloc or '').strip().lower()
    origin = (request.headers.get('origin') or '').strip()
    if origin:
        parsed = urlparse(origin)
        if not parsed.netloc or parsed.netloc.lower() != expected_host:
            raise HTTPException(status_code=403, detail='Cross-origin request rejected.')
        return

    referer = (request.headers.get('referer') or '').strip()
    if referer:
        parsed = urlparse(referer)
        if not parsed.netloc or parsed.netloc.lower() != expected_host:
            raise HTTPException(status_code=403, detail='Cross-origin referer rejected.')


def _require_write(request: Request, *, check_origin: bool = False) -> None:
    """Enforce owner write authority and optional same-origin CSRF verification."""
    if check_origin:
        _require_same_origin(request)
    if not _can_write(request):
        raise HTTPException(
            status_code=403,
            detail='Read-only mode for LAN visitors. Unlock owner session first.',
        )


def _check_unlock_rate_limit(client_ip: str) -> bool:
    """Return True if ``client_ip`` is currently rate-limited on ``POST /unlock``."""
    now = time.monotonic()
    with _unlock_lock:
        recent = [
            ts
            for ts in _unlock_failures.get(client_ip, [])
            if now - ts < _UNLOCK_RATE_LIMIT_WINDOW_S
        ]
        if recent:
            _unlock_failures[client_ip] = recent
        else:
            _unlock_failures.pop(client_ip, None)
        return len(recent) >= _UNLOCK_RATE_LIMIT_MAX


def _record_unlock_failure(client_ip: str) -> None:
    """Record a failed owner unlock attempt for ``client_ip``."""
    now = time.monotonic()
    with _unlock_lock:
        recent = [
            ts
            for ts in _unlock_failures.get(client_ip, [])
            if now - ts < _UNLOCK_RATE_LIMIT_WINDOW_S
        ]
        recent.append(now)
        _unlock_failures[client_ip] = recent


def _clear_unlock_failures(client_ip: str) -> None:
    """Clear failed unlock timestamps after a successful login."""
    with _unlock_lock:
        _unlock_failures.pop(client_ip, None)


@app.middleware('http')
async def _enforce_allowed_nets(request: Request, call_next):
    if app_config.STARTUP_ERROR:
        return PlainTextResponse(
            f'Invalid server configuration: {app_config.STARTUP_ERROR}',
            status_code=503,
        )
    nets = app_config.ALLOWED_NETS
    if nets:
        host = request.client.host if request.client else ''
        check_ip = '127.0.0.1' if host in ('testclient', 'localhost') else host
        try:
            addr = _unwrap_ip(check_ip)
            parsed_nets = _get_parsed_allowed_nets(nets)
            if not any(addr in net for net in parsed_nets):
                return PlainTextResponse('Forbidden', status_code=403)
        except ValueError:
            return PlainTextResponse('Forbidden', status_code=403)
    return await call_next(request)


# ---- Template, response & generation helpers ----


def _get_file_version(path: str) -> str:
    """Return a millisecond mtime token for cache-busting generated HTML iframes."""
    try:
        return str(int(os.path.getmtime(path) * 1000))
    except OSError:
        return str(int(time.time() * 1000))


def _inject_raw_html_head(
    html: str,
    can_write: bool = True,
    extra_head: str = '',
) -> HTMLResponse:
    """Inject write-capability state and ``paper_state.js`` into raw HTML."""
    default_lang = 'en' if app_config.DEFAULT_LANG == 'en' else 'zh'
    guard = (
        f'<script>window.__ARXIV_CAN_WRITE__ = {"true" if can_write else "false"};'
        f'window.__ARXIV_DEFAULT_LANG__ = "{default_lang}";</script>'
    )
    tag = (
        f'{guard}{extra_head}'
        f'<script src="/static/paper_state.js?v={get_asset_version("paper_state.js")}"></script>'
    )
    injected, replaced = re.subn(
        r'<head[^>]*>',
        lambda match: match.group(0) + tag,
        html,
        count=1,
        flags=re.IGNORECASE,
    )
    if replaced == 0:
        injected = tag + html
    return HTMLResponse(injected, headers=_NO_STORE_HEADERS)


def _build_raw_html_response(
    path: str,
    can_write: bool = True,
    extra_head: str = '',
) -> HTMLResponse:
    """Serve generated HTML from disk without caching stale iframe content."""
    with open(path, encoding='utf-8-sig') as f:
        html = f.read()
    return _inject_raw_html_head(html, can_write=can_write, extra_head=extra_head)


def _render_partial(name: str, **ctx) -> str:
    """Render a partial template to a string (no Response wrapping)."""
    return templates.get_template(name).render(**ctx)


def _render_controls(
    selected_date: datetime.date | None,
    *,
    can_write: bool = True,
    token_configured: bool = False,
) -> str:
    """Render the topbar Generate-form fragment for current cooldown/write state."""
    today_et = datetime.datetime.now(ARXIV_TZ).date().isoformat()
    return _render_partial(
        'partials/controls.html',
        selected_date=selected_date,
        today_et=today_et,
        cooldown_remaining=get_cooldown_remaining(),
        can_write=can_write,
        token_configured=token_configured,
    )


def _render_home(
    request: Request,
    selected_date: datetime.date | None,
    main_content: str,
    active_nav: str = 'report',
    page_title: str | None = None,
    rollup_kind: str = '',
    rollup_key: str = '',
) -> HTMLResponse:
    """Render ``home.html`` with the given main-area content."""
    can_write = _can_write(request)
    token_configured = bool(app_config.UI_TOKEN)
    nav, nav_json = nav_mod.build_nav_context(
        selected_date=selected_date,
        active_nav=active_nav,
        rollup_kind=rollup_kind,
        rollup_key=rollup_key,
        reports_dir=app_config.REPORTS_DIR,
    )
    return templates.TemplateResponse(
        request=request,
        name='home.html',
        context={
            'selected_date': selected_date,
            'main_content': main_content,
            'active_nav': active_nav,
            'page_title': page_title,
            'site_title': app_config.SITE_TITLE,
            'default_lang': app_config.DEFAULT_LANG,
            'repo_url': app_config.SITE_REPO_URL,
            'quick_q': request.query_params.get('q', ''),
            'can_write': can_write,
            'token_configured': token_configured,
            'nav': nav,
            'nav_json': nav_json,
            'controls_html': _render_controls(
                selected_date,
                can_write=can_write,
                token_configured=token_configured,
            ),
        },
        headers=_NO_STORE_HEADERS,
    )


def _humanize_fetch_error(exc: Exception) -> str:
    """Trim arXiv API exception text into a concise UI error message."""
    msg = str(exc)
    if 'cooldown active' in msg.lower():
        return msg
    if '429' in msg:
        mins = (ARXIV_COOLDOWN_SECONDS + 59) // 60
        return f'arXiv API is rate-limiting requests. Cooldown set; retry in up to {mins} min.'
    return msg


def _prune_finished_tasks_locked() -> None:
    """Trim oldest finished tasks when ``_tasks`` exceeds ``_MAX_TASKS``."""
    if len(_tasks) < _MAX_TASKS:
        return
    finished_ids = [
        tid for tid, entry in _tasks.items() if entry.get('status') in ('done', 'error')
    ]
    overflow = len(_tasks) - _MAX_TASKS + 1
    for tid in finished_ids[:overflow]:
        _tasks.pop(tid, None)


def _run_generation_task(task_id: str, as_of: datetime.datetime, date_str: str) -> None:
    """Run fetch -> LLM -> save for ``task_id`` and update ``_tasks[task_id]``.

    Each task entry holds ``status`` (``'running' | 'done' | 'error'``),
    ``date``, ``messages``, ``report_path``, ``provider``, ``error``, and
    optional ``empty_reason``.
    """
    with _tasks_lock:
        task = _tasks.get(task_id)
    if task is None:
        return

    try:
        lock_path = build_lock_path('generate', app_config.REPORTS_DIR)
        with acquire_file_lock(lock_path, blocking=False) as locked:
            if not locked:
                msg = 'Another digest generation is already in progress; retry once it finishes.'
                task['error'] = msg
                task['status'] = 'error'
                task['messages'].append(msg)
                return

            task['messages'].append(f'Task: {task_id[:8]} | Date: {date_str}')
            task['messages'].append(
                'Provider preference: '
                f'{app_config.PREFERRED_PROVIDER}; '
                f'fallback: {", ".join(app_config.FALLBACK_ORDER) or "none"}; '
                f'Gemini backend: {app_config.GEMINI_BACKEND}; '
                f'Claude backend: {app_config.CLAUDE_BACKEND}; '
                f'OpenAI backend: {app_config.OPENAI_BACKEND}'
            )
            task['messages'].append(f'Fetch anchor: {as_of.isoformat()}')
            task['messages'].append('Fetching arXiv papers...')
            try:
                papers = fetch_arxiv_papers(as_of=as_of)
            except Exception as exc:
                clean = _humanize_fetch_error(exc)
                task['error'] = clean
                task['status'] = 'error'
                task['messages'].append(f'Fetch failed: {clean}')
                return

            task['messages'].append(f'Found {len(papers)} papers')
            if not papers:
                reason = describe_empty_window(as_of=as_of)
                task['empty_reason'] = reason
                task['status'] = 'done'
                task['messages'].append(f'No papers: {reason}')
                return

            task['messages'].append('Calling LLM (may take several minutes)...')
            try:
                report, provider = generate_report(papers, on_progress=task['messages'].append)
            except Exception as exc:
                task['error'] = str(exc)
                task['status'] = 'error'
                task['messages'].append(f'LLM failed: {exc}')
                return

            task['provider'] = provider
            task['messages'].append(f'Provider: {provider}')
            task['report_path'] = save_html(papers, report, provider, as_of=as_of, strict_sync=True)
            task['messages'].append(f'Output: {task["report_path"]}')
            publisher.mark_publish_pending(date_str, app_config.REPORTS_DIR)
            if app_config.AUTO_PUBLISH_SITE:
                try:
                    publisher.schedule_background_publish(
                        on_log=lambda msg: print(f'[auto-publish] {msg}', flush=True)
                    )
                    task['messages'].append('Auto-publish queued for GitHub Pages.')
                except Exception as exc:
                    warn_msg = f'Auto-publish warning: {exc}'
                    print(f'[auto-publish] {warn_msg}', flush=True)
                    task['messages'].append(warn_msg)
            task['status'] = 'done'
            task['messages'].append('Done.')
    except Exception as exc:
        task['error'] = str(exc)
        task['status'] = 'error'
        task['messages'].append(f'Task failed: {exc}')


def _render_terminal_fragment(task: dict) -> str:
    """Render the final HTML panel shipped in the SSE ``done`` event."""
    if task['status'] == 'error':
        return _render_partial(
            'partials/error_panel.html', message=task['error'] or 'Unknown error'
        )
    if task['report_path'] is None:
        return _render_partial(
            'partials/empty_panel.html',
            date=task['date'],
            reason=task.get('empty_reason'),
        )
    return _render_partial(
        'partials/report_frame.html',
        date=task['date'],
        raw_version=_get_file_version(task['report_path']),
    )


def _pack_sse_fragment(event: str, html: str) -> str:
    """Encode a possibly multiline HTML fragment as a single SSE event."""
    lines = html.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    data_block = '\n'.join(f'data: {line}' for line in lines)
    return f'event: {event}\n{data_block}\n\n'


# ---- Reports & Starred routes ----


@app.get('/', response_model=None)
def index(request: Request) -> HTMLResponse | RedirectResponse:
    """Redirect to the latest report, or render a placeholder if none exist."""
    dates = list_report_dates(app_config.REPORTS_DIR, limit=1)
    if dates:
        return RedirectResponse(url=f'/r/{dates[0]}')
    main = _render_partial(
        'partials/placeholder_panel.html',
        date='',
        can_write=_can_write(request),
    )
    return _render_home(request, None, main)


@app.get('/r/{date}', response_class=HTMLResponse)
def report_page(date: str, request: Request) -> HTMLResponse:
    """Render the shell page for a specific date even if the file is missing."""
    parsed = parse_iso_date(date)
    if parsed is None:
        raise HTTPException(status_code=400, detail='Invalid date')
    path = build_report_path(parsed, app_config.REPORTS_DIR)
    if os.path.exists(path):
        main = _render_partial(
            'partials/report_frame.html',
            date=parsed.isoformat(),
            raw_version=_get_file_version(path),
        )
    else:
        main = _render_partial(
            'partials/placeholder_panel.html',
            date=parsed.isoformat(),
            can_write=_can_write(request),
        )
    return _render_home(request, parsed, main)


@app.get('/r/{date}/raw')
def report_raw(date: str, request: Request) -> HTMLResponse:
    """Serve the standalone report HTML for the iframe ``src``."""
    parsed = parse_iso_date(date)
    if parsed is None:
        raise HTTPException(status_code=400, detail='Invalid date')
    path = build_report_path(parsed, app_config.REPORTS_DIR)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail='Report not found')
    return _build_raw_html_response(path, can_write=_can_write(request))


@app.get('/starred', response_class=HTMLResponse)
def starred_page(request: Request) -> HTMLResponse:
    """Render the shell page for the starred / Obsidian collection."""
    path = os.path.join(app_config.REPORTS_DIR, app_config.STARRED_REPORT)
    main = _render_partial('partials/starred_frame.html', raw_version=_get_file_version(path))
    return _render_home(request, None, main, active_nav='starred', page_title='Starred Papers')


@app.get('/starred/raw')
def starred_raw(request: Request) -> HTMLResponse:
    """Serve the standalone starred / Obsidian collection page."""
    path = os.path.join(app_config.REPORTS_DIR, app_config.STARRED_REPORT)
    can_write = _can_write(request)
    extra_head = ''
    if can_write:
        meta_map = paper_state.load_starred_meta_map()
        if meta_map:
            payload = safe_inline_json(meta_map)
            extra_head = f'<script>window.__ARXIV_STARRED_META__ = {payload};</script>'
    if os.path.exists(path):
        return _build_raw_html_response(path, can_write=can_write, extra_head=extra_head)
    return _inject_raw_html_head(
        render_starred_html('local'),
        can_write=can_write,
        extra_head=extra_head,
    )


# ---- Session & owner access routes ----


@app.get('/api/session')
def session_status(request: Request) -> JSONResponse:
    """Report current visitor write capability and token lock configuration."""
    return JSONResponse(
        {'can_write': _can_write(request), 'token_configured': bool(app_config.UI_TOKEN)},
        headers=_NO_STORE_HEADERS,
    )


@app.get('/unlock', response_model=None)
def unlock_page(request: Request) -> HTMLResponse:
    """Render owner unlock form (token submission requires ``POST /unlock``)."""
    main = _render_partial(
        'partials/unlock_panel.html',
        token_configured=bool(app_config.UI_TOKEN),
        can_write=_can_write(request),
        error='',
    )
    return _render_home(request, None, main, active_nav='unlock', page_title='Unlock Owner Mode')


@app.post('/unlock', response_model=None)
def unlock_submit(request: Request, token: str = Form(...)) -> HTMLResponse | RedirectResponse:
    """Validate owner token form submission and set HMAC auth cookie."""
    _require_same_origin(request)
    client_ip = request.client.host if request.client else 'unknown'
    if _check_unlock_rate_limit(client_ip):
        main = _render_partial(
            'partials/unlock_panel.html',
            token_configured=bool(app_config.UI_TOKEN),
            can_write=False,
            error='Too many failed unlock attempts. Wait a minute and try again.',
        )
        resp = _render_home(
            request, None, main, active_nav='unlock', page_title='Unlock Owner Mode'
        )
        resp.status_code = 429
        return resp

    configured = app_config.UI_TOKEN
    if not configured or not hmac.compare_digest(token.strip(), configured):
        _record_unlock_failure(client_ip)
        main = _render_partial(
            'partials/unlock_panel.html',
            token_configured=bool(configured),
            can_write=False,
            error='Invalid token (or UI_TOKEN is not configured on the server).'
            if not configured
            else 'Invalid owner token.',
        )
        return _render_home(
            request, None, main, active_nav='unlock', page_title='Unlock Owner Mode'
        )

    _clear_unlock_failures(client_ip)
    resp = RedirectResponse(url='/', status_code=303)
    resp.set_cookie(
        'ui_token',
        _derive_session_cookie(configured),
        httponly=True,
        samesite='lax',
        secure=(request.url.scheme == 'https'),
        max_age=90 * 86400,
    )
    return resp


@app.post('/lock')
def lock_session(request: Request) -> RedirectResponse:
    """Clear the owner unlock cookie."""
    _require_same_origin(request)
    resp = RedirectResponse(url='/', status_code=303)
    resp.delete_cookie('ui_token')
    return resp


# ---- Search, similarity & recommendation routes ----


@app.get('/search', response_class=HTMLResponse)
def search_page(
    request: Request,
    q: str = '',
    days: int = 0,
    topic: str = '',
    method: str = '',
    status: str = '',
    sort: str = 'relevance',
) -> HTMLResponse:
    """Render cross-day bilingual corpus search results."""
    if days < 0:
        raise HTTPException(status_code=400, detail='days must be >= 0')
    try:
        result = discovery.search_papers(
            q,
            days=days,
            topic=topic,
            method=method,
            status=status,
            sort=sort,
            limit=100,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    main = _render_partial(
        'partials/search_panel.html',
        result=result,
        days=days,
        topic=topic,
        method=method,
        status=status,
        sort=sort,
        topics=topics.get_topics(),
    )
    return _render_home(request, None, main, active_nav='search', page_title='Search Corpus')


@app.get('/api/search')
def search_api(
    q: str = '',
    days: int = 0,
    topic: str = '',
    method: str = '',
    status: str = '',
    sort: str = 'relevance',
    limit: int = 100,
) -> JSONResponse:
    """Return bilingual corpus search results as JSON."""
    if days < 0:
        raise HTTPException(status_code=400, detail='days must be >= 0')
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=400, detail='limit must be between 1 and 200')
    try:
        res = discovery.search_papers(
            q,
            days=days,
            topic=topic,
            method=method,
            status=status,
            sort=sort,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


@app.get('/similar/{arxiv_id:path}', response_class=HTMLResponse)
def similar_page(request: Request, arxiv_id: str, days: int = 0) -> HTMLResponse:
    """Render papers most similar to ``arxiv_id`` using TF-IDF cosine similarity."""
    if days < 0:
        raise HTTPException(status_code=400, detail='days must be >= 0')
    res = discovery.find_similar_papers(arxiv_id, days=days, limit=40)
    main = _render_partial(
        'partials/similar_panel.html',
        arxiv_id=arxiv_id,
        days=days,
        result=res,
    )
    return _render_home(
        request, None, main, active_nav='similar', page_title=f'Similar to {arxiv_id}'
    )


@app.get('/recommend', response_class=HTMLResponse)
def recommend_page(request: Request, days: int = 30) -> HTMLResponse:
    """Render personalized LinearSVC recommendations for unseen papers."""
    if days < 0:
        raise HTTPException(status_code=400, detail='days must be >= 0')
    can_write = _can_write(request)
    visitor_mode = not can_write
    if visitor_mode:
        pos_info = {
            'source': 'browser',
            'starred_count': 0,
            'obsidian_count': 0,
            'combined_count': 0,
        }
        rec = None
    else:
        pos_info = discovery.collect_owner_positives(source='all')
        rec = discovery.recommend_papers(
            pos_info['selected'],
            source='all',
            days=days,
            exclude_positives=True,
            limit=30,
        )
    main = _render_partial(
        'partials/recommend_panel.html',
        visitor_mode=visitor_mode,
        can_write=can_write,
        days=days,
        pos_info=pos_info,
        rec=rec,
    )
    return _render_home(
        request, None, main, active_nav='recommend', page_title='Recommended Papers'
    )


@app.post('/api/recommend')
def recommend_api(req: RecommendRequest) -> JSONResponse:
    """Return personalized recommendations as JSON from explicit arXiv IDs."""
    res = discovery.recommend_papers(
        req.pids,
        days=req.days,
        exclude_positives=req.exclude_positives,
        limit=req.limit,
    )
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


@app.post('/api/recommend/cards', response_class=HTMLResponse)
def recommend_cards_html(req: RecommendRequest) -> HTMLResponse:
    """Render recommendation cards HTML for LAN visitor ``localStorage``."""
    res = discovery.recommend_papers(
        req.pids,
        days=req.days,
        exclude_positives=req.exclude_positives,
        limit=req.limit,
    )
    html = _render_partial('partials/recommend_results.html', rec=res, visitor_mode=True)
    return HTMLResponse(html, headers=_NO_STORE_HEADERS)


# ---- Rollups & citations routes ----


@app.get('/summary', response_class=HTMLResponse)
@app.get('/summary/{kind}/{key}', response_class=HTMLResponse)
def summary_page(request: Request, kind: str = 'month', key: str = '') -> HTMLResponse:
    """Render week, month, or year rollup statistics and top papers."""
    if kind not in ('week', 'month', 'year'):
        raise HTTPException(status_code=400, detail='Invalid rollup period kind')
    try:
        data = rollups.build_rollup(kind=kind, key=key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    main = _render_partial('partials/summary_panel.html', rollup=data)
    title = f'{kind.title()} Rollup \u00b7 {data["key"]}' if data['key'] else 'Period Rollups'
    return _render_home(
        request,
        None,
        main,
        active_nav='summary',
        page_title=title,
        rollup_kind=kind,
        rollup_key=data['key'],
    )


@app.get('/summary/{kind}/{key}/raw', response_class=HTMLResponse)
def summary_raw(request: Request, kind: str, key: str) -> HTMLResponse:
    """Render a standalone week, month, or year rollup document without app chrome."""
    if kind not in ('week', 'month', 'year'):
        raise HTTPException(status_code=400, detail='Invalid rollup period kind')
    try:
        data = rollups.build_rollup(kind=kind, key=key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    title = (
        f'{data["label"]} \u00b7 {kind.title()} Rollup'
        if data.get('label')
        else f'{kind.title()} Rollup'
    )
    return templates.TemplateResponse(
        request=request,
        name='standalone_rollup.html',
        context={
            'rollup': data,
            'page_title': title,
            'site_title': app_config.SITE_TITLE,
            'default_lang': app_config.DEFAULT_LANG,
            'standalone_rollup': True,
            'can_write': _can_write(request),
        },
        headers=_NO_STORE_HEADERS,
    )


@app.get('/api/summary')
def summary_api(kind: str = 'month', key: str = '') -> JSONResponse:
    """Return JSON week, month, or year rollup aggregation."""
    if kind not in ('week', 'month', 'year'):
        raise HTTPException(status_code=400, detail='Invalid rollup period kind')
    try:
        data = rollups.build_rollup(kind=kind, key=key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(data, headers=_NO_STORE_HEADERS)


@app.post('/api/citations/refresh')
async def citations_refresh_api(request: Request) -> JSONResponse:
    """Refresh NASA SciX / INSPIRE-HEP citation counts for owner sessions."""
    _require_write(request, check_origin=True)
    days = 30
    max_requests = 10
    provider = 'auto'

    raw_body = (await request.body()).strip()
    if raw_body:
        content_type = (request.headers.get('content-type') or '').lower()
        if 'application/json' not in content_type:
            raise HTTPException(
                status_code=415,
                detail='Content-Type must be application/json when supplying a body.',
            )
        try:
            payload = CitationRefreshRequest.model_validate_json(raw_body)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=f'Invalid request body: {exc}') from exc
        days = payload.days
        max_requests = payload.max_requests
        provider = payload.provider

    if 'days' in request.query_params:
        try:
            days = int(request.query_params['days'])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='Invalid days parameter') from exc
    if 'max_requests' in request.query_params:
        try:
            max_requests = int(request.query_params['max_requests'])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='Invalid max_requests parameter') from exc
    if 'provider' in request.query_params:
        provider = request.query_params['provider']

    if days < 0:
        raise HTTPException(status_code=400, detail='days must be >= 0')
    if max_requests < 0 or max_requests > 50:
        raise HTTPException(status_code=400, detail='max_requests must be between 0 and 50')

    try:
        res = await asyncio.to_thread(
            citations.refresh_citations,
            provider=provider,
            days=days,
            max_requests=max_requests,
        )
    except (citations.CitationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


# ---- Paper state & Obsidian routes ----


@app.get('/api/paper-state')
def paper_state_get(request: Request) -> JSONResponse:
    """Return every stored starred / Obsidian key with its paper snapshot."""
    if not _can_write(request):
        return JSONResponse({}, headers=_NO_STORE_HEADERS)
    return JSONResponse(paper_state.load_state(), headers=_NO_STORE_HEADERS)


@app.post('/api/paper-state')
def paper_state_post(patch: PaperStatePatch, request: Request) -> JSONResponse:
    """Apply mirrored starred / Obsidian writes and report the stored key count."""
    _require_write(request, check_origin=True)
    state = paper_state.apply_changes(patch.set, patch.remove)
    return JSONResponse({'count': len(state)}, headers=_NO_STORE_HEADERS)


@app.post('/api/paper-updates/refresh')
async def paper_updates_refresh_api(request: Request) -> JSONResponse:
    """Refresh arXiv version and publication status for owner-saved papers."""
    _require_write(request, check_origin=True)
    stale_days = 7.0
    max_requests = 10

    raw_body = (await request.body()).strip()
    if raw_body:
        content_type = (request.headers.get('content-type') or '').lower()
        if 'application/json' not in content_type:
            raise HTTPException(
                status_code=415,
                detail='Content-Type must be application/json when supplying a body.',
            )
        try:
            payload = PaperUpdatesRefreshRequest.model_validate_json(raw_body)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=f'Invalid request body: {exc}') from exc
        stale_days = payload.stale_days
        max_requests = payload.max_requests

    try:
        res = await asyncio.to_thread(
            paper_updates.refresh_tracked_paper_updates,
            stale_days=stale_days,
            max_requests=max_requests,
        )
    except (paper_updates.PaperUpdateError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


@app.post('/api/obsidian/save')
def obsidian_save(req: ObsidianSaveRequest, request: Request) -> JSONResponse:
    """Write or safely append a paper note in the local Obsidian vault folder."""
    _require_write(request, check_origin=True)
    try:
        result = obsidian.save_obsidian_note(
            req.model_dump(),
            vault_path=app_config.OBSIDIAN_VAULT_PATH,
            folder_name=app_config.OBSIDIAN_ARXIV_FOLDER,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f'Obsidian write failed: {exc}') from exc
    return JSONResponse(
        {
            'status': result['status'],
            'filename': result['filename'],
            'markdown': result['markdown'],
        },
        headers=_NO_STORE_HEADERS,
    )


@app.get('/api/obsidian/saved')
def obsidian_saved(request: Request) -> JSONResponse:
    """Return sorted arXiv IDs already saved in the local Obsidian folder."""
    if not _can_write(request):
        return JSONResponse({'arxiv_ids': []}, headers=_NO_STORE_HEADERS)
    ids = obsidian.list_saved_arxiv_ids(
        app_config.OBSIDIAN_VAULT_PATH,
        app_config.OBSIDIAN_ARXIV_FOLDER,
    )
    return JSONResponse({'arxiv_ids': ids}, headers=_NO_STORE_HEADERS)


# ---- Daily digest generation & SSE routes ----


@app.post('/generate', response_class=HTMLResponse)
def generate(request: Request, date: str = Form(...), force: str = Form('')) -> HTMLResponse:
    """Spawn a background generation task and return the running panel."""
    _require_write(request, check_origin=True)
    parsed = parse_iso_date(date)
    if parsed is None:
        raise HTTPException(status_code=400, detail='Invalid date')

    date_iso = parsed.isoformat()
    existing_path = build_report_path(parsed, app_config.REPORTS_DIR)
    if os.path.exists(existing_path) and force.strip().lower() not in ('1', 'true', 'yes'):
        return HTMLResponse(
            _render_partial('partials/generate_exists_panel.html', date=date_iso),
            headers=_NO_STORE_HEADERS,
        )

    cooldown_s = get_cooldown_remaining()
    if cooldown_s > 0:
        mins = (cooldown_s + 59) // 60
        msg = f'arXiv API is rate-limiting requests. Cooldown active; retry in ~{mins} min.'
        return HTMLResponse(
            _render_partial('partials/error_panel.html', message=msg),
            headers=_NO_STORE_HEADERS,
        )

    with _tasks_lock:
        for active_id, active_task in _tasks.items():
            if active_task.get('date') == date_iso and active_task.get('status') == 'running':
                html = _render_partial('partials/status_panel.html', task_id=active_id)
                return HTMLResponse(html, headers=_NO_STORE_HEADERS)
        _prune_finished_tasks_locked()
        task_id = str(uuid.uuid4())
        _tasks[task_id] = {
            'status': 'running',
            'date': date_iso,
            'messages': [],
            'report_path': None,
            'provider': None,
            'error': None,
        }

    as_of = ARXIV_TZ.localize(datetime.datetime.combine(parsed, datetime.time(hour=12)))
    threading.Thread(
        target=_run_generation_task,
        args=(task_id, as_of, date_iso),
        daemon=True,
    ).start()
    html = _render_partial('partials/status_panel.html', task_id=task_id)
    return HTMLResponse(html, headers=_NO_STORE_HEADERS)


@app.get('/generate/stream/{task_id}')
async def generate_stream(task_id: str, request: Request) -> StreamingResponse:
    """Stream worker log lines via SSE, ending with a single ``done`` event."""
    _require_write(request)

    async def _stream_events():
        sent = 0
        while True:
            if await request.is_disconnected():
                break
            with _tasks_lock:
                task = _tasks.get(task_id)
            if task is None:
                yield _pack_sse_fragment(
                    'done',
                    '<div class="alert alert-error">Task not found.</div>',
                )
                return
            messages = list(task['messages'])
            while sent < len(messages):
                safe = _html.escape(messages[sent]).replace('\r\n', '\n').replace('\r', '\n')
                safe_html = safe.replace('\n', '<br>')
                sent += 1
                yield f'data: <div class="log-line">{safe_html}</div>\n\n'
            if task['status'] in ('done', 'error'):
                yield _pack_sse_fragment('done', _render_terminal_fragment(task))
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(
        _stream_events(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@app.get('/controls', response_class=HTMLResponse)
def controls(request: Request, active: str = '') -> HTMLResponse:
    """Render the topbar Generate-form fragment reflecting cooldown state."""
    selected = parse_iso_date(active)
    return HTMLResponse(
        _render_controls(
            selected,
            can_write=_can_write(request),
            token_configured=bool(app_config.UI_TOKEN),
        ),
        headers=_NO_STORE_HEADERS,
    )
