"""Shared file I/O, report path, date parsing, and JSON serialization helpers."""

from collections.abc import Sequence
import contextlib
import datetime
import glob
import json
import os
import re
import tempfile

from core import config

ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
REPORT_FILENAME_PREFIX = 'arXiv_astro_ph_HE_daily_report_'
REPORT_FILENAME_RE = re.compile(r'arXiv_astro_ph_HE_daily_report_(\d{4}-\d{2}-\d{2})\.html$')
ANY_REPORT_FILENAME_RE = re.compile(r'^arXiv_[A-Za-z0-9_]+_daily_report_(\d{4}-\d{2}-\d{2})\.html$')


def category_to_slug(categories: Sequence[str] | None = None) -> str:
    """Convert arXiv category codes into a filesystem-safe filename slug.

    Examples:
        ``('astro-ph.HE',)`` -> ``'astro_ph_HE'``
        ``('astro-ph.GA', 'gr-qc')`` -> ``'astro_ph_GA_gr_qc'``

    Args:
        categories: Optional category sequence (defaults to ``config.ARXIV_CATEGORIES``).

    Returns:
        Underscore-separated alphanumeric slug string.
    """
    active = config.ARXIV_CATEGORIES if categories is None else tuple(categories)
    if not active:
        active = ('astro-ph.HE',)
    return '_'.join(re.sub(r'[^A-Za-z0-9]+', '_', cat).strip('_') for cat in active)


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
    """
    iso_date = date_value.isoformat() if isinstance(date_value, datetime.date) else str(date_value)
    return f'{get_report_filename_prefix()}{iso_date}.html'


def build_report_path(
    date_value: datetime.date | str,
    reports_dir: str = config.REPORTS_DIR,
) -> str:
    """Return the filesystem path for a daily digest HTML file.

    Args:
        date_value: Date object or ``YYYY-MM-DD`` string.
        reports_dir: Directory containing generated daily digest HTML files.

    Returns:
        Joined filesystem path to the daily digest HTML file.
    """
    return os.path.join(reports_dir, build_report_filename(date_value))


def list_report_dates(
    reports_dir: str = config.REPORTS_DIR,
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
    prefix = get_report_filename_prefix()
    name_re = get_report_filename_re()
    pattern = os.path.join(reports_dir, f'{prefix}*.html')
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
    reports_dir: str = config.REPORTS_DIR,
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
    if os.path.normpath(reports_dir) == os.path.normpath(config.REPORTS_DIR):
        return os.path.join(config.ARXIV_DATA_DIR, 'papers.db')
    return os.path.join(reports_dir, '.data', 'papers.db')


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


def compute_cutoff_date(conn, days: int) -> str:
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
