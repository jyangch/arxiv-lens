"""Self-hosting CLI for arXiv Lens setup, topics, diagnostics, and schedules."""

import argparse
import getpass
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
_MANAGED_INIT_ENV_KEYS: tuple[str, ...] = (
    'ARXIV_CATEGORY',
    'PREFERRED_PROVIDER',
    'FALLBACK_ORDER',
    'DOMAIN_PROFILE',
    'TOPICS_FILE',
    'DEFAULT_LANG',
    'GEMINI_API_KEY',
    'OPENAI_API_KEY',
    'CLAUDE_API_KEY',
    'ANTHROPIC_API_KEY',
    'GEMINI_BACKEND',
    'OPENAI_BACKEND',
    'CLAUDE_BACKEND',
    'GEMINI_MODEL',
    'OPENAI_MODEL',
    'CLAUDE_MODEL',
)


def _prompt_value(label: str, default: str = '') -> str:
    suffix = f' [{default}]' if default else ''
    raw = input(f'{label}{suffix}: ').strip()
    return raw or default


def _prompt_secret(label: str, default: str = '') -> str:
    suffix = ' [set]' if default else ''
    if sys.stdin.isatty():
        raw = getpass.getpass(f'{label}{suffix}: ').strip()
    else:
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
    try:
        if args.non_interactive:
            raw_cat = args.category or 'astro-ph.HE'
            provider = (args.provider or 'gemini').strip().lower()
            api_key = (args.api_key or '').strip()
            model = (args.model or '').strip()
            site_title = (args.site_title or 'arXiv Lens').strip()
            default_lang = (args.lang or 'zh').strip().lower()
            obsidian_vault = (args.obsidian_vault or '').strip()
            scix_token = (args.scix_token or '').strip()
            generate_topics = bool(args.generate_topics)
        else:
            print('=== arXiv Lens Setup Wizard ===\nBuilt-in category presets:')
            for idx, (cat_code, desc) in enumerate(_PRESET_CHOICES, start=1):
                print(f'  {idx}. {cat_code:12s} - {desc}')
            print('  Or enter any arXiv category (e.g. cs.AI, quant-ph, astro-ph.GA,gr-qc).')
            choice = _prompt_value(
                'arXiv category (number or code)', args.category or 'astro-ph.HE'
            )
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
            if provider not in _API_KEY_ENV_FOR_PROVIDER:
                print(
                    f'Init failed: unsupported provider {provider!r} '
                    '(choose gemini, openai, or claude)',
                    file=sys.stderr,
                )
                return 1
            api_key = _prompt_secret(
                f'{_API_KEY_ENV_FOR_PROVIDER[provider]} (leave blank for local CLI)',
                args.api_key or '',
            )
            model = _prompt_value(
                'Model override (leave blank for recommended default)', args.model or ''
            )
            site_title = _prompt_value('Site title', args.site_title or 'arXiv Lens')
            default_lang = _prompt_value(
                'Default display language (zh / en)', args.lang or 'zh'
            ).lower()
            obsidian_vault = _prompt_value(
                'Obsidian vault path (optional)', args.obsidian_vault or ''
            )
            scix_token = ''
            if config.get_citation_mode(cats_preview) != 'off':
                scix_token = _prompt_secret(
                    'NASA SciX / ADS token (optional, INSPIRE fallback if blank)',
                    args.scix_token or '',
                )
            needs_custom = len(cats_preview) > 1 or cats_preview[0].lower() not in {
                profile_key.lower() for profile_key in profiles.BUILTIN_PROFILES
            }
            generate_topics = bool(args.generate_topics) or (
                needs_custom
                and bool(api_key)
                and _prompt_yes_no(
                    f'Generate a tailored topics.json for {raw_cat} using {provider} now?',
                    default=True,
                )
            )
    except (KeyboardInterrupt, EOFError):
        print('\nInit cancelled.', file=sys.stderr)
        return 1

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
    if default_lang not in ('zh', 'en'):
        print(
            f'Init failed: unsupported default language {default_lang!r} (choose zh or en)',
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
    if default_lang != 'zh':
        env_values['DEFAULT_LANG'] = default_lang
    if obsidian_vault:
        env_values['OBSIDIAN_VAULT_PATH'] = obsidian_vault
    if scix_token:
        env_values['SCIX_API_TOKEN'] = scix_token

    had_existing_env = os.path.exists(env_path)
    written_path = setup_tools.write_env_file(env_values, env_path, backup=True)
    if had_existing_env:
        print(f'Backed up existing config to {written_path}.bak (mode 0600).')
    print(f'Saved configuration to {written_path} (mode 0600).')

    if generate_topics:
        for managed_key in _MANAGED_INIT_ENV_KEYS:
            os.environ.pop(managed_key, None)
        for key, env_val in env_values.items():
            os.environ[key] = env_val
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
        print(
            f'Valid topics file ({len(specs)} topics): ' + ', '.join(spec.short for spec in specs)
        )
        return 0

    try:
        config.require_valid_config()
    except (ValueError, RuntimeError) as exc:
        print(f'Invalid configuration: {exc}', file=sys.stderr)
        return 1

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
        try:
            status_info = setup_tools.get_schedule_status(platform_name=args.platform)
        except (ValueError, RuntimeError, OSError) as exc:
            print(f'Schedule status failed: {exc}', file=sys.stderr)
            return 1
        print(f'Platform: {status_info["platform"]}')
        print(f'Daily schedule installed: {status_info["daily_installed"]}')
        if status_info.get('daily_path'):
            print(f'  Daily plist: {status_info["daily_path"]}')
        if status_info.get('web_path'):
            print(
                f'  Web plist:   {status_info["web_path"]} '
                f'(installed={status_info["web_installed"]})'
            )
        return 0

    if args.sched_cmd == 'uninstall':
        try:
            res = setup_tools.uninstall_schedule(platform_name=args.platform, dry_run=args.dry_run)
        except (ValueError, RuntimeError, OSError) as exc:
            print(f'Schedule uninstall failed: {exc}', file=sys.stderr)
            return 1
        prefix = 'Would remove' if res['dry_run'] else 'Removed'
        print(f'{prefix}: {", ".join(res["removed"]) or "nothing installed"}')
        return 0

    if args.sched_cmd == 'install':
        if not 1 <= args.port <= 65535:
            print(
                f'Schedule install failed: port must be 1..65535, got {args.port}', file=sys.stderr
            )
            return 1
        try:
            config.require_valid_config()
            slots = setup_tools.parse_schedule_times(args.times)
            res = setup_tools.install_schedule(
                platform_name=args.platform,
                times=slots,
                auto_publish=bool(args.auto_publish or config.AUTO_PUBLISH_SITE),
                with_web=bool(args.with_web),
                port=args.port,
                dry_run=bool(args.dry_run),
            )
        except (ValueError, RuntimeError, OSError) as exc:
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
    subparsers = parser.add_subparsers(dest='cmd', required=True)

    init_parser = subparsers.add_parser(
        'init', help='Interactive (or scripted) .env configuration wizard.'
    )
    init_parser.add_argument(
        '--non-interactive', action='store_true', help='Skip interactive prompts.'
    )
    init_parser.add_argument('--env-file', default='.env', help='Target .env path (default: .env).')
    init_parser.add_argument(
        '--category', default=None, help='arXiv category or comma-separated list.'
    )
    init_parser.add_argument(
        '--provider', default=None, help='LLM provider (gemini, openai, claude).'
    )
    init_parser.add_argument('--api-key', default=None, help='Provider API key.')
    init_parser.add_argument('--model', default=None, help='Optional model override.')
    init_parser.add_argument('--site-title', default=None, help='Site header title.')
    init_parser.add_argument('--lang', default=None, help='Default display language (zh or en).')
    init_parser.add_argument('--obsidian-vault', default=None, help='Optional Obsidian vault path.')
    init_parser.add_argument('--scix-token', default=None, help='Optional NASA SciX / ADS token.')
    init_parser.add_argument(
        '--generate-topics',
        action='store_true',
        help='Generate topics.json using the configured LLM.',
    )

    topics_parser = subparsers.add_parser(
        'topics', help='Generate or validate a custom topics.json file.'
    )
    topics_parser.add_argument('--category', default=None, help='Target arXiv category code(s).')
    topics_parser.add_argument('--out', default='topics.json', help='Output JSON path.')
    topics_parser.add_argument('--count', type=int, default=8, help='Target topic count (4-14).')
    topics_parser.add_argument(
        '--validate', default=None, help='Validate an existing topics JSON file.'
    )

    doctor_parser = subparsers.add_parser(
        'doctor', help='Verify Python deps, config, profile, and LLM setup.'
    )
    doctor_parser.add_argument('--live', action='store_true', help='Run live arXiv and LLM pings.')

    schedule_parser = subparsers.add_parser(
        'schedule', help='Install, inspect, or remove local daily schedules.'
    )
    sched_subparsers = schedule_parser.add_subparsers(dest='sched_cmd', required=True)

    install_parser = sched_subparsers.add_parser(
        'install', help='Install macOS launchd or Linux cron schedule.'
    )
    install_parser.add_argument(
        '--times',
        default=None,
        help=(
            'Comma-separated HH:MM local times '
            '(default: 09:30,10:30,11:30,12:30,14:00,16:00,20:30,22:30; tuned for UTC+8).'
        ),
    )
    install_parser.add_argument(
        '--auto-publish', action='store_true', help='Publish to gh-pages after digest.'
    )
    install_parser.add_argument(
        '--with-web', action='store_true', help='Also install macOS web server agent.'
    )
    install_parser.add_argument(
        '--port', type=int, default=8080, help='Web server port 1-65535 (default: 8080).'
    )
    install_parser.add_argument(
        '--platform', default=None, help='Override platform (darwin or linux).'
    )
    install_parser.add_argument(
        '--dry-run', action='store_true', help='Preview without modifying OS config.'
    )

    status_parser = sched_subparsers.add_parser(
        'status', help='Check installed local schedule status.'
    )
    status_parser.add_argument(
        '--platform', default=None, help='Override platform (darwin or linux).'
    )

    uninstall_parser = sched_subparsers.add_parser(
        'uninstall', help='Remove managed local schedule.'
    )
    uninstall_parser.add_argument(
        '--platform', default=None, help='Override platform (darwin or linux).'
    )
    uninstall_parser.add_argument(
        '--dry-run', action='store_true', help='Preview without modifying OS config.'
    )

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
