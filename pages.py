"""CLI tool to build, audit, restore, and publish the static arXiv Lens site."""

import argparse
import sys

from core import citations, config, publisher, site_builder


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Build or publish the privacy-safe static arXiv Lens site.'
    )
    subparsers = parser.add_subparsers(dest='cmd', required=True)

    build_parser = subparsers.add_parser('build', help='Export static site bundle locally.')
    build_parser.add_argument('--out', default=config.SITE_OUTPUT_DIR, help='Output directory.')
    build_parser.add_argument('--title', default=config.SITE_TITLE, help='Site header title.')
    build_parser.add_argument(
        '--repo-url',
        default=None,
        help='Optional GitHub repo URL in topbar (pass "" to omit).',
    )
    build_parser.add_argument(
        '--refresh-citations',
        action='store_true',
        help='Refresh recent 30d citations before exporting.',
    )

    publish_parser = subparsers.add_parser(
        'publish',
        help='Build, privacy-audit, and publish a single snapshot to GitHub Pages.',
    )
    publish_parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Build and run privacy checks without pushing to git.',
    )
    publish_parser.add_argument(
        '--refresh-citations',
        action=argparse.BooleanOptionalAction,
        default=None,
        help='Refresh recent 30d citations before exporting (defaults to PUBLISH_REFRESH_CITATIONS).',
    )
    publish_parser.add_argument(
        '--remote',
        default=config.PUBLISH_REMOTE,
        help=f'Git remote name (default: {config.PUBLISH_REMOTE}).',
    )
    publish_parser.add_argument(
        '--branch',
        default=config.PUBLISH_BRANCH,
        help=f'Target publish branch (default: {config.PUBLISH_BRANCH}).',
    )
    publish_parser.add_argument(
        '--title',
        default=config.SITE_TITLE,
        help=f'Site header title (default: {config.SITE_TITLE}).',
    )
    publish_parser.add_argument(
        '--repo-url',
        default=None,
        help='Optional GitHub repo URL in topbar (pass "" to omit).',
    )

    restore_parser = subparsers.add_parser(
        'restore',
        help='Restore archived daily reports and citations from gh-pages into reports/.',
    )
    restore_parser.add_argument(
        '--remote',
        default=config.PUBLISH_REMOTE,
        help=f'Git remote name (default: {config.PUBLISH_REMOTE}).',
    )
    restore_parser.add_argument(
        '--branch',
        default=config.PUBLISH_BRANCH,
        help=f'Published branch to restore from (default: {config.PUBLISH_BRANCH}).',
    )
    restore_parser.add_argument(
        '--out',
        default=config.REPORTS_DIR,
        help=f'Destination reports directory (default: {config.REPORTS_DIR}).',
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch static site ``build``, ``publish``, and ``restore`` commands.

    Args:
        argv: Optional command-line arguments list (defaults to ``sys.argv[1:]``).

    Returns:
        ``0`` on success, ``1`` on any config, build, privacy, or git failure.
    """
    args = _build_parser().parse_args(argv)

    try:
        config.require_valid_config()
    except (ValueError, RuntimeError) as exc:
        print(f'Invalid configuration: {exc}', file=sys.stderr)
        return 1

    if args.cmd == 'build':
        try:
            if args.refresh_citations:
                res = citations.refresh_citations(days=30, max_requests=20)
                print(
                    f'Citations refreshed ({res["provider"]}): '
                    f'{res["fetched"]}/{res["requested"]} queried, found={res["found"]}'
                )
            summary = site_builder.build_static_site(
                out_dir=args.out,
                site_title=args.title,
                repo_url=args.repo_url,
            )
        except (ValueError, RuntimeError, OSError, citations.CitationError) as exc:
            print(f'Build failed: {exc}', file=sys.stderr)
            return 1
        print(
            f'Static site built at {summary["out_dir"]}: '
            f'{summary["days"]} days, {summary["weeks"]} weeks, '
            f'{summary["months"]} months, {summary["years"]} years, '
            f'{summary["indexed_papers"]} indexed papers.'
        )
        print(f'Preview: python -m http.server -d {summary["out_dir"]} 8090')
        return 0

    if args.cmd == 'publish':
        try:
            res = publisher.publish_static_site(
                site_title=args.title,
                repo_url=args.repo_url,
                remote=args.remote,
                branch=args.branch,
                refresh_citations=args.refresh_citations,
                dry_run=args.dry_run,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            print(f'Publish failed: {exc}', file=sys.stderr)
            return 1

        audit = res['privacy']
        size_mb = audit['total_bytes'] / (1024 * 1024)
        if res['dry_run']:
            print(
                f'Dry run passed: {res["days"]} days, {res["indexed_papers"]} papers, '
                f'{audit["files_checked"]} files ({size_mb:.1f} MB), 0 privacy violations.'
            )
        else:
            print(
                f'Published to {res["remote"]}/{res["branch"]} at {(res["commit"] or "")[:7]}: '
                f'{res["days"]} days, {res["indexed_papers"]} papers, '
                f'{audit["files_checked"]} files ({size_mb:.1f} MB).'
            )
        return 0

    if args.cmd == 'restore':
        try:
            res = publisher.restore_reports_from_branch(
                reports_dir=args.out,
                remote=args.remote,
                branch=args.branch,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            print(f'Restore failed: {exc}', file=sys.stderr)
            return 1

        if not res['branch_exists']:
            print(f'Branch {args.remote}/{args.branch} does not exist yet; starting fresh.')
        else:
            print(
                f'Restored {res["restored"]} daily reports '
                f'({res["citations_restored"]} citation records) into {args.out}.'
            )
        return 0

    return 1


if __name__ == '__main__':
    raise SystemExit(main())
