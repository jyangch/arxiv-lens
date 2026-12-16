"""Server-side store for per-paper starred / Obsidian state.

Report pages keep their state in browser ``localStorage`` under keys like
``arxiv-report:<date>:<arxiv id>:starred``. ``static/paper_state.js`` mirrors
those keys here so the collection survives cleared browser data. Only the
``starred`` / ``obsidian`` (plus legacy ``crafted``) flags are kept, along with
the ``paper`` snapshot of any paper that still carries a flag.
"""

from contextlib import closing, suppress
import json
import os
import sqlite3
import threading

from core import config
from core.citations import build_scix_abs_url
from core.config import REPORTS_DIR
from core.corpus import get_default_db_path
from core.fragments import extract_bare_arxiv_id
from core.io_utils import atomic_write_text, parse_json_list
from core.objects import extract_objects
from core.pub_status import normalize_status_label
from core.topics import reclassify_paper_topics

STATE_PATH = os.path.join(REPORTS_DIR, 'paper_state.json')

KEY_PREFIX = 'arxiv-report:'
FLAG_KINDS = ('starred', 'obsidian', 'crafted')
MAX_VALUE_CHARS = 64_000

_lock = threading.Lock()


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


def load_state(path: str = STATE_PATH) -> dict[str, str]:
    """Read the stored key -> value map; a missing or corrupt file reads as empty."""
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if isinstance(value, str) and _split_key(key)}


def _save_state(state: dict[str, str], path: str) -> None:
    payload = json.dumps(state, ensure_ascii=False, indent=4, sort_keys=True)
    atomic_write_text(path, payload)


def apply_changes(
    set_items: dict[str, str],
    remove_keys: list[str],
    path: str = STATE_PATH,
) -> dict[str, str]:
    """Apply one batch of writes and return the resulting state.

    Flags are applied before snapshots so a batch that stars a paper and
    sends its snapshot together keeps both. Invalid keys are ignored, and
    snapshots of papers with no remaining flag are dropped.

    Args:
        set_items: Mapping of ``localStorage`` keys to string values to persist.
        remove_keys: List of keys to delete from the server-side store.
        path: Target JSON state file path.

    Returns:
        Updated persisted state dictionary.
    """
    with _lock:
        state = load_state(path)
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
        _save_state(state, path)

    return state


def load_starred_meta_map(
    state_path: str = STATE_PATH,
    db_path: str | None = None,
) -> dict[str, dict]:
    """Build bare-PID -> tag metadata map for currently flagged papers.

    Backfills historical starred paper snapshots that predate storing topics,
    celestial objects, and SciX citation links inside ``localStorage``,
    reading from SQLite first and falling back to rule-based extraction.

    Args:
        state_path: Path to the persisted ``paper_state.json`` store.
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

    meta_map: dict[str, dict] = {}
    resolved_db = db_path or get_default_db_path()
    if os.path.exists(resolved_db):
        pids = list(snaps_by_pid)
        placeholders = ','.join('?' for _ in pids)
        with (
            suppress(sqlite3.Error, OSError),
            closing(sqlite3.connect(resolved_db, timeout=5.0)) as conn,
        ):
            rows = conn.execute(
                f'SELECT p.pid, p.topic_slugs_json, p.objects_json, '
                f'p.pub_status, p.status_label, '
                f'c.bibcode, c.citation_count, c.source '
                f'FROM papers p LEFT JOIN citations c ON c.pid = p.pid '
                f'WHERE p.pid IN ({placeholders})',
                pids,
            ).fetchall()
            for (
                pid,
                raw_slugs,
                raw_objs,
                pub_status,
                status_label,
                bibcode,
                cite_count,
                cite_source,
            ) in rows:
                clean_pid = str(pid)
                citations_enabled = config.get_citation_mode() != 'off'
                meta_map[clean_pid] = {
                    'topics': parse_json_list(raw_slugs),
                    'objects': parse_json_list(raw_objs),
                    'status': str(pub_status or 'submitted'),
                    'status_label': normalize_status_label(str(status_label or '')),
                    'scix_url': (
                        build_scix_abs_url(clean_pid, str(bibcode or ''))
                        if (citations_enabled or bibcode or cite_count)
                        else ''
                    ),
                    'citation_count': int(cite_count or 0),
                    'cite_source': str(cite_source or ('scix' if citations_enabled else '')),
                }

    citations_enabled = config.get_citation_mode() != 'off'
    for pid, snap in snaps_by_pid.items():
        entry = meta_map.setdefault(
            pid,
            {
                'topics': [],
                'objects': [],
                'scix_url': build_scix_abs_url(pid, '') if citations_enabled else '',
                'citation_count': 0,
                'cite_source': 'scix' if citations_enabled else '',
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
        if not entry['objects']:
            entry['objects'] = extract_objects(f'{en_text} {zh_text}')

    return meta_map
