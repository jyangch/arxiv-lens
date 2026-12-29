"""Privacy-audited single-snapshot static site publisher for GitHub Pages."""

from collections.abc import Callable, Sequence
from contextlib import closing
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


def _export_backfill_budget(target_reports: str, stage_dir: str) -> bool:
    """Copy sanitized daily backfill budget dates into ``stage_dir`` for CI persistence."""
    ns = get_cache_namespace_prefix()
    budget_path = os.path.join(target_reports, '.cache', f'backfill_budget_{ns}state.json')
    if not os.path.isfile(budget_path) or os.path.islink(budget_path):
        return False
    try:
        with open(budget_path, encoding='utf-8') as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(raw, dict):
        return False
    day = str(raw.get('day') or '').strip()
    if not ISO_DATE_RE.fullmatch(day):
        return False
    raw_dates = raw.get('backfilled')
    if not isinstance(raw_dates, list):
        return False
    clean_dates = [
        str(item).strip()
        for item in raw_dates
        if isinstance(item, str) and ISO_DATE_RE.fullmatch(item.strip())
    ]
    payload = {
        'category_ns': ns,
        'day': day,
        'backfilled': list(dict.fromkeys(clean_dates)),
    }
    atomic_write_text(
        os.path.join(stage_dir, 'backfill_budget.json'),
        json.dumps(payload, indent=2),
        encoding='utf-8',
    )
    return True


def _restore_backfill_budget(clone_dir: str, target_reports: str) -> bool:
    """Restore matching-category daily backfill budget from a cloned ``gh-pages`` snapshot."""
    src_path = os.path.join(clone_dir, 'backfill_budget.json')
    if not os.path.isfile(src_path) or os.path.islink(src_path):
        return False
    try:
        with open(src_path, encoding='utf-8') as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(raw, dict):
        return False
    ns = get_cache_namespace_prefix()
    if str(raw.get('category_ns', '')) != ns:
        return False
    day = str(raw.get('day') or '').strip()
    if not ISO_DATE_RE.fullmatch(day):
        return False
    raw_dates = raw.get('backfilled')
    if not isinstance(raw_dates, list):
        return False
    clean_dates = [
        str(item).strip()
        for item in raw_dates
        if isinstance(item, str) and ISO_DATE_RE.fullmatch(item.strip())
    ]
    dest_path = os.path.join(target_reports, '.cache', f'backfill_budget_{ns}state.json')
    atomic_write_text(
        dest_path,
        json.dumps({'day': day, 'backfilled': list(dict.fromkeys(clean_dates))}, indent=2),
        encoding='utf-8',
    )
    return True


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
) -> dict:
    """Build, privacy-audit, and optionally publish the static site snapshot.

    Runs serially under an in-process lock, builds into an isolated temporary
    staging directory so stale files in ``./dist/site`` never leak into the
    published bundle, and refuses to publish an empty site.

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

    Returns:
        Summary dictionary combining ``build_static_site`` counts with
        ``privacy``, ``remote``, ``branch``, ``commit``, and ``dry_run``.

    Raises:
        ValueError: If target branch is protected, exported site has zero days,
            or the privacy audit fails.
        RuntimeError: If git remote resolution or push fails.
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
        remote_url = ''
        expected_remote_sha: str | None = None
        if not dry_run:
            remote_url = resolve_remote_url(target_remote, repo_dir=repo_dir)
            expected_remote_sha = _get_remote_branch_sha(remote_url, target_branch)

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

            _export_backfill_budget(target_reports, stage_dir)
            audit = validate_static_bundle(stage_dir)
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

    return {
        **summary,
        'privacy': audit,
        'remote': target_remote,
        'branch': target_branch,
        'commit': commit_sha,
        'dry_run': bool(dry_run),
    }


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
        return {
            'branch_exists': False,
            'restored': 0,
            'citations_restored': 0,
            'total_papers': 0,
            'digest_papers': 0,
        }

    os.makedirs(target_reports, exist_ok=True)
    resolved_db = resolve_db_path(target_reports, db_path)
    name_re = get_report_filename_re()
    restored = 0
    citations_restored = 0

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
        for fname in sorted(os.listdir(clone_dir)):
            if not name_re.fullmatch(fname):
                continue
            src_path = os.path.join(clone_dir, fname)
            if os.path.islink(src_path) or not os.path.isfile(src_path):
                raise ValueError(f'refusing to restore non-regular file or symlink: {fname}')
            shutil.copy2(src_path, os.path.join(target_reports, fname))
            restored += 1

        boot = (
            corpus.bootstrap_corpus(reports_dir=target_reports, db_path=resolved_db)
            if restored > 0
            else {'total_papers': 0, 'digest_papers': 0}
        )
        if restored > 0:
            citations_restored = _restore_citations_from_search_index(
                os.path.join(clone_dir, 'search_index.json'),
                resolved_db,
            )
        _restore_backfill_budget(clone_dir, target_reports)

    return {
        'branch_exists': True,
        'restored': restored,
        'citations_restored': citations_restored,
        'total_papers': boot['total_papers'],
        'digest_papers': boot['digest_papers'],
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
