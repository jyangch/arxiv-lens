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
  <p>Bilingual (<code>中 / EN</code>) daily arXiv literature workbench and privacy-safe static digest for any arXiv category.</p>
  <p><a href="https://jyangch.github.io/arxiv-lens/"><strong>Live Demo (astro-ph.HE) →</strong></a></p>
</div>

## Features

- **Any arXiv Category**: Built-in curated topic presets for `astro-ph.HE / GA / CO / SR / EP / IM`, `gr-qc`, and `hep-ph`, plus custom `topics.json` (or one-shot LLM generation via `python lens.py topics`) and automatic domain toggles for astrophysical source badges and citations.
- **Bilingual Daily Digests**: Ingests daily arXiv listings (with weekend/holiday deferral awareness) and generates structured Chinese/English summaries, topic filters, method tags, and publication status badges.
- **Search, Similarity & Recommendations**: Persistent SQLite corpus (`reports/.data/papers.db`) with full-text search, similar-paper discovery, and personalized `LinearSVC` ranking trained on your Starred papers and Obsidian notes.
- **Rollups & Citations**: Week / Month / Year trend summaries with Topic-Time heatmaps plus citation counts from NASA SciX / ADS (with zero-token INSPIRE-HEP fallback for astronomy & physics).
- **Zero-Server or Local**: Fork and auto-publish to GitHub Pages via GitHub Actions with zero machine upkeep, or run the full local FastAPI workbench with Obsidian sync and OS-native daily scheduling.

## Quick Start

### Option A: Fork & Auto-Update on GitHub (No Server)

1. **Fork** this repository on GitHub.
2. In your fork's **Settings → Secrets and variables → Actions**:
   - Add one **Secret**: `GEMINI_API_KEY`, `OPENAI_API_KEY`, or `CLAUDE_API_KEY` (public API backend and model are selected automatically).
   - Add **Variables**: `ARXIV_CATEGORY` (e.g. `astro-ph.GA`, `gr-qc`, `cs.AI`), `ENABLE_DAILY_ACTIONS = true`, and optionally `SITE_TITLE`.
3. Open the **Actions** tab on your fork to enable workflows, then run **Daily arXiv Lens Digest → Run workflow** once to create the `gh-pages` branch (on weekends or arXiv holidays, enter a recent weekday in `date` such as `YYYY-MM-DD`). Once it completes, open **Settings → Pages** and set the source branch to `gh-pages`. Subsequent weekday updates run automatically.

### Option B: Local Workbench (Full Web UI + Recommend + Obsidian)

Requires **Python 3.11+**.

```bash
pip install -r requirements.txt
python lens.py init          # Interactive setup wizard (.env + optional topics.json)
python lens.py doctor        # Verify environment, category profile, and LLM config
python report.py             # Generate the latest daily digest
uvicorn server:app --port 8080
```

Open <http://localhost:8080> to browse reports, search (`/`), explore personalized recommendations, or save papers to Obsidian. To automate weekday updates locally (macOS `launchd` or Linux `cron`; default slots are tuned for UTC+8, pass `--times` for other time zones):

```bash
python lens.py schedule install --dry-run   # Preview first
python lens.py schedule install
```

## Configuration

Copy [`.env.example`](.env.example) to `.env` or run `python lens.py init`. Setting any API key automatically activates its public API backend (`gemini-4-hydrogen` with a free tier via Google AI Studio, `gpt-6.2-sol`, or `claude-sonnet-5-5`; override via `*_MODEL`). See [`core/config.py`](core/config.py) for all options and defaults.

| Variable | Purpose | Default |
|---|---|---|
| `ARXIV_CATEGORY` | arXiv category or comma-separated list (e.g. `astro-ph.GA`, `cs.AI`) | `astro-ph.HE` |
| `TOPICS_FILE` | Optional custom `topics.json` path (generate via `python lens.py topics`) | — |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` / `CLAUDE_API_KEY` | Public LLM API key (auto-selects provider, backend, and model) | — |
| `OBSIDIAN_VAULT_PATH` | Local Obsidian vault root for `Save to Obsidian` | — |
| `SCIX_API_TOKEN` | Optional NASA SciX / ADS token (INSPIRE-HEP fallback for physics/astro) | — |
| `AUTO_PUBLISH_SITE` | Auto-publish static snapshot to `gh-pages` after web generation or local scheduled runs (`1` / `0`) | `0` |
| `ALLOWED_NETS` / `UI_TOKEN` | LAN CIDR allowlist and owner `/unlock` token for read-only group sharing | — |

## License

GPL-3.0. See [LICENSE](LICENSE).
