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
  <p>Bring daily arXiv preprints into focus with bilingual (<code>中 / EN</code>) structured digests, cross-day search, trend rollups, and personalized discovery for any category.</p>
  <p><a href="https://jyangch.github.io/arxiv-lens/"><strong>Open Daily Digest (astro-ph.HE) →</strong></a></p>
</div>

## Features

- **Any arXiv Category**: Built-in curated topic presets for `astro-ph.HE / GA / CO / SR / EP / IM`, `gr-qc`, and `hep-ph`, automatic fallback for any other category, custom `topics.json` support, and domain-aware source and citation badges.
- **Bilingual Daily Digests**: Tracks weekday arXiv announcements (with completeness verification, holiday deferrals, and automatic multi-day catch-up) and turns each paper into a structured Chinese/English summary with topic filters, method tags, and publication status badges.
- **Search, Similarity & Recommendations**: Full-text bilingual search across your entire archive, one-click similar-paper lookup, personalized ranking learned from your Starred papers and Obsidian notes, and automatic version/status tracking (`v1 → v2`, `Withdrawn`) for saved papers.
- **Period Rollups & Citations**: Weekly, monthly, and yearly trend summaries with citation counts from NASA SciX / ADS (falling back to token-free INSPIRE-HEP for astronomy and physics).
- **Privacy-Safe Sharing**: Public static builds run an automated privacy audit before publishing. Visitor stars stay local to each browser, while your personal stars, Obsidian notes, and tokens never leave your machine.

## Quick Start

### Option 1: Use Directly (`astro-ph.HE`, Zero Setup)

If you follow **High-Energy Astrophysics**, open [https://jyangch.github.io/arxiv-lens/](https://jyangch.github.io/arxiv-lens/) directly with no installation or API key required. It updates automatically on weekdays with full bilingual (`中 / EN`) browsing, cross-day search, similar papers, period rollups, and per-browser Starred papers.

### Option 2: Host Your Own for Any Category (GitHub Actions, No Server)

Run an automated public digest for any arXiv category (or comma-separated list) on GitHub Pages with zero machine upkeep:

1. **Fork** this repository on GitHub.
2. Open **Settings → Secrets and variables → Actions** in your fork:
   - Add one **Secret**: `GEMINI_API_KEY`, `OPENAI_API_KEY`, or `CLAUDE_API_KEY`.
   - Add **Variables**: `ARXIV_CATEGORY` (e.g. `astro-ph.GA`, `gr-qc`, `cs.AI`), `ENABLE_DAILY_ACTIONS = true`, and optionally `DEFAULT_LANG` (`zh` or `en`) or `SITE_TITLE`. Non-preset categories automatically use a general topic set, or you can commit a custom `topics.json` and set `TOPICS_FILE=topics.json`.
3. Enable workflows in the **Actions** tab and run **Daily arXiv Lens Digest → Run workflow** once to initialize `gh-pages` (on weekends or arXiv holidays, enter a recent weekday in `date`). Then open **Settings → Pages** and select the `gh-pages` branch. Your site will publish at `https://<your-username>.github.io/arxiv-lens/` and update automatically on weekdays with quota-guarded catch-up after delayed announcements.

### Option 3: Local Workbench (Full Features + Obsidian)

For personalized recommendations, one-click **Save to Obsidian**, on-demand generation, or read-only LAN sharing (**Python 3.11+**):

```bash
git clone https://github.com/jyangch/arxiv-lens.git
cd arxiv-lens
pip install -r requirements.txt
python lens.py init          # Interactive setup wizard (.env + optional topics.json)
python lens.py doctor        # Verify Python, profile, and LLM configuration
python report.py             # Generate the latest daily digest
uvicorn server:app --port 8080
```

Open <http://localhost:8080> to browse digests, search (`/`), explore personalized recommendations, track updates on Starred papers, or save notes to Obsidian. Publish a privacy-audited static snapshot anytime with `python pages.py publish` (or set `AUTO_PUBLISH_SITE=1`), and automate weekday catch-up and saved-paper checks locally via macOS `launchd` or Linux `cron` (default times target UTC+8; pass `--times` for other time zones, or `--with-web` on macOS to manage the web server as well):

```bash
python lens.py schedule install --dry-run   # Preview first
python lens.py schedule install
```

## Configuration

Copy [`.env.example`](.env.example) to `.env` or run `python lens.py init`. Setting any public API key (`GEMINI_API_KEY`, `OPENAI_API_KEY`, or `CLAUDE_API_KEY`) automatically activates its API backend. Override the default model with `GEMINI_MODEL`, `OPENAI_MODEL`, or `CLAUDE_MODEL` (see [`.env.example`](.env.example) for defaults and all options).

| Variable | Purpose | Default |
|---|---|---|
| `ARXIV_CATEGORY` | arXiv category or comma-separated list (e.g. `astro-ph.GA`, `cs.AI`) | `astro-ph.HE` |
| `DEFAULT_LANG` | Default display language for first-time visitors (`zh` or `en`) | `zh` |
| `TOPICS_FILE` | Optional custom `topics.json` path (generate with `python lens.py topics`) | — |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` / `CLAUDE_API_KEY` | Public LLM API key (auto-selects provider, backend, and default model) | — |
| `OBSIDIAN_VAULT_PATH` | Local Obsidian vault root for `Save to Obsidian` | — |
| `SCIX_API_TOKEN` | Optional NASA SciX / ADS token (INSPIRE-HEP fallback for astronomy & physics) | — |
| `AUTO_PUBLISH_SITE` | Auto-publish static snapshot to `gh-pages` after web generation or scheduled runs (`1` / `0`) | `0` |
| `ALLOWED_NETS` / `UI_TOKEN` | LAN CIDR allowlist and owner `/unlock` token (always set `UI_TOKEN` when sharing on LAN) | — |

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
