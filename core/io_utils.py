"""Shared file I/O, report path, date parsing, and JSON serialization helpers."""

from collections.abc import Iterator, Sequence
import contextlib
import datetime
import glob
import json
import os
import re
import sqlite3
import tempfile
from typing import TypeVar

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    _fcntl = None

from core import config

_ItemT = TypeVar('_ItemT')
ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
ANY_REPORT_FILENAME_RE = re.compile(r'^arXiv_[A-Za-z0-9_]+_daily_report_(\d{4}-\d{2}-\d{2})\.html$')


def iter_chunks(items: Sequence[_ItemT], size: int = 500) -> Iterator[Sequence[_ItemT]]:
    """Yield consecutive slices of ``items`` of length at most ``size``.

    Args:
        items: Sequence to partition (for example SQLite ``IN`` clause bindings).
        size: Positive maximum chunk size.

    Yields:
        Non-empty slices of ``items``.

    Raises:
        ValueError: If ``size`` is less than 1.
    """
    if size < 1:
        raise ValueError(f'chunk size must be >= 1, got {size}')
    for offset in range(0, len(items), size):
        yield items[offset : offset + size]


def category_to_slug(categories: Sequence[str] | None = None) -> str:
    """Convert arXiv category codes into a filesystem-safe filename slug.

    Examples:
        ``('astro-ph.HE',)`` -> ``'astro_ph_HE'``
        ``('astro-ph.GA', 'gr-qc')`` -> ``'astro_ph_GA_gr_qc'``

    Args:
        categories: Optional category sequence (defaults to ``config.ARXIV_CATEGORIES``).

    Returns:
        Underscore-separated alphanumeric slug string.

    Raises:
        TypeError: If ``categories`` is passed as a bare string instead of a sequence.
    """
    if isinstance(categories, str):
        raise TypeError('categories must be a sequence of category strings, not a bare str')
    active = config.ARXIV_CATEGORIES if categories is None else tuple(categories)
    if not active:
        active = ('astro-ph.HE',)
    return '_'.join(re.sub(r'[^A-Za-z0-9]+', '_', cat).strip('_') for cat in active)


def get_cache_namespace_prefix(categories: Sequence[str] | None = None) -> str:
    """Return ``''`` for legacy single ``astro-ph.HE``, else ``'<slug>_'``."""
    active = config.ARXIV_CATEGORIES if categories is None else tuple(categories)
    if config.is_legacy_he_categories(active):
        return ''
    return f'{category_to_slug(active)}_'


def get_report_filename_prefix(categories: Sequence[str] | None = None) -> str:
    """Return the active category's daily report HTML filename prefix."""
    return f'arXiv_{category_to_slug(categories)}_daily_report_'


def get_report_filename_re(categories: Sequence[str] | None = None) -> re.Pattern[str]:
    """Return a compiled regex matching daily report filenames for the active category."""
    prefix = get_report_filename_prefix(categories)
    return re.compile(rf'^{re.escape(prefix)}(\d{{4}}-\d{{2}}-\d{{2}})\.html$')


def parse_iso_date(date_str: str) -> datetime.date | None:
    """Strictly parse a ``YYYY-MM-DD`` date string, returning ``None`` otherwise.

    Args:
        date_str: Candidate date string (no time or timezone suffixes allowed).

    Returns:
        Parsed ``datetime.date`` or ``None`` if invalid.
    """
    if not isinstance(date_str, str) or not ISO_DATE_RE.match(date_str):
        return None
    try:
        return datetime.date.fromisoformat(date_str)
    except ValueError:
        return None


def build_report_filename(date_value: datetime.date | str) -> str:
    """Return the canonical standalone HTML filename for a daily digest date.

    Args:
        date_value: Date object or ``YYYY-MM-DD`` string.

    Returns:
        Filename like ``arXiv_astro_ph_HE_daily_report_2026-12-16.html``.

    Raises:
        ValueError: If ``date_value`` is not a valid ``YYYY-MM-DD`` date.
    """
    if isinstance(date_value, datetime.datetime):
        iso_date = date_value.date().isoformat()
    elif isinstance(date_value, datetime.date):
        iso_date = date_value.isoformat()
    else:
        parsed = parse_iso_date(str(date_value))
        if parsed is None:
            raise ValueError(f'invalid report date {date_value!r}; expected YYYY-MM-DD')
        iso_date = parsed.isoformat()
    return f'{get_report_filename_prefix()}{iso_date}.html'


def build_report_path(
    date_value: datetime.date | str,
    reports_dir: str | None = None,
) -> str:
    """Return the filesystem path for a daily digest HTML file.

    Args:
        date_value: Date object or ``YYYY-MM-DD`` string.
        reports_dir: Directory containing generated daily digest HTML files.

    Returns:
        Joined filesystem path to the daily digest HTML file.
    """
    target_dir = config.REPORTS_DIR if reports_dir is None else reports_dir
    return os.path.join(target_dir, build_report_filename(date_value))


def list_report_dates(
    reports_dir: str | None = None,
    *,
    limit: int | None = None,
) -> list[str]:
    """List existing daily digest dates in ``reports_dir``, newest first.

    Args:
        reports_dir: Directory containing generated daily digest HTML files.
        limit: Optional maximum number of dates to return.

    Returns:
        Sorted list of valid ``YYYY-MM-DD`` strings in descending order.
    """
    target_dir = config.REPORTS_DIR if reports_dir is None else reports_dir
    prefix = get_report_filename_prefix()
    name_re = get_report_filename_re()
    pattern = os.path.join(target_dir, f'{prefix}*.html')
    dates: list[str] = []
    for file_path in glob.glob(pattern):
        match = name_re.fullmatch(os.path.basename(file_path))
        if not match:
            continue
        parsed = parse_iso_date(match.group(1))
        if parsed:
            dates.append(parsed.isoformat())
    dates.sort(reverse=True)
    if limit is not None:
        return dates[:limit]
    return dates


def resolve_db_path(
    reports_dir: str | None = None,
    db_path: str | None = None,
) -> str:
    """Resolve the SQLite corpus path for a given reports directory.

    Args:
        reports_dir: Reports directory whose corpus should be opened.
        db_path: Explicit SQLite path override; returned verbatim when set.

    Returns:
        Filesystem path to ``papers.db``.
    """
    if db_path:
        return db_path
    target_dir = config.REPORTS_DIR if reports_dir is None else reports_dir
    if os.path.normpath(target_dir) == os.path.normpath(config.REPORTS_DIR):
        return os.path.join(config.ARXIV_DATA_DIR, 'papers.db')
    return os.path.join(target_dir, '.data', 'papers.db')


def atomic_write_text(path: str, text: str, encoding: str = 'utf-8') -> None:
    """Atomically write ``text`` to ``path`` via a same-directory temporary file.

    Args:
        path: Target file path; parent directories are created if absent.
        text: Text content to write.
        encoding: Text encoding (defaults to ``'utf-8'``).
    """
    parent_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix='.tmp_', dir=parent_dir)
    try:
        with os.fdopen(fd, 'w', encoding=encoding) as f:
            f.write(text)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def safe_inline_json(payload: object) -> str:
    """Serialize ``payload`` to JSON safe for inline HTML ``<script>`` tags.

    Escapes ``&``, ``<``, and ``>`` so embedded data cannot break out of a
    ``</script>`` block or introduce HTML entities.

    Args:
        payload: JSON-serializable object.

    Returns:
        Escaped JSON string.
    """
    return (
        json.dumps(payload, ensure_ascii=False)
        .replace('&', '\\u0026')
        .replace('<', '\\u003c')
        .replace('>', '\\u003e')
    )


def parse_json_list(raw: str | None) -> list[str]:
    """Decode a JSON-encoded list of strings, returning ``[]`` on invalid input.

    Args:
        raw: JSON string or ``None``.

    Returns:
        List of string items (empty if ``raw`` is empty, malformed, or not a list).
    """
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def compute_cutoff_date(conn: sqlite3.Connection, days: int) -> str:
    """Compute an ISO cutoff date ``days`` before the newest indexed report date.

    Args:
        conn: Open SQLite connection containing the ``papers`` table.
        days: Lookback window in days; non-positive values disable the cutoff.

    Returns:
        Cutoff date as ``YYYY-MM-DD``, or ``''`` when ``days <= 0``.
    """
    if days <= 0:
        return ''
    row = conn.execute('SELECT MAX(NULLIF(report_date, "")) AS max_date FROM papers').fetchone()
    anchor_str = row['max_date'] if row and row['max_date'] else ''
    anchor = parse_iso_date(anchor_str) or datetime.date.today()
    return (anchor - datetime.timedelta(days=days)).isoformat()


def build_lock_path(lock_name: str, reports_dir: str | None = None) -> str:
    """Return a namespaced inter-process lock file path under ``<reports_dir>/.cache``."""
    target_dir = config.REPORTS_DIR if reports_dir is None else reports_dir
    ns = get_cache_namespace_prefix()
    return os.path.join(target_dir, '.cache', f'{lock_name}_{ns}run.lock')


@contextlib.contextmanager
def acquire_file_lock(lock_path: str, *, blocking: bool = False) -> Iterator[bool]:
    """Acquire an exclusive advisory POSIX file lock on ``lock_path``.

    Args:
        lock_path: Path to the lock file (parent directories are created).
        blocking: When True, wait until the lock is free; when False, yield
            ``False`` immediately if another process holds the lock.

    Yields:
        ``True`` if the lock was acquired, ``False`` if non-blocking lock failed.
    """
    if _fcntl is None:
        yield True
        return
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    with open(lock_path, 'a+', encoding='utf-8') as lock_file:
        flags = _fcntl.LOCK_EX if blocking else (_fcntl.LOCK_EX | _fcntl.LOCK_NB)
        try:
            _fcntl.flock(lock_file.fileno(), flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            _fcntl.flock(lock_file.fileno(), _fcntl.LOCK_UN)
