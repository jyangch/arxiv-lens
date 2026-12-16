"""TF-IDF + structured metadata feature matrix cache for similarity and SVM."""

from contextlib import closing
import io
import json
import os
import re
import tempfile
import zipfile

import numpy as np
from scipy.sparse import csr_matrix, hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize

from core import config, topics
from core.corpus import connect, ensure_bootstrapped, get_default_db_path
from core.io_utils import parse_json_list
from core.objects import normalize_object_token

FEATURE_SCHEMA_VERSION = 3

_TEXT_TOKEN_PATTERN = r'(?u)\b[a-zA-Z][a-zA-Z0-9_+-]{1,}\b'
_ET_AL_RE = re.compile(r'\bet\s+al\.?', re.IGNORECASE)
_NAME_WORD_RE = re.compile(r'[A-Za-z]+')


def _save_feature_cache(cache_path: str, index: dict) -> None:
    """Atomically write the sparse feature index as a pickle-free zip archive."""
    cache_dir = os.path.dirname(os.path.abspath(cache_path))
    os.makedirs(cache_dir, exist_ok=True)
    matrix: csr_matrix = index['matrix'].tocsr()
    meta = {
        'fingerprint': list(index['fingerprint']),
        'pids': index['pids'],
        'feature_names': index['feature_names'],
        'shape': [int(matrix.shape[0]), int(matrix.shape[1])],
    }

    fd, tmp_path = tempfile.mkstemp(prefix='.features_', dir=cache_dir)
    try:
        with (
            os.fdopen(fd, 'wb') as raw_file,
            zipfile.ZipFile(raw_file, 'w', compression=zipfile.ZIP_DEFLATED) as archive,
        ):
            archive.writestr('meta.json', json.dumps(meta, ensure_ascii=False).encode('utf-8'))
            for array_name, arr in (
                ('data.npy', matrix.data),
                ('indices.npy', matrix.indices),
                ('indptr.npy', matrix.indptr),
            ):
                buf = io.BytesIO()
                np.save(buf, arr, allow_pickle=False)
                archive.writestr(array_name, buf.getvalue())
        os.replace(tmp_path, cache_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _load_feature_cache(cache_path: str, expected_fingerprint: tuple) -> dict | None:
    """Load a cached feature index if valid and matching ``expected_fingerprint``."""
    try:
        with zipfile.ZipFile(cache_path, 'r') as archive:
            meta = json.loads(archive.read('meta.json').decode('utf-8'))
            if not isinstance(meta, dict):
                return None
            if tuple(meta.get('fingerprint') or ()) != expected_fingerprint:
                return None
            shape_raw = meta.get('shape') or [0, 0]
            shape = (int(shape_raw[0]), int(shape_raw[1]))
            data = np.load(io.BytesIO(archive.read('data.npy')), allow_pickle=False)
            indices = np.load(io.BytesIO(archive.read('indices.npy')), allow_pickle=False)
            indptr = np.load(io.BytesIO(archive.read('indptr.npy')), allow_pickle=False)
            matrix = csr_matrix((data, indices, indptr), shape=shape)
            pids = [str(pid) for pid in (meta.get('pids') or [])]
            feature_names = [str(name) for name in (meta.get('feature_names') or [])]
            return {
                'fingerprint': expected_fingerprint,
                'pids': pids,
                'pid_to_idx': {pid: idx for idx, pid in enumerate(pids)},
                'matrix': matrix,
                'feature_names': feature_names,
            }
    except (OSError, zipfile.BadZipFile, KeyError, ValueError, TypeError, EOFError):
        return None


def _extract_author_tokens(authors_str: str) -> str:
    cleaned = _ET_AL_RE.sub('', authors_str or '')
    tokens: list[str] = []
    for raw_author in cleaned.split(','):
        words = _NAME_WORD_RE.findall(raw_author.strip())
        if not words:
            continue
        surname = words[-1].lower()
        initial = words[0][0].lower()
        if len(words) >= 2:
            tokens.append(f'author_{surname}_{initial}')
        else:
            tokens.append(f'author_{surname}')
    return ' '.join(tokens)


def _build_structured_tokens(row: dict, primary_cats: set[str]) -> str:
    tokens: list[str] = []
    for slug in parse_json_list(row['topic_slugs_json']):
        if slug:
            tokens.append(f'topic:{slug}')

    method_tag = (row['method_tag'] or '').strip().lower()
    if method_tag:
        tokens.append(f'method:{method_tag}')

    for cat in (row['categories'] or '').split():
        cat_lower = cat.strip().lower()
        if cat_lower and cat_lower not in primary_cats:
            tokens.append(f'cat:{cat_lower}')

    for obj in parse_json_list(row['objects_json']):
        tok = normalize_object_token(obj)
        if tok:
            tokens.append(f'obj:{tok}')
    return ' '.join(tokens)


def _format_feature_name(
    raw_name: str,
    obj_display_map: dict[str, str],
    topic_by_slug: dict[str, topics.TopicSpec],
) -> str:
    if raw_name.startswith('author_'):
        parts = raw_name[len('author_') :].split('_')
        if len(parts) >= 2:
            return f'Author: {parts[0].title()} {parts[1].upper()}.'
        return f'Author: {parts[0].title()}'
    if raw_name.startswith('topic:'):
        slug = raw_name[len('topic:') :]
        spec = topic_by_slug.get(slug)
        return f'Topic: {spec.short if spec else slug}'
    if raw_name.startswith('method:'):
        return f'Method: {raw_name[len("method:") :].title()}'
    if raw_name.startswith('cat:'):
        return f'Cat: {raw_name[len("cat:") :]}'
    if raw_name.startswith('obj:'):
        tok = raw_name[len('obj:') :]
        return obj_display_map.get(tok, tok)
    return raw_name


def get_feature_index(
    db_path: str | None = None,
    cache_path: str | None = None,
    force_rebuild: bool = False,
) -> dict:
    """Build or load the normalized sparse TF-IDF + metadata feature matrix.

    Args:
        db_path: Optional override path for the SQLite corpus file.
        cache_path: Optional override path for ``features.npz``.
        force_rebuild: Bypass cache check and recompute features from SQLite.

    Returns:
        Dict with keys ``fingerprint``, ``pids``, ``pid_to_idx``, ``matrix``,
        and ``feature_names``.
    """
    ensure_bootstrapped(db_path=db_path)
    resolved_db = db_path or get_default_db_path()
    resolved_cache = cache_path or os.path.join(os.path.dirname(resolved_db) or '.', 'features.npz')

    with closing(connect(resolved_db)) as conn:
        fp_row = conn.execute(
            'SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_ts), 0.0) AS max_ts FROM papers'
        ).fetchone()
        cat_key = ','.join(sorted(cat.lower() for cat in config.ARXIV_CATEGORIES))
        topic_sig = ','.join(f'{spec.slug}:{spec.short}' for spec in topics.get_topics())
        fingerprint = (
            int(fp_row['cnt'] or 0),
            round(float(fp_row['max_ts'] or 0.0), 3),
            FEATURE_SCHEMA_VERSION,
            cat_key,
            topic_sig,
        )
        if not force_rebuild and os.path.exists(resolved_cache):
            cached = _load_feature_cache(resolved_cache, fingerprint)
            if cached is not None:
                return cached

        rows = conn.execute(
            """
            SELECT pid, title, title_zh, authors, summary, topic_slugs_json,
                   objects_json, method_tag, categories
            FROM papers
            ORDER BY pid
            """
        ).fetchall()

    pids = [row['pid'] for row in rows]
    pid_to_idx = {pid: i for i, pid in enumerate(pids)}
    n_docs = len(rows)
    if n_docs == 0:
        return {
            'fingerprint': fingerprint,
            'pids': [],
            'pid_to_idx': {},
            'matrix': csr_matrix((0, 0)),
            'feature_names': [],
        }

    primary_cats = {cat.lower() for cat in config.ARXIV_CATEGORIES}
    topic_by_slug = topics.get_topic_by_slug()
    obj_display_map: dict[str, str] = {}
    texts: list[str] = []
    author_docs: list[str] = []
    struct_docs: list[str] = []
    for row in rows:
        title = row['title'] or row['title_zh'] or ''
        summary = row['summary'] or ''
        texts.append(f'{title} {title} {summary}')
        author_docs.append(_extract_author_tokens(row['authors'] or ''))
        struct_docs.append(_build_structured_tokens(dict(row), primary_cats))
        for obj in parse_json_list(row['objects_json']):
            tok = normalize_object_token(obj)
            if tok and tok not in obj_display_map:
                obj_display_map[tok] = obj

    min_df = 2 if n_docs >= 10 else 1
    max_df = 0.65 if n_docs >= 10 else 1.0

    blocks = []
    raw_names: list[str] = []

    text_vec = TfidfVectorizer(
        ngram_range=(1, 2),
        max_features=30_000,
        min_df=min_df,
        max_df=max_df,
        stop_words='english',
        sublinear_tf=True,
        token_pattern=_TEXT_TOKEN_PATTERN,
    )
    try:
        x_text = text_vec.fit_transform(texts)
        if x_text.shape[1] > 0:
            blocks.append(x_text)
            raw_names.extend(text_vec.get_feature_names_out().tolist())
    except ValueError:
        pass

    if any(doc.strip() for doc in author_docs):
        auth_vec = TfidfVectorizer(
            ngram_range=(1, 1),
            max_features=8_000,
            min_df=1,
            sublinear_tf=True,
            token_pattern=r'author_[a-z0-9_]+',
        )
        try:
            x_auth = auth_vec.fit_transform(author_docs) * 0.35
            if x_auth.shape[1] > 0:
                blocks.append(x_auth)
                raw_names.extend(auth_vec.get_feature_names_out().tolist())
        except ValueError:
            pass

    if any(doc.strip() for doc in struct_docs):
        struct_vec = TfidfVectorizer(
            ngram_range=(1, 1),
            min_df=1,
            sublinear_tf=False,
            lowercase=False,
            token_pattern=r'\S+',
        )
        try:
            x_struct = struct_vec.fit_transform(struct_docs) * 0.55
            if x_struct.shape[1] > 0:
                blocks.append(x_struct)
                raw_names.extend(struct_vec.get_feature_names_out().tolist())
        except ValueError:
            pass

    if blocks:
        combined = hstack(blocks).tocsr()
        matrix = normalize(combined, norm='l2', copy=False).tocsr()
    else:
        matrix = csr_matrix((n_docs, 0))

    pretty_names = [
        _format_feature_name(name, obj_display_map, topic_by_slug) for name in raw_names
    ]
    index = {
        'fingerprint': fingerprint,
        'pids': pids,
        'pid_to_idx': pid_to_idx,
        'matrix': matrix,
        'feature_names': pretty_names,
    }
    _save_feature_cache(resolved_cache, index)
    return index
