"""Server-side store for per-paper starred / Obsidian state.

Report pages keep their state in browser ``localStorage`` under keys like
``arxiv-report:<date>:<arxiv id>:starred``. ``static/paper_state.js`` mirrors
those keys here so the collection survives cleared browser data. Only the
``starred`` / ``obsidian`` (plus legacy ``crafted``) flags are kept, along with
the ``paper`` snapshot of any paper that still carries a flag.
"""

from contextlib import closing
import json
import os
import shutil
import sqlite3
import threading
import time
import warnings

from core import config
from core.citations import build_citation_url
from core.corpus import get_default_db_path
from core.fragments import extract_bare_arxiv_id
from core.io_utils import atomic_write_text, iter_chunks, parse_json_list
from core.objects import extract_objects
from core.pub_status import merge_pub_status, normalize_status_label
from core.topics import reclassify_paper_topics

STATE_PATH = os.path.join(config.REPORTS_DIR, 'paper_state.json')

KEY_PREFIX = 'arxiv-report:'
FLAG_KINDS = ('starred', 'obsidian', 'crafted')
MAX_VALUE_CHARS = 64_000

_lock = threading.Lock()


def _resolve_state_path(path: str | None) -> str:
    """Resolve the active ``paper_state.json`` path dynamically."""
    return STATE_PATH if path is None else path


def _split_key(key: str) -> tuple[str, str] | None:
    """Return ``(base, kind)`` for a valid state key, else None."""
    if not isinstance(key, str) or not key.startswith(KEY_PREFIX):
        return None
    base, sep, kind = key.rpartition(':')
    if not sep or base == KEY_PREFIX.rstrip(':'):
        return None
    if kind not in (*FLAG_KINDS, 'paper'):
        return None
    return base, kind


def _is_flagged(state: dict[str, str], base: str) -> bool:
    return any(state.get(f'{base}:{kind}') == '1' for kind in FLAG_KINDS)


def load_state(path: str | None = None) -> dict[str, str]:
    """Read the stored key-to-value map; a missing or corrupt file reads as empty.

    Args:
        path: Optional path override for ``paper_state.json``.

    Returns:
        Validated dictionary of stored ``arxiv-report:*`` entries.
    """
    resolved_path = _resolve_state_path(path)
    try:
        with open(resolved_path, encoding='utf-8') as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if isinstance(value, str) and _split_key(key)}


def _backup_corrupt_state(path: str) -> None:
    """Preserve an unreadable ``paper_state.json`` before overwriting it."""
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding='utf-8') as f:
            parsed = json.load(f)
        if isinstance(parsed, dict):
            return
    except json.JSONDecodeError:
        pass
    except OSError:
        return
    backup_path = f'{path}.corrupt.{int(time.time())}'
    try:
        shutil.copy2(path, backup_path)
        warnings.warn(
            f'Corrupt paper state backed up to {backup_path}',
            UserWarning,
            stacklevel=3,
        )
    except OSError:
        pass


def _save_state(state: dict[str, str], path: str) -> None:
    payload = json.dumps(state, ensure_ascii=False, indent=4, sort_keys=True)
    atomic_write_text(path, payload)


def apply_changes(
    set_items: dict[str, str],
    remove_keys: list[str],
    path: str | None = None,
) -> dict[str, str]:
    """Apply one batch of writes and return the resulting state.

    Flags are applied before snapshots so a batch that stars a paper and
    sends its snapshot together keeps both. Invalid keys are ignored, and
    snapshots of papers with no remaining flag are dropped.

    Args:
        set_items: Mapping of ``localStorage`` keys to string values to persist.
        remove_keys: List of keys to delete from the server-side store.
        path: Optional target JSON state file path override.

    Returns:
        Updated persisted state dictionary.
    """
    resolved_path = _resolve_state_path(path)
    with _lock:
        _backup_corrupt_state(resolved_path)
        state = load_state(resolved_path)
        for key in remove_keys:
            if _split_key(key):
                state.pop(key, None)
        papers = {}
        for key, value in set_items.items():
            parts = _split_key(key)
            if not parts or not isinstance(value, str) or len(value) > MAX_VALUE_CHARS:
                continue
            if parts[1] == 'paper':
                papers[key] = value
            elif value == '1':
                state[key] = value
            else:
                state.pop(key, None)
        for key, value in papers.items():
            if _is_flagged(state, key.rpartition(':')[0]):
                state[key] = value
        state = {
            key: value
            for key, value in state.items()
            if not key.endswith(':paper') or _is_flagged(state, key.rpartition(':')[0])
        }
        _save_state(state, resolved_path)

    return state


def load_starred_meta_map(
    state_path: str | None = None,
    db_path: str | None = None,
) -> dict[str, dict]:
    """Build bare-PID -> tag metadata map for currently flagged Starred snapshots.

    Backfills historical starred paper snapshots stored in ``paper_state.json``
    with live SQLite topics, celestial objects, citation links, and monotonic
    ``paper_updates`` overlays. Papers saved solely as Obsidian vault markdown
    files without a browser snapshot are tracked in ``paper_updates`` by
    ``core.paper_updates.collect_tracked_pids()`` but intentionally excluded
    from this Starred UI map.

    Args:
        state_path: Optional path to the persisted ``paper_state.json`` store.
        db_path: Optional SQLite corpus path override.

    Returns:
        Mapping from bare arXiv ID to topic/object/status/citation metadata.
    """
    state = load_state(state_path)
    snaps_by_pid: dict[str, dict] = {}
    for key, flag_value in state.items():
        if flag_value != '1':
            continue
        base, sep, kind = key.rpartition(':')
        if not sep or kind not in FLAG_KINDS:
            continue
        raw_snap = state.get(f'{base}:paper')
        if not raw_snap:
            continue
        try:
            snap = json.loads(raw_snap)
        except (ValueError, TypeError):
            continue
        if not isinstance(snap, dict):
            continue
        pid = extract_bare_arxiv_id(str(snap.get('arxivId') or ''))
        if pid:
            snaps_by_pid[pid] = snap

    if not snaps_by_pid:
        return {}

    cite_mode = config.get_citation_mode()
    citations_enabled = cite_mode != 'off'
    default_source = 'inspire' if cite_mode == 'inspire' else ('scix' if citations_enabled else '')
    objects_enabled = config.is_astro_objects_enabled()

    meta_map: dict[str, dict] = {}
    resolved_db = db_path or get_default_db_path()
    if os.path.exists(resolved_db):
        pids = list(snaps_by_pid)
        try:
            with closing(sqlite3.connect(resolved_db, timeout=5.0)) as conn:
                has_updates_table = (
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_updates'"
                    ).fetchone()
                    is not None
                )
                for batch in iter_chunks(pids, 500):
                    placeholders = ','.join('?' for _ in batch)
                    if has_updates_table:
                        rows = conn.execute(
                            f'SELECT p.pid, p.topic_slugs_json, p.objects_json, '
                            f'p.pub_status, p.status_label, '
                            f'c.bibcode, c.citation_count, c.source, '
                            f'u.latest_arxiv_id, u.latest_version, u.pub_status, '
                            f'u.status_label, u.is_withdrawn, u.journal_ref, u.doi '
                            f'FROM papers p '
                            f'LEFT JOIN citations c ON c.pid = p.pid AND c.found = 1 '
                            f'LEFT JOIN paper_updates u ON u.pid = p.pid '
                            f'WHERE p.pid IN ({placeholders})',
                            list(batch),
                        ).fetchall()
                    else:
                        rows = [
                            (*row, '', None, '', '', 0, '', '')
                            for row in conn.execute(
                                f'SELECT p.pid, p.topic_slugs_json, p.objects_json, '
                                f'p.pub_status, p.status_label, '
                                f'c.bibcode, c.citation_count, c.source '
                                f'FROM papers p LEFT JOIN citations c '
                                f'ON c.pid = p.pid AND c.found = 1 '
                                f'WHERE p.pid IN ({placeholders})',
                                list(batch),
                            ).fetchall()
                        ]
                    for (
                        pid,
                        raw_slugs,
                        raw_objs,
                        pub_status,
                        status_label,
                        bibcode,
                        cite_count,
                        cite_source,
                        upd_arxiv_id,
                        upd_version,
                        upd_status,
                        upd_label,
                        upd_withdrawn,
                        upd_jref,
                        upd_doi,
                    ) in rows:
                        clean_pid = str(pid)
                        eff_source = str(cite_source or default_source) if citations_enabled else ''
                        base_status = str(pub_status or 'submitted')
                        base_label = normalize_status_label(str(status_label or ''))
                        eff_status = base_status
                        eff_label = base_label
                        if upd_version is not None:
                            eff_status, eff_label = merge_pub_status(
                                base_status,
                                base_label,
                                'withdrawn' if upd_withdrawn else str(upd_status or 'submitted'),
                                'Withdrawn' if upd_withdrawn else str(upd_label or ''),
                            )

                        entry_meta: dict = {
                            'topics': parse_json_list(raw_slugs),
                            'objects': parse_json_list(raw_objs) if objects_enabled else [],
                            'status': eff_status,
                            'status_label': eff_label,
                            'scix_url': (
                                build_citation_url(clean_pid, str(bibcode or ''), eff_source)
                                if citations_enabled
                                else ''
                            ),
                            'citation_count': int(cite_count or 0) if citations_enabled else 0,
                            'cite_source': eff_source,
                        }
                        if upd_version is not None:
                            entry_meta['latest_version'] = int(upd_version)
                            entry_meta['latest_arxiv_id'] = str(upd_arxiv_id or '')
                            entry_meta['is_withdrawn'] = bool(upd_withdrawn)
                            if upd_jref:
                                entry_meta['journal_ref'] = str(upd_jref)
                            if upd_doi:
                                entry_meta['doi'] = str(upd_doi)
                        meta_map[clean_pid] = entry_meta
                # Also surface paper_updates for starred PIDs not yet present in papers table.
                if has_updates_table:
                    missing_pids = [pid for pid in pids if pid not in meta_map]
                    for batch in iter_chunks(missing_pids, 500):
                        placeholders = ','.join('?' for _ in batch)
                        u_rows = conn.execute(
                            f'SELECT pid, latest_arxiv_id, latest_version, pub_status, '
                            f'status_label, is_withdrawn, journal_ref, doi '
                            f'FROM paper_updates WHERE pid IN ({placeholders})',
                            list(batch),
                        ).fetchall()
                        for (
                            pid,
                            upd_arxiv_id,
                            upd_version,
                            upd_status,
                            upd_label,
                            upd_withdrawn,
                            upd_jref,
                            upd_doi,
                        ) in u_rows:
                            clean_pid = str(pid)
                            eff_status = (
                                'withdrawn' if upd_withdrawn else str(upd_status or 'submitted')
                            )
                            eff_label = (
                                'Withdrawn'
                                if upd_withdrawn
                                else normalize_status_label(str(upd_label or ''))
                            )
                            meta_map[clean_pid] = {
                                'topics': [],
                                'objects': [],
                                'status': eff_status,
                                'status_label': eff_label,
                                'scix_url': (
                                    build_citation_url(clean_pid, '', default_source)
                                    if citations_enabled
                                    else ''
                                ),
                                'citation_count': 0,
                                'cite_source': default_source,
                                'latest_version': int(upd_version or 1),
                                'latest_arxiv_id': str(upd_arxiv_id or ''),
                                'is_withdrawn': bool(upd_withdrawn),
                                'journal_ref': str(upd_jref or ''),
                                'doi': str(upd_doi or ''),
                            }
        except (sqlite3.Error, OSError) as exc:
            warnings.warn(
                f'Failed to load starred metadata from SQLite: {exc}',
                UserWarning,
                stacklevel=2,
            )

    for pid, snap in snaps_by_pid.items():
        entry = meta_map.setdefault(
            pid,
            {
                'topics': [],
                'objects': [],
                'status': 'submitted',
                'status_label': '',
                'scix_url': (
                    build_citation_url(pid, '', default_source) if citations_enabled else ''
                ),
                'citation_count': 0,
                'cite_source': default_source,
            },
        )
        zh_text = ' '.join(
            str(snap.get(field) or '') for field in ('titleZh', 'question', 'method', 'result')
        )
        en_text = ' '.join(
            str(snap.get(field) or '')
            for field in ('titleEn', 'questionEn', 'methodEn', 'resultEn')
        )
        if not entry['topics']:
            entry['topics'] = reclassify_paper_topics(
                [],
                title=str(snap.get('titleEn') or ''),
                method_tag=str(snap.get('methodTag') or ''),
                zh_text=zh_text,
            )
        if objects_enabled and not entry['objects']:
            entry['objects'] = extract_objects(f'{en_text} {zh_text}')

    return meta_map
