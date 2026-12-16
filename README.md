<div align="center">
  <p>
    <a href="https://jyangch.github.io/arxiv-lens/">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="static/logo-dark.svg" />
        <source media="(prefers-color-scheme: light)" srcset="static/logo-light.svg" />
        <img src="static/logo-light.svg" alt="arXiv Lens" height="48" />
      </picture>
    </a>
  </p>
  <p>Bilingual (<code>中 / EN</code>) daily <code>astro-ph.HE</code> literature workbench and static digest for high-energy astrophysics.</p>
  <p><a href="https://jyangch.github.io/arxiv-lens/"><strong>Live Daily Digest →</strong></a></p>
</div>

## Features

- **Bilingual Daily Digests**: Ingests `astro-ph.HE` submissions (with weekend/holiday deferral awareness) and generates structured Chinese/English summaries, 16-topic classification, method tags, and astrophysical source badges.
- **Search, Similarity & Recommendations**: Persistent SQLite corpus (`reports/.data/papers.db`) with full-text search, similar-paper discovery, and personalized `LinearSVC` ranking trained on your Starred papers and Obsidian notes.
- **Rollups & Citations**: Week / Month / Year trend summaries with Topic-Time matrices plus citation counts from NASA SciX / ADS (with zero-token INSPIRE-HEP fallback).
- **Flexible LLM Backends**: Works with Gemini (`agy` CLI or API), Claude (CLI or API), and OpenAI (Codex CLI or API), with automatic chunking and zero-LLM layout re-rendering.
- **Privacy-Safe Sharing**: Read-only LAN group mode with per-browser local stars, or single-snapshot GitHub Pages publishing guarded by a fail-closed privacy audit.

## Quick Start

```bash
pip install -r requirements.txt
uvicorn server:app --port 8080
```

Open <http://localhost:8080> to browse reports, search (`/`), explore recommendations, or generate a new daily digest from the top bar.

### CLI Commands

```bash
# Daily digest generation
python report.py
python report.py --date 2026-11-13

# Corpus search, similarity, recommendations & zero-LLM re-render
python corpus.py search "EP240414a"
python corpus.py similar 2611.12945
python corpus.py recommend --days 30
python corpus.py rerender

# Citation counts (NASA SciX / INSPIRE-HEP)
python citations.py refresh --days 30 --rerender

# Static site build & privacy-audited GitHub Pages publish
python pages.py build
python pages.py publish --dry-run
python pages.py publish
```

## Configuration

Place settings in a gitignored `.env` file in the project root. Common options are listed below; see [`core/config.py`](core/config.py) for all variables and defaults.

| Variable | Purpose | Default |
|---|---|---|
| `PREFERRED_PROVIDER` | LLM provider (`gemini`, `claude`, or `openai`) | `gemini` |
| `GEMINI_BACKEND` | `cli` (`agy`) or `api` (`GEMINI_API_KEY`) | `cli` |
| `OBSIDIAN_VAULT_PATH` | Local Obsidian vault root for `Save to Obsidian` | — |
| `SCIX_API_TOKEN` | NASA SciX / ADS token (falls back to INSPIRE-HEP if unset) | — |
| `ALLOWED_NETS` / `UI_TOKEN` | LAN CIDR allowlist and owner `/unlock` token for read-only sharing | — |
| `AUTO_PUBLISH_SITE` | Auto-publish static snapshot to `gh-pages` after web generation (`1` / `0`) | `0` |
| `SITE_TITLE` / `SITE_REPO_URL` | Static site header title and optional GitHub link | `arXiv Lens` |

## License

GPL-3.0. See [LICENSE](LICENSE).
