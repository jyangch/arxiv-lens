"""FastAPI web UI for browsing, searching, and generating arXiv Lens digests.

Run with::

    uvicorn server:app --port 8080

Then open http://localhost:8080.
"""

import asyncio
import datetime
import hmac
import html as _html
import ipaddress
import os
import re
import threading
import time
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
from pydantic import BaseModel, ValidationError

from core import (
    citations,
    config as app_config,
    discovery,
    nav as nav_mod,
    obsidian,
    paper_state,
    publisher,
    rollups,
    topics,
)
from core.config import (
    ALLOWED_NETS,
    CLAUDE_BACKEND,
    FALLBACK_ORDER,
    GEMINI_BACKEND,
    OBSIDIAN_ARXIV_FOLDER,
    OBSIDIAN_VAULT_PATH,
    OPENAI_BACKEND,
    PREFERRED_PROVIDER,
    REPORTS_DIR,
    STARRED_REPORT,
    UI_TOKEN,
)
from core.fetcher import (
    ARXIV_COOLDOWN_SECONDS,
    ARXIV_TZ,
    describe_empty_window,
    fetch_arxiv_papers,
    get_cooldown_remaining,
)
from core.io_utils import (
    build_report_path,
    list_report_dates,
    parse_iso_date,
    safe_inline_json,
)
from core.providers import generate_report
from core.render import save_html, write_starred_html
from core.ui_assets import (
    get_asset_version,
    render_brand_icon_svg,
    render_shell_topic_dot_css,
)

_NO_STORE_HEADERS = {
    'Cache-Control': 'no-store, max-age=0',
    'Pragma': 'no-cache',
    'Expires': '0',
}
_tasks: dict[str, dict] = {}

app = FastAPI(title='arXiv Lens')
templates = Jinja2Templates(directory='templates')
templates.env.globals['render_brand_icon_svg'] = render_brand_icon_svg
templates.env.globals['get_asset_version'] = get_asset_version
templates.env.globals['render_shell_topic_dot_css'] = render_shell_topic_dot_css
templates.env.globals['get_active_method_tags'] = topics.get_active_method_tags
templates.env.globals['is_astro_objects_enabled'] = app_config.is_astro_objects_enabled
app.mount('/static', StaticFiles(directory='static'), name='static')


# ---- Request schemas ----


class RecommendRequest(BaseModel):
    """Request payload for client-side positive-ID recommendations."""

    pids: list[str] = []
    days: int = 30
    exclude_positives: bool = True
    limit: int = 30


class CitationRefreshRequest(BaseModel):
    """Parameters for owner-initiated citation refresh requests."""

    days: int = 30
    max_requests: int = 10
    provider: str = 'auto'


class PaperStatePatch(BaseModel):
    """Represent one batch of ``localStorage`` writes mirrored from the browser."""

    set: dict[str, str] = {}
    remove: list[str] = []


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


def _is_local_owner_host(host: str) -> bool:
    if host in ('127.0.0.1', '::1', 'localhost', 'testclient'):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _can_write(request: Request) -> bool:
    """Return True if this request holds owner write authority."""
    token = UI_TOKEN
    if token:
        supplied = request.cookies.get('ui_token', '') or request.headers.get('X-UI-Token', '')
        return bool(supplied) and hmac.compare_digest(supplied, token)
    host = request.client.host if request.client else ''
    return _is_local_owner_host(host)


def _require_write(request: Request) -> None:
    if not _can_write(request):
        raise HTTPException(
            status_code=403,
            detail='Read-only mode for LAN visitors. Unlock owner session first.',
        )


@app.middleware('http')
async def _enforce_allowed_nets(request: Request, call_next):
    nets = ALLOWED_NETS
    if nets:
        host = request.client.host if request.client else ''
        check_ip = '127.0.0.1' if host in ('testclient', 'localhost') else host
        try:
            addr = ipaddress.ip_address(check_ip)
            parsed_nets = [ipaddress.ip_network(cidr, strict=False) for cidr in nets]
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


def _build_raw_html_response(
    path: str,
    can_write: bool = True,
    extra_head: str = '',
) -> HTMLResponse:
    """Serve generated HTML without caching stale iframe content.

    Injects the write-capability flag and ``paper_state.js`` sync script at the
    top of ``<head>`` so it runs before the page's own scripts read ``localStorage``.
    """
    with open(path, encoding='utf-8-sig') as f:
        html = f.read()
    guard = f'<script>window.__ARXIV_CAN_WRITE__ = {"true" if can_write else "false"};</script>'
    tag = (
        f'{guard}{extra_head}'
        f'<script src="/static/paper_state.js?v={get_asset_version("paper_state.js")}"></script>'
    )
    html, replaced = re.subn(r'<head[^>]*>', lambda m: m.group(0) + tag, html, count=1)
    if replaced == 0:
        html = tag + html
    return HTMLResponse(html, headers=_NO_STORE_HEADERS)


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
    token_configured = bool(UI_TOKEN)
    nav, nav_json = nav_mod.build_nav_context(
        selected_date=selected_date,
        active_nav=active_nav,
        rollup_kind=rollup_kind,
        rollup_key=rollup_key,
        reports_dir=REPORTS_DIR,
    )
    return templates.TemplateResponse(
        request=request,
        name='home.html',
        context={
            'selected_date': selected_date,
            'main_content': main_content,
            'active_nav': active_nav,
            'page_title': page_title,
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


def _run_generation_task(task_id: str, as_of: datetime.datetime, date_str: str) -> None:
    """Run fetch -> LLM -> save for ``task_id`` and update ``_tasks[task_id]``.

    Each task entry holds ``status`` (``'running' | 'done' | 'error'``),
    ``date``, ``messages``, ``report_path``, ``provider``, ``error``, and
    optional ``empty_reason``.
    """
    task = _tasks[task_id]
    task['messages'].append(f'Task: {task_id[:8]} | Date: {date_str}')
    task['messages'].append(
        'Provider preference: '
        f'{PREFERRED_PROVIDER}; fallback: {", ".join(FALLBACK_ORDER) or "none"}; '
        f'Gemini backend: {GEMINI_BACKEND}; Claude backend: {CLAUDE_BACKEND}; '
        f'OpenAI backend: {OPENAI_BACKEND}'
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
    task['report_path'] = save_html(papers, report, provider, as_of=as_of)
    task['messages'].append(f'Output: {task["report_path"]}')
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
    lines = html.replace('\r\n', '\n').split('\n')
    data_block = '\n'.join(f'data: {line}' for line in lines)
    return f'event: {event}\n{data_block}\n\n'


# ---- Reports & Starred routes ----


@app.get('/', response_model=None)
def index(request: Request) -> HTMLResponse | RedirectResponse:
    """Redirect to the latest report, or render a placeholder if none exist."""
    dates = list_report_dates(REPORTS_DIR, limit=1)
    if dates:
        return RedirectResponse(url=f'/r/{dates[0]}')
    main = _render_partial('partials/placeholder_panel.html', date='any date')
    return _render_home(request, None, main)


@app.get('/r/{date}', response_class=HTMLResponse)
def report_page(date: str, request: Request) -> HTMLResponse:
    """Render the shell page for a specific date even if the file is missing."""
    parsed = parse_iso_date(date)
    if parsed is None:
        raise HTTPException(status_code=400, detail='Invalid date')
    path = build_report_path(parsed, REPORTS_DIR)
    if os.path.exists(path):
        main = _render_partial(
            'partials/report_frame.html',
            date=parsed.isoformat(),
            raw_version=_get_file_version(path),
        )
    else:
        main = _render_partial('partials/placeholder_panel.html', date=parsed.isoformat())
    return _render_home(request, parsed, main)


@app.get('/r/{date}/raw')
def report_raw(date: str, request: Request) -> HTMLResponse:
    """Serve the standalone report HTML for the iframe ``src``."""
    parsed = parse_iso_date(date)
    if parsed is None:
        raise HTTPException(status_code=400, detail='Invalid date')
    path = build_report_path(parsed, REPORTS_DIR)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail='Report not found')
    return _build_raw_html_response(path, can_write=_can_write(request))


@app.get('/starred', response_class=HTMLResponse)
def starred_page(request: Request) -> HTMLResponse:
    """Render the shell page for the starred / Obsidian collection."""
    path = os.path.join(REPORTS_DIR, STARRED_REPORT)
    main = _render_partial('partials/starred_frame.html', raw_version=_get_file_version(path))
    return _render_home(request, None, main, active_nav='starred', page_title='Starred paper list')


@app.get('/starred/raw')
def starred_raw(request: Request) -> HTMLResponse:
    """Serve the standalone starred / Obsidian collection page."""
    path = os.path.join(REPORTS_DIR, STARRED_REPORT)
    if not os.path.exists(path):
        write_starred_html(provider='local', reports_dir=REPORTS_DIR)
    can_write = _can_write(request)
    extra_head = ''
    if can_write:
        meta_map = paper_state.load_starred_meta_map()
        if meta_map:
            payload = safe_inline_json(meta_map)
            extra_head = f'<script>window.__ARXIV_STARRED_META__ = {payload};</script>'
    return _build_raw_html_response(path, can_write=can_write, extra_head=extra_head)


# ---- Session & owner access routes ----


@app.get('/api/session')
def session_status(request: Request) -> JSONResponse:
    """Report current visitor write capability and token lock configuration."""
    return JSONResponse(
        {'can_write': _can_write(request), 'token_configured': bool(UI_TOKEN)},
        headers=_NO_STORE_HEADERS,
    )


@app.get('/unlock', response_model=None)
def unlock_page(request: Request, token: str = ''):
    """Render owner unlock form or accept ``?token=...`` shortcut."""
    if token and UI_TOKEN and hmac.compare_digest(token, UI_TOKEN):
        resp = RedirectResponse(url='/', status_code=303)
        resp.set_cookie('ui_token', token, httponly=True, samesite='lax', max_age=90 * 86400)
        return resp
    main = _render_partial(
        'partials/unlock_panel.html',
        token_configured=bool(UI_TOKEN),
        can_write=_can_write(request),
        error='',
    )
    return _render_home(request, None, main, active_nav='unlock', page_title='Unlock Owner Mode')


@app.post('/unlock', response_model=None)
def unlock_submit(request: Request, token: str = Form(...)):
    """Validate owner token form submission and set auth cookie."""
    if not UI_TOKEN or not hmac.compare_digest(token.strip(), UI_TOKEN):
        main = _render_partial(
            'partials/unlock_panel.html',
            token_configured=bool(UI_TOKEN),
            can_write=False,
            error='Invalid token (or UI_TOKEN is not configured on the server).'
            if not UI_TOKEN
            else 'Invalid owner token.',
        )
        return _render_home(
            request, None, main, active_nav='unlock', page_title='Unlock Owner Mode'
        )
    resp = RedirectResponse(url='/', status_code=303)
    resp.set_cookie('ui_token', token.strip(), httponly=True, samesite='lax', max_age=90 * 86400)
    return resp


@app.post('/lock')
def lock_session() -> RedirectResponse:
    """Clear the owner unlock cookie."""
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
    result = discovery.search_papers(
        q,
        days=days,
        topic=topic,
        method=method,
        status=status,
        sort=sort,
        limit=100,
    )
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
    res = discovery.search_papers(
        q,
        days=days,
        topic=topic,
        method=method,
        status=status,
        sort=sort,
        limit=limit,
    )
    return JSONResponse(res, headers=_NO_STORE_HEADERS)


@app.get('/similar/{arxiv_id:path}', response_class=HTMLResponse)
def similar_page(request: Request, arxiv_id: str, days: int = 0) -> HTMLResponse:
    """Render papers most similar to ``arxiv_id`` using TF-IDF cosine similarity."""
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
    data = rollups.build_rollup(kind=kind, key=key)
    main = _render_partial('partials/summary_panel.html', rollup=data)
    title = f'{kind.title()} Rollup · {data["key"]}' if data['key'] else 'Period Rollups'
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
    data = rollups.build_rollup(kind=kind, key=key)
    title = (
        f'{data["label"]} · {kind.title()} Rollup'
        if data.get('label')
        else f'{kind.title()} Rollup'
    )
    return templates.TemplateResponse(
        request=request,
        name='standalone_rollup.html',
        context={
            'rollup': data,
            'page_title': title,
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
    data = rollups.build_rollup(kind=kind, key=key)
    return JSONResponse(data, headers=_NO_STORE_HEADERS)


@app.post('/api/citations/refresh')
async def citations_refresh_api(request: Request) -> JSONResponse:
    """Refresh NASA SciX / INSPIRE-HEP citation counts for owner sessions."""
    _require_write(request)
    days = 30
    max_requests = 10
    provider = 'auto'

    raw_body = (await request.body()).strip()
    if raw_body:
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

    try:
        res = citations.refresh_citations(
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
    return JSONResponse(paper_state.load_state(paper_state.STATE_PATH), headers=_NO_STORE_HEADERS)


@app.post('/api/paper-state')
def paper_state_post(patch: PaperStatePatch, request: Request) -> JSONResponse:
    """Apply mirrored starred / Obsidian writes and report the stored key count."""
    _require_write(request)
    state = paper_state.apply_changes(patch.set, patch.remove, paper_state.STATE_PATH)
    return JSONResponse({'count': len(state)}, headers=_NO_STORE_HEADERS)


@app.post('/api/obsidian/save')
def obsidian_save(req: ObsidianSaveRequest, request: Request) -> JSONResponse:
    """Write or safely append a paper note in the local Obsidian vault folder."""
    _require_write(request)
    try:
        result = obsidian.save_obsidian_note(
            req.model_dump(),
            vault_path=OBSIDIAN_VAULT_PATH,
            folder_name=OBSIDIAN_ARXIV_FOLDER,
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
    ids = obsidian.list_saved_arxiv_ids(OBSIDIAN_VAULT_PATH, OBSIDIAN_ARXIV_FOLDER)
    return JSONResponse({'arxiv_ids': ids}, headers=_NO_STORE_HEADERS)


# ---- Daily digest generation & SSE routes ----


@app.post('/generate', response_class=HTMLResponse)
def generate(request: Request, date: str = Form(...), force: str = Form('')) -> HTMLResponse:
    """Spawn a background generation task and return the running panel."""
    _require_write(request)
    parsed = parse_iso_date(date)
    if parsed is None:
        raise HTTPException(status_code=400, detail='Invalid date')

    existing_path = build_report_path(parsed, REPORTS_DIR)
    if os.path.exists(existing_path) and force.strip().lower() not in ('1', 'true', 'yes'):
        return HTMLResponse(
            _render_partial('partials/generate_exists_panel.html', date=parsed.isoformat())
        )

    cooldown_s = get_cooldown_remaining()
    if cooldown_s > 0:
        mins = (cooldown_s + 59) // 60
        msg = f'arXiv API is rate-limiting requests. Cooldown active; retry in ~{mins} min.'
        return HTMLResponse(_render_partial('partials/error_panel.html', message=msg))

    as_of = ARXIV_TZ.localize(datetime.datetime.combine(parsed, datetime.time(hour=12)))
    task_id = str(uuid.uuid4())
    _tasks[task_id] = {
        'status': 'running',
        'date': parsed.isoformat(),
        'messages': [],
        'report_path': None,
        'provider': None,
        'error': None,
    }
    threading.Thread(
        target=_run_generation_task,
        args=(task_id, as_of, parsed.isoformat()),
        daemon=True,
    ).start()
    html = _render_partial('partials/status_panel.html', task_id=task_id)
    return HTMLResponse(html)


@app.get('/generate/stream/{task_id}')
async def generate_stream(task_id: str, request: Request) -> StreamingResponse:
    """Stream worker log lines via SSE, ending with a single ``done`` event."""

    async def _stream_events():
        sent = 0
        while True:
            if await request.is_disconnected():
                break
            task = _tasks.get(task_id)
            if task is None:
                yield _pack_sse_fragment(
                    'done',
                    '<div class="alert alert-error">Task not found.</div>',
                )
                return
            while sent < len(task['messages']):
                safe = _html.escape(task['messages'][sent])
                sent += 1
                yield f'data: <div class="log-line">{safe}</div>\n\n'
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
            token_configured=bool(UI_TOKEN),
        )
    )
