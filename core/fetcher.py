"""arXiv ingestion: compute the daily submission window and pull category papers."""

import concurrent.futures
import datetime
from datetime import timedelta
from html import unescape as _html_unescape
import json
import os
import re
import threading
import time
from typing import Literal
from urllib.error import HTTPError as _UrllibHTTPError, URLError as _UrllibURLError
import urllib.request

import arxiv
import feedparser
import holidays
import pytz

from core import config
from core.fragments import extract_bare_arxiv_id
from core.io_utils import atomic_write_text, get_cache_namespace_prefix

ARXIV_MAX_RESULTS = 2000
ARXIV_TZ = pytz.timezone('US/Eastern')
ARXIV_LISTING_TTL_SECONDS = 10 * 60  # in-process reuse of the pastweek page
ARXIV_CACHE_DIR = os.path.join(config.REPORTS_DIR, '.cache')
ARXIV_COOLDOWN_PATH = os.path.join(ARXIV_CACHE_DIR, 'arxiv_api_cooldown')
ARXIV_COOLDOWN_SECONDS = 30 * 60  # after a 429, skip the API for 30 minutes
_LISTING_CACHE_SCHEMA = 2

ListingState = Literal['listed', 'pending', 'skipped', 'older', 'unreachable', 'incomplete']


class ListingPendingError(RuntimeError):
    """Raised when arXiv has not yet published a complete listing for the target date."""


class ListingIncompleteError(ListingPendingError):
    """Raised when a listing page is truncated or only partially updated across categories."""


class ListingUnreachableError(ListingPendingError):
    """Raised when the arXiv ``pastweek`` listing cannot be reached or parsed."""


def _to_et(dt: datetime.datetime | None) -> datetime.datetime:
    """Convert ``dt`` into timezone-aware Eastern Time, localizing naive timestamps."""
    if dt is None:
        return datetime.datetime.now(ARXIV_TZ)
    if dt.tzinfo is None:
        return ARXIV_TZ.localize(dt)
    return dt.astimezone(ARXIV_TZ)


def build_arxiv_query(categories: tuple[str, ...] | None = None) -> str:
    """Build the arXiv API category filter clause for ``categories``."""
    active = config.ARXIV_CATEGORIES if categories is None else categories
    if len(active) == 1:
        return f'cat:{active[0]}'
    return '(' + ' OR '.join(f'cat:{cat}' for cat in active) + ')'


def resolve_announcement_as_of(now: datetime.datetime | None = None) -> datetime.datetime:
    """Resolve the active arXiv announcement date as noon ET.

    arXiv posts Sun-Thu announcements at 20:00 ET dated for the next calendar
    day (Mon-Fri). Once ``now`` reaches 20:00 ET, this rolls forward to the
    next calendar date so scheduled jobs in UTC or CST always align with the
    newly published listing across EST/EDT transitions.

    Args:
        now: Optional reference timestamp; defaults to current wall time in ET.

    Returns:
        Timezone-aware noon ET datetime for the active announcement date.
    """
    now_et = _to_et(now)
    target_day = now_et.date() + timedelta(days=1) if now_et.hour >= 20 else now_et.date()
    return ARXIV_TZ.localize(
        datetime.datetime(target_day.year, target_day.month, target_day.day, 12, 0)
    )


# prior to Fall 2026, arXiv ignored Washington's Birthday and Memorial Day;
# starting October 2026 (and for all of 2027+), info.arxiv.org/help/availability.html
# lists every weekday US federal holiday in `holidays.US`. Ad-hoc closures (e.g.
# maintenance or unscheduled year-end days) are caught once the next listing lands
# on pastweek.
_PRE_FALL_2026_HOLIDAYS = frozenset(
    {
        "New Year's Day",
        'Martin Luther King Jr. Day',
        'Juneteenth National Independence Day',
        'Independence Day',
        'Labor Day',
        'Thanksgiving Day',
        'Christmas Day',
    }
)
_FULL_FEDERAL_HOLIDAYS_FROM = datetime.date(2026, 10, 1)

# abs-page metadata extraction patterns (see arxiv.org/abs/<id> markup)
_ABS_COMMENTS_RE = re.compile(r'<td class="tablecell comments[^"]*">([^<]+)</td>', re.IGNORECASE)
_ABS_JREF_RE = re.compile(
    r'<td class="tablecell label">\s*Journal(?:&nbsp;|\s)+reference:\s*</td>\s*'
    r'<td class="tablecell jref">([^<]+)</td>',
    re.IGNORECASE,
)
_ABS_DOI_RE = re.compile(
    r'<td class="tablecell doi">.*?data-doi="([^"]+)"', re.IGNORECASE | re.DOTALL
)
# original-submission (v1) timestamp from the abs-page submission history, e.g.
# "[v1] Thu, 21 May 2026 18:00:32 UTC"; arXiv always renders these in UTC
_ABS_SUBMITTED_RE = re.compile(
    r'\[v1\].*?(\w{3}, \d{1,2} \w{3} \d{4} \d{2}:\d{2}:\d{2})\s+UTC', re.DOTALL
)
_ABS_TITLE_RE = re.compile(r'<meta name="citation_title" content="([^"]*)"')
_ABS_ABSTRACT_RE = re.compile(r'<meta name="citation_abstract" content="([^"]*)"', re.DOTALL)
_ABS_VERSION_URL_RE = re.compile(
    r'<meta property="og:url" content="https?://arxiv\.org/abs/([^"]+)"'
)
_ABS_AUTHORS_RE = re.compile(r'<div class="authors">(.*?)</div>', re.DOTALL)
_ABS_SUBJECTS_RE = re.compile(r'<td class="tablecell subjects">(.*?)</td>', re.DOTALL)
_ANCHOR_TEXT_RE = re.compile(r'<a [^>]*>([^<]+)</a>')
_SUBJECT_CODE_RE = re.compile(r'\(([a-z\-]+(?:\.[A-Za-z\-]+)?)\)')

# pastweek listing markup: one ``<h3>Mon, 2 Nov 2026 (showing N of N entries )</h3>``
# per announcement, followed by its new + cross-listed entries (no replacements)
_LISTING_HEAD_RE = re.compile(
    r'<h3>\s*\w{3},\s*(\d{1,2}\s+\w{3}\s+\d{4})([^<]*)</h3>',
    re.IGNORECASE,
)
_LISTING_COUNT_RE = re.compile(
    r'\(\s*showing\s+(?:first\s+)?(\d+)\s+of\s+(\d+)\s+entr(?:y|ies)\s*\)',
    re.IGNORECASE,
)
_LISTING_ID_RE = re.compile(r'<a href ?="/abs/([^"]+)" title="Abstract"')
_listing_memo_lock = threading.Lock()
_listing_memo: dict = {'fetched_at': 0.0, 'by_category': None, 'key': ()}


def _announcement_cutoff_date(day: datetime.date) -> datetime.date:
    """Return the ET submission-cutoff calendar date (14:00 ET) for weekday ``day``."""
    return day - timedelta(days=3 if day.weekday() == 0 else 1)


def get_arxiv_sync_window(
    as_of: datetime.datetime | None = None,
) -> tuple[datetime.datetime, datetime.datetime]:
    """Compute the (start, end) ET submission window of the listing dated ``as_of``.

    arXiv announces Sunday-Thursday at 20:00 ET; the submission deadline is
    14:00 ET. Each calendar listing covers a fixed submission window:

    ====== =================================== ====================
    Listing Submission window (ET)             Announced
    ====== =================================== ====================
    Mon     Thu 14:00 -> Fri 14:00             Sun 20:00
    Tue     Fri 14:00 -> Mon 14:00 (weekend)   Mon 20:00
    Wed     Mon 14:00 -> Tue 14:00             Tue 20:00
    Thu     Tue 14:00 -> Wed 14:00             Wed 20:00
    Fri     Wed 14:00 -> Thu 14:00             Thu 20:00
    ====== =================================== ====================

    When one or more preceding weekdays were deferred by an arXiv holiday, the
    window start extends back to the cutoff of the most recent non-deferred
    announcement day so holiday-queued submissions are included. On Sat/Sun
    there is no listing and ``start == end``.

    Args:
        as_of: Reference timestamp; defaults to ``now`` in the Eastern timezone.

    Returns:
        A pair of timezone-aware ET datetimes ``(start, end)``.
    """
    now_et = _to_et(as_of)
    day = now_et.date()
    if day.weekday() in (5, 6):
        end_date = day - timedelta(days=1)
        empty_time = ARXIV_TZ.localize(
            datetime.datetime(end_date.year, end_date.month, end_date.day, 14, 0)
        )
        return empty_time, empty_time

    end_date = _announcement_cutoff_date(day)
    prev_day = day - timedelta(days=1)
    for _ in range(14):
        if prev_day.weekday() < 5 and _find_holiday_deferral(prev_day) is None:
            break
        prev_day -= timedelta(days=1)
    start_date = _announcement_cutoff_date(prev_day)

    # localize each calendar boundary independently so DST transitions stay at 14:00 ET
    end_time = ARXIV_TZ.localize(
        datetime.datetime(end_date.year, end_date.month, end_date.day, 14, 0)
    )
    start_time = ARXIV_TZ.localize(
        datetime.datetime(start_date.year, start_date.month, start_date.day, 14, 0)
    )
    return start_time, end_time


def _get_arxiv_holiday_name(day: datetime.date) -> str | None:
    """Return the arXiv-observed weekday holiday name for ``day``, or ``None``.

    Per ``info.arxiv.org/help/availability.html``, arXiv observes weekday US
    federal holidays (including Friday/Monday ``(observed)`` shifts for weekend
    holidays). Prior to October 2026, Washington's Birthday and Memorial Day
    were not observed.

    Args:
        day: Calendar date to classify.

    Returns:
        The holiday name (possibly with an ``(observed)`` suffix) when arXiv
        staff are offline for a holiday on ``day``, else ``None``.
    """
    if day.weekday() >= 5:
        return None
    name = holidays.US(years=day.year).get(day)
    if not name:
        return None
    if (
        day < _FULL_FEDERAL_HOLIDAYS_FROM
        and name.removesuffix(' (observed)') not in _PRE_FALL_2026_HOLIDAYS
    ):
        return None
    return name


def _find_holiday_deferral(day: datetime.date) -> tuple[datetime.date, str] | None:
    """Return ``(holiday_date, holiday_name)`` if ``day``'s listing was deferred.

    Each Mon-Fri listing is prepared on the preceding business day (Friday for
    Monday's Sunday-20:00-ET mailing; Mon-Thu for Tue-Fri's 20:00-ET mailings).
    When arXiv observes a holiday on that preceding business day, no mailing
    goes out that evening and no listing dated ``day`` is published -- whereas
    a listing dated on the holiday itself was already mailed the night before.
    """
    if day.weekday() >= 5:
        return None
    prep_day = day - timedelta(days=3 if day.weekday() == 0 else 1)
    holiday = _get_arxiv_holiday_name(prep_day)
    return (prep_day, holiday) if holiday else None


def _are_all_weekdays_holiday_deferred(after: datetime.date, through: datetime.date) -> bool:
    """Return True if weekdays in ``(after, through]`` are all holiday-deferred."""
    found = False
    cur = after + timedelta(days=1)
    while cur <= through:
        if cur.weekday() < 5:
            if _find_holiday_deferral(cur) is None:
                return False
            found = True
        cur += timedelta(days=1)
    return found


def _fetch_html(url: str, timeout: float = 20.0, max_retries: int = 2) -> str:
    """GET ``url`` from arxiv.org and return the decoded body.

    Retries on transient failures (read timeout, connection error, 5xx) up to
    ``max_retries`` times with a 1-second backoff; 4xx HTTP responses are
    raised immediately because they do not improve on retry.
    """
    req = urllib.request.Request(url, headers={'User-Agent': 'arxiv-lens/1.0'})
    for attempt in range(max_retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode('utf-8', errors='replace')
        except _UrllibHTTPError as exc:
            if 400 <= getattr(exc, 'code', 0) < 500 or attempt >= max_retries:
                raise
        except (TimeoutError, _UrllibURLError, OSError):
            if attempt >= max_retries:
                raise
        time.sleep(1)
    return ''


def _extract_first_match(regex: re.Pattern, html: str) -> str:
    """Return the first capture group of ``regex`` in ``html``, unescaped and stripped."""
    match = regex.search(html)
    return _html_unescape(match.group(1)).strip() if match else ''


def _parse_listing_details(html: str) -> dict[datetime.date, dict]:
    """Parse each announcement section on a pastweek page with count validation.

    Returns a mapping ``{date: {'ids', 'shown', 'total', 'complete'}}`` where
    ``complete`` is False whenever arXiv's heading reports pagination or the
    parsed ID count does not match the declared entry total.
    """
    listings: dict[datetime.date, dict] = {}
    heads = list(_LISTING_HEAD_RE.finditer(html))
    for i, head in enumerate(heads):
        stop = heads[i + 1].start() if i + 1 < len(heads) else len(html)
        day = datetime.datetime.strptime(head.group(1), '%d %b %Y').date()
        ids = list(dict.fromkeys(_LISTING_ID_RE.findall(html[head.end() : stop])))
        count_match = _LISTING_COUNT_RE.search(head.group(2) or '')
        if count_match:
            shown = int(count_match.group(1))
            total = int(count_match.group(2))
            complete = shown == total and len(ids) == total
        else:
            # fail closed when heading lacks verifiable entry counts
            shown = None
            total = None
            complete = False
        listings[day] = {
            'ids': ids,
            'shown': shown,
            'total': total,
            'complete': complete,
        }
    return listings


def _parse_listing(html: str) -> dict[datetime.date, list[str]]:
    """Map each announcement date on a pastweek page to its arXiv ids, in page order."""
    return {day: entry['ids'] for day, entry in _parse_listing_details(html).items()}


def fetch_listings_by_category() -> dict[str, dict[datetime.date, dict]] | None:
    """Return per-category pastweek listing metadata, or ``None`` if unreachable.

    The pages are reused in-process for ``ARXIV_LISTING_TTL_SECONDS`` keyed by
    ``config.ARXIV_CATEGORIES``. If any configured category fails to fetch or
    contains no announcement headings, returns ``None`` so callers treat the
    listing as unreachable rather than merging partial categories.
    """
    categories = config.ARXIV_CATEGORIES
    with _listing_memo_lock:
        if (
            _listing_memo.get('by_category') is not None
            and _listing_memo.get('key') == categories
            and time.time() - _listing_memo['fetched_at'] < ARXIV_LISTING_TTL_SECONDS
        ):
            return _listing_memo['by_category']

    by_category: dict[str, dict[datetime.date, dict]] = {}
    for cat in categories:
        listing_url = f'https://arxiv.org/list/{cat}/pastweek?show=2000'
        try:
            parsed = _parse_listing_details(_fetch_html(listing_url))
        except Exception as exc:
            print(f'⚠️  pastweek listing fetch failed ({cat}): {exc}')
            return None
        if not parsed:
            print(f'⚠️  pastweek listing had no announcement headings ({cat}); ignoring it.')
            return None
        by_category[cat] = parsed

    with _listing_memo_lock:
        _listing_memo.update(fetched_at=time.time(), by_category=by_category, key=categories)
    return by_category


def _classify_single_category_day(
    day: datetime.date,
    cat_listings: dict[datetime.date, dict] | None,
) -> ListingState:
    """Classify ``day`` against one category's pastweek listing."""
    if not cat_listings:
        return 'unreachable'
    if day in cat_listings:
        entry = cat_listings[day]
        if isinstance(entry, dict) and not entry.get('complete', True):
            return 'incomplete'
        return 'listed'
    latest = max(cat_listings)
    if day > latest:
        if _are_all_weekdays_holiday_deferred(latest, day):
            return 'skipped'
        return 'pending'
    if day > min(cat_listings):
        return 'skipped'
    return 'older'


def classify_listing_day(
    day: datetime.date,
    by_category: dict[str, dict[datetime.date, dict]] | None,
) -> tuple[ListingState, list[str], str]:
    """Evaluate ``day`` across every configured category before merging IDs.

    Returns:
        Tuple ``(state, merged_ids, detail)`` where ``state`` is one of
        ``'listed'``, ``'pending'``, ``'skipped'``, ``'older'``,
        ``'unreachable'``, or ``'incomplete'``.
    """
    if not by_category:
        return ('unreachable', [], 'pastweek listing could not be fetched')

    states_by_cat: dict[str, ListingState] = {}
    for cat, cat_listings in by_category.items():
        states_by_cat[cat] = _classify_single_category_day(day, cat_listings)

    states = set(states_by_cat.values())
    if 'unreachable' in states:
        return ('unreachable', [], 'one or more category listings were unreachable')
    if 'incomplete' in states:
        bad_cats = []
        for cat, cat_state in states_by_cat.items():
            if cat_state == 'incomplete':
                entry = by_category[cat].get(day, {})
                bad_cats.append(
                    f'{cat} (parsed {len(entry.get("ids", []))}, '
                    f'shown {entry.get("shown")}/{entry.get("total")})'
                )
        return (
            'incomplete',
            [],
            'pastweek listing appears truncated or paginated for ' + ', '.join(bad_cats),
        )

    if 'listed' in states:
        if 'pending' in states:
            lagging = [cat for cat, st in states_by_cat.items() if st == 'pending']
            return (
                'incomplete',
                [],
                f'categories have not all updated to {day} yet (still lagging: {", ".join(lagging)})',
            )
        if 'older' in states:
            return ('older', [], f'{day} predates pastweek coverage for at least one category')
        # remaining categories are either 'listed' or legitimately 'skipped' (0 entries on day)
        merged: list[str] = []
        seen: set[str] = set()
        for cat_listings in by_category.values():
            entry = cat_listings.get(day)
            raw_ids = entry['ids'] if isinstance(entry, dict) else (entry or [])
            for raw_id in raw_ids:
                bare = extract_bare_arxiv_id(raw_id) or raw_id
                if bare not in seen:
                    seen.add(bare)
                    merged.append(raw_id)
        return ('listed', merged, '')

    # pending precedes older so a lagging category never triggers premature API fallback
    if 'pending' in states:
        latest_all = max(max(cat_map) for cat_map in by_category.values() if cat_map)
        return (
            'pending',
            [],
            f'arXiv has not published the listing dated {day} yet (latest is {latest_all}); '
            'announcements go out at 20:00 ET, retry later.',
        )
    if 'older' in states:
        return ('older', [], f'{day} predates pastweek coverage')
    return ('skipped', [], f'arXiv published no listing dated {day}')


def fetch_listings() -> dict[datetime.date, list[str]] | None:
    """Return merged complete pastweek announcements across active categories, or ``None``.

    Only announcement dates confirmed complete across every active category
    (``state == 'listed'``) are included in the returned mapping.
    """
    by_category = fetch_listings_by_category()
    if not by_category:
        return None
    all_days = sorted({day for cat_map in by_category.values() for day in cat_map}, reverse=True)
    merged: dict[datetime.date, list[str]] = {}
    for day in all_days:
        state, ids, _ = classify_listing_day(day, by_category)
        if state == 'listed':
            merged[day] = ids
    return merged or None


def _classify_listing_state(day: datetime.date, listings: dict | None) -> ListingState:
    """Classify ``day`` against either a flat ``{date: ids}`` or per-category listing map."""
    if not listings:
        return 'unreachable'
    first_key = next(iter(listings))
    if isinstance(first_key, str):
        state, _, _ = classify_listing_day(day, listings)
        return state
    wrapped = {
        '_merged': {
            d: (v if isinstance(v, dict) else {'ids': v, 'complete': True})
            for d, v in listings.items()
        }
    }
    state, _, _ = classify_listing_day(day, wrapped)
    return state


def describe_empty_window(as_of: datetime.datetime | None = None) -> str:
    """Explain why the announcement date for ``as_of`` yielded no papers.

    Classifies the announcement day (``as_of`` in ET) as a weekend, a listing
    deferred by an arXiv holiday on the preceding business day, an ad-hoc
    skipped listing, or an unexpected weekday miss.

    Args:
        as_of: Reference timestamp; defaults to ``now`` in the Eastern timezone.

    Returns:
        A one-line, human-readable reason suitable for UI display.
    """
    now_et = _to_et(as_of)
    day = now_et.date()
    if day.weekday() >= 5:
        return (
            f'{day:%A} {day:%Y-%m-%d} has no arXiv listing -- arXiv announces '
            'Sun-Thu 20:00 ET, so listings are dated Mon-Fri and never Sat/Sun.'
        )
    deferred = _find_holiday_deferral(day)
    if deferred:
        holiday_day, holiday_name = deferred
        return (
            f'arXiv published no listing dated {day:%Y-%m-%d} -- arXiv observed '
            f'{holiday_name} ({holiday_day:%Y-%m-%d}) and deferred submissions '
            'to the next announcement.'
        )
    if _classify_listing_state(day, fetch_listings_by_category()) == 'skipped':
        return (
            f'arXiv published no listing dated {day:%Y-%m-%d}; its submissions were '
            'announced in the next listing instead.'
        )
    return (
        f'No papers came back for {day:%Y-%m-%d}. That is unexpected for a weekday -- '
        'arXiv was likely rate-limiting the fetch. Try generating again in a few minutes.'
    )


def _fmt_arxiv_date(dt: datetime.datetime) -> str:
    """Format an aware datetime as UTC ``YYYYMMDDHHMM`` for arXiv submittedDate query."""
    return dt.astimezone(pytz.UTC).strftime('%Y%m%d%H%M')


def _build_cache_path(start_t: datetime.datetime, end_t: datetime.datetime) -> str:
    """Build the per-window cache file path."""
    ns = get_cache_namespace_prefix()
    key = f'{start_t.strftime("%Y%m%dT%H%M")}_{end_t.strftime("%Y%m%dT%H%M")}'
    return os.path.join(ARXIV_CACHE_DIR, f'arxiv_{ns}{key}.json')


def _load_cache(start_t: datetime.datetime, end_t: datetime.datetime) -> list[dict] | None:
    """Return cached papers for this window, or None if absent/unreadable."""
    cache_path = _build_cache_path(start_t, end_t)
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _save_cache(start_t: datetime.datetime, end_t: datetime.datetime, papers: list[dict]) -> None:
    """Persist papers for this window so same-day re-runs hit the cache."""
    payload = json.dumps(papers, ensure_ascii=False, indent=2)
    atomic_write_text(_build_cache_path(start_t, end_t), payload)


def _parse_abs_submitted(html: str) -> datetime.datetime | None:
    """Return the v1 (original) submission time from abs-page HTML, or None.

    arXiv renders submission-history timestamps in UTC; the returned datetime
    is timezone-aware UTC. ``None`` means the timestamp could not be located.
    """
    match = _ABS_SUBMITTED_RE.search(html)
    if not match:
        return None
    try:
        naive = datetime.datetime.strptime(match.group(1), '%a, %d %b %Y %H:%M:%S')
    except ValueError:
        return None
    return pytz.UTC.localize(naive)


def _fetch_abs_metadata(
    arxiv_id: str, timeout: float = 20.0, max_retries: int = 2
) -> tuple[str, str, str, datetime.datetime | None]:
    """Scrape (comment, journal_ref, doi, v1_submitted) from arxiv.org/abs/<id>.

    Used to backfill fields missing in the RSS fallback and to recover each
    paper's submission time (RSS exposes only the announcement date). The
    arxiv.org/abs host is separate from export.arxiv.org/api and rarely 429s.
    """
    html = _fetch_html(f'https://arxiv.org/abs/{arxiv_id}', timeout, max_retries)
    return (
        _extract_first_match(_ABS_COMMENTS_RE, html),
        _extract_first_match(_ABS_JREF_RE, html),
        _extract_first_match(_ABS_DOI_RE, html),
        _parse_abs_submitted(html),
    )


def _parse_abs_paper(html: str, arxiv_id: str) -> dict:
    """Build a paper dict (same keys as the API path) from abs-page HTML."""
    versioned = _extract_first_match(_ABS_VERSION_URL_RE, html) or arxiv_id
    authors_match = _ABS_AUTHORS_RE.search(html)
    authors = _ANCHOR_TEXT_RE.findall(authors_match.group(1)) if authors_match else []
    subjects_match = _ABS_SUBJECTS_RE.search(html)
    categories = _SUBJECT_CODE_RE.findall(subjects_match.group(1)) if subjects_match else []
    return {
        'title': ' '.join(_extract_first_match(_ABS_TITLE_RE, html).split()),
        'authors': ', '.join(_html_unescape(author).strip() for author in authors),
        'summary': _extract_first_match(_ABS_ABSTRACT_RE, html),
        'url': f'https://arxiv.org/abs/{versioned}',
        'pdf_url': f'https://arxiv.org/pdf/{versioned}',
        'categories': categories,
        'comment': _extract_first_match(_ABS_COMMENTS_RE, html),
        'journal_ref': _extract_first_match(_ABS_JREF_RE, html),
        'doi': _extract_first_match(_ABS_DOI_RE, html),
    }


def _build_listing_cache_path(day: datetime.date) -> str:
    """Build the per-announcement cache file path."""
    ns = get_cache_namespace_prefix()
    return os.path.join(ARXIV_CACHE_DIR, f'arxiv_{ns}listing_{day:%Y%m%d}.json')


def _validate_listing_cache_payload(raw: object, expected_day: datetime.date) -> list[dict] | None:
    """Validate listing cache payload (schema-2 dict or legacy list of dicts).

    Schema-2 dicts must match ``schema == _LISTING_CACHE_SCHEMA``,
    ``source == 'pastweek'``, ``date == expected_day.isoformat()``, and carry a
    confirmed ``ids`` list matching the cached ``papers`` bare-ID set.
    """
    if isinstance(raw, list):
        items = [item for item in raw if isinstance(item, dict)]
        return items if len(items) == len(raw) else None
    if not isinstance(raw, dict):
        return None
    if (
        raw.get('schema') != _LISTING_CACHE_SCHEMA
        or raw.get('source') != 'pastweek'
        or raw.get('date') != expected_day.isoformat()
    ):
        return None
    raw_ids = raw.get('ids')
    raw_papers = raw.get('papers')
    if not isinstance(raw_ids, list) or not isinstance(raw_papers, list):
        return None
    papers = [item for item in raw_papers if isinstance(item, dict)]
    if len(papers) != len(raw_papers):
        return None
    expected_ids = {
        extract_bare_arxiv_id(str(raw_id)) or str(raw_id).strip()
        for raw_id in raw_ids
        if str(raw_id).strip()
    }
    paper_ids = {
        extract_bare_arxiv_id(str(item.get('url') or ''))
        for item in papers
        if extract_bare_arxiv_id(str(item.get('url') or ''))
    }
    if expected_ids != paper_ids:
        return None
    return papers


def _load_listing_cache(day: datetime.date) -> list[dict] | None:
    """Read and validate cached listing papers for ``day``."""
    cache_path = _build_listing_cache_path(day)
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, encoding='utf-8') as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError):
        print(f'⚠️  Corrupt listing cache ignored: {cache_path}')
        return None
    validated = _validate_listing_cache_payload(raw, day)
    if validated is None:
        print(f'⚠️  Corrupt listing cache ignored: {cache_path}')
        return None
    return validated


def _save_listing_cache(day: datetime.date, listed_ids: list[str], papers: list[dict]) -> None:
    """Persist validated listing papers with schema version and confirmed ID list."""
    payload = {
        'schema': _LISTING_CACHE_SCHEMA,
        'source': 'pastweek',
        'date': day.isoformat(),
        'ids': [extract_bare_arxiv_id(raw_id) or raw_id for raw_id in listed_ids],
        'papers': papers,
    }
    atomic_write_text(
        _build_listing_cache_path(day),
        json.dumps(payload, ensure_ascii=False, indent=2),
    )


def _fetch_via_listing(
    day: datetime.date, arxiv_ids: list[str], max_workers: int = 5
) -> list[dict]:
    """Fetch every paper of one announcement from its abs page.

    Raises ``RuntimeError`` if any abs page fails, so a partial announcement is
    never returned (and therefore never cached).
    """
    print(f'📰 Listing dated {day} has {len(arxiv_ids)} papers; fetching abs pages...')

    def fetch_one(arxiv_id: str) -> dict | None:
        try:
            return _parse_abs_paper(_fetch_html(f'https://arxiv.org/abs/{arxiv_id}'), arxiv_id)
        except Exception as exc:
            print(f'  ⚠️  abs-page fetch failed for {arxiv_id}: {exc}')
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        papers = list(executor.map(fetch_one, arxiv_ids))
    missing = [
        arxiv_id
        for arxiv_id, paper in zip(arxiv_ids, papers, strict=True)
        if paper is None or not paper['title']
    ]
    if missing:
        raise RuntimeError(
            f'{len(missing)} of {len(arxiv_ids)} abs pages for the {day} listing failed '
            f'({", ".join(missing[:5])}); retry in a few minutes.'
        )
    return [paper for paper in papers if paper is not None]


def _enrich_papers(papers: list[dict], max_workers: int = 5) -> None:
    """Fill missing ``comment / journal_ref / doi`` on each paper via abs pages.

    Mutates ``papers`` in place. Individual failures are logged and skipped.
    """

    def enrich_one(paper: dict) -> None:
        arxiv_id = extract_bare_arxiv_id(paper.get('url', ''))
        if not arxiv_id:
            return
        try:
            comment, journal_ref, doi, submitted = _fetch_abs_metadata(arxiv_id)
        except Exception as exc:
            print(f'  ⚠️  abs-page fetch failed for {arxiv_id}: {exc}')
            return
        paper['comment'] = comment
        paper['journal_ref'] = journal_ref
        paper['doi'] = doi
        paper['_submitted_dt'] = submitted

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        list(executor.map(enrich_one, papers))


def get_cooldown_remaining() -> int:
    """Return remaining arXiv API 429 cooldown seconds, or ``0`` if inactive."""
    try:
        with open(ARXIV_COOLDOWN_PATH, encoding='utf-8') as f:
            until = float(f.read().strip())
        return max(0, int(until - time.time()))
    except (FileNotFoundError, ValueError, OSError):
        return 0


def _is_in_cooldown() -> bool:
    """Return True if a recent 429 marked the arXiv API as off-limits."""
    return get_cooldown_remaining() > 0


def _mark_cooldown() -> None:
    """Record that the arXiv API is off-limits until now + ARXIV_COOLDOWN_SECONDS."""
    until = time.time() + ARXIV_COOLDOWN_SECONDS
    atomic_write_text(ARXIV_COOLDOWN_PATH, str(until))


def _fetch_via_api(
    start_t: datetime.datetime,
    end_t: datetime.datetime,
    *,
    _min_split_window: timedelta = timedelta(hours=1),
) -> list[dict]:
    """Fetch papers via arXiv's Atom query API, splitting windows on cap hits.

    Fail-fast on 429 so the caller can fall back to RSS within seconds. If the
    query hits ``ARXIV_MAX_RESULTS``, recursively bisects ``[start_t, end_t)``
    down to ``_min_split_window`` and deduplicates by bare ID rather than
    returning (and caching) a silently truncated result.
    """
    cat_query = build_arxiv_query()
    query = (
        f'{cat_query} AND submittedDate:[{_fmt_arxiv_date(start_t)} TO {_fmt_arxiv_date(end_t)}]'
    )
    arxiv_client = arxiv.Client(
        page_size=100,
        delay_seconds=3.0,
        num_retries=1,
    )
    search = arxiv.Search(
        query=query,
        max_results=ARXIV_MAX_RESULTS,
        sort_by=arxiv.SortCriterion.SubmittedDate,
    )

    papers = []
    raw_count = 0
    for result in arxiv_client.results(search):
        raw_count += 1
        pub_et = result.published.astimezone(ARXIV_TZ)
        if start_t <= pub_et < end_t:
            papers.append(
                {
                    'title': ' '.join(str(result.title or '').split()),
                    'authors': ', '.join(author.name for author in result.authors),
                    'summary': result.summary,
                    'url': result.entry_id,
                    'pdf_url': result.pdf_url,
                    'categories': result.categories,
                    'comment': result.comment or '',
                    'journal_ref': result.journal_ref or '',
                    'doi': result.doi or '',
                }
            )
    if raw_count >= ARXIV_MAX_RESULTS:
        span = end_t - start_t
        if span <= _min_split_window:
            raise RuntimeError(
                f'arXiv Atom API hit {ARXIV_MAX_RESULTS}-paper cap inside '
                f'{start_t} -> {end_t}; refusing to return truncated results.'
            )
        mid_t = start_t + span / 2
        print(
            f'⚠️  arXiv Atom API hit {ARXIV_MAX_RESULTS}-paper cap for '
            f'{start_t} -> {end_t}; bisecting window at {mid_t}...'
        )
        left = _fetch_via_api(start_t, mid_t, _min_split_window=_min_split_window)
        right = _fetch_via_api(mid_t, end_t, _min_split_window=_min_split_window)
        merged: list[dict] = []
        seen_pids: set[str] = set()
        for item in (*left, *right):
            bare = extract_bare_arxiv_id(str(item.get('url') or '')) or str(item.get('url') or '')
            if bare and bare in seen_pids:
                continue
            if bare:
                seen_pids.add(bare)
            merged.append(item)
        return merged
    return papers


def _filter_to_window(
    papers: list[dict], start_t: datetime.datetime, end_t: datetime.datetime
) -> list[dict]:
    """Keep papers whose v1 submission time lies in ``[start_t, end_t)``.

    Inspects the transient ``_submitted_dt`` stashed by enrichment but leaves
    it on the kept dicts so the caller can distinguish papers with a real
    timestamp from fail-open passes (where enrichment failed). A paper with
    no recovered timestamp is kept (fail-open).
    """
    kept = []
    for paper in papers:
        submitted = paper.get('_submitted_dt')
        if submitted is None or start_t <= submitted < end_t:
            kept.append(paper)
    return kept


def _parse_rss_announcement_date(entry: dict, feed: object) -> datetime.date | None:
    """Extract the ET announcement date from an RSS item or channel ``pubDate``."""
    feed_meta = getattr(feed, 'feed', None) or {}
    parsed_tm = (
        entry.get('published_parsed')
        or entry.get('updated_parsed')
        or (feed_meta.get('published_parsed') if isinstance(feed_meta, dict) else None)
        or (feed_meta.get('updated_parsed') if isinstance(feed_meta, dict) else None)
    )
    if parsed_tm is None:
        return None
    try:
        dt_utc = datetime.datetime(*parsed_tm[:6], tzinfo=pytz.UTC)
        return dt_utc.astimezone(ARXIV_TZ).date()
    except (TypeError, ValueError):
        return None


def _fetch_via_rss(
    start_t: datetime.datetime,
    end_t: datetime.datetime,
    *,
    target_day: datetime.date | None = None,
) -> list[dict]:
    """Fetch active-category RSS papers for ``target_day`` or ``[start_t, end_t)``.

    The RSS endpoint is far less rate-limited than the query API but exposes
    only the most recent announcement, so it is a fallback for ``as_of ==
    today`` when the API is 429-ing.

    Only ``announce_type in ('new', 'cross')`` items are kept (replacements and
    entries missing an explicit announcement type are excluded to match the
    daily listing scope). When RSS items or the channel carry a ``pubDate``,
    announcement-date matching is used directly so cross-listed papers submitted
    days earlier in another primary category are retained while stale feeds from
    a prior day are rejected. Without ``pubDate``, items fall back to v1
    submission-window filtering.
    """
    papers = []
    seen_ids: set[str] = set()
    for cat in config.ARXIV_CATEGORIES:
        rss_url = f'https://rss.arxiv.org/rss/{cat}'
        print(f'⚠️  Falling back to RSS feed: {rss_url}')
        xml_text = _fetch_html(rss_url, timeout=20.0, max_retries=2)
        feed = feedparser.parse(xml_text)
        if feed.bozo and not feed.entries:
            raise RuntimeError(f'RSS parse failed ({cat}): {feed.bozo_exception}')

        for entry in feed.entries:
            announce_type = (entry.get('arxiv_announce_type') or '').strip().lower()
            if announce_type not in ('new', 'cross'):
                continue

            announce_day = _parse_rss_announcement_date(entry, feed)
            announced_match = False
            if target_day is not None and announce_day is not None:
                if announce_day != target_day:
                    continue
                announced_match = True

            link = entry.get('link', '') or entry.get('id', '')
            bare = extract_bare_arxiv_id(link)
            if bare and bare in seen_ids:
                continue
            if bare:
                seen_ids.add(bare)

            pdf_url = ''
            for lnk in entry.get('links', []) or []:
                if lnk.get('type') == 'application/pdf':
                    pdf_url = lnk.get('href', '')
                    break
            if not pdf_url and '/abs/' in link:
                pdf_url = link.replace('/abs/', '/pdf/')

            # new RSS format puts authors as a comma-separated string in
            # ``dc:creator``; feedparser surfaces it as ``entry.author`` or
            # populates ``entry.authors`` with one entry containing the joined name
            if entry.get('authors'):
                authors = ', '.join(
                    author.get('name', '') for author in entry.authors if author.get('name')
                )
            else:
                authors = entry.get('author', '')

            papers.append(
                {
                    'title': entry.get('title', '').replace('\n', ' ').strip(),
                    'authors': authors,
                    'summary': entry.get('summary', ''),
                    'url': link,
                    'pdf_url': pdf_url,
                    'categories': [tag['term'] for tag in entry.get('tags', []) if tag.get('term')],
                    'comment': '',
                    'journal_ref': '',
                    'doi': '',
                    '_announced_match': announced_match,
                }
            )

    if papers:
        print(f'🌐 Enriching {len(papers)} papers from abs pages...')
        _enrich_papers(papers)
        matched_by_pubdate = [paper for paper in papers if paper.get('_announced_match')]
        unmatched_pubdate = [paper for paper in papers if not paper.get('_announced_match')]
        if unmatched_pubdate:
            unmatched_pubdate = _filter_to_window(unmatched_pubdate, start_t, end_t)
            if unmatched_pubdate and not any(
                paper.get('_submitted_dt') is not None for paper in unmatched_pubdate
            ):
                # every unverified item passed only via fail-open; discard so retry can re-fetch
                print(
                    '⚠️  All undated RSS papers came through fail-open (abs-page enrichment '
                    'failed for every one); discarding result so the next retry can re-fetch.'
                )
                unmatched_pubdate = []
        papers = matched_by_pubdate + unmatched_pubdate
        print(f'🪟 {len(papers)} of the announcement matched the target day / window.')

    for paper in papers:
        paper.pop('_submitted_dt', None)
        paper.pop('_announced_match', None)
    return papers


def fetch_arxiv_papers(
    as_of: datetime.datetime | None = None,
    *,
    allow_api_fallback: bool = False,
) -> list[dict]:
    """Fetch active-category arXiv papers announced in the listing dated ``as_of``.

    The per-category ``pastweek`` listing page is the source of truth for the
    last ~5 announcements: each configured category is validated for date
    availability, declared entry count, and pagination completeness before IDs
    are merged and fetched from abs pages.

    Six listing states govern behavior:
    - ``'listed'``: complete announcement across all categories; fetch abs pages.
    - ``'skipped'``: confirmed no announcement on ``day``; return ``[]``.
    - ``'pending'``: newer than latest listing; raise ``ListingPendingError``.
    - ``'incomplete'``: truncated page or partial category update; raise
      ``ListingIncompleteError``.
    - ``'unreachable'``: listing fetch/parse failed; raise
      ``ListingUnreachableError`` unless ``allow_api_fallback=True``.
    - ``'older'``: predates ``pastweek`` coverage; fall back to the
      holiday-aware submission-window Export API (with RSS fallback on 429).

    Args:
        as_of: Reference timestamp; defaults to ``now`` in the Eastern timezone.
        allow_api_fallback: When True, allow submission-window API fallback even
            if ``pastweek`` is unreachable (for explicit manual recovery only).

    Returns:
        A list of paper dicts keyed by ``title``, ``authors``, ``summary``,
        ``url``, ``pdf_url``, ``categories``, ``comment``, ``journal_ref``,
        ``doi``. Empty when the window is empty (weekend / holiday deferral).

    Raises:
        ListingPendingError: If the listing is pending, incomplete, or unreachable.
        RuntimeError: If an active API 429 cooldown blocks a historical fetch or
            required abs pages fail to download.
    """
    start_t, end_t = get_arxiv_sync_window(as_of=as_of)
    print(f'🔍 Fetching arXiv announcements (Submission window: {start_t} -> {end_t} ET)')

    if start_t >= end_t:
        print('✅ Empty window (weekend); nothing to fetch.')
        return []

    day = _to_et(as_of).date()
    by_category = fetch_listings_by_category()
    state, listed_ids, detail = classify_listing_day(day, by_category)
    if state == 'listed':
        expected_bare = [extract_bare_arxiv_id(raw_id) or raw_id for raw_id in listed_ids]
        cached_papers = _load_listing_cache(day)
        cached_by_bare: dict[str, dict] = {}
        if cached_papers:
            for item in cached_papers:
                bare = extract_bare_arxiv_id(str(item.get('url') or ''))
                if bare and bare not in cached_by_bare:
                    cached_by_bare[bare] = item

        if expected_bare and set(expected_bare).issubset(cached_by_bare):
            ordered = [cached_by_bare[bare] for bare in expected_bare]
            if len(cached_by_bare) != len(expected_bare):
                _save_listing_cache(day, listed_ids, ordered)
            print(f'📁 Listing cache hit ({len(ordered)} papers); skipping arXiv request.')
            return ordered

        missing_ids = [
            raw_id
            for raw_id, bare in zip(listed_ids, expected_bare, strict=True)
            if bare not in cached_by_bare
        ]
        if cached_by_bare and missing_ids:
            print(
                f'⚠️  Listing cache mismatch for {day} '
                f'(cached {len(cached_by_bare)}, expected {len(expected_bare)}); '
                f'fetching {len(missing_ids)} missing paper(s)...'
            )
            fetched_missing = _fetch_via_listing(day, missing_ids)
            for item in fetched_missing:
                bare = extract_bare_arxiv_id(str(item.get('url') or ''))
                if bare:
                    cached_by_bare[bare] = item
            papers = [cached_by_bare[bare] for bare in expected_bare if bare in cached_by_bare]
        else:
            papers = _fetch_via_listing(day, listed_ids) if listed_ids else []

        if papers:
            _save_listing_cache(day, listed_ids, papers)
        print(f'✅ Found {len(papers)} papers in the listing dated {day}.')
        return papers
    if state == 'skipped':
        print(f'✅ arXiv published no listing dated {day}; nothing to fetch.')
        return []
    if state == 'pending':
        raise ListingPendingError(detail)
    if state == 'incomplete':
        raise ListingIncompleteError(
            f'arXiv listing for {day} is incomplete ({detail}); retry later.'
        )
    if state == 'unreachable':
        if not allow_api_fallback:
            raise ListingUnreachableError(
                f'arXiv pastweek listing is unreachable ({detail}); retry later '
                'or pass --allow-api-fallback for manual submission-window recovery.'
            )
        print(
            f'⚠️  pastweek unreachable ({detail}); using manual submission-window API fallback '
            '(may differ from the official announcement listing).'
        )
    elif state == 'older':
        deferred = _find_holiday_deferral(day)
        if deferred:
            holiday_day, holiday_name = deferred
            print(
                f'✅ arXiv published no listing dated {day} '
                f'({holiday_name} on {holiday_day}); skipping historical API fallback.'
            )
            return []
        cached_listing = _load_listing_cache(day)
        if cached_listing:
            print(
                f'📁 Historical listing cache hit ({len(cached_listing)} papers); '
                'skipping arXiv request.'
            )
            return cached_listing
        print(
            f'ℹ️  {day} predates arXiv pastweek coverage; using submission-window API '
            '(historical API results may differ slightly from the original announcement listing).'
        )

    cached = _load_cache(start_t, end_t)
    if cached is not None:
        print(f'📁 Cache hit ({len(cached)} papers); skipping arXiv request.')
        return cached

    age_hours = (datetime.datetime.now(ARXIV_TZ) - end_t).total_seconds() / 3600
    window_is_recent = age_hours <= 26

    if window_is_recent and _is_in_cooldown():
        print('⏭️  Skipping API (recent 429 cooldown active); going straight to RSS.')
        papers = _fetch_via_rss(start_t, end_t, target_day=day)
    elif _is_in_cooldown() and not window_is_recent:
        # historical windows have no RSS fallback, but still respect the cooldown
        remaining_min = max(1, (get_cooldown_remaining() + 59) // 60)
        raise RuntimeError(
            f'arXiv API cooldown active (set after a recent HTTP 429); '
            f'retry in ~{remaining_min} min.'
        )
    else:
        try:
            papers = _fetch_via_api(start_t, end_t)
        except (arxiv.HTTPError, _UrllibHTTPError) as exc:
            status = getattr(exc, 'status', None) or getattr(exc, 'code', None)
            if status != 429:
                raise
            _mark_cooldown()
            print(f'⚠️  API returned 429; cooldown set for {ARXIV_COOLDOWN_SECONDS // 60} min.')
            if not window_is_recent:
                raise
            papers = _fetch_via_rss(start_t, end_t, target_day=day)

    papers.sort(key=lambda paper: extract_bare_arxiv_id(paper.get('url', '')) or '', reverse=True)
    # never cache an empty result: a degraded RSS fallback during a 429 can
    # return [] and would otherwise mask the real window data on later runs
    if papers:
        _save_cache(start_t, end_t, papers)
    print(f'✅ Found {len(papers)} papers within the sync window.')
    return papers
