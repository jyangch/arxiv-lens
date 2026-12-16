"""Provider keys, model defaults, paths, and runtime configuration.

All values come from environment variables (optionally loaded from a local
gitignored ``.env`` file); defaults are baked in for offline runs (though API
keys must be supplied -- an empty key disables the provider).
"""

import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_dotenv() -> None:
    """Populate unset environment variables from a local ``.env`` file if present."""
    if 'pytest' in sys.modules:
        return
    env_path = os.path.join(_PROJECT_ROOT, '.env')
    try:
        with open(env_path, encoding='utf-8') as f:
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
        env_value = raw_value.strip()
        if len(env_value) >= 2 and env_value[0] == env_value[-1] and env_value[0] in ('"', "'"):
            env_value = env_value[1:-1]
        if key:
            os.environ.setdefault(key, env_value)


def _parse_env_bool(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable (``1``/``true``/``yes``/``on``)."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


_load_dotenv()

REPORTS_DIR = 'reports'
STARRED_REPORT = 'starred.html'

PREFERRED_PROVIDER = os.getenv('PREFERRED_PROVIDER', 'gemini')  # 'claude' | 'gemini' | 'openai'
FALLBACK_ORDER = tuple(
    provider.strip()
    for provider in os.getenv('FALLBACK_ORDER', 'gemini').split(',')
    if provider.strip()
)

CLAUDE_BACKEND = os.getenv('CLAUDE_BACKEND', 'cli')
CLAUDE_API_KEY = os.getenv('CLAUDE_API_KEY', '')
CLAUDE_MODEL = os.getenv('CLAUDE_MODEL', 'claude-opus-4-6')

GEMINI_BACKEND = os.getenv('GEMINI_BACKEND', 'cli')
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
GEMINI_MODEL = os.getenv('GEMINI_MODEL', 'gemini-4-hydrogen-high')
AGY_CLI = os.getenv('AGY_CLI', '')
MAX_PAPERS_PER_CHUNK = int(os.getenv('MAX_PAPERS_PER_CHUNK', '25'))

OPENAI_BACKEND = os.getenv('OPENAI_BACKEND', 'codex')
OPENAI_API_KEY = os.getenv('OPENAI_API_KEY', '')
OPENAI_MODEL = os.getenv('OPENAI_MODEL', 'gpt-5.5')
CODEX_CLI = os.getenv('CODEX_CLI', '')

OBSIDIAN_VAULT_PATH = os.path.expanduser(os.getenv('OBSIDIAN_VAULT_PATH', '')).strip()
OBSIDIAN_ARXIV_FOLDER = os.getenv('OBSIDIAN_ARXIV_FOLDER', 'Arxiv-Notes')

ARXIV_DATA_DIR = os.getenv('ARXIV_DATA_DIR', './reports/.data')
ALLOWED_NETS = tuple(
    cidr.strip() for cidr in os.getenv('ALLOWED_NETS', '').split(',') if cidr.strip()
)
UI_TOKEN = os.getenv('UI_TOKEN', '')
SCIX_API_URL = os.getenv('SCIX_API_URL', 'https://api.adsabs.harvard.edu/v1/search/query')
SCIX_API_TOKEN = os.getenv('SCIX_API_TOKEN', '')
SITE_OUTPUT_DIR = os.getenv('SITE_OUTPUT_DIR', './dist/site')
SITE_TITLE = os.getenv('SITE_TITLE', 'arXiv Lens')
SITE_REPO_URL = os.getenv('SITE_REPO_URL', 'https://github.com/jyangch/arxiv-lens').strip()
AUTO_PUBLISH_SITE = _parse_env_bool('AUTO_PUBLISH_SITE', False)
PUBLISH_REMOTE = os.getenv('PUBLISH_REMOTE', 'origin').strip() or 'origin'
PUBLISH_BRANCH = os.getenv('PUBLISH_BRANCH', 'gh-pages').strip() or 'gh-pages'
PUBLISH_REFRESH_CITATIONS = _parse_env_bool('PUBLISH_REFRESH_CITATIONS', False)
