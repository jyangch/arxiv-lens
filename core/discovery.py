"""Bilingual corpus search, similar-paper retrieval, and SVM recommendations."""

from contextlib import closing
import datetime
import json
import math
import re
import time

import numpy as np
from sklearn.svm import LinearSVC

from core import config, obsidian, paper_state, topics
from core.citations import get_citation_map
from core.corpus import connect, enrich_cards_with_citations, ensure_bootstrapped, row_to_card
from core.features import get_feature_index
from core.fragments import extract_bare_arxiv_id
from core.io_utils import compute_cutoff_date, iter_chunks, parse_json_list
from core.objects import extract_objects_with_spans, normalize_object_token
from core.topics import resolve_topic

_ALLOWED_SORTS = frozenset({'relevance', 'date', 'citations'})
_ALLOWED_SOURCES = frozenset({'all', 'starred', 'obsidian'})

_QUOTED_RE = re.compile(r'"([^"]+)"')
_ALPHA_WORD_RE = re.compile(r'^[a-z]{4,}$')
_MIN_CORPUS_FOR_CUTOFF = 20
_DEFAULT_SVM_MIN_SCORE = -0.05
_DEFAULT_CENTROID_MIN_SCORE = 0.08
_SVM_SIGMOID_SLOPE = 2.5
_GENERIC_SIGNAL_STOPWORDS = frozenset(
    {
        'about',
        'after',
        'also',
        'among',
        'analysis',
        'approximately',
        'based',
        'because',
        'been',
        'before',
        'between',
        'both',
        'case',
        'cases',
        'compare',
        'compared',
        'consistent',
        'could',
        'data',
        'did',
        'different',
        'does',
        'during',
        'each',
        'effect',
        'effects',
        'especially',
        'examine',
        'explore',
        'find',
        'finds',
        'first',
        'found',
        'from',
        'furthermore',
        'have',
        'hence',
        'here',
        'high',
        'however',
        'indicate',
        'indicates',
        'into',
        'investigate',
        'large',
        'less',
        'low',
        'made',
        'make',
        'many',
        'method',
        'methods',
        'might',
        'model',
        'models',
        'more',
        'moreover',
        'most',
        'must',
        'new',
        'observation',
        'observations',
        'observe',
        'observed',
        'only',
        'other',
        'over',
        'paper',
        'papers',
        'particularly',
        'possible',
        'potential',
        'present',
        'presented',
        'presents',
        'properties',
        'property',
        'provide',
        'provides',
        'relative',
        'report',
        'reported',
        'reports',
        'respectively',
        'result',
        'results',
        'reveal',
        'reveals',
        'should',
        'show',
        'shown',
        'shows',
        'significantly',
        'similar',
        'small',
        'some',
        'source',
        'sources',
        'studies',
        'study',
        'such',
        'suggest',
        'suggests',
        'system',
        'systems',
        'than',
        'that',
        'their',
        'them',
        'then',
        'there',
        'therefore',
        'these',
        'they',
        'this',
        'those',
        'three',
        'through',
        'thus',
        'time',
        'times',
        'two',
        'under',
        'use',
        'used',
        'using',
        'very',
        'well',
        'were',
        'what',
        'when',
        'where',
        'which',
        'while',
        'will',
        'with',
        'within',
        'without',
        'work',
        'would',
    }
)


def _stem_signal(label: str) -> str:
    """Return a light singular stem for deduplicating English plural terms."""
    low = label.strip().lower()
    if not _ALPHA_WORD_RE.match(low):
        return low
    if len(low) > 4 and low.endswith('ies'):
        return low[:-3] + 'y'
    if len(low) > 4 and low.endswith(('shes', 'ches', 'xes', 'zes', 'ses')):
        return low[:-2]
    if low.endswith('s') and not low.endswith(('ss', 'us', 'is', 'os')):
        return low[:-1]
    return low


def format_profile_signals(features: list[dict], max_items: int = 10) -> list[dict]:
    """Convert raw vectorizer/SVM feature entries into clean human-readable chips.

    Strips internal prefixes (``Topic:``, ``Cat:``, ``Author:``, ``Method:``),
    filters broken short/LaTeX fragments (e.g. ``t_``), and deduplicates raw
    tokens already represented by a topic label.

    Args:
        features: Ordered list of ``{'term': str, ...}`` dicts.
        max_items: Maximum number of cleaned signal dicts to return.

    Returns:
        List of dicts with ``label``, ``kind`` (``topic``/``author``/``method``/
        ``cat``/``term``), and ``slug`` (non-empty only for recognized topics).
    """
    topic_by_short = topics.get_topic_by_short()
    topic_tokens: set[str] = set()
    for feat in features:
        raw = str(feat.get('term') or '').strip()
        if not raw.startswith('Topic: '):
            continue
        short = raw[7:].strip()
        spec = topic_by_short.get(short.lower()) or resolve_topic(short)
        lbl = spec.short if spec else short
        topic_tokens.add(lbl.lower())
        for part in re.split(r'[/\s]+', lbl):
            part_l = part.strip().lower()
            if len(part_l) >= 2:
                topic_tokens.add(part_l)

    out: list[dict] = []
    seen: set[str] = set()
    for feat in features:
        raw = str(feat.get('term') or '').strip()
        if not raw:
            continue
        slug = ''
        if raw.startswith('Topic: '):
            short = raw[7:].strip()
            spec = topic_by_short.get(short.lower()) or resolve_topic(short)
            label = spec.short if spec else short
            slug = spec.slug if spec else ''
            kind = 'topic'
        elif raw.startswith('Author: '):
            label = raw[8:].strip()
            kind = 'author'
        elif raw.startswith('Method: '):
            label = raw[8:].strip()
            kind = 'method'
        elif raw.startswith('Cat: '):
            label = raw[5:].strip()
            kind = 'cat'
        else:
            low = raw.lower()
            stem = _stem_signal(low)
            if (
                len(raw) <= 2
                or raw.endswith('_')
                or raw.startswith('_')
                or raw.isdigit()
                or low in _GENERIC_SIGNAL_STOPWORDS
                or stem in _GENERIC_SIGNAL_STOPWORDS
                or low in topic_tokens
                or stem in topic_tokens
            ):
                continue
            label = raw
            kind = 'term'

        dedup_key = _stem_signal(label) if kind == 'term' else label.lower()
        if not label or dedup_key in seen:
            continue
        seen.add(dedup_key)
        out.append({'label': label, 'kind': kind, 'slug': slug})
        if len(out) >= max_items:
            break

    return out


def parse_search_query(query: str) -> list[str]:
    """Tokenize a bilingual query string while preserving phrases and object names.

    Args:
        query: Raw user search string.

    Returns:
        Deduplicated list of phrases, normalized source names, and plain tokens.
    """
    cleaned_query = (query or '').strip()
    if not cleaned_query:
        return []
    tokens: list[str] = []
    seen_lower: set[str] = set()
    for phrase in _QUOTED_RE.findall(cleaned_query):
        cleaned = phrase.strip()
        if cleaned and cleaned.lower() not in seen_lower:
            tokens.append(cleaned)
            seen_lower.add(cleaned.lower())
    remainder = _QUOTED_RE.sub(' ', cleaned_query)

    obj_spans = extract_objects_with_spans(remainder)
    if obj_spans:
        chars = list(remainder)
        for start, end, obj in obj_spans:
            if obj.lower() not in seen_lower:
                tokens.append(obj)
                seen_lower.add(obj.lower())
            for idx in range(start, min(end, len(chars))):
                chars[idx] = ' '
        remainder = ''.join(chars)

    for tok in remainder.split():
        cleaned = tok.strip()
        if cleaned and cleaned.lower() not in seen_lower:
            tokens.append(cleaned)
            seen_lower.add(cleaned.lower())
    return tokens


def _count_hits(haystack_lower: str, needle_lower: str, cap: int = 3) -> int:
    if not needle_lower or needle_lower not in haystack_lower:
        return 0
    return min(haystack_lower.count(needle_lower), cap)


def _read_field(row: dict, key: str) -> str:
    return str(row.get(key) or '')


def _score_row_against_query(
    row: dict,
    tokens: list[str],
    full_phrase_lower: str,
    anchor_date: datetime.date,
) -> tuple[int, float]:
    pid_l = (row['pid'] or '').lower()
    arxiv_l = (row['arxiv_id'] or '').lower()
    title_l = (row['title'] or '').lower()
    title_zh_l = (row['title_zh'] or '').lower()
    authors_l = (row['authors'] or '').lower()
    question_l = ' '.join(
        text for text in (row['question_zh'] or '', _read_field(row, 'question_en')) if text
    ).lower()
    method_l = ' '.join(
        text for text in (row['method_zh'] or '', _read_field(row, 'method_en')) if text
    ).lower()
    result_l = ' '.join(
        text for text in (row['result_zh'] or '', _read_field(row, 'result_en')) if text
    ).lower()
    caveat_l = ' '.join(
        text for text in (row['caveat_zh'] or '', _read_field(row, 'caveat_en')) if text
    ).lower()
    summary_l = (row['summary'] or '').lower()
    highlight_l = ' '.join(
        text for text in (row['highlight_zh'] or '', _read_field(row, 'highlight_en')) if text
    ).lower()
    topics_l = (row['topics_json'] or '').lower()
    objs = parse_json_list(row['objects_json'])
    obj_canon_set = {normalize_object_token(obj) for obj in objs}
    obj_str_l = ' '.join(obj.lower() for obj in objs)

    matched_tokens = 0
    score = 0.0
    for tok in tokens:
        tok_l = tok.lower()
        tok_canon = normalize_object_token(tok)
        tok_score = 0.0

        if tok_l in (pid_l, arxiv_l) or (
            tok_l.startswith('arxiv:') and tok_l[6:] in (pid_l, arxiv_l)
        ):
            tok_score += 100.0
        if tok_canon and tok_canon in obj_canon_set:
            tok_score += 45.0
        elif tok_l in obj_str_l:
            tok_score += 25.0

        if tok_l in title_l or tok_l in title_zh_l:
            tok_score += 20.0
        if tok_l in authors_l:
            tok_score += 14.0
        if tok_l in topics_l:
            tok_score += 12.0
        if tok_l in highlight_l:
            tok_score += 10.0

        q_hits = _count_hits(question_l, tok_l)
        r_hits = _count_hits(result_l, tok_l)
        tok_score += 6.0 * (q_hits + r_hits)

        body_hits = (
            _count_hits(summary_l, tok_l)
            + _count_hits(method_l, tok_l)
            + _count_hits(caveat_l, tok_l)
        )
        tok_score += 2.5 * body_hits

        if tok_score > 0:
            matched_tokens += 1
            score += tok_score

    if matched_tokens == 0:
        return 0, 0.0

    if (
        full_phrase_lower
        and len(tokens) > 1
        and (
            full_phrase_lower in title_l
            or full_phrase_lower in title_zh_l
            or full_phrase_lower in result_l
        )
    ):
        score += 12.0

    try:
        row_d = datetime.date.fromisoformat(row['report_date'] or '')
        age_days = max(0, (anchor_date - row_d).days)
    except ValueError:
        age_days = 365
    score += 0.02 * max(0, 180 - age_days)
    return matched_tokens, score


def search_papers(
    query: str = '',
    *,
    days: int = 0,
    topic: str = '',
    method: str = '',
    status: str = '',
    sort: str = 'relevance',
    limit: int = 100,
    db_path: str | None = None,
) -> dict:
    """Search the corpus using bilingual weighted matching and structured filters.

    Args:
        query: Search string across English/Chinese titles, authors, objects,
            and digest/abstract fields.
        days: Restrict to papers within the last ``N`` days relative to the
            latest report date (``0`` disables the window filter).
        topic: Topic slug, short name, or Chinese label filter.
        method: Method tag filter (e.g., ``Observation``, ``Theory``).
        status: Publication status filter (``published``, ``accepted``, ``submitted``).
        sort: ``relevance``, ``date``, or ``citations``.
        limit: Maximum number of results returned in ``items`` (must be >= 1).
        db_path: Optional override path for SQLite corpus.

    Returns:
        Dict with ``query``, ``tokens``, ``total``, ``elapsed_ms``, and ``items``.

    Raises:
        ValueError: If ``limit < 1`` or ``sort`` is unsupported.
    """
    if limit < 1:
        raise ValueError(f'limit must be >= 1, got {limit}')
    norm_sort = (sort or 'relevance').strip().lower()
    if norm_sort not in _ALLOWED_SORTS:
        raise ValueError(f'unsupported sort={sort!r}; expected one of {sorted(_ALLOWED_SORTS)}')

    t0 = time.perf_counter()
    ensure_bootstrapped(db_path=db_path)

    resolved_spec = resolve_topic(topic) if topic and topic != 'all' else None
    topic_slug = (
        resolved_spec.slug if resolved_spec else (topic.strip() if topic and topic != 'all' else '')
    )

    with closing(connect(db_path)) as conn:
        cutoff = compute_cutoff_date(conn, days)
        where = ['1=1']
        params: list = []
        if cutoff:
            where.append('report_date >= ?')
            params.append(cutoff)
        if method and method != 'all':
            where.append('LOWER(method_tag) = LOWER(?)')
            params.append(method.strip())
        if status and status != 'all':
            where.append('LOWER(pub_status) = LOWER(?)')
            params.append(status.strip())
        sql = f"""
            SELECT * FROM papers
            WHERE {' AND '.join(where)}
            ORDER BY report_date DESC, has_report DESC, number ASC, pid DESC
        """
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]

    if topic_slug:
        rows = [
            row
            for row in rows
            if topic_slug in parse_json_list(row['topic_slugs_json'])
            or (resolved_spec and resolved_spec.label in parse_json_list(row['topics_json']))
        ]

    tokens = parse_search_query(query)
    if not tokens:
        cite_map: dict[str, dict] | None = None
        if norm_sort == 'citations':
            cite_map = get_citation_map([row['pid'] for row in rows], db_path=db_path)
            rows.sort(
                key=lambda row: (
                    cite_map.get(row['pid'], {}).get('citation_count', -1),
                    int(row.get('has_report') or 0),
                    row.get('report_date') or '',
                ),
                reverse=True,
            )
            cards = [row_to_card(row, cite_info=cite_map.get(row['pid'])) for row in rows[:limit]]
        else:
            cards = enrich_cards_with_citations(
                [row_to_card(row) for row in rows[:limit]], db_path=db_path
            )
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            'query': query,
            'tokens': [],
            'total': len(rows),
            'elapsed_ms': elapsed_ms,
            'items': cards,
        }

    try:
        anchor_date = max(
            datetime.date.fromisoformat(row['report_date'])
            for row in rows
            if row.get('report_date')
        )
    except ValueError:
        anchor_date = datetime.date.today()

    full_phrase_l = query.strip().lower()
    scored_strict: list[tuple[float, dict]] = []
    scored_partial: list[tuple[int, float, dict]] = []
    min_partial = max(1, math.ceil(0.6 * len(tokens)))

    for row in rows:
        matched_cnt, score = _score_row_against_query(row, tokens, full_phrase_l, anchor_date)
        if matched_cnt == len(tokens):
            scored_strict.append((score, row))
        elif matched_cnt >= min_partial:
            scored_partial.append((matched_cnt, score, row))

    if scored_strict:
        winners = scored_strict
    else:
        winners = [(score + matched_cnt * 15.0, row) for matched_cnt, score, row in scored_partial]

    cite_map_winners: dict[str, dict] | None = None
    if norm_sort == 'citations':
        cite_map_winners = get_citation_map([pair[1]['pid'] for pair in winners], db_path=db_path)
        winners.sort(
            key=lambda pair: (
                cite_map_winners.get(pair[1]['pid'], {}).get('citation_count', -1),
                pair[0],
                pair[1]['report_date'],
            ),
            reverse=True,
        )
    elif norm_sort == 'date':
        winners.sort(key=lambda pair: (pair[1]['report_date'], pair[0]), reverse=True)
    else:
        winners.sort(key=lambda pair: (pair[0], pair[1]['report_date']), reverse=True)

    cards = []
    for score, row in winners[:limit]:
        cite_info = cite_map_winners.get(row['pid']) if cite_map_winners is not None else None
        card = row_to_card(row, cite_info=cite_info)
        card['score'] = round(score, 1)
        cards.append(card)
    if cite_map_winners is None:
        cards = enrich_cards_with_citations(cards, db_path=db_path)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        'query': query,
        'tokens': tokens,
        'total': len(winners),
        'elapsed_ms': elapsed_ms,
        'items': cards,
    }


def _fetch_rows_by_pids(pids: list[str], db_path: str | None) -> dict[str, dict]:
    """Fetch ``papers`` rows keyed by PID using 500-item SQLite ``IN`` batches."""
    row_map: dict[str, dict] = {}
    if not pids:
        return row_map
    with closing(connect(db_path)) as conn:
        for batch in iter_chunks(pids, 500):
            placeholders = ','.join('?' for _ in batch)
            rows = conn.execute(
                f'SELECT * FROM papers WHERE pid IN ({placeholders})',
                list(batch),
            ).fetchall()
            for row in rows:
                row_map[row['pid']] = dict(row)
    return row_map


def find_similar_papers(
    pid: str,
    *,
    days: int = 0,
    limit: int = 40,
    db_path: str | None = None,
    cache_path: str | None = None,
) -> dict:
    """Find the most similar papers in the corpus using cosine similarity.

    Args:
        pid: Seed paper arXiv identifier or URL (version optional).
        days: Optional window cutoff in days relative to the corpus max date.
        limit: Maximum number of similar papers to return (must be >= 1).
        db_path: Optional SQLite corpus path override.
        cache_path: Optional ``features.npz`` path override.

    Returns:
        Dict with ``seed`` card (or ``None`` if absent), ``items``, and
        ``elapsed_ms``.

    Raises:
        ValueError: If ``limit < 1``.
    """
    if limit < 1:
        raise ValueError(f'limit must be >= 1, got {limit}')
    t0 = time.perf_counter()
    clean_pid = extract_bare_arxiv_id(pid)
    if not clean_pid:
        return {'seed': None, 'items': [], 'elapsed_ms': 0.0}

    index = get_feature_index(db_path=db_path, cache_path=cache_path)
    pid_to_idx = index['pid_to_idx']
    if clean_pid not in pid_to_idx:
        return {
            'seed': None,
            'items': [],
            'elapsed_ms': round((time.perf_counter() - t0) * 1000, 1),
        }

    matrix = index['matrix']
    pids = index['pids']
    feature_names = index['feature_names']
    seed_idx = pid_to_idx[clean_pid]
    seed_vec = matrix[seed_idx]
    sims = (matrix @ seed_vec.T).toarray().ravel()

    with closing(connect(db_path)) as conn:
        cutoff = compute_cutoff_date(conn, days)
        seed_row = conn.execute('SELECT * FROM papers WHERE pid = ?', (clean_pid,)).fetchone()
        date_rows = conn.execute('SELECT pid, report_date FROM papers').fetchall()
        date_by_pid = {row['pid']: row['report_date'] for row in date_rows}

    seed_card = row_to_card(dict(seed_row)) if seed_row else None

    ranked_idxs = np.argsort(-sims)
    candidate_idxs: list[int] = []
    for idx in ranked_idxs:
        if len(candidate_idxs) >= limit:
            break
        if int(idx) == seed_idx:
            continue
        sim = float(sims[idx])
        if sim <= 0.01:
            break
        cand_pid = pids[idx]
        if cutoff and (date_by_pid.get(cand_pid, '') < cutoff):
            continue
        candidate_idxs.append(int(idx))

    items: list[dict] = []
    if candidate_idxs:
        target_pids = [pids[i] for i in candidate_idxs]
        row_map = _fetch_rows_by_pids(target_pids, db_path)

        for idx in candidate_idxs:
            cand_pid = pids[idx]
            row = row_map.get(cand_pid)
            if not row:
                continue
            card = row_to_card(row)
            card['score'] = round(float(sims[idx]), 4)
            prod = seed_vec.multiply(matrix[idx])
            if prod.nnz > 0:
                top_order = np.argsort(-prod.data)[:12]
                card['shared_terms'] = [
                    feature_names[int(prod.indices[term_idx])] for term_idx in top_order
                ]
            else:
                card['shared_terms'] = []
            card['shared_labels'] = [
                sig['label']
                for sig in format_profile_signals(
                    [{'term': term} for term in card['shared_terms']],
                    max_items=4,
                )
            ]
            items.append(card)

    if seed_card is not None:
        enriched = enrich_cards_with_citations([seed_card, *items], db_path=db_path)
        seed_card, items = enriched[0], enriched[1:]
    else:
        items = enrich_cards_with_citations(items, db_path=db_path)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {'seed': seed_card, 'items': items, 'elapsed_ms': elapsed_ms}


def collect_owner_positives(
    source: str = 'all',
    state_path: str | None = None,
    vault_path: str | None = None,
    folder_name: str | None = None,
) -> dict:
    """Gather the owner's positive arXiv IDs from Starred state and Obsidian vault.

    Args:
        source: One of ``'all'``, ``'starred'``, or ``'obsidian'``.
        state_path: Optional override for ``paper_state.json``.
        vault_path: Optional override for ``OBSIDIAN_VAULT_PATH``.
        folder_name: Optional override for ``OBSIDIAN_ARXIV_FOLDER``.

    Returns:
        Dict with ``selected`` list of bare arXiv IDs and source counts.

    Raises:
        ValueError: If ``source`` is not one of ``'all'``, ``'starred'``, ``'obsidian'``.
    """
    src_norm = (source or 'all').strip().lower()
    if src_norm not in _ALLOWED_SOURCES:
        raise ValueError(
            f'unsupported source={source!r}; expected one of {sorted(_ALLOWED_SOURCES)}'
        )

    state = paper_state.load_state(state_path)
    starred: set[str] = set()
    state_obsidian: set[str] = set()

    for key, flag_value in state.items():
        if flag_value != '1':
            continue
        base, _, kind = key.rpartition(':')
        pid = ''
        paper_raw = state.get(f'{base}:paper')
        if paper_raw:
            try:
                parsed_snap = json.loads(paper_raw)
                if isinstance(parsed_snap, dict):
                    pid = extract_bare_arxiv_id(str(parsed_snap.get('arxivId') or ''))
            except json.JSONDecodeError:
                pid = ''
        if not pid:
            pid = extract_bare_arxiv_id(base)
        if not pid:
            continue
        if kind == 'starred':
            starred.add(pid)
        elif kind in ('obsidian', 'crafted'):
            state_obsidian.add(pid)

    vault_ids = obsidian.list_saved_arxiv_ids(
        config.OBSIDIAN_VAULT_PATH if vault_path is None else vault_path,
        config.OBSIDIAN_ARXIV_FOLDER if folder_name is None else folder_name,
    )
    obsidian_all = state_obsidian | {
        extract_bare_arxiv_id(item) for item in vault_ids if extract_bare_arxiv_id(item)
    }
    combined = starred | obsidian_all

    if src_norm == 'starred':
        selected = starred
    elif src_norm == 'obsidian':
        selected = obsidian_all
    else:
        selected = combined

    return {
        'source': src_norm,
        'selected': sorted(selected),
        'starred_count': len(starred),
        'obsidian_count': len(obsidian_all),
        'combined_count': len(combined),
    }


def _score_to_match_pct(score: float, mode: str) -> int:
    """Map an SVM decision margin or cosine centroid similarity to ``1..99``."""
    if mode == 'svm':
        z = max(-20.0, min(20.0, _SVM_SIGMOID_SLOPE * float(score)))
        raw_pct = 100.0 / (1.0 + math.exp(-z))
    else:
        raw_pct = float(score) * 100.0
    return max(1, min(99, round(raw_pct)))


def recommend_papers(
    positive_pids: list[str] | set[str] | None = None,
    *,
    source: str = 'all',
    days: int = 30,
    exclude_positives: bool = True,
    c_value: float = 0.05,
    limit: int = 30,
    min_score: float | None = None,
    db_path: str | None = None,
    cache_path: str | None = None,
) -> dict:
    """Rank papers by personalized interest using LinearSVC over positive examples.

    Falls back cleanly to cosine centroid scoring when only 1 positive paper
    matches the corpus. Applies a relevance score cutoff before capping at
    ``limit`` so short windows do not pad results with unrelated papers.

    Args:
        positive_pids: Explicit collection of arXiv IDs to treat as positives;
            if ``None``, uses ``collect_owner_positives(source=source)``.
        source: Positive source selector passed to ``collect_owner_positives``.
        days: Candidate window in days relative to the corpus max date (``0`` = all).
        exclude_positives: Whether to omit already-starred/saved papers from results.
        c_value: LinearSVC regularization strength ``C``.
        limit: Maximum number of recommended items to return (must be >= 1).
        min_score: Minimum relevance score cutoff; defaults to ``-0.05`` in SVM
            mode and ``0.08`` in cosine centroid mode.
        db_path: Optional SQLite corpus override.
        cache_path: Optional ``features.npz`` override.

    Returns:
        Dict containing ``mode``, ``matched_positives``, ``total_positives``,
        ``min_score``, ``top_positive_features``, ``top_negative_features``,
        ``elapsed_ms``, and ranked ``items``.

    Raises:
        ValueError: If ``limit < 1`` or ``source`` is unsupported.
    """
    if limit < 1:
        raise ValueError(f'limit must be >= 1, got {limit}')
    t0 = time.perf_counter()
    if positive_pids is None:
        pos_list = collect_owner_positives(source=source)['selected']
    else:
        pos_list = sorted(
            {extract_bare_arxiv_id(pid) for pid in positive_pids if extract_bare_arxiv_id(pid)}
        )

    index = get_feature_index(db_path=db_path, cache_path=cache_path)
    pids = index['pids']
    pid_to_idx = index['pid_to_idx']
    matrix = index['matrix']
    feature_names = index['feature_names']
    n_docs = len(pids)

    pos_indices = [pid_to_idx[pid] for pid in pos_list if pid in pid_to_idx]
    pos_idx_set = set(pos_indices)

    if not pos_indices or n_docs == 0 or matrix.shape[1] == 0:
        return {
            'mode': 'empty',
            'total_positives': len(pos_list),
            'matched_positives': 0,
            'min_score': min_score,
            'top_positive_features': [],
            'top_negative_features': [],
            'profile_positive_signals': [],
            'profile_negative_signals': [],
            'elapsed_ms': round((time.perf_counter() - t0) * 1000, 1),
            'items': [],
        }

    with closing(connect(db_path)) as conn:
        cutoff = compute_cutoff_date(conn, days)
        meta_rows = conn.execute('SELECT pid, title, title_zh, report_date FROM papers').fetchall()
        date_by_pid = {row['pid']: row['report_date'] for row in meta_rows}
        title_en_by_pid = {
            row['pid']: (row['title'] or row['title_zh'] or row['pid']) for row in meta_rows
        }
        title_zh_by_pid = {row['pid']: (row['title_zh'] or '') for row in meta_rows}

    if len(pos_indices) == 1 or len(pos_indices) >= n_docs:
        mode = 'centroid'
        centroid = np.asarray(matrix[pos_indices].mean(axis=0)).ravel()
        norm = float(np.linalg.norm(centroid))
        if norm > 0:
            centroid = centroid / norm
        scores = matrix.dot(centroid)
        weights = centroid
    else:
        mode = 'svm'
        labels = np.zeros(n_docs, dtype=np.int32)
        labels[pos_indices] = 1
        clf = LinearSVC(
            class_weight='balanced',
            C=c_value,
            max_iter=10_000,
            random_state=42,
        )
        clf.fit(matrix, labels)
        scores = clf.decision_function(matrix)
        weights = np.asarray(clf.coef_).ravel()

    pos_order = np.argsort(-weights)
    top_positive_features = [
        {'term': feature_names[int(feat_idx)], 'weight': round(float(weights[feat_idx]), 3)}
        for feat_idx in pos_order[:14]
        if weights[feat_idx] > 0
    ]
    neg_order = np.argsort(weights)
    top_negative_features = [
        {'term': feature_names[int(feat_idx)], 'weight': round(float(weights[feat_idx]), 3)}
        for feat_idx in neg_order[:8]
        if weights[feat_idx] < 0
    ]

    if min_score is not None:
        score_cutoff: float | None = float(min_score)
    elif n_docs >= _MIN_CORPUS_FOR_CUTOFF:
        score_cutoff = _DEFAULT_SVM_MIN_SCORE if mode == 'svm' else _DEFAULT_CENTROID_MIN_SCORE
    else:
        score_cutoff = None
    ranked_idxs = np.argsort(-scores)
    selected_idxs: list[int] = []
    for idx in ranked_idxs:
        if len(selected_idxs) >= limit:
            break
        idx_i = int(idx)
        if score_cutoff is not None and float(scores[idx_i]) < score_cutoff:
            break
        if exclude_positives and idx_i in pos_idx_set:
            continue
        cand_pid = pids[idx_i]
        if cutoff and date_by_pid.get(cand_pid, '') < cutoff:
            continue
        selected_idxs.append(idx_i)

    items: list[dict] = []
    if selected_idxs:
        pos_submatrix = matrix[pos_indices]
        target_pids = [pids[i] for i in selected_idxs]
        row_map = _fetch_rows_by_pids(target_pids, db_path)

        for idx_i in selected_idxs:
            cand_pid = pids[idx_i]
            row = row_map.get(cand_pid)
            if not row:
                continue
            card = row_to_card(row)
            raw_score = float(scores[idx_i])
            card['score'] = round(raw_score, 3)
            card['recommend_pct'] = _score_to_match_pct(raw_score, mode)
            card['is_positive'] = idx_i in pos_idx_set

            row_vec = matrix[idx_i]
            matched_terms: list[str] = []
            if row_vec.nnz > 0:
                contribs = row_vec.data * weights[row_vec.indices]
                pos_mask = contribs > 0
                if np.any(pos_mask):
                    top_indices = np.argsort(-contribs)[:12]
                    for feat_idx in top_indices:
                        if contribs[feat_idx] > 0:
                            matched_terms.append(feature_names[int(row_vec.indices[feat_idx])])
            card['matched_terms'] = matched_terms
            card['matched_labels'] = [
                sig['label']
                for sig in format_profile_signals(
                    [{'term': term} for term in matched_terms],
                    max_items=4,
                )
            ]

            sims_to_pos = (pos_submatrix @ row_vec.T).toarray().ravel()
            best_pos_local = int(np.argmax(sims_to_pos))
            best_pos_sim = float(sims_to_pos[best_pos_local])
            best_pos_pid = pids[pos_indices[best_pos_local]]
            card['nearest_positive'] = (
                {
                    'pid': best_pos_pid,
                    'title': title_en_by_pid.get(best_pos_pid, best_pos_pid),
                    'title_zh': title_zh_by_pid.get(best_pos_pid, ''),
                    'similarity': round(best_pos_sim, 3),
                }
                if best_pos_sim > 0.02
                else None
            )
            items.append(card)

    items = enrich_cards_with_citations(items, db_path=db_path)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        'mode': mode,
        'total_positives': len(pos_list),
        'matched_positives': len(pos_indices),
        'min_score': score_cutoff,
        'top_positive_features': top_positive_features,
        'top_negative_features': top_negative_features,
        'profile_positive_signals': format_profile_signals(top_positive_features, max_items=10),
        'profile_negative_signals': format_profile_signals(top_negative_features, max_items=8),
        'elapsed_ms': elapsed_ms,
        'items': items,
    }
