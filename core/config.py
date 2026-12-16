"""Provider keys, model defaults, paths, and runtime configuration.

All values come from environment variables (optionally loaded from a local
gitignored ``.env`` file). When an API key is supplied without explicit CLI
overrides, the matching provider automatically selects its public API backend
and public default model; without API keys, local CLI defaults are preserved.
"""

import ipaddress
import os
import re
import subprocess
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROJECT_ROOT = PROJECT_ROOT
_ENV_KEY_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_ARXIV_CATEGORY_RE = re.compile(r'^[a-zA-Z]+(?:-[a-zA-Z]+)*(?:\.[a-zA-Z]+(?:-[a-zA-Z]+)*)?$')
_SSH_REMOTE_RE = re.compile(r'^(?:ssh://)?git@([^:/]+)(?::\d+)?[:/](.+)$')
_URL_CREDENTIALS_RE = re.compile(r'^(https?://)[^@\s/]+@', re.IGNORECASE)
_ALLOWED_PROVIDERS = ('gemini', 'openai', 'claude')
_ALLOWED_BACKENDS: dict[str, tuple[str, ...]] = {
    'gemini': ('api', 'cli'),
    'openai': ('api', 'codex'),
    'claude': ('api', 'cli'),
}
_CANONICAL_CATEGORIES: dict[str, str] = {
    'astro-ph.he': 'astro-ph.HE',
    'astro-ph.ga': 'astro-ph.GA',
    'astro-ph.co': 'astro-ph.CO',
    'astro-ph.sr': 'astro-ph.SR',
    'astro-ph.ep': 'astro-ph.EP',
    'astro-ph.im': 'astro-ph.IM',
    'gr-qc': 'gr-qc',
    'hep-ph': 'hep-ph',
    'hep-th': 'hep-th',
    'hep-ex': 'hep-ex',
}
_ALLOWED_CITATION_MODES = frozenset({'auto', 'scix', 'inspire', 'off'})
_ALLOWED_LANGS = ('zh', 'en')
ASTRO_OBJECT_PREFIXES = ('astro-ph', 'gr-qc')
_ASTRO_OBJECT_PREFIXES = ASTRO_OBJECT_PREFIXES
_PHYSICS_CITATION_PREFIXES = ('astro-ph', 'gr-qc', 'hep-', 'nucl-')

_API_DEFAULT_MODELS: dict[str, str] = {
    'gemini': 'gemini-4-hydrogen',
    'openai': 'gpt-6.2-sol',
    'claude': 'claude-sonnet-5-5',
}
_CLI_DEFAULT_MODELS: dict[str, str] = {
    'gemini': 'gemini-4-hydrogen-high',
    'openai': 'gpt-5.5',
    'claude': 'claude-opus-4-6',
}

REPORTS_DIR = 'reports'
STARRED_REPORT = 'starred.html'


def _parse_dotenv_value(raw_value: str) -> str:
    """Parse a scalar ``.env`` value with inline comments and double-quote escapes."""
    text = raw_value.strip()
    if not text:
        return ''
    quote = text[0]
    if quote == '"':
        chars: list[str] = []
        escaped = False
        for idx in range(1, len(text)):
            ch = text[idx]
            if escaped:
                if ch in ('"', '\\'):
                    chars.append(ch)
                elif ch == 'n':
                    chars.append('\n')
                elif ch == 't':
                    chars.append('\t')
                else:
                    chars.append('\\' + ch)
                escaped = False
                continue
            if ch == '\\':
                escaped = True
                continue
            if ch == '"':
                return ''.join(chars)
            chars.append(ch)
        return text
    if quote == "'":
        end_idx = text.find("'", 1)
        if end_idx != -1:
            return text[1:end_idx]
        return text
    # strip unquoted inline comment preceded by whitespace
    for idx, ch in enumerate(text):
        if ch == '#' and idx > 0 and text[idx - 1].isspace():
            return text[:idx].rstrip()
    return text


def _load_dotenv(env_path: str | None = None, *, force: bool = False) -> None:
    """Populate unset environment variables from a local ``.env`` file if present."""
    if not force and 'pytest' in sys.modules:
        return
    resolved_path = env_path or os.path.join(PROJECT_ROOT, '.env')
    try:
        with open(resolved_path, encoding='utf-8') as f:
            lines = f.read().splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].strip()
        key, sep, raw_value = line.partition('=')
        if not sep:
            continue
        key = key.strip()
        if not key or not _ENV_KEY_RE.fullmatch(key):
            continue
        env_value = _parse_dotenv_value(raw_value)
        os.environ.setdefault(key, env_value)


def _parse_bool_literal(raw: str) -> bool | None:
    """Parse an explicit boolean literal, returning ``None`` if unrecognized."""
    lowered = raw.strip().lower()
    if lowered in ('1', 'true', 'yes', 'on'):
        return True
    if lowered in ('0', 'false', 'no', 'off'):
        return False
    return None


def _parse_env_bool(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable, raising on invalid non-empty literals."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    parsed = _parse_bool_literal(raw)
    if parsed is None:
        raise ValueError(f'invalid {name}={raw!r}; expected 1/0 or true/false')
    return parsed


def _parse_positive_int_env(name: str, default: int) -> int:
    """Parse a positive integer environment variable, falling back when empty."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f'invalid {name}={raw!r}; expected a positive integer') from exc
    if value < 1:
        raise ValueError(f'invalid {name}={raw!r}; expected an integer >= 1')
    return value


def _parse_allowed_nets(raw: str) -> tuple[str, ...]:
    """Validate and normalize a comma-separated list of IPv4/IPv6 CIDR strings."""
    nets = tuple(cidr.strip() for cidr in (raw or '').split(',') if cidr.strip())
    for cidr in nets:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise ValueError(f'invalid ALLOWED_NETS entry {cidr!r}: {exc}') from exc
    return nets


def is_legacy_he_categories(categories: tuple[str, ...] | None = None) -> bool:
    """Return True when the active feed is strictly the legacy ``astro-ph.HE`` single category."""
    active = ARXIV_CATEGORIES if categories is None else categories
    return len(active) == 1 and active[0].lower() == 'astro-ph.he'


def require_valid_config() -> None:
    """Raise ``RuntimeError`` when import-time configuration validation recorded an error.

    Raises:
        RuntimeError: If ``STARTUP_ERROR`` is set.
    """
    if STARTUP_ERROR:
        raise RuntimeError(f'Invalid configuration: {STARTUP_ERROR}')


def parse_arxiv_categories(raw: str) -> tuple[str, ...]:
    """Parse and validate a comma-separated arXiv category list.

    Empty input defaults to ``('astro-ph.HE',)``. Valid tokens are deduplicated
    case-insensitively while preserving the first spelling and order.

    Args:
        raw: Comma-separated arXiv category string (e.g. ``'astro-ph.GA, gr-qc'``).

    Returns:
        Non-empty tuple of validated arXiv category identifiers.

    Raises:
        ValueError: If any non-empty token is not a valid arXiv category code.
    """
    tokens = [part.strip() for part in (raw or '').split(',') if part.strip()]
    if not tokens:
        return ('astro-ph.HE',)
    categories: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if not _ARXIV_CATEGORY_RE.fullmatch(token):
            raise ValueError(
                f'invalid arXiv category {token!r}; expected e.g. astro-ph.HE, gr-qc, cs.AI'
            )
        lowered = token.lower()
        canonical = _CANONICAL_CATEGORIES.get(lowered, token)
        if lowered not in seen:
            seen.add(lowered)
            categories.append(canonical)
    return tuple(categories)


def _normalize_git_remote_url(raw_url: str) -> str:
    """Convert a git remote URL into a safe public HTTPS repository link."""
    cleaned = (raw_url or '').strip()
    if not cleaned:
        return ''
    ssh_match = _SSH_REMOTE_RE.match(cleaned)
    if ssh_match:
        host, path = ssh_match.group(1), ssh_match.group(2).lstrip('/')
        cleaned = f'https://{host}/{path}'
    cleaned = _URL_CREDENTIALS_RE.sub(r'\1', cleaned)
    if not cleaned.startswith(('https://', 'http://')):
        return ''
    cleaned = cleaned.rstrip('/')
    if cleaned.endswith('.git'):
        cleaned = cleaned[:-4]
    return cleaned.rstrip('/')


def resolve_site_repo_url(raw: str | None = None, repo_dir: str = _PROJECT_ROOT) -> str:
    """Resolve the repository URL rendered in the static site topbar.

    Pass ``''`` to hide the link, an explicit HTTP(S) URL to use it verbatim,
    or ``'auto'`` to derive the clean HTTPS URL from ``git remote get-url origin``.

    Args:
        raw: Configured ``SITE_REPO_URL`` value (defaults to module ``SITE_REPO_URL``).
        repo_dir: Git repository directory inspected when resolving ``'auto'``.

    Returns:
        Normalized public repository URL, or ``''`` when hidden or unavailable.
    """
    candidate = (SITE_REPO_URL if raw is None else raw).strip()
    if not candidate or candidate.lower() in ('off', 'none', 'false', '0'):
        return ''
    if candidate.lower() != 'auto':
        return _normalize_git_remote_url(candidate)
    try:
        proc = subprocess.run(
            ['git', '-C', repo_dir, 'remote', 'get-url', 'origin'],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    if proc.returncode != 0:
        return ''
    return _normalize_git_remote_url(proc.stdout)


def is_astro_objects_enabled(categories: tuple[str, ...] | None = None) -> bool:
    """Return True when astrophysical source designation badges should be extracted.

    Args:
        categories: Optional category tuple override (defaults to ``ARXIV_CATEGORIES``).

    Returns:
        Boolean flag controlling ``core.objects.extract_objects``.

    Raises:
        ValueError: If ``ENABLE_ASTRO_OBJECTS`` is not ``auto`` or a boolean literal.
    """
    mode = (ENABLE_ASTRO_OBJECTS or 'auto').strip().lower()
    if mode != 'auto':
        parsed = _parse_bool_literal(mode)
        if parsed is None:
            raise ValueError(
                f'invalid ENABLE_ASTRO_OBJECTS={ENABLE_ASTRO_OBJECTS!r}; expected auto, 1, or 0'
            )
        return parsed
    active = ARXIV_CATEGORIES if categories is None else categories
    return any(cat.lower().startswith(_ASTRO_OBJECT_PREFIXES) for cat in active)


def get_citation_mode(categories: tuple[str, ...] | None = None) -> str:
    """Return the effective citation provider mode for the active categories.

    Under ``CITATION_PROVIDER=auto``, astronomy and high-energy/nuclear physics
    categories use ``'auto'`` (SciX with INSPIRE-HEP fallback), while non-physics
    categories return ``'off'`` so cards omit inapplicable SciX links.

    Args:
        categories: Optional category tuple override (defaults to ``ARXIV_CATEGORIES``).

    Returns:
        One of ``'auto'``, ``'scix'``, ``'inspire'``, or ``'off'``.

    Raises:
        ValueError: If ``CITATION_PROVIDER`` is not a recognized mode.
    """
    raw = (CITATION_PROVIDER or 'auto').strip().lower()
    if raw not in _ALLOWED_CITATION_MODES:
        raise ValueError(
            f'invalid CITATION_PROVIDER={CITATION_PROVIDER!r}; '
            f'expected one of {sorted(_ALLOWED_CITATION_MODES)}'
        )
    if raw != 'auto':
        return raw
    active = ARXIV_CATEGORIES if categories is None else categories
    if any(cat.lower().startswith(_PHYSICS_CITATION_PREFIXES) for cat in active):
        return 'auto'
    return 'off'


def _resolve_provider_defaults() -> dict[str, object]:
    """Compute effective provider, backend, and model settings from the environment."""
    gemini_key = os.getenv('GEMINI_API_KEY', '').strip()
    openai_key = os.getenv('OPENAI_API_KEY', '').strip()
    claude_key = os.getenv('CLAUDE_API_KEY', '').strip()

    raw_gemini_backend = os.getenv('GEMINI_BACKEND', '').strip().lower()
    gemini_backend = raw_gemini_backend or ('api' if gemini_key else 'cli')
    if gemini_backend not in _ALLOWED_BACKENDS['gemini']:
        raise ValueError(
            f'invalid GEMINI_BACKEND={gemini_backend!r}; expected one of {list(_ALLOWED_BACKENDS["gemini"])}'
        )

    raw_openai_backend = os.getenv('OPENAI_BACKEND', '').strip().lower()
    openai_backend = raw_openai_backend or ('api' if openai_key else 'codex')
    if openai_backend not in _ALLOWED_BACKENDS['openai']:
        raise ValueError(
            f'invalid OPENAI_BACKEND={openai_backend!r}; expected one of {list(_ALLOWED_BACKENDS["openai"])}'
        )

    raw_claude_backend = os.getenv('CLAUDE_BACKEND', '').strip().lower()
    claude_backend = raw_claude_backend or ('api' if claude_key else 'cli')
    if claude_backend not in _ALLOWED_BACKENDS['claude']:
        raise ValueError(
            f'invalid CLAUDE_BACKEND={claude_backend!r}; expected one of {list(_ALLOWED_BACKENDS["claude"])}'
        )

    gemini_model = os.getenv('GEMINI_MODEL', '').strip() or (
        _API_DEFAULT_MODELS['gemini'] if gemini_backend == 'api' else _CLI_DEFAULT_MODELS['gemini']
    )
    openai_model = os.getenv('OPENAI_MODEL', '').strip() or (
        _API_DEFAULT_MODELS['openai'] if openai_backend == 'api' else _CLI_DEFAULT_MODELS['openai']
    )
    claude_model = os.getenv('CLAUDE_MODEL', '').strip() or (
        _API_DEFAULT_MODELS['claude'] if claude_backend == 'api' else _CLI_DEFAULT_MODELS['claude']
    )

    api_keyed = [
        name
        for name, key in (
            ('gemini', gemini_key),
            ('openai', openai_key),
            ('claude', claude_key),
        )
        if key
    ]

    raw_preferred = os.getenv('PREFERRED_PROVIDER', '').strip().lower()
    if raw_preferred:
        if raw_preferred not in _ALLOWED_PROVIDERS:
            raise ValueError(
                f'invalid PREFERRED_PROVIDER={raw_preferred!r}; '
                f'expected one of {list(_ALLOWED_PROVIDERS)}'
            )
        preferred = raw_preferred
    elif api_keyed:
        preferred = api_keyed[0]
    else:
        preferred = 'gemini'

    raw_fallback = os.getenv('FALLBACK_ORDER', '').strip()
    if raw_fallback:
        fallback_items = list(
            dict.fromkeys(
                provider.strip().lower() for provider in raw_fallback.split(',') if provider.strip()
            )
        )
        if not fallback_items:
            raise ValueError(
                f'invalid FALLBACK_ORDER={raw_fallback!r}; '
                f'expected subset of {list(_ALLOWED_PROVIDERS)}'
            )
        invalid_fb = [provider for provider in fallback_items if provider not in _ALLOWED_PROVIDERS]
        if invalid_fb:
            raise ValueError(
                f'invalid FALLBACK_ORDER entries {invalid_fb!r}; '
                f'expected subset of {list(_ALLOWED_PROVIDERS)}'
            )
        fallback = tuple(fallback_items)
    else:
        ordered = [preferred] + [name for name in api_keyed if name != preferred]
        fallback = tuple(ordered)

    return {
        'PREFERRED_PROVIDER': preferred,
        'FALLBACK_ORDER': fallback,
        'CLAUDE_BACKEND': claude_backend,
        'CLAUDE_API_KEY': claude_key,
        'CLAUDE_MODEL': claude_model,
        'GEMINI_BACKEND': gemini_backend,
        'GEMINI_API_KEY': gemini_key,
        'GEMINI_MODEL': gemini_model,
        'OPENAI_BACKEND': openai_backend,
        'OPENAI_API_KEY': openai_key,
        'OPENAI_MODEL': openai_model,
    }


def reload_config(*, load_dotenv: bool = False, env_path: str | None = None) -> None:
    """Re-read all runtime configuration attributes from ``os.environ``.

    Args:
        load_dotenv: When True, populate unset env vars from ``.env`` first.
        env_path: Optional explicit ``.env`` file path when ``load_dotenv=True``.

    Raises:
        ValueError: If any configuration variable fails validation.
    """
    if load_dotenv:
        _load_dotenv(env_path=env_path, force=True)

    categories = parse_arxiv_categories(os.getenv('ARXIV_CATEGORY', 'astro-ph.HE'))
    citation_provider = os.getenv('CITATION_PROVIDER', 'auto').strip().lower() or 'auto'
    if citation_provider not in _ALLOWED_CITATION_MODES:
        raise ValueError(
            f'invalid CITATION_PROVIDER={citation_provider!r}; '
            f'expected one of {sorted(_ALLOWED_CITATION_MODES)}'
        )
    enable_objects_raw = os.getenv('ENABLE_ASTRO_OBJECTS', 'auto').strip().lower() or 'auto'
    if enable_objects_raw != 'auto' and _parse_bool_literal(enable_objects_raw) is None:
        raise ValueError(
            f'invalid ENABLE_ASTRO_OBJECTS={enable_objects_raw!r}; expected auto, 1, or 0'
        )
    default_lang = os.getenv('DEFAULT_LANG', 'zh').strip().lower() or 'zh'
    if default_lang not in _ALLOWED_LANGS:
        raise ValueError(
            f'invalid DEFAULT_LANG={default_lang!r}; expected one of {list(_ALLOWED_LANGS)}'
        )

    provider_settings = _resolve_provider_defaults()
    max_papers_per_chunk = _parse_positive_int_env('MAX_PAPERS_PER_CHUNK', 25)
    allowed_nets = _parse_allowed_nets(os.getenv('ALLOWED_NETS', ''))
    auto_publish_site = _parse_env_bool('AUTO_PUBLISH_SITE', False)
    publish_refresh_citations = _parse_env_bool('PUBLISH_REFRESH_CITATIONS', False)
    raw_repo_url = os.getenv('SITE_REPO_URL')
    resolved_repo_url = (
        resolve_site_repo_url('auto')
        if raw_repo_url is None
        else resolve_site_repo_url(raw_repo_url)
    )

    globals().update(
        {
            **provider_settings,
            'STARTUP_ERROR': None,
            'ARXIV_CATEGORIES': categories,
            'ARXIV_CATEGORY': ','.join(categories),
            'DOMAIN_PROFILE': os.getenv('DOMAIN_PROFILE', 'auto').strip() or 'auto',
            'TOPICS_FILE': os.getenv('TOPICS_FILE', '').strip(),
            'ENABLE_ASTRO_OBJECTS': enable_objects_raw,
            'CITATION_PROVIDER': citation_provider,
            'DEFAULT_LANG': default_lang,
            'AGY_CLI': os.getenv('AGY_CLI', '').strip(),
            'MAX_PAPERS_PER_CHUNK': max_papers_per_chunk,
            'CODEX_CLI': os.getenv('CODEX_CLI', '').strip(),
            'OBSIDIAN_VAULT_PATH': os.path.expanduser(os.getenv('OBSIDIAN_VAULT_PATH', '').strip()),
            'OBSIDIAN_ARXIV_FOLDER': os.getenv('OBSIDIAN_ARXIV_FOLDER', 'Arxiv-Notes'),
            'ARXIV_DATA_DIR': os.getenv('ARXIV_DATA_DIR', './reports/.data'),
            'ALLOWED_NETS': allowed_nets,
            'UI_TOKEN': os.getenv('UI_TOKEN', ''),
            'SCIX_API_URL': os.getenv(
                'SCIX_API_URL', 'https://api.adsabs.harvard.edu/v1/search/query'
            ),
            'SCIX_API_TOKEN': os.getenv('SCIX_API_TOKEN', ''),
            'SITE_OUTPUT_DIR': os.getenv('SITE_OUTPUT_DIR', './dist/site'),
            'SITE_TITLE': os.getenv('SITE_TITLE', 'arXiv Lens'),
            'SITE_REPO_URL': resolved_repo_url,
            'AUTO_PUBLISH_SITE': auto_publish_site,
            'PUBLISH_REMOTE': os.getenv('PUBLISH_REMOTE', 'origin').strip() or 'origin',
            'PUBLISH_BRANCH': os.getenv('PUBLISH_BRANCH', 'gh-pages').strip() or 'gh-pages',
            'PUBLISH_REFRESH_CITATIONS': publish_refresh_citations,
        }
    )


# declared defaults populated immediately by reload_config() below
ARXIV_CATEGORIES: tuple[str, ...] = ('astro-ph.HE',)
ARXIV_CATEGORY: str = 'astro-ph.HE'
DOMAIN_PROFILE: str = 'auto'
TOPICS_FILE: str = ''
ENABLE_ASTRO_OBJECTS: str = 'auto'
CITATION_PROVIDER: str = 'auto'
DEFAULT_LANG: str = 'zh'
PREFERRED_PROVIDER: str = 'gemini'
FALLBACK_ORDER: tuple[str, ...] = ('gemini',)
CLAUDE_BACKEND: str = 'cli'
CLAUDE_API_KEY: str = ''
CLAUDE_MODEL: str = 'claude-opus-4-6'
GEMINI_BACKEND: str = 'cli'
GEMINI_API_KEY: str = ''
GEMINI_MODEL: str = 'gemini-4-hydrogen-high'
AGY_CLI: str = ''
MAX_PAPERS_PER_CHUNK: int = 25
OPENAI_BACKEND: str = 'codex'
OPENAI_API_KEY: str = ''
OPENAI_MODEL: str = 'gpt-5.5'
CODEX_CLI: str = ''
OBSIDIAN_VAULT_PATH: str = ''
OBSIDIAN_ARXIV_FOLDER: str = 'Arxiv-Notes'
ARXIV_DATA_DIR: str = './reports/.data'
ALLOWED_NETS: tuple[str, ...] = ()
UI_TOKEN: str = ''
SCIX_API_URL: str = 'https://api.adsabs.harvard.edu/v1/search/query'
SCIX_API_TOKEN: str = ''
SITE_OUTPUT_DIR: str = './dist/site'
SITE_TITLE: str = 'arXiv Lens'
SITE_REPO_URL: str = ''
AUTO_PUBLISH_SITE: bool = False
PUBLISH_REMOTE: str = 'origin'
PUBLISH_BRANCH: str = 'gh-pages'
PUBLISH_REFRESH_CITATIONS: bool = False
STARTUP_ERROR: str | None = None

_load_dotenv()
try:
    reload_config()
except ValueError as _startup_exc:
    STARTUP_ERROR = str(_startup_exc)
