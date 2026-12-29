"""Privacy-audited single-snapshot static site publisher for GitHub Pages."""

from collections.abc import Callable, Sequence
from contextlib import closing, suppress
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import warnings

from core import citations, config, corpus, fragments, site_builder
from core.fragments import extract_bare_arxiv_id
from core.io_utils import (
    ANY_REPORT_FILENAME_RE,
    ISO_DATE_RE,
    acquire_file_lock,
    atomic_write_text,
    build_lock_path,
    get_cache_namespace_prefix,
    get_report_filename_prefix,
    get_report_filename_re,
    resolve_db_path,
)
from core.pub_status import normalize_status_label

_ROOT_ALLOWED_FILES = frozenset(
    {
        'index.html',
        'latest.html',
        'starred.html',
        'favicon.svg',
        '.nojekyll',
        'search_index.json',
        'backfill_budget.json',
        *site_builder.SHARED_STATIC_ASSETS,
    }
)
_FRAGMENT_DATE_FILE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}\.html$')
_ROLLUP_FILE_RE = re.compile(r'^(week-\d{4}-W\d{2}|month-\d{4}-\d{2}|year-\d{4})\.html$')
_OBSIDIAN_SAVED_ASSIGN_RE = re.compile(r'window\.__OBSIDIAN_SAVED_IDS__\s*=')
_STARRED_META_ASSIGN_RE = re.compile(r'window\.__ARXIV_STARRED_META__\s*=')
_URL_CREDENTIALS_RE = re.compile(r'((?:https?|ssh)://)[^@\s/]+@', re.IGNORECASE)
_PROTECTED_BRANCHES = frozenset({'main', 'master'})
_SECRET_CONFIG_KEYS = (
    ('gemini_api_key', 'GEMINI_API_KEY'),
    ('claude_api_key', 'CLAUDE_API_KEY'),
    ('openai_api_key', 'OPENAI_API_KEY'),
    *((env_var.lower(), env_var) for env_var in citations.SCIX_TOKEN_ENV_VARS),
    ('ui_token', 'UI_TOKEN'),
    ('obsidian_vault_path', 'OBSIDIAN_VAULT_PATH'),
    ('github_token', 'GITHUB_TOKEN'),
)
_GIT_FLAGS_WITH_VALUE = frozenset({'-c', '-C', '--git-dir', '--work-tree', '--namespace'})
_MIN_SECRET_LITERAL_LEN = 6
_GIT_TIMEOUT_SECONDS = 180
_DEFAULT_AUTHOR_NAME = 'arXiv Lens Publisher'
_DEFAULT_AUTHOR_EMAIL = 'publisher@arxiv-lens.invalid'

_PUBLISH_LOCK = threading.Lock()
_SCHED_LOCK = threading.Lock()
_sched_thread: threading.Thread | None = None
_sched_rerun = False
_sched_next_fn: Callable[[], dict] | None = None
_sched_next_log: Callable[[str], None] | None = None


def _is_allowed_rel_path(rel_posix: str) -> bool:
    """Return True if ``rel_posix`` matches the strict static bundle allowlist."""
    if '/' not in rel_posix:
        return rel_posix in _ROOT_ALLOWED_FILES or bool(ANY_REPORT_FILENAME_RE.fullmatch(rel_posix))
    parts = rel_posix.split('/')
    if len(parts) == 2 and parts[0] == 'rollups':
        return bool(_ROLLUP_FILE_RE.match(parts[1]))
    return False


def _collect_forbidden_literals(
    extra_forbidden_literals: Sequence[str] = (),
) -> list[tuple[str, str]]:
    """Build ``(label, literal)`` pairs that must never appear in exported text."""
    pairs: list[tuple[str, str]] = [
        ('paper_state_json', 'paper_state.json'),
        ('obsidian_vault_env', 'OBSIDIAN_VAULT_PATH'),
    ]
    seen_literals: set[str] = {lit for _, lit in pairs}

    def _add(label: str, raw: str, min_len: int = _MIN_SECRET_LITERAL_LEN) -> None:
        literal = str(raw or '').strip()
        if len(literal) >= min_len and literal not in seen_literals:
            seen_literals.add(literal)
            pairs.append((label, literal))

    _add('home_path', os.path.expanduser('~'))

    for label, attr in _SECRET_CONFIG_KEYS:
        _add(label, getattr(config, attr, ''))
        _add(label, os.getenv(attr, ''))
    _add('scix_api_token', citations.get_scix_token())

    for idx, extra in enumerate(extra_forbidden_literals, 1):
        _add(f'forbidden_literal_{idx}', extra, min_len=1)

    return pairs


def validate_static_bundle(
    out_dir: str,
    *,
    extra_forbidden_literals: Sequence[str] = (),
) -> dict:
    """Audit an exported static site directory before publishing (fail-closed).

    Enforces a strict relative-path allowlist, rejects symlinks and unexpected
    directories, and scans exported files for local paths, secrets, and
    owner-only state injections. Violation messages report only relative paths
    and rule labels -- never raw secret values.

    Args:
        out_dir: Directory containing the exported static site bundle.
        extra_forbidden_literals: Optional extra strings to forbid in exports.

    Returns:
        Summary dictionary with ``files_checked`` and ``total_bytes``.

    Raises:
        ValueError: If ``out_dir`` is missing or any privacy/allowlist violation
            is detected.
    """
    if not out_dir or not os.path.isdir(out_dir):
        raise ValueError(f'static bundle directory does not exist: {out_dir!r}')
    normalized_root = out_dir.rstrip(os.sep) or out_dir
    if os.path.islink(normalized_root):
        raise ValueError(f'static bundle root must not be a symlink: {out_dir!r}')

    violations: list[str] = []
    files_to_scan: list[tuple[str, str]] = []

    for dirpath, dirnames, filenames in os.walk(out_dir, followlinks=False):
        rel_dir = os.path.relpath(dirpath, out_dir)
        rel_dir_posix = '' if rel_dir == '.' else rel_dir.replace(os.sep, '/')

        safe_dirnames: list[str] = []
        for dname in sorted(dirnames):
            full_d = os.path.join(dirpath, dname)
            rel_d = f'{rel_dir_posix}/{dname}' if rel_dir_posix else dname
            if os.path.islink(full_d):
                violations.append(f'symlink directory forbidden: {rel_d}')
                continue
            if rel_d != 'rollups':
                violations.append(f'disallowed directory in bundle: {rel_d}')
                continue
            safe_dirnames.append(dname)
        dirnames[:] = safe_dirnames

        for fname in sorted(filenames):
            full_f = os.path.join(dirpath, fname)
            rel_f = f'{rel_dir_posix}/{fname}' if rel_dir_posix else fname
            if os.path.islink(full_f):
                violations.append(f'symlink file forbidden: {rel_f}')
                continue
            if not _is_allowed_rel_path(rel_f):
                violations.append(f'disallowed file in bundle: {rel_f}')
                continue
            files_to_scan.append((rel_f, full_f))

    forbidden_literals = _collect_forbidden_literals(extra_forbidden_literals)
    total_bytes = 0

    for rel_f, full_f in files_to_scan:
        total_bytes += os.path.getsize(full_f)
        with open(full_f, encoding='utf-8', errors='replace') as fh:
            text = fh.read()
        for label, literal in forbidden_literals:
            if literal in text:
                violations.append(f'sensitive match ({label}) in {rel_f}')
        if _OBSIDIAN_SAVED_ASSIGN_RE.search(text):
            violations.append(f'sensitive match (obsidian_saved_ids) in {rel_f}')
        if _STARRED_META_ASSIGN_RE.search(text):
            violations.append(f'sensitive match (starred_meta) in {rel_f}')

    if violations:
        preview = '; '.join(violations[:10])
        suffix = f' (+{len(violations) - 10} more)' if len(violations) > 10 else ''
        raise ValueError(f'static bundle privacy check failed: {preview}{suffix}')

    return {'files_checked': len(files_to_scan), 'total_bytes': total_bytes}


def _validate_target_branch(branch: str) -> str:
    """Validate and normalize the publish target branch name."""
    cleaned = str(branch or '').strip()
    if not cleaned:
        raise ValueError('publish branch must not be empty')
    if cleaned in _PROTECTED_BRANCHES:
        raise ValueError(f'refusing to force-push to protected branch: {cleaned!r}')
    if (
        cleaned.startswith('-')
        or '..' in cleaned
        or any(ch.isspace() for ch in cleaned)
        or cleaned.startswith('/')
        or cleaned.endswith('/')
    ):
        raise ValueError(f'invalid publish branch name: {cleaned!r}')
    return cleaned


def _extract_git_subcommand(args: Sequence[str]) -> str:
    """Return the git subcommand name after skipping leading global options."""
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token in _GIT_FLAGS_WITH_VALUE:
            idx += 2
            continue
        if token.startswith('-'):
            idx += 1
            continue
        return token
    return 'command'


def _redact_git_detail(text: str) -> str:
    """Scrub embedded HTTP(S) credentials from git diagnostic output."""
    return _URL_CREDENTIALS_RE.sub(r'\1***@', text)


def _run_git(
    args: Sequence[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Execute a git subprocess non-interactively and return stripped stdout."""
    run_env = os.environ.copy()
    run_env['GIT_TERMINAL_PROMPT'] = '0'
    if env:
        run_env.update(env)
    subcmd = _extract_git_subcommand(args)
    try:
        proc = subprocess.run(
            ['git', *args],
            cwd=cwd,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raw_out = exc.stderr or exc.stdout or ''
        if isinstance(raw_out, bytes):
            raw_out = raw_out.decode('utf-8', errors='replace')
        detail = _redact_git_detail(str(raw_out).strip())
        suffix = f': {detail}' if detail else ''
        raise RuntimeError(
            f'git {subcmd} timed out after {_GIT_TIMEOUT_SECONDS}s{suffix}'
        ) from None
    if proc.returncode != 0:
        detail = _redact_git_detail((proc.stderr or proc.stdout or '').strip())
        raise RuntimeError(f'git {subcmd} failed ({proc.returncode}): {detail}')
    return proc.stdout.strip()


def resolve_remote_url(remote: str = 'origin', *, repo_dir: str | None = None) -> str:
    """Resolve the push URL of ``remote`` from the git repository at ``repo_dir``.

    Args:
        remote: Git remote name (for example ``'origin'``).
        repo_dir: Optional repository root path; defaults to current directory.

    Returns:
        The resolved remote URL string.

    Raises:
        ValueError: If ``remote`` is empty or starts with ``'-'``.
        RuntimeError: If git cannot resolve the remote URL.
    """
    cleaned = str(remote or '').strip()
    if not cleaned or cleaned.startswith('-'):
        raise ValueError(f'invalid publish remote: {remote!r}')
    url = _run_git(['remote', 'get-url', '--', cleaned], cwd=repo_dir)
    if not url:
        raise RuntimeError(f'git remote {cleaned!r} has an empty URL')
    return url


def _resolve_commit_author(*, repo_dir: str | None = None) -> tuple[str, str]:
    """Return ``(name, email)`` from git config or an RFC 2606 fallback."""
    name = ''
    email = ''
    try:
        name = _run_git(['config', '--get', 'user.name'], cwd=repo_dir)
    except RuntimeError:
        name = ''
    try:
        email = _run_git(['config', '--get', 'user.email'], cwd=repo_dir)
    except RuntimeError:
        email = ''
    return (name or _DEFAULT_AUTHOR_NAME, email or _DEFAULT_AUTHOR_EMAIL)


def _get_remote_branch_sha(remote_url: str, branch: str) -> str:
    """Return the current 40-char commit SHA of ``branch`` on ``remote_url``, or ``''``."""
    out = _run_git(['ls-remote', '--heads', '--', remote_url, f'refs/heads/{branch}'])
    line = out.splitlines()[0].strip() if out.strip() else ''
    return line.split()[0] if line else ''


def build_publish_pending_path(reports_dir: str | None = None) -> str:
    """Return the namespaced pending-publish marker path under ``<reports_dir>/.cache``."""
    target_dir = config.REPORTS_DIR if reports_dir is None else reports_dir
    ns = get_cache_namespace_prefix()
    return os.path.join(target_dir, '.cache', f'publish_pending_{ns}state.json')


def list_publish_pending_dates(reports_dir: str | None = None) -> list[str]:
    """Return sorted ISO report dates queued for publication."""
    path = build_publish_pending_path(reports_dir)
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get('dates'), list):
        return []
    return [
        str(item).strip()
        for item in data['dates']
        if isinstance(item, str) and ISO_DATE_RE.fullmatch(item.strip())
    ]


def has_publish_pending(reports_dir: str | None = None) -> bool:
    """Return True if at least one newly generated report has not been published yet."""
    return bool(list_publish_pending_dates(reports_dir))


def mark_publish_pending(date_iso: str, reports_dir: str | None = None) -> None:
    """Record ``date_iso`` as pending publication until a push succeeds."""
    clean_date = str(date_iso or '').strip()
    if not ISO_DATE_RE.fullmatch(clean_date):
        return
    dates = list_publish_pending_dates(reports_dir)
    if clean_date not in dates:
        dates.append(clean_date)
    atomic_write_text(
        build_publish_pending_path(reports_dir),
        json.dumps({'dates': dates}, indent=2),
        encoding='utf-8',
    )


def clear_publish_pending(
    reports_dir: str | None = None,
    *,
    dates: Sequence[str] | None = None,
) -> None:
    """Clear published dates (or all dates when ``dates is None``) from pending state."""
    path = build_publish_pending_path(reports_dir)
    if dates is None:
        with suppress(FileNotFoundError):
            os.unlink(path)
        return
    cleared_set = {str(d).strip() for d in dates if d}
    remaining = [d for d in list_publish_pending_dates(reports_dir) if d not in cleared_set]
    if not remaining:
        with suppress(FileNotFoundError):
            os.unlink(path)
        return
    atomic_write_text(path, json.dumps({'dates': remaining}, indent=2), encoding='utf-8')


def _build_restore_baseline_path(reports_dir: str | None = None) -> str:
    target_dir = config.REPORTS_DIR if reports_dir is None else reports_dir
    ns = get_cache_namespace_prefix()
    return os.path.join(target_dir, '.cache', f'restore_baseline_{ns}state.json')


def _read_restore_baseline(target_reports: str, branch: str) -> dict | None:
    path = _build_restore_baseline_path(target_reports)
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict) or data.get('branch') != branch:
        return None
    return data


def _write_restore_baseline(
    target_reports: str,
    *,
    branch: str,
    remote_sha: str,
    pid_count: int,
    pids: Sequence[str] | None = None,
    budgets_by_category: dict[str, dict],
) -> None:
    clean_pids = sorted(
        {
            extract_bare_arxiv_id(str(raw_pid)) or str(raw_pid).strip()
            for raw_pid in (pids or ())
            if str(raw_pid).strip()
        }
    )
    payload = {
        'branch': branch,
        'remote_sha': str(remote_sha or ''),
        'pid_count': max(len(clean_pids), max(0, int(pid_count))),
        'pids': clean_pids,
        'budgets_by_category': budgets_by_category,
    }
    atomic_write_text(
        _build_restore_baseline_path(target_reports),
        json.dumps(payload, indent=2),
        encoding='utf-8',
    )


def _sanitize_budget_entry(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    day = str(raw.get('day') or '').strip()
    if not ISO_DATE_RE.fullmatch(day):
        return None
    raw_dates = raw.get('backfilled')
    if not isinstance(raw_dates, list):
        return None
    clean_dates = [
        str(item).strip()
        for item in raw_dates
        if isinstance(item, str) and ISO_DATE_RE.fullmatch(item.strip())
    ]
    return {'day': day, 'backfilled': list(dict.fromkeys(clean_dates))}


def _parse_remote_budgets(raw: object) -> dict[str, dict]:
    """Parse sanitized per-category budgets from ``backfill_budget.json``."""
    if not isinstance(raw, dict):
        return {}
    by_cat_raw = raw.get('by_category')
    if isinstance(by_cat_raw, dict):
        out: dict[str, dict] = {}
        for cat_ns, entry in by_cat_raw.items():
            if not isinstance(cat_ns, str):
                continue
            clean = _sanitize_budget_entry(entry)
            if clean is not None:
                out[cat_ns] = clean
        return out
    # backward compatibility with legacy single-category backfill_budget.json
    clean = _sanitize_budget_entry(raw)
    if clean is not None and isinstance(raw.get('category_ns'), str):
        return {str(raw['category_ns']): clean}
    return {}


def _merge_budget_entries(base_entry: dict | None, local_entry: dict | None) -> dict | None:
    if local_entry is None:
        return base_entry
    if base_entry is None:
        return local_entry
    if local_entry['day'] > base_entry['day']:
        return local_entry
    if local_entry['day'] < base_entry['day']:
        return base_entry
    merged_dates = list(dict.fromkeys([*base_entry['backfilled'], *local_entry['backfilled']]))
    return {'day': local_entry['day'], 'backfilled': merged_dates}


def _export_backfill_budget(
    target_reports: str,
    stage_dir: str,
    *,
    baseline_budgets: dict[str, dict] | None = None,
) -> dict[str, dict]:
    """Merge and export sanitized per-category daily backfill budgets into ``stage_dir``."""
    merged: dict[str, dict] = {}
    if isinstance(baseline_budgets, dict):
        for cat_ns, entry in baseline_budgets.items():
            clean = _sanitize_budget_entry(entry)
            if isinstance(cat_ns, str) and clean is not None:
                merged[cat_ns] = clean

    ns = get_cache_namespace_prefix()
    budget_path = os.path.join(target_reports, '.cache', f'backfill_budget_{ns}state.json')
    if os.path.isfile(budget_path) and not os.path.islink(budget_path):
        try:
            with open(budget_path, encoding='utf-8') as f:
                local_entry = _sanitize_budget_entry(json.load(f))
        except (OSError, json.JSONDecodeError):
            local_entry = None
        if local_entry is not None:
            combined = _merge_budget_entries(merged.get(ns), local_entry)
            if combined is not None:
                merged[ns] = combined

    if not merged:
        return {}

    payload = {'by_category': merged}
    atomic_write_text(
        os.path.join(stage_dir, 'backfill_budget.json'),
        json.dumps(payload, indent=2),
        encoding='utf-8',
    )
    return merged


def _restore_backfill_budget(clone_dir: str, target_reports: str) -> dict[str, dict]:
    """Restore and merge matching-category daily backfill budget with local unpushed records."""
    src_path = os.path.join(clone_dir, 'backfill_budget.json')
    if not os.path.isfile(src_path) or os.path.islink(src_path):
        return {}
    try:
        with open(src_path, encoding='utf-8') as f:
            all_budgets = _parse_remote_budgets(json.load(f))
    except (OSError, json.JSONDecodeError):
        return {}

    ns = get_cache_namespace_prefix()
    remote_entry = all_budgets.get(ns)
    dest_path = os.path.join(target_reports, '.cache', f'backfill_budget_{ns}state.json')
    local_entry: dict | None = None
    if os.path.isfile(dest_path) and not os.path.islink(dest_path):
        try:
            with open(dest_path, encoding='utf-8') as f:
                local_entry = _sanitize_budget_entry(json.load(f))
        except (OSError, json.JSONDecodeError):
            local_entry = None

    merged_entry = _merge_budget_entries(remote_entry, local_entry)
    if merged_entry is not None:
        all_budgets[ns] = merged_entry
        atomic_write_text(
            dest_path,
            json.dumps(merged_entry, indent=2),
            encoding='utf-8',
        )
    return all_budgets


def _read_search_index_entries(index_path: str, *, required: bool = False) -> list[dict]:
    """Read and validate ``search_index.json`` entries, failing closed when ``required``."""
    if not os.path.isfile(index_path) or os.path.islink(index_path):
        if required:
            raise RuntimeError(f'remote search_index.json is missing or invalid: {index_path}')
        return []
    try:
        with open(index_path, encoding='utf-8') as f:
            entries = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        if required:
            raise RuntimeError(f'remote search_index.json is corrupt: {exc}') from exc
        return []
    if not isinstance(entries, list) or (required and not entries):
        if required:
            raise RuntimeError('remote search_index.json is empty or not a JSON list')
        return []
    valid_entries = [entry for entry in entries if isinstance(entry, dict)]
    if required and not valid_entries:
        raise RuntimeError('remote search_index.json contains no valid paper entries')
    return valid_entries


def _extract_index_pids(entries: list[dict]) -> list[str]:
    pids: set[str] = set()
    for entry in entries:
        raw_pid = str(entry.get('pid') or '').strip()
        pid = extract_bare_arxiv_id(raw_pid) or raw_pid
        if pid:
            pids.add(pid)
    return sorted(pids)


def _reconcile_remote_baseline(
    remote_url: str,
    target_branch: str,
    target_reports: str,
) -> dict:
    """Inspect an existing remote ``gh-pages`` branch once to build a trusted publish baseline."""
    name_re = get_report_filename_re()
    with tempfile.TemporaryDirectory(prefix='arxiv-lens-reconcile-') as tmp_root:
        clone_dir = os.path.join(tmp_root, 'pages')
        _run_git(
            [
                'clone',
                '--depth',
                '1',
                '--single-branch',
                '--branch',
                target_branch,
                '--',
                remote_url,
                clone_dir,
            ]
        )
        remote_sha = _run_git(['-C', clone_dir, 'rev-parse', 'HEAD'])
        has_matching_reports = any(
            name_re.fullmatch(fname) and os.path.isfile(os.path.join(clone_dir, fname))
            for fname in os.listdir(clone_dir)
        )
        remote_pids: list[str] = []
        if has_matching_reports:
            entries = _read_search_index_entries(
                os.path.join(clone_dir, 'search_index.json'),
                required=True,
            )
            remote_pids = _extract_index_pids(entries)
        budgets_by_category = _restore_backfill_budget(clone_dir, target_reports)
    return {
        'branch': target_branch,
        'remote_sha': remote_sha,
        'pid_count': len(remote_pids),
        'pids': remote_pids,
        'budgets_by_category': budgets_by_category,
    }


def push_static_snapshot(
    stage_dir: str,
    *,
    remote_url: str,
    branch: str = 'gh-pages',
    commit_message: str | None = None,
    author_name: str = _DEFAULT_AUTHOR_NAME,
    author_email: str = _DEFAULT_AUTHOR_EMAIL,
    expected_remote_sha: str | None = None,
) -> str:
    """Create a single fresh orphan commit of ``stage_dir`` and push it.

    Uses an isolated temporary ``--git-dir`` so neither ``stage_dir`` nor the
    caller's checked-out repository or working tree is modified. When
    ``expected_remote_sha`` is supplied (including ``''`` for a brand-new
    branch), uses ``--force-with-lease`` so concurrent pushes from another
    publisher are rejected instead of silently overwritten.

    Args:
        stage_dir: Directory containing the audited static site files.
        remote_url: Target git remote URL to push to.
        branch: Target branch name (cannot be ``main`` or ``master``).
        commit_message: Optional commit message; defaults to a UTC timestamped
            snapshot note.
        author_name: Git author and committer name for the snapshot commit.
        author_email: Git author and committer email for the snapshot commit.
        expected_remote_sha: Optional pre-build remote branch SHA to enforce via
            ``--force-with-lease``.

    Returns:
        The full 40-character SHA of the pushed orphan commit.

    Raises:
        ValueError: If ``branch``, ``stage_dir``, or ``remote_url`` is invalid.
        RuntimeError: If any git operation fails.
    """
    target_branch = _validate_target_branch(branch)
    if not stage_dir or not os.path.isdir(stage_dir):
        raise ValueError(f'stage_dir does not exist: {stage_dir!r}')
    cleaned_url = str(remote_url or '').strip()
    if not cleaned_url or cleaned_url.startswith('-'):
        raise ValueError(f'invalid remote_url: {remote_url!r}')

    msg = commit_message or (
        f'Publish arXiv Lens static site ({datetime.datetime.now(datetime.UTC):%Y-%m-%d %H:%M UTC})'
    )
    git_env = {
        'GIT_AUTHOR_NAME': author_name,
        'GIT_AUTHOR_EMAIL': author_email,
        'GIT_COMMITTER_NAME': author_name,
        'GIT_COMMITTER_EMAIL': author_email,
    }

    with tempfile.TemporaryDirectory(prefix='arxiv-lens-git-') as git_dir:
        _run_git(['--git-dir', git_dir, 'init', '-q'], env=git_env)
        _run_git(['--git-dir', git_dir, '--work-tree', stage_dir, 'add', '-A'], env=git_env)
        _run_git(
            [
                '-c',
                'commit.gpgsign=false',
                '--git-dir',
                git_dir,
                '--work-tree',
                stage_dir,
                'commit',
                '-q',
                '-m',
                msg,
            ],
            env=git_env,
        )
        sha = _run_git(['--git-dir', git_dir, 'rev-parse', 'HEAD'], env=git_env)
        push_flag = (
            f'--force-with-lease=refs/heads/{target_branch}:{expected_remote_sha}'
            if expected_remote_sha is not None
            else '--force'
        )
        _run_git(
            [
                '--git-dir',
                git_dir,
                'push',
                push_flag,
                '--',
                cleaned_url,
                f'HEAD:refs/heads/{target_branch}',
            ],
            env=git_env,
        )

    return sha


def _has_exportable_reports(reports_dir: str) -> bool:
    """Return True if ``reports_dir`` contains at least one report or dated fragment."""
    if not reports_dir or not os.path.isdir(reports_dir):
        return False
    prefix = get_report_filename_prefix()
    name_re = get_report_filename_re()
    pattern = os.path.join(reports_dir, f'{prefix}*.html')
    for path in glob.glob(pattern):
        if name_re.fullmatch(os.path.basename(path)):
            return True
    frag_dir = fragments.get_fragments_dir(reports_dir)
    if os.path.isdir(frag_dir):
        for path in glob.glob(os.path.join(frag_dir, '*.html')):
            if _FRAGMENT_DATE_FILE_RE.match(os.path.basename(path)):
                return True
    return False


def publish_static_site(
    *,
    reports_dir: str | None = None,
    db_path: str | None = None,
    site_title: str | None = None,
    repo_url: str | None = None,
    remote: str | None = None,
    branch: str | None = None,
    refresh_citations: bool | None = None,
    dry_run: bool = False,
    repo_dir: str | None = None,
    allow_corpus_shrink: bool = False,
) -> dict:
    """Build, privacy-audit, and optionally publish the static site snapshot.

    Runs serially under in-process and cross-process locks, builds into an
    isolated temporary staging directory so stale files never leak into the
    published bundle, refuses to publish an empty or unexpectedly shrunk
    corpus, and binds ``--force-with-lease`` to the restored baseline commit
    SHA when publishing after ``restore_reports_from_branch``.

    Args:
        reports_dir: Source directory containing reports and fragments.
        db_path: Optional SQLite corpus path override.
        site_title: Optional site header title override.
        repo_url: Optional GitHub repository URL override (``""`` omits link).
        remote: Git remote name; defaults to ``config.PUBLISH_REMOTE``.
        branch: Target branch name; defaults to ``config.PUBLISH_BRANCH``.
        refresh_citations: Whether to refresh recent 30d citations before export.
            Defaults to ``config.PUBLISH_REFRESH_CITATIONS``.
        dry_run: When True, run build and privacy audit without pushing.
        repo_dir: Optional git repository path used to resolve ``remote``.
        allow_corpus_shrink: Permit publishing fewer indexed papers than the
            restored baseline count (default ``False``).

    Returns:
        Summary dictionary combining ``build_static_site`` counts with
        ``privacy``, ``remote``, ``branch``, ``commit``, and ``dry_run``.

    Raises:
        ValueError: If target branch is protected, exported site has zero days,
            corpus unexpectedly shrank below the restored baseline, or the
            privacy audit fails.
        RuntimeError: If git remote resolution or push fails (including lease
            rejection when the remote branch moved since restore).
    """
    target_reports = config.REPORTS_DIR if reports_dir is None else reports_dir
    target_remote = (config.PUBLISH_REMOTE if remote is None else remote).strip()
    target_branch = _validate_target_branch(config.PUBLISH_BRANCH if branch is None else branch)
    do_refresh = (
        config.PUBLISH_REFRESH_CITATIONS if refresh_citations is None else bool(refresh_citations)
    )
    if not _has_exportable_reports(target_reports):
        raise ValueError(
            f'refusing to publish empty static site (0 report days in {target_reports!r})'
        )
    resolved_db = resolve_db_path(target_reports, db_path)

    publish_lock = build_lock_path('publish', target_reports)
    with _PUBLISH_LOCK, acquire_file_lock(publish_lock, blocking=True):
        # unified pre-publish SQLite sync gate (strictly read-only on dry_run)
        unsynced_dates = corpus.verify_all_reports_synced(
            target_reports, resolved_db, repair=not dry_run
        )
        if unsynced_dates:
            raise RuntimeError(
                'refusing to publish static site: SQLite sync incomplete for '
                + ', '.join(unsynced_dates)
            )

        pending_before = set(list_publish_pending_dates(target_reports))
        baseline = _read_restore_baseline(target_reports, target_branch)
        remote_url = ''
        expected_remote_sha: str | None = None
        if not dry_run:
            remote_url = resolve_remote_url(target_remote, repo_dir=repo_dir)
            if baseline is not None:
                expected_remote_sha = str(baseline.get('remote_sha') or '')
            else:
                live_sha = _get_remote_branch_sha(remote_url, target_branch)
                if live_sha:
                    # reconcile once against existing remote branch to establish SHA, PID set, and budgets
                    baseline = _reconcile_remote_baseline(remote_url, target_branch, target_reports)
                    expected_remote_sha = str(baseline.get('remote_sha') or '')
                else:
                    expected_remote_sha = ''

        if do_refresh:
            try:
                citations.refresh_citations(days=30, max_requests=20, db_path=resolved_db)
            except citations.CitationError as exc:
                warnings.warn(
                    f'Citation refresh skipped during publish: {exc}',
                    UserWarning,
                    stacklevel=2,
                )

        with tempfile.TemporaryDirectory(prefix='arxiv-lens-publish-') as tmp_root:
            stage_dir = os.path.join(tmp_root, 'site')
            summary = site_builder.build_static_site(
                out_dir=stage_dir,
                reports_dir=target_reports,
                db_path=resolved_db,
                site_title=site_title,
                repo_url=repo_url,
            )
            if summary.get('days', 0) <= 0:
                raise ValueError(
                    f'refusing to publish empty static site (0 report days in {target_reports!r})'
                )

            exported_entries = _read_search_index_entries(
                os.path.join(stage_dir, 'search_index.json'),
                required=True,
            )
            exported_pids = set(_extract_index_pids(exported_entries))
            indexed_papers = len(exported_pids)

            baseline_pids = (
                {str(pid) for pid in (baseline.get('pids') or ()) if pid} if baseline else set()
            )
            baseline_pid_count = int(baseline.get('pid_count') or 0) if baseline else 0
            if not allow_corpus_shrink:
                if baseline_pids:
                    missing_pids = sorted(baseline_pids - exported_pids)
                    if missing_pids:
                        preview = ', '.join(missing_pids[:5])
                        raise ValueError(
                            f'refusing to publish shrunk corpus: {len(missing_pids)} historical '
                            f'paper(s) missing from export (e.g. {preview}) '
                            '(pass allow_corpus_shrink=True only for intentional deletions)'
                        )
                elif baseline_pid_count > 0 and indexed_papers < baseline_pid_count:
                    raise ValueError(
                        f'refusing to publish shrunk corpus: export has {indexed_papers} papers '
                        f'vs restored baseline {baseline_pid_count} '
                        '(pass allow_corpus_shrink=True only for intentional deletions)'
                    )

            merged_budgets = _export_backfill_budget(
                target_reports,
                stage_dir,
                baseline_budgets=baseline.get('budgets_by_category') if baseline else None,
            )
            audit = validate_static_bundle(stage_dir)
            exported_frag_hashes: dict[str, str] = {}
            name_re = get_report_filename_re()
            for fname in os.listdir(stage_dir):
                m = name_re.fullmatch(fname)
                if m:
                    exported_frag_hashes[m.group(1)] = _read_report_html_fragment_sha256(
                        os.path.join(stage_dir, fname)
                    )
            exported_dates = set(exported_frag_hashes)
            commit_sha: str | None = None
            if not dry_run:
                author_name, author_email = _resolve_commit_author(repo_dir=repo_dir)
                commit_sha = push_static_snapshot(
                    stage_dir,
                    remote_url=remote_url,
                    branch=target_branch,
                    author_name=author_name,
                    author_email=author_email,
                    expected_remote_sha=expected_remote_sha,
                )
                # persist updated baseline FIRST so cleanup errors never leave a stale local SHA
                _write_restore_baseline(
                    target_reports,
                    branch=target_branch,
                    remote_sha=commit_sha,
                    pid_count=indexed_papers,
                    pids=sorted(exported_pids),
                    budgets_by_category=merged_budgets,
                )
                # clear only pending dates that were snapshotted before build and exported
                published_pending = sorted(pending_before & exported_dates)
                if published_pending:
                    clear_publish_pending(target_reports, dates=published_pending)
                from core.render import clear_staged_unsynced_report

                for exported_date, exported_sha in exported_frag_hashes.items():
                    clear_staged_unsynced_report(
                        exported_date,
                        target_reports,
                        expected_sha256=exported_sha,
                    )

    return {
        **summary,
        'privacy': audit,
        'remote': target_remote,
        'branch': target_branch,
        'commit': commit_sha,
        'dry_run': bool(dry_run),
    }


def _restore_raw_papers_from_search_index(
    index_path: str,
    db_path: str,
    *,
    required: bool = True,
) -> tuple[int, list[str]]:
    """Restore raw-only corpus papers and missing abstracts from ``search_index.json``.

    Fails closed when ``required=True`` and ``search_index.json`` is missing,
    corrupt, or empty so a broken remote snapshot never silently shrinks the
    restored baseline.

    Returns:
        Tuple ``(raw_restored_count, all_remote_pids)``.
    """
    entries = _read_search_index_entries(index_path, required=required)
    remote_pids = _extract_index_pids(entries)
    if not entries:
        return (0, remote_pids)

    restored_raw = 0
    now_ts = datetime.datetime.now(datetime.UTC).timestamp()
    with closing(corpus.connect(db_path)) as conn:
        existing_rows = {
            row['pid']: str(row['summary'] or '')
            for row in conn.execute('SELECT pid, summary FROM papers').fetchall()
        }
        for entry in entries:
            raw_pid = str(entry.get('pid') or '').strip()
            pid = extract_bare_arxiv_id(raw_pid) or raw_pid
            if not pid:
                continue
            summary = str(entry.get('sum') or '').strip()
            if pid in existing_rows:
                if summary and not existing_rows[pid].strip():
                    conn.execute(
                        'UPDATE papers SET summary = ? WHERE pid = ? AND summary = ""',
                        (summary, pid),
                    )
                continue

            disp_id = str(entry.get('arxiv_id') or pid).strip()
            ver_match = re.search(r'v(\d+)$', disp_id, re.IGNORECASE)
            version = int(ver_match.group(1)) if ver_match else 1
            title = str(entry.get('title') or '').strip()
            authors = str(entry.get('authors') or '').strip()
            raw_status = str(entry.get('status') or 'submitted').strip().lower()
            pub_status = (
                raw_status if raw_status in ('submitted', 'accepted', 'published') else 'submitted'
            )
            status_label = normalize_status_label(str(entry.get('status_label') or ''))
            url = str(entry.get('url') or '').strip() or f'https://arxiv.org/abs/{disp_id}'
            pdf_url = f'https://arxiv.org/pdf/{disp_id}'
            raw_date = str(entry.get('date') or '').strip()
            report_date = raw_date if ISO_DATE_RE.fullmatch(raw_date) else ''
            slugs = entry.get('topics') if isinstance(entry.get('topics'), list) else []
            objs = entry.get('objects') if isinstance(entry.get('objects'), list) else []

            conn.execute(
                """
                INSERT OR IGNORE INTO papers (
                    pid, arxiv_id, version, title, authors, summary,
                    topic_slugs_json, objects_json, pub_status, status_label,
                    url, pdf_url, report_date, number, has_report, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                """,
                (
                    pid,
                    disp_id,
                    version,
                    title,
                    authors,
                    summary,
                    json.dumps([str(s) for s in slugs if s], ensure_ascii=False),
                    json.dumps([str(o) for o in objs if o], ensure_ascii=False),
                    pub_status,
                    status_label,
                    url,
                    pdf_url,
                    report_date,
                    now_ts,
                ),
            )
            restored_raw += 1
        conn.commit()
    return (restored_raw, remote_pids)


def _restore_citations_from_search_index(index_path: str, db_path: str) -> int:
    """Backfill SQLite ``citations`` from a published ``search_index.json`` for restored pids."""
    if not os.path.isfile(index_path) or os.path.islink(index_path):
        return 0
    try:
        with open(index_path, encoding='utf-8') as f:
            entries = json.load(f)
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(entries, list):
        return 0

    with closing(corpus.connect(db_path)) as conn:
        known_pids = {row['pid'] for row in conn.execute('SELECT pid FROM papers').fetchall()}
    if not known_pids:
        return 0

    by_source: dict[str, dict[str, dict]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid = str(entry.get('pid', '')).strip()
        if not pid or pid not in known_pids:
            continue
        try:
            count = int(entry.get('citation_count') or 0)
        except (TypeError, ValueError):
            count = 0
        bibcode = str(entry.get('bibcode', '')).strip()
        if count <= 0 and not bibcode:
            continue
        raw_source = str(entry.get('cite_source', '')).strip().lower()
        source = (
            raw_source if raw_source in ('scix', 'inspire') else ('scix' if bibcode else 'inspire')
        )
        try:
            saved_ts = float(entry.get('cite_fetched_ts') or 0.0)
        except (TypeError, ValueError):
            saved_ts = 0.0
        by_source.setdefault(source, {})[pid] = {
            'citation_count': count,
            'bibcode': bibcode,
            'refereed': False,
            'fetched_ts': saved_ts,
        }

    total = 0
    for source, records in by_source.items():
        if records:
            # preserve exported timestamps (defaulting to 0.0 for legacy snapshots so CI refreshes stale rows)
            citations.store_citations(records, [], source, db_path=db_path, fetched_ts=0.0)
            total += len(records)
    return total


def _read_report_html_fragment_sha256(html_path: str) -> str:
    """Return the render-invariant digest revision ID embedded in a report HTML file."""
    try:
        with open(html_path, encoding='utf-8-sig') as f:
            frag_html, _ = fragments.extract_fragment_from_report_html(f.read())
        return fragments.hash_digest_revision(frag_html)
    except (OSError, ValueError):
        return ''


def _reconcile_cached_pending_and_staged(
    target_reports: str,
    restored_hashes: dict[str, str],
) -> None:
    """Retire cached pending/staged items already live or superseded on ``gh-pages``.

    Keeps a staged draft intact only when it was derived from the exact remote
    revision (``base_fragment_sha256 == remote_sha``) with newer content.
    """
    if not restored_hashes:
        return
    from core.render import clear_staged_unsynced_report, load_staged_unsynced_report

    pending_set = set(list_publish_pending_dates(target_reports))
    retire_pending: list[str] = []
    for date_str, remote_sha in restored_hashes.items():
        staged = load_staged_unsynced_report(date_str, target_reports)
        if staged is None:
            if date_str in pending_set:
                retire_pending.append(date_str)
            continue
        staged_sha = str(staged.get('fragment_sha256') or '')
        base_sha = str(staged.get('base_fragment_sha256') or '')
        # already published OR remote moved past the staged draft's base revision
        if staged_sha == remote_sha or (remote_sha and base_sha != remote_sha):
            clear_staged_unsynced_report(date_str, target_reports, expected_sha256=staged_sha)
            if date_str in pending_set:
                retire_pending.append(date_str)
    if retire_pending:
        clear_publish_pending(target_reports, dates=retire_pending)


def restore_reports_from_branch(
    *,
    reports_dir: str | None = None,
    db_path: str | None = None,
    remote: str | None = None,
    branch: str | None = None,
    repo_dir: str = '.',
) -> dict:
    """Restore daily reports and citations from a published ``gh-pages`` branch.

    Designed for stateless CI runners (such as GitHub Actions) so daily runs
    accumulate history across days without committing ``reports/`` to ``main``.
    Strictly copies only non-symlink HTML files matching the active category's
    filename prefix, preventing upstream fork pollution when switching categories.

    Args:
        reports_dir: Local destination directory for restored report HTML files.
        db_path: Optional SQLite corpus path override.
        remote: Git remote name (defaults to ``config.PUBLISH_REMOTE``).
        branch: Published static-site branch (defaults to ``config.PUBLISH_BRANCH``).
        repo_dir: Git repository directory used to resolve ``remote``.

    Returns:
        Summary dict with ``branch_exists``, ``restored``, ``citations_restored``,
        ``total_papers``, and ``digest_papers``.
    """
    target_reports = config.REPORTS_DIR if reports_dir is None else reports_dir
    target_remote = (config.PUBLISH_REMOTE if remote is None else remote).strip()
    target_branch = _validate_target_branch(config.PUBLISH_BRANCH if branch is None else branch)
    remote_url = resolve_remote_url(target_remote, repo_dir=repo_dir)
    if remote_url.startswith('-'):
        raise ValueError(f'invalid remote URL: {remote_url!r}')

    ls_out = _run_git(['ls-remote', '--heads', '--', remote_url, f'refs/heads/{target_branch}'])
    if not ls_out.strip():
        os.makedirs(target_reports, exist_ok=True)
        _write_restore_baseline(
            target_reports,
            branch=target_branch,
            remote_sha='',
            pid_count=0,
            budgets_by_category={},
        )
        return {
            'branch_exists': False,
            'restored': 0,
            'raw_restored': 0,
            'citations_restored': 0,
            'total_papers': 0,
            'digest_papers': 0,
            'remote_sha': '',
        }

    os.makedirs(target_reports, exist_ok=True)
    resolved_db = resolve_db_path(target_reports, db_path)
    name_re = get_report_filename_re()
    restored = 0
    raw_restored = 0
    citations_restored = 0
    restored_sha = ''
    remote_pids: list[str] = []
    all_budgets: dict[str, dict] = {}

    with tempfile.TemporaryDirectory(prefix='arxiv-lens-restore-') as tmp_root:
        clone_dir = os.path.join(tmp_root, 'pages')
        _run_git(
            [
                'clone',
                '--depth',
                '1',
                '--single-branch',
                '--branch',
                target_branch,
                '--',
                remote_url,
                clone_dir,
            ]
        )
        restored_sha = _run_git(['-C', clone_dir, 'rev-parse', 'HEAD'])
        restored_hashes: dict[str, str] = {}
        for fname in sorted(os.listdir(clone_dir)):
            m = name_re.fullmatch(fname)
            if not m:
                continue
            src_path = os.path.join(clone_dir, fname)
            if os.path.islink(src_path) or not os.path.isfile(src_path):
                raise ValueError(f'refusing to restore non-regular file or symlink: {fname}')
            dest_path = os.path.join(target_reports, fname)
            shutil.copy2(src_path, dest_path)
            restored_hashes[m.group(1)] = _read_report_html_fragment_sha256(dest_path)
            restored += 1

        boot = (
            corpus.bootstrap_corpus(reports_dir=target_reports, db_path=resolved_db)
            if restored > 0
            else {'total_papers': 0, 'digest_papers': 0}
        )
        if restored > 0:
            search_index_path = os.path.join(clone_dir, 'search_index.json')
            raw_restored, remote_pids = _restore_raw_papers_from_search_index(
                search_index_path, resolved_db, required=True
            )
            citations_restored = _restore_citations_from_search_index(
                search_index_path,
                resolved_db,
            )
            with closing(corpus.connect(resolved_db)) as conn:
                restored_db_pids = {
                    str(row['pid']) for row in conn.execute('SELECT pid FROM papers').fetchall()
                }
                boot['total_papers'] = len(restored_db_pids)
            missing_after_restore = sorted(set(remote_pids) - restored_db_pids)
            if missing_after_restore:
                raise RuntimeError(
                    f'restore integrity check failed: {len(missing_after_restore)} remote paper(s) '
                    f'missing after restore (e.g. {", ".join(missing_after_restore[:5])})'
                )
            _reconcile_cached_pending_and_staged(target_reports, restored_hashes)
        all_budgets = _restore_backfill_budget(clone_dir, target_reports)

    _write_restore_baseline(
        target_reports,
        branch=target_branch,
        remote_sha=restored_sha,
        pid_count=max(len(remote_pids), int(boot['total_papers'])),
        pids=remote_pids,
        budgets_by_category=all_budgets,
    )

    return {
        'branch_exists': True,
        'restored': restored,
        'raw_restored': raw_restored,
        'citations_restored': citations_restored,
        'total_papers': boot['total_papers'],
        'digest_papers': boot['digest_papers'],
        'remote_sha': restored_sha,
    }


def schedule_background_publish(
    *,
    on_log: Callable[[str], None] | None = None,
    publish_fn: Callable[[], dict] | None = None,
) -> threading.Thread:
    """Trigger an asynchronous publish, coalescing overlapping requests.

    At most one background publish thread runs at a time. Additional calls while
    a publish is in flight record a single pending rerun rather than spawning
    unbounded threads. Exceptions are caught and passed to ``on_log`` (or
    ``print``).

    Args:
        on_log: Optional callback receiving one-line progress/error messages.
        publish_fn: Optional zero-argument publish callable (defaults to
            ``publish_static_site``); primarily used for testing.

    Returns:
        The active background ``threading.Thread`` handling the publish queue.
    """
    global _sched_thread, _sched_rerun, _sched_next_fn, _sched_next_log

    fn = publish_fn or publish_static_site
    logger = on_log or print

    with _SCHED_LOCK:
        _sched_next_fn = fn
        _sched_next_log = logger
        if _sched_thread is not None and _sched_thread.is_alive():
            _sched_rerun = True
            return _sched_thread

        def _run_publish_loop() -> None:
            global _sched_thread, _sched_rerun
            while True:
                with _SCHED_LOCK:
                    cur_fn = _sched_next_fn or publish_static_site
                    cur_log = _sched_next_log or print
                    _sched_rerun = False
                try:
                    res = cur_fn()
                    sha = (res.get('commit') or '')[:7] or 'dry-run'
                    cur_log(
                        f'Published static site to {res.get("branch", "gh-pages")} '
                        f'({res.get("days", 0)} days, {res.get("indexed_papers", 0)} papers, '
                        f'commit {sha}).'
                    )
                except Exception as exc:
                    cur_log(f'Auto-publish failed: {exc}')
                with _SCHED_LOCK:
                    if not _sched_rerun:
                        _sched_thread = None
                        return

        thread = threading.Thread(
            target=_run_publish_loop, name='arxiv-lens-publisher', daemon=True
        )
        _sched_thread = thread
        thread.start()
        return thread
