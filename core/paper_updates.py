"""Lightweight arXiv version and publication-status tracker for saved papers.

Periodically checks Starred and Obsidian-saved papers against the arXiv Atom
Export API (``id_list``) and persists latest version and bibliographic status
in the local SQLite ``paper_updates`` table without mutating historical daily
digests.
"""

from contextlib import closing
import json
import os
import re
import time
from urllib.error import HTTPError as _UrllibHTTPError, URLError as _UrllibURLError
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from core import config, obsidian, paper_state
from core.corpus import connect, ensure_bootstrapped, get_default_db_path
from core.fragments import extract_bare_arxiv_id, extract_display_arxiv_id
from core.io_utils import acquire_file_lock, iter_chunks
from core.pub_status import (
    classify_pub_status,
    is_report_number,
    merge_pub_status,
    normalize_status_label,
)

_EXPORT_API_URL = 'https://export.arxiv.org/api/query'
_ATOM_NS = {
    'atom': 'http://www.w3.org/2005/Atom',
    'arxiv': 'http://arxiv.org/schemas/atom',
}
_BATCH_SIZE = 40
_VERSION_RE = re.compile(r'v(\d+)$', re.IGNORECASE)
# match explicit arXiv withdrawal notices in comments rather than bare title occurrences
_WITHDRAWN_COMMENT_RE = re.compile(
    r'(?:^\s*withdrawn\b'
    r'|\b(?:this\s+)?(?:paper|preprint|manuscript|article|submission|work)\s+'
    r'(?:has\s+been\s+|was\s+|is\s+)?withdrawn\b'
    r'|\bwithdrawn\s+by\s+(?:the\s+)?authors?\b)',
    re.IGNORECASE,
)


class PaperUpdateError(RuntimeError):
    """Raised when querying arXiv for tracked paper updates fails."""


def _parse_version(arxiv_id: str) -> int:
    match = _VERSION_RE.search(arxiv_id or '')
    return int(match.group(1)) if match else 1


def _fetch_xml(url: str, timeout: float = 25.0) -> str:
    """GET XML text from the arXiv Export API with explicit status handling."""
    req = urllib.request.Request(url, headers={'User-Agent': 'arxiv-lens/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode('utf-8', errors='replace')
    except _UrllibHTTPError as exc:
        if exc.code == 429:
            raise PaperUpdateError('arXiv Export API rate limited (HTTP 429)') from exc
        raise PaperUpdateError(f'arXiv Export API HTTP {exc.code}') from exc
    except (_UrllibURLError, TimeoutError, OSError) as exc:
        raise PaperUpdateError(f'arXiv Export API request failed: {exc}') from exc


def parse_export_api_feed(xml_text: str) -> dict[str, dict]:
    """Parse an arXiv Atom Export API XML feed into ``{pid: update_record}``.

    Args:
        xml_text: Raw Atom XML returned by ``export.arxiv.org/api/query``.

    Returns:
        Mapping from bare arXiv ID to latest version and publication metadata.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise PaperUpdateError(f'invalid arXiv Export API XML: {exc}') from exc

    records: dict[str, dict] = {}
    for entry in root.findall('atom:entry', _ATOM_NS):
        entry_id = (entry.findtext('atom:id', '', _ATOM_NS) or '').strip()
        pid = extract_bare_arxiv_id(entry_id)
        if not pid:
            continue
        disp_id = extract_display_arxiv_id(entry_id) or pid
        version = _parse_version(disp_id)
        comment = ' '.join((entry.findtext('arxiv:comment', '', _ATOM_NS) or '').split())
        raw_jref = ' '.join((entry.findtext('arxiv:journal_ref', '', _ATOM_NS) or '').split())
        journal_ref = '' if is_report_number(raw_jref) else raw_jref
        doi = (entry.findtext('arxiv:doi', '', _ATOM_NS) or '').strip()
        updated_at = (entry.findtext('atom:updated', '', _ATOM_NS) or '').strip()

        is_withdrawn = bool(_WITHDRAWN_COMMENT_RE.search(comment))
        if is_withdrawn:
            pub_status = 'withdrawn'
            status_label = 'Withdrawn'
        else:
            raw_status, raw_label = classify_pub_status(comment, journal_ref, doi)
            pub_status = 'submitted' if raw_status == 'preprint' else raw_status
            status_label = normalize_status_label(raw_label)

        records[pid] = {
            'latest_arxiv_id': disp_id,
            'latest_version': version,
            'comment': comment,
            'journal_ref': journal_ref,
            'doi': doi,
            'pub_status': pub_status,
            'status_label': status_label,
            'is_withdrawn': is_withdrawn,
            'updated_at': updated_at,
        }
    return records


def query_arxiv_metadata_batch(pids: list[str]) -> dict[str, dict]:
    """Query arXiv Export API ``id_list`` for up to ``_BATCH_SIZE`` bare IDs.

    Args:
        pids: Bare arXiv identifiers (for example ``['2602.22926']``).

    Returns:
        Mapping ``{pid: update_record}`` for matched records.
    """
    clean_pids = list(
        dict.fromkeys(extract_bare_arxiv_id(raw_pid) or raw_pid for raw_pid in pids if raw_pid)
    )[:_BATCH_SIZE]
    if not clean_pids:
        return {}
    params = urllib.parse.urlencode(
        {
            'id_list': ','.join(clean_pids),
            'max_results': len(clean_pids),
        }
    )
    xml_text = _fetch_xml(f'{_EXPORT_API_URL}?{params}')
    return parse_export_api_feed(xml_text)


def collect_tracked_pids(
    *,
    state_path: str | None = None,
    vault_path: str | None = None,
    folder_name: str | None = None,
) -> list[str]:
    """Collect deduplicated bare arXiv IDs from local Starred and Obsidian saves.

    Args:
        state_path: Optional override for ``paper_state.json``.
        vault_path: Optional override for ``OBSIDIAN_VAULT_PATH``.
        folder_name: Optional override for ``OBSIDIAN_ARXIV_FOLDER``.

    Returns:
        Sorted list of unique bare arXiv IDs tracked by the owner.
    """
    seen: set[str] = set()
    state = paper_state.load_state(state_path)
    for key, flag_value in state.items():
        if flag_value != '1':
            continue
        base, sep, kind = key.rpartition(':')
        if not sep or kind not in paper_state.FLAG_KINDS:
            continue
        pid = ''
        raw_snap = state.get(f'{base}:paper')
        if raw_snap:
            try:
                snap = json.loads(raw_snap)
                if isinstance(snap, dict):
                    pid = extract_bare_arxiv_id(str(snap.get('arxivId') or ''))
            except (ValueError, TypeError):
                pid = ''
        if not pid:
            parts = base.split(':')
            if len(parts) >= 3:
                pid = extract_bare_arxiv_id(parts[2])
        if pid:
            seen.add(pid)

    eff_vault = config.OBSIDIAN_VAULT_PATH if vault_path is None else vault_path
    eff_folder = config.OBSIDIAN_ARXIV_FOLDER if folder_name is None else folder_name
    if eff_vault:
        for raw_id in obsidian.list_saved_arxiv_ids(eff_vault, eff_folder):
            pid = extract_bare_arxiv_id(raw_id)
            if pid:
                seen.add(pid)

    return sorted(seen)


def store_paper_updates(
    records: dict[str, dict],
    *,
    source: str = 'arxiv_api',
    db_path: str | None = None,
    checked_ts: float | None = None,
) -> dict[str, int]:
    """Persist latest arXiv metadata monotonically into ``paper_updates``.

    Acquires a ``BEGIN IMMEDIATE`` write transaction and enforces version
    monotonicity inside the SQL ``ON CONFLICT`` clause so concurrent writers
    cannot race and downgrade ``latest_version``. Existing ``papers`` version
    and publication status act as floors on first insert; a strictly higher
    arXiv version without withdrawal wording can recover from a prior withdrawn
    flag.

    Args:
        records: Mapping ``{pid: update_record}`` from ``parse_export_api_feed``.
        source: Source identifier (default ``'arxiv_api'``).
        db_path: Optional SQLite corpus path override.
        checked_ts: Optional Unix timestamp override.

    Returns:
        Summary counts ``{'updated', 'version_bumped', 'status_changed', 'withdrawn'}``.
    """
    if not records:
        return {'updated': 0, 'version_bumped': 0, 'status_changed': 0, 'withdrawn': 0}

    now_ts = time.time() if checked_ts is None else float(checked_ts)
    updated = 0
    version_bumped = 0
    status_changed = 0
    withdrawn_count = 0

    with closing(connect(db_path)) as conn:
        # acquire SQLite write lock before reading so concurrent refreshes cannot race
        conn.isolation_level = None
        conn.execute('BEGIN IMMEDIATE')
        try:
            for raw_pid, record in records.items():
                clean_pid = extract_bare_arxiv_id(raw_pid) or raw_pid
                if not clean_pid:
                    continue

                incoming_ver = max(1, int(record.get('latest_version') or 1))
                incoming_id = str(record.get('latest_arxiv_id') or f'{clean_pid}v{incoming_ver}')
                incoming_comment = str(record.get('comment') or '')
                incoming_jref = str(record.get('journal_ref') or '')
                incoming_doi = str(record.get('doi') or '')
                incoming_status = str(record.get('pub_status') or 'submitted')
                incoming_label = normalize_status_label(str(record.get('status_label') or ''))
                incoming_withdrawn = 1 if record.get('is_withdrawn') else 0
                incoming_updated_at = str(record.get('updated_at') or '')

                paper_row = conn.execute(
                    'SELECT arxiv_id, version, comment, journal_ref, doi, '
                    'pub_status, status_label FROM papers WHERE pid = ?',
                    (clean_pid,),
                ).fetchone()
                base_ver = max(1, int(paper_row['version'] or 1)) if paper_row else 1
                base_id = (
                    str(paper_row['arxiv_id'] or f'{clean_pid}v{base_ver}')
                    if paper_row
                    else f'{clean_pid}v1'
                )
                base_comment = str(paper_row['comment'] or '') if paper_row else ''
                base_jref = str(paper_row['journal_ref'] or '') if paper_row else ''
                base_doi = str(paper_row['doi'] or '') if paper_row else ''
                base_status = (
                    str(paper_row['pub_status'] or 'submitted') if paper_row else 'submitted'
                )
                base_label = (
                    normalize_status_label(str(paper_row['status_label'] or ''))
                    if paper_row
                    else ''
                )

                existing = conn.execute(
                    'SELECT latest_arxiv_id, latest_version, comment, journal_ref, doi, '
                    'pub_status, status_label, is_withdrawn, updated_at '
                    'FROM paper_updates WHERE pid = ?',
                    (clean_pid,),
                ).fetchone()

                existing_ver = int(existing['latest_version'] or 1) if existing else 0
                floor_ver = max(base_ver, existing_ver)

                if incoming_ver < floor_ver:
                    if existing and existing_ver >= base_ver:
                        # strictly older API payload: keep existing version-coherent bundle intact
                        conn.execute(
                            'UPDATE paper_updates SET checked_ts = ? WHERE pid = ?',
                            (now_ts, clean_pid),
                        )
                        updated += 1
                        continue
                    # papers table has a strictly newer version than both paper_updates and incoming:
                    # synthesize a coherent bundle from papers instead of mixing stale incoming fields
                    eff_ver = base_ver
                    eff_id = base_id
                    eff_comment = base_comment
                    eff_jref = base_jref
                    eff_doi = base_doi
                    eff_status = base_status
                    eff_label = base_label
                    eff_withdrawn = 0
                    eff_updated_at = str(existing['updated_at'] or '') if existing else ''
                    prev_ver_cmp = existing_ver if existing else base_ver
                    prev_status_cmp = (
                        str(existing['pub_status'] or 'submitted') if existing else base_status
                    )
                    prev_label_cmp = (
                        normalize_status_label(str(existing['status_label'] or ''))
                        if existing
                        else base_label
                    )
                elif existing:
                    eff_ver = incoming_ver
                    is_newer_version = incoming_ver > existing_ver
                    eff_id = (
                        incoming_id
                        if is_newer_version
                        else (existing['latest_arxiv_id'] or incoming_id)
                    )
                    # version-exclusive raw fields (comment, updated_at) belong to the new version
                    # rather than inheriting stale text (such as a prior version's withdrawal note);
                    # cumulative bibliographic identifiers (journal_ref, doi) carry forward when omitted
                    if is_newer_version:
                        eff_comment = incoming_comment
                        eff_updated_at = incoming_updated_at
                    else:
                        eff_comment = incoming_comment or str(existing['comment'] or '')
                        eff_updated_at = incoming_updated_at or str(existing['updated_at'] or '')
                    eff_jref = incoming_jref or str(existing['journal_ref'] or '') or base_jref
                    eff_doi = incoming_doi or str(existing['doi'] or '') or base_doi
                    allow_unwithdraw = bool(is_newer_version and not incoming_withdrawn)
                    prev_status_cmp = str(existing['pub_status'] or 'submitted')
                    prev_label_cmp = normalize_status_label(str(existing['status_label'] or ''))
                    eff_status, eff_label = merge_pub_status(
                        prev_status_cmp,
                        prev_label_cmp,
                        'withdrawn' if incoming_withdrawn else incoming_status,
                        'Withdrawn' if incoming_withdrawn else incoming_label,
                        allow_unwithdraw=allow_unwithdraw,
                    )
                    if eff_status != 'withdrawn':
                        eff_status, eff_label = merge_pub_status(
                            base_status,
                            base_label,
                            eff_status,
                            eff_label,
                        )
                    eff_withdrawn = 1 if eff_status == 'withdrawn' else 0
                    prev_ver_cmp = existing_ver
                else:
                    eff_ver = incoming_ver
                    eff_id = incoming_id
                    eff_comment = (
                        incoming_comment
                        if incoming_ver > base_ver
                        else (incoming_comment or base_comment)
                    )
                    eff_jref = incoming_jref or base_jref
                    eff_doi = incoming_doi or base_doi
                    eff_status, eff_label = merge_pub_status(
                        base_status,
                        base_label,
                        'withdrawn' if incoming_withdrawn else incoming_status,
                        'Withdrawn' if incoming_withdrawn else incoming_label,
                    )
                    eff_withdrawn = 1 if eff_status == 'withdrawn' else 0
                    eff_updated_at = incoming_updated_at
                    prev_ver_cmp = base_ver
                    prev_status_cmp = base_status
                    prev_label_cmp = base_label

                conn.execute(
                    """
                    INSERT INTO paper_updates (
                        pid, latest_arxiv_id, latest_version, comment, journal_ref, doi,
                        pub_status, status_label, is_withdrawn, source, updated_at, checked_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(pid) DO UPDATE SET
                        latest_arxiv_id = CASE
                            WHEN excluded.latest_version >= paper_updates.latest_version
                            THEN excluded.latest_arxiv_id
                            ELSE paper_updates.latest_arxiv_id
                        END,
                        latest_version = MAX(paper_updates.latest_version, excluded.latest_version),
                        comment = CASE
                            WHEN excluded.latest_version >= paper_updates.latest_version
                            THEN excluded.comment
                            ELSE paper_updates.comment
                        END,
                        journal_ref = CASE
                            WHEN excluded.latest_version >= paper_updates.latest_version
                            THEN excluded.journal_ref
                            ELSE paper_updates.journal_ref
                        END,
                        doi = CASE
                            WHEN excluded.latest_version >= paper_updates.latest_version
                            THEN excluded.doi
                            ELSE paper_updates.doi
                        END,
                        pub_status = CASE
                            WHEN excluded.latest_version >= paper_updates.latest_version
                            THEN excluded.pub_status
                            ELSE paper_updates.pub_status
                        END,
                        status_label = CASE
                            WHEN excluded.latest_version >= paper_updates.latest_version
                            THEN excluded.status_label
                            ELSE paper_updates.status_label
                        END,
                        is_withdrawn = CASE
                            WHEN excluded.latest_version >= paper_updates.latest_version
                            THEN excluded.is_withdrawn
                            ELSE paper_updates.is_withdrawn
                        END,
                        source = excluded.source,
                        updated_at = CASE
                            WHEN excluded.latest_version >= paper_updates.latest_version
                            THEN excluded.updated_at
                            ELSE paper_updates.updated_at
                        END,
                        checked_ts = excluded.checked_ts
                    """,
                    (
                        clean_pid,
                        eff_id,
                        eff_ver,
                        eff_comment,
                        eff_jref,
                        eff_doi,
                        eff_status,
                        eff_label,
                        eff_withdrawn,
                        source,
                        eff_updated_at,
                        now_ts,
                    ),
                )
                updated += 1
                if eff_ver > prev_ver_cmp:
                    version_bumped += 1
                if (eff_status, eff_label) != (prev_status_cmp, prev_label_cmp) and eff_label:
                    status_changed += 1
                if eff_withdrawn:
                    withdrawn_count += 1

            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise

    return {
        'updated': updated,
        'version_bumped': version_bumped,
        'status_changed': status_changed,
        'withdrawn': withdrawn_count,
    }


def get_paper_updates_map(
    pids: list[str],
    *,
    db_path: str | None = None,
) -> dict[str, dict]:
    """Load stored update records for ``pids`` from ``paper_updates``.

    Args:
        pids: Bare or versioned arXiv identifiers.
        db_path: Optional SQLite corpus path override.

    Returns:
        Mapping from bare ``pid`` to latest version and bibliographic fields.
    """
    clean_pids = list(
        dict.fromkeys(extract_bare_arxiv_id(raw_pid) or raw_pid for raw_pid in pids if raw_pid)
    )
    if not clean_pids:
        return {}
    out: dict[str, dict] = {}
    with closing(connect(db_path)) as conn:
        for batch in iter_chunks(clean_pids, 500):
            placeholders = ','.join('?' for _ in batch)
            rows = conn.execute(
                f'SELECT pid, latest_arxiv_id, latest_version, comment, journal_ref, doi, '
                f'pub_status, status_label, is_withdrawn, source, updated_at, checked_ts '
                f'FROM paper_updates WHERE pid IN ({placeholders})',
                list(batch),
            ).fetchall()
            for row in rows:
                out[str(row['pid'])] = {
                    'latest_arxiv_id': str(row['latest_arxiv_id'] or ''),
                    'latest_version': int(row['latest_version'] or 1),
                    'comment': str(row['comment'] or ''),
                    'journal_ref': str(row['journal_ref'] or ''),
                    'doi': str(row['doi'] or ''),
                    'pub_status': str(row['pub_status'] or 'submitted'),
                    'status_label': normalize_status_label(str(row['status_label'] or '')),
                    'is_withdrawn': bool(row['is_withdrawn']),
                    'source': str(row['source'] or ''),
                    'updated_at': str(row['updated_at'] or ''),
                    'checked_ts': float(row['checked_ts'] or 0.0),
                }
    return out


def list_stale_tracked_pids(
    pids: list[str],
    *,
    stale_days: float = 7.0,
    db_path: str | None = None,
) -> list[str]:
    """Return subset of ``pids`` needing an arXiv metadata refresh."""
    clean_pids = list(
        dict.fromkeys(extract_bare_arxiv_id(raw_pid) or raw_pid for raw_pid in pids if raw_pid)
    )
    if not clean_pids:
        return []
    if stale_days <= 0:
        return clean_pids

    cutoff_ts = time.time() - stale_days * 86400.0
    existing_map = get_paper_updates_map(clean_pids, db_path=db_path)
    stale: list[str] = []
    for pid in clean_pids:
        info = existing_map.get(pid)
        if info is None or info['checked_ts'] < cutoff_ts:
            stale.append(pid)
    return stale


def refresh_tracked_paper_updates(
    *,
    pids: list[str] | None = None,
    stale_days: float = 7.0,
    max_requests: int = 10,
    sleep_s: float = 3.0,
    state_path: str | None = None,
    vault_path: str | None = None,
    folder_name: str | None = None,
    db_path: str | None = None,
) -> dict:
    """Refresh arXiv version and publication status for tracked saved papers.

    Serializes concurrent refresh callers against the same SQLite database via
    an inter-process advisory file lock, and queries the arXiv Export API in
    batches of up to 40 IDs with ``sleep_s`` spacing.

    Args:
        pids: Optional explicit list of arXiv IDs (defaults to Starred + Obsidian).
        stale_days: Skip records checked within this many days (``<= 0`` forces all).
        max_requests: Maximum batch HTTP requests to issue in this call.
        sleep_s: Pause between consecutive HTTP batch requests in seconds.
        state_path: Optional override for ``paper_state.json``.
        vault_path: Optional override for ``OBSIDIAN_VAULT_PATH``.
        folder_name: Optional override for ``OBSIDIAN_ARXIV_FOLDER``.
        db_path: Optional SQLite corpus path override.

    Returns:
        Summary dict with ``tracked``, ``stale``, ``attempted``, ``queried``,
        ``missing``, ``updated``, ``version_bumped``, ``status_changed``,
        ``withdrawn``, ``requests``, ``remaining``, and ``rate_limited``.
    """
    if max_requests < 0:
        raise ValueError(f'max_requests must be >= 0, got {max_requests}')

    resolved_db = db_path or get_default_db_path()
    lock_path = os.path.join(os.path.dirname(os.path.abspath(resolved_db)), '.paper_updates.lock')

    with acquire_file_lock(lock_path, blocking=True):
        ensure_bootstrapped(db_path=resolved_db)
        if pids is None:
            tracked = collect_tracked_pids(
                state_path=state_path,
                vault_path=vault_path,
                folder_name=folder_name,
            )
        else:
            tracked = sorted(
                {extract_bare_arxiv_id(raw_pid) or raw_pid for raw_pid in pids if raw_pid}
            )

        stale = list_stale_tracked_pids(tracked, stale_days=stale_days, db_path=resolved_db)
        if not stale or max_requests == 0:
            return {
                'tracked': len(tracked),
                'stale': len(stale),
                'attempted': 0,
                'queried': 0,
                'missing': 0,
                'updated': 0,
                'version_bumped': 0,
                'status_changed': 0,
                'withdrawn': 0,
                'requests': 0,
                'remaining': len(stale),
                'rate_limited': False,
            }

        attempted = 0
        queried = 0
        missing = 0
        total_updated = 0
        total_bumped = 0
        total_status_changed = 0
        total_withdrawn = 0
        requests_sent = 0
        rate_limited = False

        batches = list(iter_chunks(stale, _BATCH_SIZE))
        for idx, batch in enumerate(batches):
            if requests_sent >= max_requests:
                break
            if idx > 0 and sleep_s > 0:
                time.sleep(sleep_s)
            try:
                records = query_arxiv_metadata_batch(batch)
            except PaperUpdateError as exc:
                if '429' in str(exc):
                    rate_limited = True
                    break
                raise
            requests_sent += 1
            attempted += len(batch)
            matched_ids = [pid for pid in batch if pid in records]
            queried += len(matched_ids)
            missing += len(batch) - len(matched_ids)
            res = store_paper_updates(records, source='arxiv_api', db_path=resolved_db)
            total_updated += res['updated']
            total_bumped += res['version_bumped']
            total_status_changed += res['status_changed']
            total_withdrawn += res['withdrawn']

        return {
            'tracked': len(tracked),
            'stale': len(stale),
            'attempted': attempted,
            'queried': queried,
            'missing': missing,
            'updated': total_updated,
            'version_bumped': total_bumped,
            'status_changed': total_status_changed,
            'withdrawn': total_withdrawn,
            'requests': requests_sent,
            'remaining': max(0, len(stale) - attempted),
            'rate_limited': rate_limited,
        }
