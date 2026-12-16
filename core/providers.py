"""LLM provider clients, individual generators, and the fallback dispatcher."""

from collections.abc import Callable
import json
import math
import os
import shutil
import subprocess
import tempfile
import time

from core import config
from core.fragments import merge_chunk_fragments
from core.prompt import build_prompt

DEFAULT_AGY_CLI_PATHS = (
    os.path.join(os.path.expanduser('~'), '.local', 'bin', 'agy'),
    '/opt/homebrew/bin/agy',
    '/usr/local/bin/agy',
)
DEFAULT_CODEX_CLI_PATHS = (
    '/Applications/ChatGPT.app/Contents/Resources/codex',
    '/opt/homebrew/bin/codex',
    '/usr/local/bin/codex',
)
CODEX_EXTRA_PATHS = (
    '/opt/homebrew/bin',
    '/usr/local/bin',
)


def _is_quota_error(error: Exception) -> bool:
    """Heuristic check for 429 / quota / rate-limit errors across SDK conventions."""
    msg = str(error).lower()
    return ('429' in msg) or ('resource_exhausted' in msg) or ('quota exceeded' in msg)


def _is_output_limit_error(error: Exception) -> bool:
    """Return True if an exception indicates the LLM output token limit was hit."""
    msg = str(error).lower()
    return any(
        needle in msg
        for needle in (
            'output token limit',
            'max_output_tokens',
            'maximum output',
            'length_limit',
            'exceeded the output token',
        )
    )


def _get_provider_model(provider: str) -> str:
    """Return the configured model identifier for ``provider``."""
    return {
        'gemini': config.GEMINI_MODEL,
        'claude': config.CLAUDE_MODEL,
        'openai': config.OPENAI_MODEL,
    }.get(provider, '')


def _split_into_batches(total: int, max_per_chunk: int) -> list[tuple[int, int]]:
    """Split ``total`` items into balanced ``(offset, count)`` slices."""
    if total <= 0:
        return []
    if max_per_chunk <= 0 or total <= max_per_chunk:
        return [(0, total)]
    num_chunks = math.ceil(total / max_per_chunk)
    base, rem = divmod(total, num_chunks)
    batches: list[tuple[int, int]] = []
    offset = 0
    for idx in range(num_chunks):
        count = base + (1 if idx < rem else 0)
        batches.append((offset, count))
        offset += count
    return batches


def _generate_with_claude_api(prompt: str) -> str:
    if not config.CLAUDE_API_KEY:
        raise RuntimeError('Claude API key is missing. Set CLAUDE_API_KEY.')
    import anthropic

    client = anthropic.Anthropic(api_key=config.CLAUDE_API_KEY)
    response = client.messages.create(
        model=config.CLAUDE_MODEL,
        max_tokens=16000,
        messages=[{'role': 'user', 'content': prompt}],
    )
    text = next((block.text for block in response.content if block.type == 'text'), None)
    if not text or not text.strip():
        raise RuntimeError('Claude API returned an empty response.')
    return text


def _generate_with_claude_cli(prompt: str) -> str:
    """Headless Claude Code CLI: opus, streams progress, consumes Max quota.

    Uses ``--output-format stream-json --include-partial-messages`` so each
    text delta and ``api_retry`` event is surfaced live. Without streaming a
    buffered subprocess looks identical to a hang, and silent server-side
    retries (up to 10 attempts with backoff) eat the timeout invisibly.
    ``--tools ""`` disables built-in tools (no agent loops);
    ``--no-session-persistence`` skips an unused session record. ``--bare``
    is avoided: it forces ``ANTHROPIC_API_KEY`` and would break Max OAuth.

    Raises:
        subprocess.CalledProcessError: If the CLI exits non-zero.
        RuntimeError: If the stream ends without a ``result`` event.
    """
    proc = subprocess.Popen(
        [
            'claude',
            '-p',
            '--output-format',
            'stream-json',
            '--include-partial-messages',
            '--verbose',
            '--model',
            'opus',
            '--tools',
            '',
            '--no-session-persistence',
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc.stdin.write(prompt)
    proc.stdin.close()

    start = time.monotonic()
    output_chars = 0
    last_tick = start
    result_text: str | None = None

    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev_type = event.get('type')
            if ev_type == 'system':
                subtype = event.get('subtype')
                if subtype == 'init':
                    print(f'   [claude] session started, model={event.get("model")}')
                elif subtype == 'api_retry':
                    attempt = event.get('attempt')
                    max_retries = event.get('max_retries')
                    err = event.get('error') or 'unknown'
                    delay_s = (event.get('retry_delay_ms') or 0) / 1000
                    print(
                        f'   [claude] api retry {attempt}/{max_retries} '
                        f'(error={err}, wait={delay_s:.1f}s)'
                    )
            elif ev_type == 'stream_event':
                inner = event.get('event', {})
                inner_type = inner.get('type')
                if inner_type == 'message_start':
                    ttft = event.get('ttft_ms')
                    if ttft is not None:
                        print(f'   [claude] first token at {ttft / 1000:.1f}s')
                elif inner_type == 'content_block_delta':
                    text = inner.get('delta', {}).get('text', '')
                    output_chars += len(text)
                    now = time.monotonic()
                    if now - last_tick >= 5:
                        print(
                            f'   [claude] streaming... {output_chars} chars, '
                            f'{now - start:.0f}s elapsed'
                        )
                        last_tick = now
            elif ev_type == 'result':
                result_text = event.get('result', '')
                cost = event.get('total_cost_usd')
                cost_str = f', cost ${cost:.4f}' if cost is not None else ''
                print(
                    f'   [claude] done in {time.monotonic() - start:.0f}s, '
                    f'{output_chars} chars{cost_str}'
                )
    except BaseException:
        proc.kill()
        raise

    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()

    if proc.returncode != 0:
        stderr = proc.stderr.read() if proc.stderr else ''
        raise subprocess.CalledProcessError(proc.returncode, proc.args, stderr=stderr)
    if result_text is None:
        raise RuntimeError('Claude CLI finished without a result event.')
    return result_text.strip()


def _generate_with_claude(prompt: str) -> str:
    """Dispatch to the API SDK or CLI subprocess depending on ``CLAUDE_BACKEND``."""
    if config.CLAUDE_BACKEND == 'api':
        return _generate_with_claude_api(prompt)
    return _generate_with_claude_cli(prompt)


def _resolve_agy_cli() -> str:
    if config.AGY_CLI:
        return config.AGY_CLI
    for path in DEFAULT_AGY_CLI_PATHS:
        if os.path.exists(path):
            return path
    path = shutil.which('agy')
    if path:
        return path
    return 'agy'


def _generate_with_gemini_api(prompt: str) -> str:
    if not config.GEMINI_API_KEY:
        raise RuntimeError('Gemini API key is missing. Set GEMINI_API_KEY.')
    from google import genai

    client = genai.Client(api_key=config.GEMINI_API_KEY)
    response = client.models.generate_content(model=config.GEMINI_MODEL, contents=prompt)
    text = getattr(response, 'text', None)
    if not text or not text.strip():
        raise RuntimeError('Gemini API returned an empty response.')
    return text


def _generate_with_gemini_cli(prompt: str) -> str:
    """Headless Antigravity CLI (agy): streams progress, consumes Gemini subscription.

    Uses ``--input-format stream-json --output-format stream-json`` so the full
    prompt is piped over stdin without argv length limits and each text delta
    is surfaced live.

    Raises:
        subprocess.CalledProcessError: If the CLI exits non-zero.
        RuntimeError: If the stream reports an error or ends without a ``result`` event.
    """
    proc = subprocess.Popen(
        [
            _resolve_agy_cli(),
            '--model',
            config.GEMINI_MODEL,
            '--disable-slash-commands',
            '--input-format',
            'stream-json',
            '--output-format',
            'stream-json',
            '-p',
            '',
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    payload = json.dumps(
        {'event': 'user', 'message': {'role': 'user', 'content': prompt}},
        ensure_ascii=False,
    )
    proc.stdin.write(payload + '\n')
    proc.stdin.close()

    start = time.monotonic()
    output_chars = 0
    first_token_logged = False
    last_tick = start
    result_text: str | None = None
    stream_error: str | None = None

    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev_type = event.get('event')
            if ev_type == 'init':
                model = event.get('init', {}).get('model') or config.GEMINI_MODEL
                print(f'   [gemini] session started, model={model}')
            elif ev_type == 'step_update':
                step_update = event.get('step_update', {})
                if step_update.get('step_type') == 'agent_response':
                    text = step_update.get('text_delta', '')
                    if text:
                        now = time.monotonic()
                        if not first_token_logged:
                            print(f'   [gemini] first token at {now - start:.1f}s')
                            first_token_logged = True
                        output_chars += len(text)
                        if now - last_tick >= 5:
                            print(
                                f'   [gemini] streaming... {output_chars} chars, '
                                f'{now - start:.0f}s elapsed'
                            )
                            last_tick = now
            elif ev_type == 'result':
                res = event.get('result', {})
                if res.get('status') == 'ERROR' or res.get('error'):
                    stream_error = res.get('error') or 'unknown error'
                else:
                    result_text = res.get('response', '')
                    print(
                        f'   [gemini] done in {time.monotonic() - start:.0f}s, {output_chars} chars'
                    )
    except BaseException:
        proc.kill()
        raise

    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()

    if stream_error:
        raise RuntimeError(f'Gemini CLI error: {stream_error}')
    if proc.returncode != 0:
        stderr = proc.stderr.read() if proc.stderr else ''
        raise subprocess.CalledProcessError(proc.returncode, proc.args, stderr=stderr)
    if result_text is None:
        raise RuntimeError('Gemini CLI finished without a result event.')
    return result_text.strip()


def _generate_with_gemini(prompt: str) -> str:
    """Dispatch to the API SDK or Antigravity CLI depending on ``GEMINI_BACKEND``."""
    if config.GEMINI_BACKEND == 'api':
        return _generate_with_gemini_api(prompt)
    return _generate_with_gemini_cli(prompt)


def _generate_with_openai_api(prompt: str) -> str:
    if not config.OPENAI_API_KEY:
        raise RuntimeError('OpenAI API key is missing. Set OPENAI_API_KEY.')
    from openai import OpenAI

    client = OpenAI(api_key=config.OPENAI_API_KEY)
    response = client.chat.completions.create(
        model=config.OPENAI_MODEL,
        messages=[{'role': 'user', 'content': prompt}],
    )
    text = response.choices[0].message.content if response.choices else None
    if not text or not text.strip():
        raise RuntimeError('OpenAI API returned an empty response.')
    return text


def _resolve_codex_cli() -> str:
    if config.CODEX_CLI:
        return config.CODEX_CLI
    for path in DEFAULT_CODEX_CLI_PATHS:
        if os.path.exists(path):
            return path
    path = shutil.which('codex')
    if path:
        return path
    return 'codex'


def _build_codex_env(codex_cli: str) -> dict[str, str]:
    env = os.environ.copy()
    path_parts = [os.path.dirname(codex_cli) or '.', *CODEX_EXTRA_PATHS]
    existing = env.get('PATH')
    if existing:
        path_parts.append(existing)
    env['PATH'] = ':'.join(dict.fromkeys(path_parts))
    return env


def _generate_with_openai_codex(prompt: str) -> str:
    """Headless Codex CLI backend, using the logged-in ChatGPT/Codex account."""
    with tempfile.TemporaryDirectory(prefix='arxiv-lens-codex-') as tmp_dir:
        output_path = os.path.join(tmp_dir, 'last-message.txt')
        codex_cli = _resolve_codex_cli()
        args = [
            codex_cli,
            'exec',
            '--model',
            config.OPENAI_MODEL,
            '--sandbox',
            'read-only',
            '--skip-git-repo-check',
            '--ephemeral',
            '--ignore-user-config',
            '--ignore-rules',
            '--output-last-message',
            output_path,
            '-',
        ]
        try:
            subprocess.run(
                args,
                input=prompt,
                capture_output=True,
                text=True,
                check=True,
                env=_build_codex_env(codex_cli),
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            raise RuntimeError(
                f'Codex CLI failed with exit code {exc.returncode}: {detail}'
            ) from exc
        with open(output_path, encoding='utf-8') as f:
            return f.read().strip()


def _generate_with_openai(prompt: str) -> str:
    if config.OPENAI_BACKEND == 'api':
        return _generate_with_openai_api(prompt)
    return _generate_with_openai_codex(prompt)


_GENERATORS = {
    'claude': ('Claude', _generate_with_claude),
    'gemini': ('Gemini', _generate_with_gemini),
    'openai': ('OpenAI', _generate_with_openai),
}


def _generate_slice(
    generate_fn: Callable[[str], str],
    slice_papers: list[dict],
    start_index: int,
    max_highlights: int,
    emit: Callable[[str], None],
    depth: int = 0,
) -> str:
    """Generate one slice, automatically bisecting if output exceeds token limits."""
    prompt = build_prompt(
        slice_papers,
        start_index=start_index,
        max_highlights=max_highlights,
    )
    try:
        return generate_fn(prompt)
    except Exception as exc:
        if _is_output_limit_error(exc) and len(slice_papers) > 1:
            mid = len(slice_papers) // 2
            end_index = start_index + len(slice_papers) - 1
            emit(
                f'   [split d={depth + 1}] output limit hit on papers {start_index}-{end_index}; '
                f'bisecting into {mid} + {len(slice_papers) - mid}...'
            )
            left_html = _generate_slice(
                generate_fn,
                slice_papers[:mid],
                start_index,
                max_highlights,
                emit,
                depth + 1,
            )
            right_html = _generate_slice(
                generate_fn,
                slice_papers[mid:],
                start_index + mid,
                max_highlights,
                emit,
                depth + 1,
            )
            return merge_chunk_fragments(
                [
                    (start_index, mid, left_html),
                    (start_index + mid, len(slice_papers) - mid, right_html),
                ],
                max_highlights=max_highlights,
            )
        raise


def _resolve_provider_order() -> list[str]:
    return [config.PREFERRED_PROVIDER] + [
        provider for provider in config.FALLBACK_ORDER if provider != config.PREFERRED_PROVIDER
    ]


def generate_text(
    prompt: str,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[str, str]:
    """Send a single raw prompt through configured LLM providers in fallback order.

    Args:
        prompt: Complete prompt string sent to the LLM.
        on_progress: Optional callback invoked with status lines.

    Returns:
        A pair ``(response_text, provider)`` from the first succeeding provider.

    Raises:
        RuntimeError: If every configured provider fails.
    """

    def _emit(msg: str) -> None:
        if on_progress is not None:
            on_progress(msg)

    providers = _resolve_provider_order()
    last_error: Exception | None = None
    for idx, provider in enumerate(providers):
        label, generate = _GENERATORS[provider]
        model_name = _get_provider_model(provider)
        tag = f'{label} ({model_name})' if model_name else label
        try:
            _emit(f'Trying {tag}...')
            return generate(prompt), provider
        except Exception as exc:
            last_error = exc
            next_provider = providers[idx + 1] if idx + 1 < len(providers) else None
            if _is_quota_error(exc) and next_provider:
                _emit(f'{provider} rate-limited, falling back to {next_provider}: {exc}')
                continue
            _emit(f'{provider} failed: {exc}')

    raise RuntimeError(f'All providers failed. Last error: {last_error}')


def generate_report(
    papers: list[dict],
    on_progress: Callable[[str], None] | None = None,
) -> tuple[str, str]:
    """Build prompts and dispatch to LLM providers in fallback order.

    Large paper lists above ``MAX_PAPERS_PER_CHUNK`` are split into balanced
    chunks, with automatic bisection if an individual slice hits an output
    token ceiling.

    Args:
        papers: Papers from ``fetch_arxiv_papers``; an empty list short-circuits
            to a placeholder HTML fragment.
        on_progress: Optional callback invoked with status lines during batching.

    Returns:
        A pair ``(report_html, provider)``: the LLM-generated HTML body
        fragment and the slug of the provider that produced it.

    Raises:
        RuntimeError: If every provider fails.
    """
    if not papers:
        return '<p>No new papers today.</p>', ''

    def _emit(msg: str) -> None:
        print(msg)
        if on_progress is not None:
            on_progress(msg)

    batches = _split_into_batches(len(papers), config.MAX_PAPERS_PER_CHUNK)
    per_chunk_highlights = 2 if len(batches) > 1 else 3

    providers = _resolve_provider_order()
    print(f'🧠 Preferred provider: {providers[0]}. Generating report ({len(papers)} papers)...')

    last_error: Exception | None = None
    for i, provider in enumerate(providers):
        label, generate = _GENERATORS[provider]
        model_name = _get_provider_model(provider)
        tag = f'{label} ({model_name})' if model_name else label
        try:
            _emit(f'   Trying {tag} in {len(batches)} batch(es)...')
            if len(batches) == 1:
                result_html = _generate_slice(
                    generate,
                    papers,
                    1,
                    per_chunk_highlights,
                    _emit,
                )
                return result_html, provider

            chunk_outputs: list[tuple[int, int, str]] = []
            for b_idx, (offset, count) in enumerate(batches, start=1):
                start_index = offset + 1
                end_index = offset + count
                _emit(
                    f'   [{provider}/{model_name or label}] batch {b_idx}/{len(batches)} '
                    f'(papers {start_index}-{end_index})...'
                )
                chunk_html = _generate_slice(
                    generate,
                    papers[offset : offset + count],
                    start_index,
                    per_chunk_highlights,
                    _emit,
                )
                chunk_outputs.append((start_index, count, chunk_html))
            return merge_chunk_fragments(chunk_outputs, max_highlights=3), provider
        except Exception as e:
            last_error = e
            next_provider = providers[i + 1] if i + 1 < len(providers) else None
            if _is_quota_error(e) and next_provider:
                _emit(
                    f'⚠️ {provider} quota/rate limit hit, falling back to {next_provider}. Details: {e}'
                )
                continue
            _emit(f'⚠️ {provider} failed: {e}')

    raise RuntimeError(f'All providers failed. Last error: {last_error}')
