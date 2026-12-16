"""LLM provider clients, individual generators, and the fallback dispatcher."""

from collections.abc import Callable
import contextlib
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time

from core import config
from core.fragments import merge_chunk_fragments
from core.prompt import build_prompt

_DEFAULT_CLI_TIMEOUT_SECONDS = 900.0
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


def _get_cli_timeout() -> float:
    """Return the configured subprocess timeout in seconds for CLI LLM backends."""
    raw = os.getenv('LLM_CLI_TIMEOUT', '').strip()
    if not raw:
        return _DEFAULT_CLI_TIMEOUT_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _DEFAULT_CLI_TIMEOUT_SECONDS
    return max(10.0, parsed)


def _start_stderr_drain(stream) -> tuple[list[str], threading.Thread | None]:
    """Drain a subprocess stderr pipe on a daemon thread to avoid pipe deadlocks."""
    chunks: list[str] = []
    if stream is None:
        return chunks, None

    def _drain() -> None:
        try:
            chunks.append(stream.read())
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                stream.close()

    thread = threading.Thread(target=_drain, daemon=True)
    thread.start()
    return chunks, thread


def _read_drained_stderr(chunks: list[str], thread: threading.Thread | None) -> str:
    """Join the stderr drain thread and return the captured stderr string."""
    if thread is not None:
        thread.join(timeout=5)
    return ''.join(chunks)


def _terminate_process(proc: subprocess.Popen) -> None:
    """Terminate a running subprocess and reap it cleanly."""
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def _generate_with_claude_api(prompt: str) -> str:
    """Generate text via the official Anthropic Messages API."""
    if not config.CLAUDE_API_KEY:
        raise RuntimeError('Claude API key is missing. Set CLAUDE_API_KEY.')
    import anthropic

    client = anthropic.Anthropic(api_key=config.CLAUDE_API_KEY)
    response = client.messages.create(
        model=config.CLAUDE_MODEL,
        max_tokens=16000,
        messages=[{'role': 'user', 'content': prompt}],
    )
    if getattr(response, 'stop_reason', None) == 'max_tokens':
        raise RuntimeError('Claude API hit max_output_tokens limit (stop_reason=max_tokens).')
    parts = [
        block.text
        for block in (getattr(response, 'content', None) or [])
        if getattr(block, 'type', None) == 'text' and getattr(block, 'text', None)
    ]
    text = ''.join(parts)
    if not text.strip():
        raise RuntimeError('Claude API returned an empty response.')
    return text


def _generate_with_claude_cli(prompt: str) -> str:
    """Generate text via headless Claude Code CLI using the configured model.

    Uses ``--output-format stream-json --include-partial-messages`` so each
    text delta and ``api_retry`` event is surfaced live. Without streaming a
    buffered subprocess looks identical to a hang, and silent server-side
    retries (up to 10 attempts with backoff) eat the timeout invisibly.
    ``--tools ""`` disables built-in tools (no agent loops);
    ``--no-session-persistence`` skips an unused session record. ``--bare``
    is avoided: it forces ``ANTHROPIC_API_KEY`` and would break Max OAuth.

    Raises:
        subprocess.CalledProcessError: If the CLI exits non-zero.
        RuntimeError: If the CLI times out, returns empty output, or ends without a ``result`` event.
    """
    timeout_s = _get_cli_timeout()
    proc = subprocess.Popen(
        [
            'claude',
            '-p',
            '--output-format',
            'stream-json',
            '--include-partial-messages',
            '--verbose',
            '--model',
            config.CLAUDE_MODEL,
            '--tools',
            '',
            '--no-session-persistence',
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stderr_chunks, stderr_thread = _start_stderr_drain(proc.stderr)
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        _terminate_process(proc)

    timer = threading.Timer(timeout_s, _on_timeout)
    timer.daemon = True
    timer.start()

    start = time.monotonic()
    output_chars = 0
    last_tick = start
    result_text: str | None = None

    try:
        try:
            assert proc.stdin is not None
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass

        assert proc.stdout is not None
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
        timer.cancel()
        _terminate_process(proc)
        raise
    finally:
        timer.cancel()
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()

    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _terminate_process(proc)

    stderr = _read_drained_stderr(stderr_chunks, stderr_thread)
    if timed_out.is_set():
        raise RuntimeError(f'Claude CLI timed out after {int(timeout_s)}s.')
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, stderr=stderr)
    if result_text is None:
        raise RuntimeError('Claude CLI finished without a result event.')
    cleaned = result_text.strip()
    if not cleaned:
        raise RuntimeError('Claude CLI returned an empty response.')
    return cleaned


def _generate_with_claude(prompt: str) -> str:
    """Dispatch to the API SDK or CLI subprocess depending on ``CLAUDE_BACKEND``."""
    if config.CLAUDE_BACKEND == 'api':
        return _generate_with_claude_api(prompt)
    return _generate_with_claude_cli(prompt)


def resolve_agy_cli() -> str:
    """Resolve the Antigravity CLI executable path from config, defaults, or PATH."""
    if config.AGY_CLI:
        return config.AGY_CLI
    for path in DEFAULT_AGY_CLI_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    path = shutil.which('agy')
    if path:
        return path
    return 'agy'


_resolve_agy_cli = resolve_agy_cli


def _generate_with_gemini_api(prompt: str) -> str:
    """Generate text via the official Google GenAI SDK."""
    if not config.GEMINI_API_KEY:
        raise RuntimeError('Gemini API key is missing. Set GEMINI_API_KEY.')
    from google import genai

    client = genai.Client(api_key=config.GEMINI_API_KEY)
    response = client.models.generate_content(model=config.GEMINI_MODEL, contents=prompt)
    candidates = getattr(response, 'candidates', None) or []
    if candidates:
        finish_reason = getattr(candidates[0], 'finish_reason', None)
        if finish_reason is not None and 'MAX_TOKENS' in str(finish_reason).upper():
            raise RuntimeError(
                f'Gemini API hit max_output_tokens limit (finish_reason={finish_reason}).'
            )
    text = getattr(response, 'text', None)
    if not text or not text.strip():
        raise RuntimeError('Gemini API returned an empty response.')
    return text


def _generate_with_gemini_cli(prompt: str) -> str:
    """Generate text via headless Antigravity CLI (``agy``) with streaming logs.

    Uses ``--input-format stream-json --output-format stream-json`` so the full
    prompt is piped over stdin without argv length limits and each text delta
    is surfaced live.

    Raises:
        subprocess.CalledProcessError: If the CLI exits non-zero.
        RuntimeError: If the stream reports an error, times out, returns empty
            output, or ends without a ``result`` event.
    """
    timeout_s = _get_cli_timeout()
    proc = subprocess.Popen(
        [
            resolve_agy_cli(),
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
    stderr_chunks, stderr_thread = _start_stderr_drain(proc.stderr)
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        _terminate_process(proc)

    timer = threading.Timer(timeout_s, _on_timeout)
    timer.daemon = True
    timer.start()

    payload = json.dumps(
        {'event': 'user', 'message': {'role': 'user', 'content': prompt}},
        ensure_ascii=False,
    )

    start = time.monotonic()
    output_chars = 0
    first_token_logged = False
    last_tick = start
    result_text: str | None = None
    stream_error: str | None = None

    try:
        try:
            assert proc.stdin is not None
            proc.stdin.write(payload + '\n')
            proc.stdin.close()
        except BrokenPipeError:
            pass

        assert proc.stdout is not None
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
                result_payload = event.get('result', {})
                if result_payload.get('status') == 'ERROR' or result_payload.get('error'):
                    stream_error = result_payload.get('error') or 'unknown error'
                else:
                    result_text = result_payload.get('response', '')
                    print(
                        f'   [gemini] done in {time.monotonic() - start:.0f}s, {output_chars} chars'
                    )
    except BaseException:
        timer.cancel()
        _terminate_process(proc)
        raise
    finally:
        timer.cancel()
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()

    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _terminate_process(proc)

    stderr = _read_drained_stderr(stderr_chunks, stderr_thread)
    if timed_out.is_set():
        raise RuntimeError(f'Gemini CLI timed out after {int(timeout_s)}s.')
    if stream_error:
        raise RuntimeError(f'Gemini CLI error: {stream_error}')
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, stderr=stderr)
    if result_text is None:
        raise RuntimeError('Gemini CLI finished without a result event.')
    cleaned = result_text.strip()
    if not cleaned:
        raise RuntimeError('Gemini CLI returned an empty response.')
    return cleaned


def _generate_with_gemini(prompt: str) -> str:
    """Dispatch to the API SDK or Antigravity CLI depending on ``GEMINI_BACKEND``."""
    if config.GEMINI_BACKEND == 'api':
        return _generate_with_gemini_api(prompt)
    return _generate_with_gemini_cli(prompt)


def _generate_with_openai_api(prompt: str) -> str:
    """Generate text via the official OpenAI Chat Completions API."""
    if not config.OPENAI_API_KEY:
        raise RuntimeError('OpenAI API key is missing. Set OPENAI_API_KEY.')
    from openai import OpenAI

    client = OpenAI(api_key=config.OPENAI_API_KEY)
    response = client.chat.completions.create(
        model=config.OPENAI_MODEL,
        messages=[{'role': 'user', 'content': prompt}],
    )
    choices = getattr(response, 'choices', None) or []
    if choices and getattr(choices[0], 'finish_reason', None) == 'length':
        raise RuntimeError('OpenAI API hit max_output_tokens limit (finish_reason=length).')
    text = choices[0].message.content if choices else None
    if not text or not text.strip():
        raise RuntimeError('OpenAI API returned an empty response.')
    return text


def resolve_codex_cli() -> str:
    """Resolve the Codex CLI executable path from config, defaults, or PATH."""
    if config.CODEX_CLI:
        return config.CODEX_CLI
    for path in DEFAULT_CODEX_CLI_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    path = shutil.which('codex')
    if path:
        return path
    return 'codex'


_resolve_codex_cli = resolve_codex_cli


def _build_codex_env(codex_cli: str) -> dict[str, str]:
    """Build subprocess environment for Codex CLI without adding CWD to ``PATH``."""
    env = os.environ.copy()
    path_parts: list[str] = []
    cli_dir = os.path.dirname(codex_cli)
    if cli_dir:
        path_parts.append(cli_dir)
    path_parts.extend(CODEX_EXTRA_PATHS)
    existing = env.get('PATH')
    if existing:
        path_parts.append(existing)
    env['PATH'] = ':'.join(dict.fromkeys(path_parts))
    return env


def _generate_with_openai_codex(prompt: str) -> str:
    """Generate text via headless Codex CLI using the logged-in account."""
    timeout_s = _get_cli_timeout()
    with tempfile.TemporaryDirectory(prefix='arxiv-lens-codex-') as tmp_dir:
        output_path = os.path.join(tmp_dir, 'last-message.txt')
        codex_cli = resolve_codex_cli()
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
                timeout=timeout_s,
                check=True,
                env=_build_codex_env(codex_cli),
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f'Codex CLI timed out after {int(timeout_s)}s.') from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            raise RuntimeError(
                f'Codex CLI failed with exit code {exc.returncode}: {detail}'
            ) from exc
        with open(output_path, encoding='utf-8') as f:
            cleaned = f.read().strip()
        if not cleaned:
            raise RuntimeError('Codex CLI returned an empty response.')
        return cleaned


def _generate_with_openai(prompt: str) -> str:
    """Dispatch to the API SDK or Codex CLI depending on ``OPENAI_BACKEND``."""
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
    """Return deduplicated provider slugs starting with ``PREFERRED_PROVIDER``."""
    return [config.PREFERRED_PROVIDER] + [
        provider for provider in config.FALLBACK_ORDER if provider != config.PREFERRED_PROVIDER
    ]


def _run_with_provider_fallback(
    run_provider: Callable[[str, str, str, Callable[[str], str]], str],
    emit: Callable[[str], None],
) -> tuple[str, str]:
    """Execute ``run_provider`` across configured providers in fallback order."""
    providers = _resolve_provider_order()
    last_error: Exception | None = None
    for idx, provider in enumerate(providers):
        label, generate = _GENERATORS[provider]
        model_name = _get_provider_model(provider)
        try:
            return run_provider(provider, label, model_name, generate), provider
        except Exception as exc:
            last_error = exc
            next_provider = providers[idx + 1] if idx + 1 < len(providers) else None
            if _is_quota_error(exc) and next_provider:
                emit(
                    f'⚠️ {provider} quota/rate limit hit, falling back to {next_provider}. '
                    f'Details: {exc}'
                )
                continue
            emit(f'⚠️ {provider} failed: {exc}')

    raise RuntimeError(f'All providers failed. Last error: {last_error}')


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

    def _run_single(
        _provider: str,
        label: str,
        model_name: str,
        generate: Callable[[str], str],
    ) -> str:
        tag = f'{label} ({model_name})' if model_name else label
        _emit(f'Trying {tag}...')
        return generate(prompt)

    return _run_with_provider_fallback(_run_single, _emit)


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

    def _run_batched(
        provider: str,
        label: str,
        model_name: str,
        generate: Callable[[str], str],
    ) -> str:
        tag = f'{label} ({model_name})' if model_name else label
        _emit(f'   Trying {tag} in {len(batches)} batch(es)...')
        if len(batches) == 1:
            return _generate_slice(
                generate,
                papers,
                1,
                per_chunk_highlights,
                _emit,
            )

        chunk_outputs: list[tuple[int, int, str]] = []
        for batch_idx, (offset, count) in enumerate(batches, start=1):
            start_index = offset + 1
            end_index = offset + count
            _emit(
                f'   [{provider}/{model_name or label}] batch {batch_idx}/{len(batches)} '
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
        return merge_chunk_fragments(chunk_outputs, max_highlights=3)

    return _run_with_provider_fallback(_run_batched, _emit)
