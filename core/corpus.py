"""Persistent SQLite corpus storing bilingual arXiv metadata and digests."""

from contextlib import closing
import datetime
import glob
import hashlib
import json
import os
import re
import sqlite3
import time

from core import config, topics
from core.fragments import (
    extract_bare_arxiv_id,
    extract_display_arxiv_id,
    extract_fragment_from_report_html,
    get_fragments_dir,
    hash_fragment_text,
    load_fragment,
    migrate_fragment_topics,
    parse_fragment,
    save_fragment,
    validate_fragment_structure,
    validate_listing_cache_payload,
)
from core.io_utils import (
    build_report_path,
    get_cache_namespace_prefix,
    get_report_filename_prefix,
    get_report_filename_re,
    iter_chunks,
    list_report_dates,
    parse_iso_date,
    parse_json_list,
)
from core.objects import extract_objects
from core.pub_status import (
    classify_pub_status,
    is_report_number,
    merge_pub_status,
    normalize_status_label,
)

_FRAG_FILE_RE = re.compile(r'^(\d{4}-\d{2}-\d{2})\.html$')
_VERSION_RE = re.compile(r'v(\d+)$', re.IGNORECASE)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS papers (
    pid TEXT PRIMARY KEY,
    arxiv_id TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL DEFAULT '',
    title_zh TEXT NOT NULL DEFAULT '',
    authors TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    question_zh TEXT NOT NULL DEFAULT '',
    question_en TEXT NOT NULL DEFAULT '',
    method_zh TEXT NOT NULL DEFAULT '',
    method_en TEXT NOT NULL DEFAULT '',
    method_tag TEXT NOT NULL DEFAULT '',
    result_zh TEXT NOT NULL DEFAULT '',
    result_en TEXT NOT NULL DEFAULT '',
    caveat_zh TEXT NOT NULL DEFAULT '',
    caveat_en TEXT NOT NULL DEFAULT '',
    topics_json TEXT NOT NULL DEFAULT '[]',
    topic_slugs_json TEXT NOT NULL DEFAULT '[]',
    objects_json TEXT NOT NULL DEFAULT '[]',
    categories TEXT NOT NULL DEFAULT '',
    comment TEXT NOT NULL DEFAULT '',
    journal_ref TEXT NOT NULL DEFAULT '',
    doi TEXT NOT NULL DEFAULT '',
    pub_status TEXT NOT NULL DEFAULT 'submitted',
    status_label TEXT NOT NULL DEFAULT '',
    is_highlight INTEGER NOT NULL DEFAULT 0,
    highlight_zh TEXT NOT NULL DEFAULT '',
    highlight_en TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    pdf_url TEXT NOT NULL DEFAULT '',
    report_date TEXT NOT NULL DEFAULT '',
    number INTEGER NOT NULL DEFAULT 0,
    has_report INTEGER NOT NULL DEFAULT 0,
    updated_ts REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_papers_date ON papers(report_date);
CREATE INDEX IF NOT EXISTS idx_papers_method ON papers(method_tag);
CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(pub_status);
CREATE INDEX IF NOT EXISTS idx_papers_has_report ON papers(has_report);
CREATE TABLE IF NOT EXISTS citations (
    pid TEXT PRIMARY KEY,
    bibcode TEXT NOT NULL DEFAULT '',
    citation_count INTEGER NOT NULL DEFAULT 0,
    read_count INTEGER NOT NULL DEFAULT 0,
    refereed INTEGER NOT NULL DEFAULT 0,
    pub TEXT NOT NULL DEFAULT '',
    pubdate TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    found INTEGER NOT NULL DEFAULT 1,
    fetched_ts REAL NOT NULL DEFAULT 0,
    scix_checked_ts REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_citations_count ON citations(citation_count DESC);
CREATE TABLE IF NOT EXISTS paper_updates (
    pid TEXT PRIMARY KEY,
    latest_arxiv_id TEXT NOT NULL DEFAULT '',
    latest_version INTEGER NOT NULL DEFAULT 1,
    comment TEXT NOT NULL DEFAULT '',
    journal_ref TEXT NOT NULL DEFAULT '',
    doi TEXT NOT NULL DEFAULT '',
    pub_status TEXT NOT NULL DEFAULT 'submitted',
    status_label TEXT NOT NULL DEFAULT '',
    is_withdrawn INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    checked_ts REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_paper_updates_checked ON paper_updates(checked_ts);
CREATE TABLE IF NOT EXISTS report_sync (
    report_date TEXT PRIMARY KEY,
    fragment_sha256 TEXT NOT NULL DEFAULT '',
    pids_json TEXT NOT NULL DEFAULT '[]',
    raw_sha256 TEXT NOT NULL DEFAULT '',
    synced_ts REAL NOT NULL DEFAULT 0
);
"""


def get_default_db_path() -> str:
    """Return the resolved SQLite corpus path under ``ARXIV_DATA_DIR``."""
    return os.path.join(config.ARXIV_DATA_DIR, 'papers.db')


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection and ensure corpus schema exists.

    Args:
        db_path: Optional override path for the SQLite file.

    Returns:
        Configured ``sqlite3.Connection`` with ``sqlite3.Row`` row factory.
    """
    resolved = db_path or get_default_db_path()
    os.makedirs(os.path.dirname(resolved) or '.', exist_ok=True)
    conn = sqlite3.connect(resolved, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.executescript(_SCHEMA_SQL)
    existing_cols = {row['name'] for row in conn.execute('PRAGMA table_info(papers)').fetchall()}
    for col in ('question_en', 'method_en', 'result_en', 'caveat_en', 'highlight_en'):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE papers ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
    cite_cols = {row['name'] for row in conn.execute('PRAGMA table_info(citations)').fetchall()}
    if 'scix_checked_ts' not in cite_cols:
        conn.execute('ALTER TABLE citations ADD COLUMN scix_checked_ts REAL NOT NULL DEFAULT 0')
    return conn


def _connect_readonly(db_path: str | None = None) -> sqlite3.Connection | None:
    """Open a checkpointed corpus without creating SQLite sidecars.

    Immutable reads ignore WAL frames. Decline verification while a nonempty
    WAL exists instead of reading a stale main file or touching shared memory.
    """

    resolved = db_path or get_default_db_path()
    if not os.path.isfile(resolved):
        return None
    abs_path = os.path.realpath(resolved)
    try:
        if os.path.getsize(f'{abs_path}-wal') > 0:
            return None
    except FileNotFoundError:
        pass
    except OSError:
        return None

    uri_path = abs_path.replace('%', '%25').replace('?', '%3F').replace('#', '%23')
    conn = sqlite3.connect(f'file:{uri_path}?mode=ro&immutable=1', uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row

    return conn


def _build_cache_filename_res(
    categories: tuple[str, ...] | None = None,
) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """Build listing and window cache regexes scoped strictly to ``categories``."""
    ns = re.escape(get_cache_namespace_prefix(categories))
    return (
        re.compile(rf'^arxiv_{ns}listing_(\d{{8}})\.json$'),
        re.compile(rf'^arxiv_{ns}\d{{8}}T\d{{4}}_(\d{{8}})T\d{{4}}\.json$'),
    )


def infer_listing_date_from_cache_filename(
    filename: str,
    *,
    active_only: bool = False,
) -> str | None:
    """Infer the arXiv announcement date ``YYYY-MM-DD`` from a cache filename.

    Supports both ``arxiv_[<slug>_]listing_YYYYMMDD.json`` and legacy
    ``arxiv_[<slug>_]YYYYMMDDTHHMM_YYYYMMDDTHHMM.json`` filenames.

    Args:
        filename: Cache basename (or full path).
        active_only: When True, accept only filenames matching the active
            ``config.ARXIV_CATEGORIES`` namespace prefix.

    Returns:
        Announcement date formatted as ``YYYY-MM-DD``, or ``None``.
    """
    base = os.path.basename(filename)
    if active_only:
        listing_re, window_re = _build_cache_filename_res()
    else:
        listing_re = re.compile(r'^arxiv_(?:[A-Za-z0-9_]+_)?listing_(\d{8})\.json$')
        window_re = re.compile(r'^arxiv_(?:[A-Za-z0-9_]+_)?\d{8}T\d{4}_(\d{8})T\d{4}\.json$')

    m_list = listing_re.match(base)
    if m_list:
        try:
            day = datetime.datetime.strptime(m_list.group(1), '%Y%m%d').date()
        except ValueError:
            return None
        return day.isoformat()
    m_win = window_re.match(base)
    if m_win:
        try:
            end_day = datetime.datetime.strptime(m_win.group(1), '%Y%m%d').date()
        except ValueError:
            return None
        delta = 3 if end_day.weekday() == 4 else 1
        return (end_day + datetime.timedelta(days=delta)).isoformat()
    return None


def _parse_version(disp_id: str) -> int:
    match = _VERSION_RE.search(disp_id or '')
    return int(match.group(1)) if match else 1


def _resolve_monotonic_version(
    existing_arxiv_id: str,
    existing_version: int,
    incoming_arxiv_id: str,
    incoming_version: int,
) -> tuple[str, int]:
    """Return ``(arxiv_id, version)`` without downgrading a newer stored version."""
    if existing_version > incoming_version:
        return (existing_arxiv_id or incoming_arxiv_id, existing_version)
    if incoming_version > existing_version:
        return (incoming_arxiv_id or existing_arxiv_id, incoming_version)
    if existing_arxiv_id and _VERSION_RE.search(existing_arxiv_id):
        if incoming_arxiv_id and _VERSION_RE.search(incoming_arxiv_id):
            return (incoming_arxiv_id, incoming_version)
        return (existing_arxiv_id, existing_version)
    return (incoming_arxiv_id or existing_arxiv_id, incoming_version)


def _upsert_raw_with_conn(
    conn: sqlite3.Connection,
    papers: list[dict],
    listing_date: str,
) -> int:
    now_ts = time.time()
    count = 0
    for paper in papers:
        if not isinstance(paper, dict):
            continue
        url = str(paper.get('url') or '').strip()
        pid = extract_bare_arxiv_id(url) or extract_bare_arxiv_id(str(paper.get('pdf_url') or ''))
        if not pid:
            continue
        disp_id = extract_display_arxiv_id(url) or pid
        version = _parse_version(disp_id)
        title = str(paper.get('title') or '').strip()
        authors = str(paper.get('authors') or '').strip()
        summary = str(paper.get('summary') or '').strip()
        raw_cats = paper.get('categories') or []
        categories = (
            ' '.join(str(cat).strip() for cat in raw_cats if str(cat).strip())
            if isinstance(raw_cats, list)
            else str(raw_cats).strip()
        )
        comment = str(paper.get('comment') or '').strip()
        raw_jref = str(paper.get('journal_ref') or '').strip()
        journal_ref = '' if is_report_number(raw_jref) else raw_jref
        doi = str(paper.get('doi') or '').strip()
        pdf_url = str(paper.get('pdf_url') or '').strip() or f'https://arxiv.org/pdf/{disp_id}'

        existing = conn.execute(
            'SELECT pid, arxiv_id, version, url, pdf_url, title, authors, summary, categories, '
            'comment, journal_ref, doi, pub_status, status_label, '
            'title_zh, question_zh, question_en, result_zh, result_en, '
            'has_report, report_date '
            'FROM papers WHERE pid = ?',
            (pid,),
        ).fetchone()

        existing_ver = int(existing['version'] or 1) if existing else 0
        incoming_is_older = bool(existing and existing_ver > version)

        if incoming_is_older:
            # older-version cache replay must not overwrite newer version's metadata
            effective_title = str(existing['title'] or '') or title
            effective_authors = str(existing['authors'] or '') or authors
            effective_summary = str(existing['summary'] or '') or summary
            effective_categories = str(existing['categories'] or '') or categories
            effective_comment = str(existing['comment'] or '') or comment
            existing_jref = str(existing['journal_ref'] or '').strip()
            clean_existing_jref = '' if is_report_number(existing_jref) else existing_jref
            effective_jref = clean_existing_jref or journal_ref
            effective_doi = str(existing['doi'] or '') or doi
        else:
            effective_title = title or (str(existing['title'] or '') if existing else '')
            effective_authors = authors or (str(existing['authors'] or '') if existing else '')
            effective_summary = summary or (str(existing['summary'] or '') if existing else '')
            effective_categories = categories or (
                str(existing['categories'] or '') if existing else ''
            )
            effective_comment = comment or (str(existing['comment'] or '') if existing else '')
            existing_jref = str(existing['journal_ref'] or '').strip() if existing else ''
            effective_jref = journal_ref or (
                '' if is_report_number(existing_jref) else existing_jref
            )
            effective_doi = doi or (str(existing['doi'] or '') if existing else '')

        raw_status, raw_label = classify_pub_status(
            effective_comment, effective_jref, effective_doi
        )
        classified_status = 'submitted' if raw_status == 'preprint' else raw_status
        if existing:
            pub_status, status_label = merge_pub_status(
                str(existing['pub_status'] or 'submitted'),
                str(existing['status_label'] or ''),
                classified_status,
                raw_label,
            )
        else:
            pub_status, status_label = classified_status, normalize_status_label(raw_label)

        obj_sources = [effective_title, effective_summary]
        if existing:
            obj_sources.extend(
                [
                    existing['title_zh'],
                    existing['question_zh'],
                    existing['question_en'],
                    existing['result_zh'],
                    existing['result_en'],
                ]
            )
        objects = extract_objects('\n'.join(part for part in obj_sources if part))
        objects_json = json.dumps(objects, ensure_ascii=False)

        if existing:
            eff_disp_id, eff_version = _resolve_monotonic_version(
                str(existing['arxiv_id'] or ''),
                existing_ver,
                disp_id,
                version,
            )
            eff_url = (
                str(existing['url'] or '')
                if incoming_is_older and existing['url']
                else (url or str(existing['url'] or ''))
            )
            eff_pdf_url = (
                str(existing['pdf_url'] or '')
                if incoming_is_older and existing['pdf_url']
                else (pdf_url or str(existing['pdf_url'] or ''))
            )
            target_date = (
                existing['report_date']
                if existing['has_report'] or not listing_date
                else listing_date
            )
            conn.execute(
                """
                UPDATE papers SET
                    arxiv_id = ?, version = ?,
                    title = ?,
                    authors = ?,
                    summary = ?,
                    categories = ?,
                    comment = ?,
                    journal_ref = ?,
                    doi = ?,
                    pub_status = ?, status_label = ?,
                    url = CASE WHEN ? != '' THEN ? ELSE url END,
                    pdf_url = CASE WHEN ? != '' THEN ? ELSE pdf_url END,
                    objects_json = ?,
                    report_date = ?,
                    updated_ts = ?
                WHERE pid = ?
                """,
                (
                    eff_disp_id,
                    eff_version,
                    effective_title,
                    effective_authors,
                    effective_summary,
                    effective_categories,
                    effective_comment,
                    effective_jref,
                    effective_doi,
                    pub_status,
                    status_label,
                    eff_url,
                    eff_url,
                    eff_pdf_url,
                    eff_pdf_url,
                    objects_json,
                    target_date,
                    now_ts,
                    pid,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO papers (
                    pid, arxiv_id, version, title, authors, summary,
                    objects_json, categories, comment, journal_ref, doi,
                    pub_status, status_label, url, pdf_url, report_date,
                    has_report, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    pid,
                    disp_id,
                    version,
                    title,
                    authors,
                    summary,
                    objects_json,
                    categories,
                    comment,
                    journal_ref,
                    doi,
                    pub_status,
                    status_label,
                    url or f'https://arxiv.org/abs/{disp_id}',
                    pdf_url,
                    listing_date,
                    now_ts,
                ),
            )
        count += 1
    return count


def _apply_digest_with_conn(
    conn: sqlite3.Connection,
    report_date: str,
    fragment_html: str,
) -> int:
    parsed = parse_fragment(fragment_html)
    now_ts = time.time()
    count = 0
    seen_pids_in_report: set[str] = set()
    for item in parsed['items'].values():
        pid = item.get('pid') or ''
        if not pid or pid in seen_pids_in_report:
            continue
        seen_pids_in_report.add(pid)
        existing = conn.execute(
            'SELECT pid, arxiv_id, version, title, summary, authors, comment, journal_ref, doi, '
            'pub_status, status_label, url, report_date, number, has_report '
            'FROM papers WHERE pid = ?',
            (pid,),
        ).fetchone()

        title_en = (existing['title'] if existing and existing['title'] else '') or item['title_en']
        summary = existing['summary'] if existing else ''
        authors = (existing['authors'] if existing and existing['authors'] else '') or item[
            'authors'
        ]
        url = item['url'] or (existing['url'] if existing else '') or f'https://arxiv.org/abs/{pid}'
        disp_id = item['arxiv_id'] or pid
        version = _parse_version(disp_id)

        has_arxiv_meta = bool(
            existing
            and (
                (existing['comment'] or '').strip()
                or (existing['journal_ref'] or '').strip()
                or (existing['doi'] or '').strip()
            )
        )
        if has_arxiv_meta:
            raw_st, raw_label = classify_pub_status(
                existing['comment'] or '',
                existing['journal_ref'] or '',
                existing['doi'] or '',
            )
            classified_status = 'submitted' if raw_st == 'preprint' else raw_st
            pub_status, status_label = merge_pub_status(
                str(existing['pub_status'] or 'submitted'),
                str(existing['status_label'] or ''),
                classified_status,
                raw_label,
            )
        else:
            item_status = item['status']
            item_label = normalize_status_label(item['status_label'])
            if existing:
                pub_status, status_label = merge_pub_status(
                    str(existing['pub_status'] or 'submitted'),
                    str(existing['status_label'] or ''),
                    item_status,
                    item_label,
                )
            else:
                pub_status, status_label = item_status, item_label

        question_en = item.get('question_en', '')
        method_en = item.get('method_en', '')
        result_en = item.get('result_en', '')
        caveat_en = item.get('caveat_en', '')
        highlight_en = item.get('highlight_en', '')

        objects = extract_objects(
            '\n'.join(
                s
                for s in (
                    title_en,
                    summary,
                    item['title_zh'],
                    item['question_zh'],
                    question_en,
                    item['result_zh'],
                    result_en,
                )
                if s
            )
        )

        topics_json = json.dumps(item['topics'], ensure_ascii=False)
        slugs_json = json.dumps(item['topic_slugs'], ensure_ascii=False)
        objects_json = json.dumps(objects, ensure_ascii=False)

        if existing:
            existing_ver = int(existing['version'] or 1)
            eff_disp_id, eff_version = _resolve_monotonic_version(
                str(existing['arxiv_id'] or ''),
                existing_ver,
                disp_id,
                version,
            )
            keep_first_report = bool(
                existing['has_report']
                and existing['report_date']
                and existing['report_date'] < report_date
            )
            eff_url = (
                str(existing['url'] or '') if existing_ver > version and existing['url'] else url
            )
            if keep_first_report:
                # preserve original digest date, number, and bilingual text; only bump higher version
                conn.execute(
                    """
                    UPDATE papers SET
                        arxiv_id = CASE WHEN ? != '' THEN ? ELSE arxiv_id END,
                        version = ?,
                        url = CASE WHEN ? != '' THEN ? ELSE url END,
                        updated_ts = ?
                    WHERE pid = ?
                    """,
                    (
                        eff_disp_id,
                        eff_disp_id,
                        eff_version,
                        eff_url,
                        eff_url,
                        now_ts,
                        pid,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE papers SET
                        arxiv_id = CASE WHEN ? != '' THEN ? ELSE arxiv_id END,
                        version = ?,
                        title = CASE WHEN title = '' THEN ? ELSE title END,
                        title_zh = ?,
                        authors = CASE WHEN authors = '' THEN ? ELSE authors END,
                        question_zh = ?,
                        question_en = ?,
                        method_zh = ?,
                        method_en = ?,
                        method_tag = ?,
                        result_zh = ?,
                        result_en = ?,
                        caveat_zh = ?,
                        caveat_en = ?,
                        topics_json = ?,
                        topic_slugs_json = ?,
                        objects_json = ?,
                        pub_status = ?,
                        status_label = ?,
                        is_highlight = ?,
                        highlight_zh = ?,
                        highlight_en = ?,
                        url = CASE WHEN ? != '' THEN ? ELSE url END,
                        report_date = ?,
                        number = ?,
                        has_report = 1,
                        updated_ts = ?
                    WHERE pid = ?
                    """,
                    (
                        eff_disp_id,
                        eff_disp_id,
                        eff_version,
                        title_en,
                        item['title_zh'],
                        authors,
                        item['question_zh'],
                        question_en,
                        item['method_zh'],
                        method_en,
                        item['method_tag'],
                        item['result_zh'],
                        result_en,
                        item['caveat_zh'],
                        caveat_en,
                        topics_json,
                        slugs_json,
                        objects_json,
                        pub_status,
                        status_label,
                        item['is_highlight'],
                        item['highlight_zh'],
                        highlight_en,
                        eff_url,
                        eff_url,
                        report_date,
                        item['number'],
                        now_ts,
                        pid,
                    ),
                )
        else:
            conn.execute(
                """
                INSERT INTO papers (
                    pid, arxiv_id, version, title, title_zh, authors,
                    question_zh, question_en, method_zh, method_en, method_tag,
                    result_zh, result_en, caveat_zh, caveat_en,
                    topics_json, topic_slugs_json, objects_json,
                    pub_status, status_label, is_highlight, highlight_zh, highlight_en,
                    url, pdf_url, report_date, number, has_report, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    pid,
                    disp_id,
                    version,
                    title_en,
                    item['title_zh'],
                    authors,
                    item['question_zh'],
                    question_en,
                    item['method_zh'],
                    method_en,
                    item['method_tag'],
                    item['result_zh'],
                    result_en,
                    item['caveat_zh'],
                    caveat_en,
                    topics_json,
                    slugs_json,
                    objects_json,
                    pub_status,
                    status_label,
                    item['is_highlight'],
                    item['highlight_zh'],
                    highlight_en,
                    url,
                    f'https://arxiv.org/pdf/{disp_id}',
                    report_date,
                    item['number'],
                    now_ts,
                ),
            )
        count += 1
    return count


def upsert_raw_papers(
    papers: list[dict],
    listing_date: str,
    db_path: str | None = None,
) -> int:
    """Insert or refresh fetched English arXiv paper metadata.

    Args:
        papers: Raw paper dicts returned by ``core.fetcher``.
        listing_date: Announcement date formatted as ``YYYY-MM-DD``.
        db_path: Optional SQLite corpus path override.

    Returns:
        Number of paper records inserted or updated.
    """
    with closing(connect(db_path)) as conn:
        count = _upsert_raw_with_conn(conn, papers, listing_date)
        conn.commit()
    return count


def _hash_fragment_text(fragment_html: str) -> str:
    return hash_fragment_text(fragment_html)


def _hash_raw_papers(papers: list[dict] | None) -> str:
    if not papers:
        return ''
    canonical = []
    for paper in papers:
        if not isinstance(paper, dict):
            continue
        pid = extract_bare_arxiv_id(str(paper.get('url') or ''))
        if not pid:
            continue
        canonical.append(
            (
                pid,
                str(paper.get('title') or '').strip(),
                str(paper.get('summary') or '').strip(),
            )
        )
    if not canonical:
        return ''
    canonical.sort(key=lambda row: row[0])
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    ).hexdigest()


def _extract_ordered_card_pairs(
    fragment_html: str,
) -> tuple[list[list[object]], dict[str, set[int]]]:
    """Return deduplicated ``[[pid, first_num], ...]`` and ``{pid: {all_card_nums}}``."""
    parsed = parse_fragment(fragment_html)
    ordered_pairs: list[list[object]] = []
    nums_by_pid: dict[str, set[int]] = {}
    for item in parsed['items'].values():
        pid = str(item.get('pid') or '').strip()
        if not pid:
            continue
        num = int(item.get('number') or 0)
        if pid not in nums_by_pid:
            ordered_pairs.append([pid, num])
            nums_by_pid[pid] = {num}
        else:
            nums_by_pid[pid].add(num)
    return ordered_pairs, nums_by_pid


def _record_report_sync_with_conn(
    conn: sqlite3.Connection,
    report_date: str,
    fragment_html: str,
    *,
    raw_papers: list[dict] | None = None,
) -> None:
    """Persist the synced fragment/raw content fingerprint for ``report_date``."""
    ordered_pairs, _ = _extract_ordered_card_pairs(fragment_html)
    frag_sha = _hash_fragment_text(fragment_html)
    raw_sha = _hash_raw_papers(raw_papers)
    now_ts = time.time()
    conn.execute(
        """
        INSERT INTO report_sync (report_date, fragment_sha256, pids_json, raw_sha256, synced_ts)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(report_date) DO UPDATE SET
            fragment_sha256 = excluded.fragment_sha256,
            pids_json = excluded.pids_json,
            raw_sha256 = CASE
                WHEN excluded.raw_sha256 != '' THEN excluded.raw_sha256
                ELSE report_sync.raw_sha256
            END,
            synced_ts = excluded.synced_ts
        """,
        (
            report_date,
            frag_sha,
            json.dumps(ordered_pairs, ensure_ascii=False, separators=(',', ':')),
            raw_sha,
            now_ts,
        ),
    )


def apply_report_digest(
    report_date: str,
    fragment_html: str,
    db_path: str | None = None,
) -> int:
    """Parse a report HTML fragment and store its bilingual digest fields.

    Args:
        report_date: Report date formatted as ``YYYY-MM-DD``.
        fragment_html: Clean body HTML fragment for ``report_date``.
        db_path: Optional SQLite corpus path override.

    Returns:
        Number of digested paper items synced to SQLite.
    """
    with closing(connect(db_path)) as conn:
        count = _apply_digest_with_conn(conn, report_date, fragment_html)
        _record_report_sync_with_conn(conn, report_date, fragment_html)
        conn.commit()
    return count


def sync_daily_report(
    report_date: str,
    papers: list[dict],
    fragment_html: str,
    db_path: str | None = None,
) -> None:
    """Sync both raw fetched papers and LLM bilingual digest for one report date.

    Args:
        report_date: Report date formatted as ``YYYY-MM-DD``.
        papers: Raw paper dicts returned by ``core.fetcher``.
        fragment_html: Clean body HTML fragment for ``report_date``.
        db_path: Optional SQLite corpus path override.
    """
    with closing(connect(db_path)) as conn:
        _upsert_raw_with_conn(conn, papers, report_date)
        _apply_digest_with_conn(conn, report_date, fragment_html)
        _record_report_sync_with_conn(conn, report_date, fragment_html, raw_papers=papers)
        conn.commit()


def _load_validated_listing_cache(
    report_date: str, reports_dir: str
) -> tuple[list[dict] | None, bool]:
    """Return ``(validated_papers, is_authoritative_schema_v2)`` for ``report_date``."""
    parsed = parse_iso_date(report_date)
    if parsed is None:
        return (None, False)
    ns = get_cache_namespace_prefix()
    cache_path = os.path.join(reports_dir, '.cache', f'arxiv_{ns}listing_{parsed:%Y%m%d}.json')
    if not os.path.isfile(cache_path):
        return (None, False)
    try:
        with open(cache_path, encoding='utf-8') as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return (None, False)
    papers = validate_listing_cache_payload(raw, report_date)
    return (papers, bool(papers is not None and isinstance(raw, dict)))


def _load_disk_report_fragment(report_date: str, reports_dir: str) -> tuple[str | None, bool]:
    """Return ``(fragment_html, is_empty_stub)`` for ``report_date`` on disk.

    Returns ``(None, False)`` when neither fragment nor report HTML exists,
    when a saved fragment file is empty/truncated, or when report HTML is
    malformed or truncated.
    """
    loaded = load_fragment(report_date, reports_dir)
    if loaded is not None:
        if not loaded[0].strip():
            return (None, False)
        return (loaded[0], False)
    report_path = build_report_path(report_date, reports_dir)
    if not os.path.isfile(report_path):
        return (None, False)
    try:
        with open(report_path, encoding='utf-8-sig') as f:
            full_html = f.read()
    except OSError:
        return (None, False)
    if not full_html.strip():
        return (None, False)
    try:
        frag_html, _ = extract_fragment_from_report_html(full_html)
        return (frag_html, False)
    except ValueError:
        lower = full_html.lower()
        if 'paper-item' in lower:
            return (None, False)
        if ('<html' in lower or '<body' in lower) and '</html>' not in lower:
            return (None, False)
        return ('', True)


def _has_reported_rows_readonly(report_date: str, db_path: str | None) -> bool:
    """Protect empty reports when rows exist or the corpus cannot be verified."""
    conn = _connect_readonly(db_path)
    if conn is None:
        return os.path.isfile(db_path or get_default_db_path())
    try:
        with closing(conn):
            tables = {
                row['name']
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if 'papers' not in tables:
                return False
            row = conn.execute(
                'SELECT 1 FROM papers WHERE report_date = ? AND has_report = 1 LIMIT 1',
                (report_date,),
            ).fetchone()
            return row is not None
    except sqlite3.Error:
        return True


def _preserves_report_members(
    conn: sqlite3.Connection, report_date: str, expected_pids: set[str], has_extra_rows: bool
) -> bool:
    """Protect prior membership when no authoritative listing is available."""

    previous = conn.execute(
        'SELECT pids_json FROM report_sync WHERE report_date = ?', (report_date,)
    ).fetchone()
    if previous is None:
        return not has_extra_rows

    pairs = json.loads(previous['pids_json'])

    return isinstance(pairs, list) and all(
        isinstance(pair, list)
        and len(pair) == 2
        and isinstance(pair[0], str)
        and pair[0] in expected_pids
        for pair in pairs
    )


def verify_report_sync(
    report_date: str,
    reports_dir: str | None = None,
    db_path: str | None = None,
    *,
    repair: bool = False,
) -> tuple[bool, bool]:
    """Verify (and optionally repair) full SQLite sync integrity for ``report_date``.

    Validates fragment structure (balanced ``.paper-item`` blocks, valid PIDs,
    no dangling index/highlight links, and cache completeness) before touching
    SQLite. When ``repair=False``, opens the database in strict read-only URI
    mode with zero disk writes. When ``repair=True``, verifies repaired rows
    inside the transaction before committing.

    Args:
        report_date: Report date formatted as ``YYYY-MM-DD``.
        reports_dir: Reports directory (defaults to ``config.REPORTS_DIR``).
        db_path: Optional SQLite corpus path override.
        repair: When True, attempt atomic repair from disk fragment and
            validated listing cache before re-verifying and committing.

    Returns:
        Tuple ``(is_synced, did_repair)``.
    """
    target_reports = config.REPORTS_DIR if reports_dir is None else reports_dir
    frag_html, is_empty_stub = _load_disk_report_fragment(report_date, target_reports)
    if is_empty_stub:
        if _has_reported_rows_readonly(report_date, db_path):
            return (False, False)
        return (True, False)
    if frag_html is None:
        return (False, False)

    is_struct_valid, parsed = validate_fragment_structure(frag_html)
    if not is_struct_valid:
        return (False, False)

    ordered_pairs: list[list[object]] = []
    nums_by_pid: dict[str, set[int]] = {}
    for item in parsed['items'].values():
        pid = str(item.get('pid') or '').strip()
        num = int(item.get('number') or 0)
        if pid not in nums_by_pid:
            ordered_pairs.append([pid, num])
            nums_by_pid[pid] = {num}
        else:
            nums_by_pid[pid].add(num)

    if not ordered_pairs:
        if not frag_html.strip() or _has_reported_rows_readonly(report_date, db_path):
            return (False, False)
        return (True, False)

    expected_pids = {str(pair[0]) for pair in ordered_pairs}
    disk_frag_sha = _hash_fragment_text(frag_html)
    expected_pids_json = json.dumps(ordered_pairs, ensure_ascii=False, separators=(',', ':'))
    raw_cached, is_schema_v2_cache = _load_validated_listing_cache(report_date, target_reports)
    if raw_cached and is_schema_v2_cache:
        cached_pids = {extract_bare_arxiv_id(str(item.get('url') or '')) for item in raw_cached} - {
            ''
        }
        if cached_pids and not (cached_pids <= expected_pids):
            return (False, False)
    disk_raw_sha = _hash_raw_papers(raw_cached)

    def _check_conn(conn: sqlite3.Connection) -> tuple[bool, bool]:
        tables = {
            row['name']
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if 'papers' not in tables:
            return (False, False)

        has_sync_table = 'report_sync' in tables
        sync_row = (
            conn.execute(
                'SELECT fragment_sha256, pids_json, raw_sha256 '
                'FROM report_sync WHERE report_date = ?',
                (report_date,),
            ).fetchone()
            if has_sync_table
            else None
        )
        has_sync_row = sync_row is not None
        if sync_row is not None:
            if (
                str(sync_row['fragment_sha256'] or '') != disk_frag_sha
                or str(sync_row['pids_json'] or '') != expected_pids_json
            ):
                return (False, True)
            if disk_raw_sha and str(sync_row['raw_sha256'] or '') != disk_raw_sha:
                return (False, True)

        paper_cols = {row['name'] for row in conn.execute('PRAGMA table_info(papers)').fetchall()}
        opt_cols = [
            col
            for col in ('question_zh', 'question_en', 'result_zh', 'result_en')
            if col in paper_cols
        ]
        select_cols = ', '.join(
            ['pid', 'version', 'has_report', 'report_date', 'number', 'summary', *opt_cols]
        )

        found: dict[str, dict] = {}
        for batch in iter_chunks(list(expected_pids), 500):
            placeholders = ','.join('?' for _ in batch)
            rows = conn.execute(
                f'SELECT {select_cols} FROM papers WHERE pid IN ({placeholders})',
                list(batch),
            ).fetchall()
            for row in rows:
                found[str(row['pid'])] = dict(row)

        for pid, valid_nums in nums_by_pid.items():
            row = found.get(pid)
            if row is None or int(row.get('has_report') or 0) != 1:
                return (False, has_sync_row)
            row_date = str(row.get('report_date') or '')
            if not row_date or row_date > report_date:
                return (False, has_sync_row)
            row_num = int(row.get('number') or 0)
            if row_date == report_date and row_num not in valid_nums:
                return (False, has_sync_row)
            if not has_sync_row and row_date == report_date:
                card_item = parsed['items'].get(row_num)
                if card_item is not None:
                    for col in opt_cols:
                        expected_val = str(card_item.get(col) or '').strip()
                        if expected_val and str(row.get(col) or '').strip() != expected_val:
                            return (False, False)

        # reverse check: no stale reported rows left attached to report_date
        extra_rows = conn.execute(
            'SELECT pid FROM papers WHERE report_date = ? AND has_report = 1',
            (report_date,),
        ).fetchall()
        for row in extra_rows:
            if str(row['pid']) not in expected_pids:
                return (False, has_sync_row)

        # always verify raw summary consistency against validated cache when available
        if raw_cached:
            for item in raw_cached:
                url = str(item.get('url') or '').strip()
                pid = extract_bare_arxiv_id(url)
                cached_ver = _parse_version(extract_display_arxiv_id(url) or pid)
                cached_summary = str(item.get('summary') or '').strip()
                if pid in found and cached_summary:
                    db_ver = int(found[pid].get('version') or 1)
                    db_summary = str(found[pid].get('summary') or '').strip()
                    if cached_ver >= db_ver and db_summary != cached_summary:
                        return (False, has_sync_row)

        return (True, has_sync_row)

    try:
        if not repair:
            ro_conn = _connect_readonly(db_path)
            if ro_conn is None:
                return (False, False)
            with closing(ro_conn):
                synced, _ = _check_conn(ro_conn)
                return (synced, False)

        with closing(connect(db_path)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            synced, has_sync_row = _check_conn(conn)
            if synced:
                if not has_sync_row:
                    _record_report_sync_with_conn(
                        conn, report_date, frag_html, raw_papers=raw_cached
                    )
                    conn.commit()
                return (True, False)

            # clear stale reverse-extra rows that belonged to an earlier version of this date
            extra_rows = conn.execute(
                'SELECT pid FROM papers WHERE report_date = ? AND has_report = 1',
                (report_date,),
            ).fetchall()
            stale_pids = [str(r['pid']) for r in extra_rows if str(r['pid']) not in expected_pids]
            if not is_schema_v2_cache and not _preserves_report_members(
                conn, report_date, expected_pids, bool(stale_pids)
            ):
                return (False, False)
            if stale_pids:
                for batch in iter_chunks(stale_pids, 500):
                    placeholders = ','.join('?' for _ in batch)
                    conn.execute(
                        f'UPDATE papers SET has_report = 0, report_date = "", number = 0 '
                        f'WHERE report_date = ? AND pid IN ({placeholders})',
                        [report_date, *batch],
                    )
            if raw_cached:
                _upsert_raw_with_conn(conn, raw_cached, report_date)
            _apply_digest_with_conn(conn, report_date, frag_html)
            _record_report_sync_with_conn(conn, report_date, frag_html, raw_papers=raw_cached)
            # verify repaired state inside the transaction before committing
            ok, _ = _check_conn(conn)
            if not ok:
                conn.rollback()
                return (False, False)
            conn.commit()
            return (True, True)
    except (sqlite3.Error, OSError, ValueError):
        return (False, False)


def verify_all_reports_synced(
    reports_dir: str | None = None,
    db_path: str | None = None,
    *,
    repair: bool = False,
) -> list[str]:
    """Verify SQLite sync across every dated report/fragment in ``reports_dir``.

    Args:
        reports_dir: Reports directory (defaults to ``config.REPORTS_DIR``).
        db_path: Optional SQLite corpus path override.
        repair: When True, attempt in-place repair for any unsynced dates.

    Returns:
        Sorted list of dates that remain unsynced (empty when fully consistent).
    """
    target_reports = config.REPORTS_DIR if reports_dir is None else reports_dir
    dates = set(list_report_dates(target_reports))
    frag_dir = get_fragments_dir(target_reports)
    if os.path.isdir(frag_dir):
        for fname in os.listdir(frag_dir):
            match = _FRAG_FILE_RE.match(fname)
            if match:
                dates.add(match.group(1))
    unsynced: list[str] = []
    for report_date in sorted(dates):
        ok, _ = verify_report_sync(report_date, target_reports, db_path, repair=repair)
        if not ok:
            unsynced.append(report_date)
    return unsynced


def bootstrap_corpus(
    reports_dir: str | None = None,
    cache_dir: str | None = None,
    db_path: str | None = None,
    extract_fragments: bool = True,
) -> dict[str, int]:
    """Import active-category JSON caches and daily reports/fragments into SQLite.

    Args:
        reports_dir: Root directory containing daily HTML reports and fragments
            (defaults to ``config.REPORTS_DIR``).
        cache_dir: Directory containing arXiv JSON caches (defaults to
            ``<reports_dir>/.cache``).
        db_path: Override SQLite database path.
        extract_fragments: If True, write extracted ``fragments/<date>.html``
            files when bootstrapping from full report HTMLs.

    Returns:
        Summary count dict with keys ``cache_files``, ``reports``,
        ``fragments_extracted``, ``total_papers``, and ``digest_papers``.
    """
    target_reports = config.REPORTS_DIR if reports_dir is None else reports_dir
    resolved_cache = cache_dir or os.path.join(target_reports, '.cache')
    cache_files = 0
    reports = 0
    fragments_extracted = 0

    with closing(connect(db_path)) as conn:
        raw_by_date: dict[str, list[dict]] = {}
        if os.path.isdir(resolved_cache):
            for path in sorted(glob.glob(os.path.join(resolved_cache, '*.json'))):
                listing_date = infer_listing_date_from_cache_filename(path, active_only=True)
                if not listing_date:
                    continue
                try:
                    with open(path, encoding='utf-8') as f:
                        data = json.load(f)
                except (OSError, json.JSONDecodeError):
                    continue
                cached_items = validate_listing_cache_payload(data, listing_date)
                if cached_items:
                    _upsert_raw_with_conn(conn, cached_items, listing_date)
                    raw_by_date[listing_date] = cached_items
                    cache_files += 1

        seen_dates: set[str] = set()
        prefix = get_report_filename_prefix()
        name_re = get_report_filename_re()
        report_pattern = os.path.join(target_reports, f'{prefix}*.html')
        for path in sorted(glob.glob(report_pattern)):
            match = name_re.fullmatch(os.path.basename(path))
            if not match:
                continue
            date_str = match.group(1)
            seen_dates.add(date_str)
            loaded = load_fragment(date_str, target_reports)
            if loaded is not None:
                frag_html, _ = loaded
            else:
                try:
                    with open(path, encoding='utf-8-sig') as f:
                        full_html = f.read()
                    frag_html, provider = extract_fragment_from_report_html(full_html)
                except (OSError, ValueError):
                    continue
                if extract_fragments:
                    save_fragment(date_str, frag_html, provider, target_reports)
                    fragments_extracted += 1
            _apply_digest_with_conn(conn, date_str, frag_html)
            _record_report_sync_with_conn(
                conn, date_str, frag_html, raw_papers=raw_by_date.get(date_str)
            )
            reports += 1

        frag_dir = get_fragments_dir(target_reports)
        if os.path.isdir(frag_dir):
            for path in sorted(glob.glob(os.path.join(frag_dir, '*.html'))):
                m_f = _FRAG_FILE_RE.match(os.path.basename(path))
                if not m_f or m_f.group(1) in seen_dates:
                    continue
                loaded = load_fragment(m_f.group(1), target_reports)
                if loaded is not None:
                    _apply_digest_with_conn(conn, m_f.group(1), loaded[0])
                    _record_report_sync_with_conn(
                        conn,
                        m_f.group(1),
                        loaded[0],
                        raw_papers=raw_by_date.get(m_f.group(1)),
                    )
                    reports += 1

        conn.commit()
        totals = conn.execute(
            'SELECT COUNT(*) AS total, SUM(has_report) AS digested FROM papers'
        ).fetchone()
        total_papers = int(totals['total'] or 0)
        digest_papers = int(totals['digested'] or 0)

    return {
        'cache_files': cache_files,
        'reports': reports,
        'fragments_extracted': fragments_extracted,
        'total_papers': total_papers,
        'digest_papers': digest_papers,
    }


def ensure_bootstrapped(
    db_path: str | None = None,
    reports_dir: str | None = None,
) -> None:
    """Populate an empty corpus from existing caches and reports if available.

    When an explicit custom ``db_path`` is supplied without ``reports_dir``,
    auto-scanning the workspace's default ``config.REPORTS_DIR`` is skipped so
    isolated databases and tests cannot be silently polluted.

    Args:
        db_path: Optional SQLite corpus path override.
        reports_dir: Optional reports directory to import from when empty.
    """
    with closing(connect(db_path)) as conn:
        row = conn.execute('SELECT COUNT(*) AS cnt FROM papers').fetchone()
        if int(row['cnt'] or 0) > 0:
            return
    if reports_dir is None:
        if db_path is not None and os.path.abspath(db_path) != os.path.abspath(
            get_default_db_path()
        ):
            return
        target_reports = config.REPORTS_DIR
    else:
        target_reports = reports_dir
    if os.path.isdir(target_reports):
        bootstrap_corpus(reports_dir=target_reports, db_path=db_path)


def get_corpus_stats(db_path: str | None = None) -> dict:
    """Compute summary statistics over the indexed paper corpus.

    Args:
        db_path: Optional SQLite corpus path override.

    Returns:
        Summary dictionary of paper counts, date bounds, topics, and methods.
    """
    ensure_bootstrapped(db_path=db_path)
    with closing(connect(db_path)) as conn:
        agg = conn.execute(
            """
            SELECT
                COUNT(*) AS total_papers,
                COALESCE(SUM(has_report), 0) AS digest_papers,
                MIN(NULLIF(report_date, '')) AS min_date,
                MAX(NULLIF(report_date, '')) AS max_date,
                COUNT(DISTINCT CASE WHEN has_report = 1 THEN report_date END) AS report_days
            FROM papers
            """
        ).fetchone()
        method_rows = conn.execute(
            'SELECT method_tag, COUNT(*) AS cnt FROM papers WHERE method_tag != "" '
            'GROUP BY method_tag ORDER BY cnt DESC'
        ).fetchall()
        slug_rows = conn.execute(
            'SELECT topic_slugs_json FROM papers WHERE topic_slugs_json != "[]"'
        ).fetchall()

    topic_counts: dict[str, int] = {}
    for row in slug_rows:
        for slug in parse_json_list(row['topic_slugs_json']):
            topic_counts[slug] = topic_counts.get(slug, 0) + 1

    return {
        'total_papers': int(agg['total_papers'] or 0),
        'digest_papers': int(agg['digest_papers'] or 0),
        'min_date': agg['min_date'] or '',
        'max_date': agg['max_date'] or '',
        'report_days': int(agg['report_days'] or 0),
        'topic_counts': dict(sorted(topic_counts.items(), key=lambda kv: kv[1], reverse=True)),
        'method_counts': {row['method_tag']: int(row['cnt']) for row in method_rows},
    }


def _read_col_str(row, key: str) -> str:
    try:
        return str(row[key] or '')
    except (KeyError, IndexError):
        return ''


def row_to_card(row, cite_info: dict | None = None) -> dict:
    """Convert a SQLite ``papers`` row into a template-ready card dictionary.

    Args:
        row: ``sqlite3.Row`` or mapping containing ``papers`` table columns.
        cite_info: Optional pre-fetched citation metadata mapping for the row.

    Returns:
        Normalized paper card dictionary shared by search, rollups, and citations.
    """
    from core.citations import build_citation_url

    slugs = parse_json_list(row['topic_slugs_json'])
    topic_labels = parse_json_list(row['topics_json'])
    objects = parse_json_list(row['objects_json']) if config.is_astro_objects_enabled() else []
    topic_chips = []
    topic_by_slug = topics.get_topic_by_slug()
    for slug in slugs:
        spec = topic_by_slug.get(slug)
        if spec:
            topic_chips.append(
                {
                    'slug': spec.slug,
                    'short': spec.short,
                    'label': spec.label,
                    'label_en': spec.label_en,
                }
            )
    disp_id = row['arxiv_id'] or row['pid']
    report_date = row['report_date'] or ''
    has_report = bool(row['has_report'])
    number = int(row['number'] or 0)
    report_href = f'/r/{report_date}#p{number}' if has_report and report_date and number else ''
    cite_mode = config.get_citation_mode()
    if cite_mode == 'off':
        effective_cite = None
        default_cite_url = ''
        default_source = ''
    else:
        effective_cite = cite_info
        default_source = 'inspire' if cite_mode == 'inspire' else 'scix'
        default_cite_url = build_citation_url(row['pid'], '', default_source)
    return {
        'pid': row['pid'],
        'arxiv_id': disp_id,
        'title': row['title'] or '',
        'title_zh': row['title_zh'] or '',
        'authors': row['authors'] or '',
        'summary': row['summary'] or '',
        'question_zh': row['question_zh'] or '',
        'question_en': _read_col_str(row, 'question_en'),
        'method_zh': row['method_zh'] or '',
        'method_en': _read_col_str(row, 'method_en'),
        'method_tag': row['method_tag'] or '',
        'result_zh': row['result_zh'] or '',
        'result_en': _read_col_str(row, 'result_en'),
        'caveat_zh': row['caveat_zh'] or '',
        'caveat_en': _read_col_str(row, 'caveat_en'),
        'topics': topic_labels,
        'topic_slugs': slugs,
        'topic_chips': topic_chips,
        'objects': objects,
        'categories': row['categories'] or '',
        'pub_status': row['pub_status'] or 'submitted',
        'status_label': normalize_status_label(row['status_label'] or ''),
        'is_highlight': bool(row['is_highlight']),
        'highlight_zh': row['highlight_zh'] or '',
        'highlight_en': _read_col_str(row, 'highlight_en'),
        'url': row['url'] or f'https://arxiv.org/abs/{disp_id}',
        'pdf_url': row['pdf_url'] or f'https://arxiv.org/pdf/{disp_id}',
        'report_date': report_date,
        'number': number,
        'has_report': has_report,
        'report_href': report_href,
        'scix_url': effective_cite['scix_url'] if effective_cite else default_cite_url,
        'citation_count': effective_cite['citation_count'] if effective_cite else None,
        'read_count': effective_cite['read_count'] if effective_cite else 0,
        'bibcode': effective_cite['bibcode'] if effective_cite else '',
        'cite_source': effective_cite['source'] if effective_cite else default_source,
    }


def enrich_cards_with_citations(cards: list[dict], db_path: str | None = None) -> list[dict]:
    """Attach cached citation metadata and external citation URLs to card copies.

    Args:
        cards: List of card dictionaries.
        db_path: Optional SQLite corpus path override.

    Returns:
        New list of card dictionaries with citation fields populated.
    """
    from core.citations import get_citation_map

    copied_cards = [dict(card) for card in cards]
    if config.get_citation_mode() == 'off':
        for card in copied_cards:
            card['scix_url'] = ''
            card['citation_count'] = None
            card['read_count'] = 0
            card['bibcode'] = ''
            card['cite_source'] = ''
        return copied_cards

    pids = [card['pid'] for card in copied_cards if card.get('pid')]
    if not pids:
        return copied_cards
    cite_map = get_citation_map(pids, db_path=db_path)
    if not cite_map:
        return copied_cards
    for card in copied_cards:
        pid = card.get('pid') or ''
        info = cite_map.get(pid)
        if not info:
            continue
        card['scix_url'] = info['scix_url']
        card['citation_count'] = info['citation_count']
        card['read_count'] = info['read_count']
        card['bibcode'] = info['bibcode']
        card['cite_source'] = info['source']
    return copied_cards


def get_status_map(
    pids: list[str],
    db_path: str | None = None,
) -> dict[str, tuple[str, str]]:
    """Return ``{pid: (pub_status, status_label)}`` for requested arXiv IDs.

    Args:
        pids: Bare arXiv identifiers to look up.
        db_path: Optional SQLite corpus path override.

    Returns:
        Mapping from bare arXiv ID to ``(pub_status, status_label)``.
    """
    clean_pids = [pid for pid in dict.fromkeys(pids) if pid]
    if not clean_pids:
        return {}
    path = db_path or get_default_db_path()
    if not os.path.exists(path):
        return {}
    out: dict[str, tuple[str, str]] = {}
    with closing(connect(path)) as conn:
        for batch in iter_chunks(clean_pids, 500):
            placeholders = ','.join('?' for _ in batch)
            rows = conn.execute(
                f'SELECT pid, pub_status, status_label FROM papers WHERE pid IN ({placeholders})',
                list(batch),
            ).fetchall()
            for row in rows:
                out[str(row['pid'])] = (
                    str(row['pub_status'] or 'submitted'),
                    normalize_status_label(str(row['status_label'] or '')),
                )
    return out


def migrate_all_fragments(
    reports_dir: str | None = None,
    db_path: str | None = None,
) -> dict[str, int]:
    """Reclassify all stored fragments into the active topic taxonomy.

    Updates ``fragments/<date>.html`` in place without calling an LLM, refreshes
    ``topics_json`` and ``topic_slugs_json`` in SQLite, and returns summary
    counts.

    Args:
        reports_dir: Directory containing daily reports and fragments
            (defaults to ``config.REPORTS_DIR``).
        db_path: Optional SQLite corpus path override.

    Returns:
        Count dict with ``fragments_migrated``, ``fragments_changed``, and
        ``papers_updated``.
    """
    target_reports = config.REPORTS_DIR if reports_dir is None else reports_dir
    ensure_bootstrapped(db_path=db_path, reports_dir=target_reports)

    fragments_migrated = 0
    fragments_changed = 0
    papers_updated = 0

    with closing(connect(db_path)) as conn:
        meta_rows = conn.execute('SELECT pid, title, summary, categories FROM papers').fetchall()
        paper_meta_by_pid = {row['pid']: dict(row) for row in meta_rows}

        prefix = get_report_filename_prefix()
        name_re = get_report_filename_re()
        report_pattern = os.path.join(target_reports, f'{prefix}*.html')
        for path in sorted(glob.glob(report_pattern)):
            match = name_re.fullmatch(os.path.basename(path))
            if not match:
                continue
            date_str = match.group(1)
            if load_fragment(date_str, target_reports) is not None:
                continue
            try:
                with open(path, encoding='utf-8-sig') as f:
                    full_html = f.read()
                frag_html, provider = extract_fragment_from_report_html(full_html)
                save_fragment(date_str, frag_html, provider, target_reports)
            except (OSError, ValueError):
                continue

        frag_dir = get_fragments_dir(target_reports)
        if os.path.isdir(frag_dir):
            for path in sorted(glob.glob(os.path.join(frag_dir, '*.html'))):
                m_f = _FRAG_FILE_RE.match(os.path.basename(path))
                if not m_f:
                    continue
                date_str = m_f.group(1)
                loaded = load_fragment(date_str, target_reports)
                if loaded is None:
                    continue
                old_html, provider = loaded
                migrated_html = migrate_fragment_topics(
                    old_html,
                    paper_meta_by_pid=paper_meta_by_pid,
                )
                save_fragment(date_str, migrated_html, provider, target_reports)
                if migrated_html != old_html:
                    fragments_changed += 1
                papers_updated += _apply_digest_with_conn(conn, date_str, migrated_html)
                fragments_migrated += 1

        conn.commit()

    return {
        'fragments_migrated': fragments_migrated,
        'fragments_changed': fragments_changed,
        'papers_updated': papers_updated,
    }
