"""Self-hosting CLI for arXiv Lens: init wizard, topic generator, doctor, and scheduler."""

import argparse
import os
import sys

from core import config, profiles, setup_tools

_PRESET_CHOICES: tuple[tuple[str, str], ...] = (
    ('astro-ph.HE', 'High-Energy Astrophysics (16 curated topics)'),
    ('astro-ph.GA', 'Astrophysics of Galaxies (9 topics)'),
    ('astro-ph.CO', 'Cosmology & Nongalactic Astrophysics (9 topics)'),
    ('astro-ph.SR', 'Solar & Stellar Astrophysics (9 topics)'),
    ('astro-ph.EP', 'Earth & Planetary Astrophysics (8 topics)'),
    ('astro-ph.IM', 'Instrumentation & Methods for Astrophysics (8 topics)'),
    ('gr-qc', 'General Relativity & Quantum Cosmology (8 topics)'),
    ('hep-ph', 'High Energy Physics - Phenomenology (8 topics)'),
)
_API_KEY_ENV_FOR_PROVIDER: dict[str, str] = {
    'gemini': 'GEMINI_API_KEY',
    'openai': 'OPENAI_API_KEY',
    'claude': 'CLAUDE_API_KEY',
}


def _prompt_value(label: str, default: str = '') -> str:
    suffix = f' [{default}]' if default else ''
    raw = input(f'{label}{suffix}: ').strip()
    return raw or default


def _prompt_yes_no(label: str, default: bool = False) -> bool:
    hint = 'Y/n' if default else 'y/N'
    raw = input(f'{label} [{hint}]: ').strip().lower()
    if not raw:
        return default
    return raw in ('y', 'yes')


def _print_doctor_checks(checks: list[dict[str, str]]) -> int:
    has_fail = False
    for item in checks:
        status = item['status']
        if status == 'FAIL':
            has_fail = True
        print(f'[{status:4s}] {item["name"]}: {item["detail"]}')
    return 1 if has_fail else 0


def _handle_init(args: argparse.Namespace) -> int:
    env_path = os.path.abspath(args.env_file)
    if args.non_interactive:
        raw_cat = args.category or 'astro-ph.HE'
        provider = (args.provider or 'gemini').strip().lower()
        api_key = (args.api_key or '').strip()
        model = (args.model or '').strip()
        site_title = (args.site_title or 'arXiv Lens').strip()
        obsidian_vault = (args.obsidian_vault or '').strip()
        scix_token = (args.scix_token or '').strip()
        generate_topics = bool(args.generate_topics)
    else:
        print('=== arXiv Lens Setup Wizard ===\nBuilt-in category presets:')
        for idx, (cat_code, desc) in enumerate(_PRESET_CHOICES, start=1):
            print(f'  {idx}. {cat_code:12s} - {desc}')
        print('  Or enter any arXiv category (e.g. cs.AI, quant-ph, astro-ph.GA,gr-qc).')
        choice = _prompt_value('arXiv category (number or code)', args.category or 'astro-ph.HE')
        if choice.isdigit() and 1 <= int(choice) <= len(_PRESET_CHOICES):
            raw_cat = _PRESET_CHOICES[int(choice) - 1][0]
        else:
            raw_cat = choice
        try:
            cats_preview = config.parse_arxiv_categories(raw_cat)
        except ValueError as exc:
            print(f'Init failed: {exc}', file=sys.stderr)
            return 1

        provider = _prompt_value(
            'LLM provider (gemini / openai / claude)', args.provider or 'gemini'
        ).lower()
        api_key = _prompt_value(
            f'{_API_KEY_ENV_FOR_PROVIDER.get(provider, "API_KEY")} (leave blank for local CLI)',
            args.api_key or '',
        )
        model = _prompt_value(
            'Model override (leave blank for recommended default)', args.model or ''
        )
        site_title = _prompt_value('Site title', args.site_title or 'arXiv Lens')
        obsidian_vault = _prompt_value('Obsidian vault path (optional)', args.obsidian_vault or '')
        scix_token = ''
        if config.get_citation_mode(cats_preview) != 'off':
            scix_token = _prompt_value(
                'NASA SciX / ADS token (optional, INSPIRE fallback if blank)', args.scix_token or ''
            )
        needs_custom = len(cats_preview) > 1 or cats_preview[0].lower() not in {
            k.lower() for k in profiles.BUILTIN_PROFILES
        }
        generate_topics = bool(args.generate_topics) or (
            needs_custom
            and bool(api_key)
            and _prompt_yes_no(
                f'Generate a tailored topics.json for {raw_cat} using {provider} now?',
                default=True,
            )
        )

    try:
        categories = config.parse_arxiv_categories(raw_cat)
    except ValueError as exc:
        print(f'Init failed: {exc}', file=sys.stderr)
        return 1

    if provider not in _API_KEY_ENV_FOR_PROVIDER:
        print(
            f'Init failed: unsupported provider {provider!r} (choose gemini, openai, or claude)',
            file=sys.stderr,
        )
        return 1

    env_values: dict[str, str] = {
        'ARXIV_CATEGORY': ','.join(categories),
        'PREFERRED_PROVIDER': provider,
    }
    if api_key:
        env_values[_API_KEY_ENV_FOR_PROVIDER[provider]] = api_key
    if model:
        env_values[f'{provider.upper()}_MODEL'] = model
    if site_title and site_title != 'arXiv Lens':
        env_values['SITE_TITLE'] = site_title
    if obsidian_vault:
        env_values['OBSIDIAN_VAULT_PATH'] = obsidian_vault
    if scix_token:
        env_values['SCIX_API_TOKEN'] = scix_token

    written_path = setup_tools.write_env_file(env_values, env_path, backup=True)
    print(f'Saved configuration to {written_path} (mode 0600).')

    if generate_topics:
        for key, val in env_values.items():
            os.environ[key] = val
        config.reload_config()
        topics_out = os.path.join(os.path.dirname(written_path), 'topics.json')
        try:
            generated = setup_tools.generate_topics_for_category(
                ','.join(categories), output_path=topics_out
            )
            project_root = os.path.dirname(os.path.abspath(__file__))
            topics_env_val = (
                'topics.json' if os.path.dirname(written_path) == project_root else topics_out
            )
            env_values['TOPICS_FILE'] = topics_env_val
            setup_tools.write_env_file(env_values, env_path, backup=False)
            print(f'Generated {len(generated)} topics at {topics_out}.')
        except (ValueError, RuntimeError) as exc:
            print(f'Warning: topic generation skipped ({exc}); using fallback profile.')

    print('\nNext steps:')
    print('  1. Verify setup:    python lens.py doctor')
    print('  2. First digest:    python report.py')
    print('  3. Launch web UI:   uvicorn server:app --port 8080')
    print('  4. Auto schedule:   python lens.py schedule install --dry-run')
    return 0


def _handle_topics(args: argparse.Namespace) -> int:
    if args.validate:
        try:
            specs = profiles.load_custom_topics(args.validate)
        except ValueError as exc:
            print(f'Invalid topics file: {exc}', file=sys.stderr)
            return 1
        print(f'Valid topics file ({len(specs)} topics): ' + ', '.join(t.short for t in specs))
        return 0

    category = args.category or config.ARXIV_CATEGORY
    try:
        specs = setup_tools.generate_topics_for_category(
            category,
            output_path=args.out,
            num_topics=args.count,
        )
    except (ValueError, RuntimeError) as exc:
        print(f'Topic generation failed: {exc}', file=sys.stderr)
        return 1
    print(f'Wrote {len(specs)} topics for {category} to {args.out}:')
    for spec in specs:
        print(f'  - {spec.slug:14s} | {spec.label}')
    print(f'Set TOPICS_FILE={args.out} in .env to activate.')
    return 0


def _handle_doctor(args: argparse.Namespace) -> int:
    checks = setup_tools.run_doctor(live=bool(args.live))
    return _print_doctor_checks(checks)


def _handle_schedule(args: argparse.Namespace) -> int:
    if args.sched_cmd == 'status':
        st = setup_tools.get_schedule_status(platform_name=args.platform)
        print(f'Platform: {st["platform"]}')
        print(f'Daily schedule installed: {st["daily_installed"]}')
        if st.get('daily_path'):
            print(f'  Daily plist: {st["daily_path"]}')
        if st.get('web_path'):
            print(f'  Web plist:   {st["web_path"]} (installed={st["web_installed"]})')
        return 0

    if args.sched_cmd == 'uninstall':
        res = setup_tools.uninstall_schedule(platform_name=args.platform, dry_run=args.dry_run)
        prefix = 'Would remove' if res['dry_run'] else 'Removed'
        print(f'{prefix}: {", ".join(res["removed"]) or "nothing installed"}')
        return 0

    if args.sched_cmd == 'install':
        try:
            slots = setup_tools.parse_schedule_times(args.times)
            res = setup_tools.install_schedule(
                platform_name=args.platform,
                times=slots,
                auto_publish=bool(args.auto_publish or config.AUTO_PUBLISH_SITE),
                with_web=bool(args.with_web),
                port=args.port,
                dry_run=bool(args.dry_run),
            )
        except (ValueError, RuntimeError) as exc:
            print(f'Schedule install failed: {exc}', file=sys.stderr)
            return 1

        if res['dry_run']:
            for target, body in res['artifacts'].items():
                print(f'--- {target} ---\n{body}')
        else:
            print(f'Installed {res["platform"]} schedule: ' + ', '.join(res['artifacts'].keys()))
        return 0

    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Initialize, diagnose, and schedule your self-hosted arXiv Lens instance.'
    )
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_init = sub.add_parser('init', help='Interactive (or scripted) .env configuration wizard.')
    p_init.add_argument('--non-interactive', action='store_true', help='Skip interactive prompts.')
    p_init.add_argument('--env-file', default='.env', help='Target .env path (default: .env).')
    p_init.add_argument('--category', default=None, help='arXiv category or comma-separated list.')
    p_init.add_argument('--provider', default=None, help='LLM provider (gemini, openai, claude).')
    p_init.add_argument('--api-key', default=None, help='Provider API key.')
    p_init.add_argument('--model', default=None, help='Optional model override.')
    p_init.add_argument('--site-title', default=None, help='Site header title.')
    p_init.add_argument('--obsidian-vault', default=None, help='Optional Obsidian vault path.')
    p_init.add_argument('--scix-token', default=None, help='Optional NASA SciX / ADS token.')
    p_init.add_argument(
        '--generate-topics',
        action='store_true',
        help='Generate topics.json using the configured LLM.',
    )

    p_topics = sub.add_parser('topics', help='Generate or validate a custom topics.json file.')
    p_topics.add_argument('--category', default=None, help='Target arXiv category code(s).')
    p_topics.add_argument('--out', default='topics.json', help='Output JSON path.')
    p_topics.add_argument('--count', type=int, default=8, help='Target topic count (4-14).')
    p_topics.add_argument('--validate', default=None, help='Validate an existing topics JSON file.')

    p_doc = sub.add_parser('doctor', help='Verify Python deps, config, profile, and LLM setup.')
    p_doc.add_argument('--live', action='store_true', help='Run live arXiv and LLM pings.')

    p_sched = sub.add_parser('schedule', help='Install, inspect, or remove local daily schedules.')
    sched_sub = p_sched.add_subparsers(dest='sched_cmd', required=True)

    p_si = sched_sub.add_parser('install', help='Install macOS launchd or Linux cron schedule.')
    p_si.add_argument(
        '--times',
        default=None,
        help='Comma-separated HH:MM local times (default: 09:30,10:30,11:30,12:30,14:00,16:00).',
    )
    p_si.add_argument(
        '--auto-publish', action='store_true', help='Publish to gh-pages after digest.'
    )
    p_si.add_argument(
        '--with-web', action='store_true', help='Also install macOS web server agent.'
    )
    p_si.add_argument('--port', type=int, default=8080, help='Web server port (default: 8080).')
    p_si.add_argument('--platform', default=None, help='Override platform (darwin or linux).')
    p_si.add_argument('--dry-run', action='store_true', help='Preview without modifying OS config.')

    p_ss = sched_sub.add_parser('status', help='Check installed local schedule status.')
    p_ss.add_argument('--platform', default=None, help='Override platform (darwin or linux).')

    p_su = sched_sub.add_parser('uninstall', help='Remove managed local schedule.')
    p_su.add_argument('--platform', default=None, help='Override platform (darwin or linux).')
    p_su.add_argument('--dry-run', action='store_true', help='Preview without modifying OS config.')

    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the ``lens.py`` CLI subcommand.

    Args:
        argv: Optional CLI argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Exit status code (``0`` on success, ``1`` on failure).
    """
    args = _build_parser().parse_args(argv)
    if args.cmd == 'init':
        return _handle_init(args)
    if args.cmd == 'topics':
        return _handle_topics(args)
    if args.cmd == 'doctor':
        return _handle_doctor(args)
    if args.cmd == 'schedule':
        return _handle_schedule(args)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
