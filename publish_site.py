"""CLI tool to privacy-audit and publish the static arXiv Lens site to GitHub Pages."""

import argparse
import sys

from core import config, publisher


def main(argv: list[str] | None = None) -> int:
    """Build, audit, and publish the static site snapshot to a Git branch.

    Args:
        argv: Optional command-line arguments list (defaults to ``sys.argv[1:]``).

    Returns:
        ``0`` on success, ``1`` on any privacy, build, or git failure.
    """
    parser = argparse.ArgumentParser(
        description='Build, privacy-audit, and publish the static arXiv Lens site.'
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Build and run privacy checks without pushing to git.',
    )
    parser.add_argument(
        '--refresh-citations',
        action=argparse.BooleanOptionalAction,
        default=None,
        help='Refresh recent 30d citations before exporting (defaults to PUBLISH_REFRESH_CITATIONS).',
    )
    parser.add_argument(
        '--remote',
        default=config.PUBLISH_REMOTE,
        help=f'Git remote name (default: {config.PUBLISH_REMOTE}).',
    )
    parser.add_argument(
        '--branch',
        default=config.PUBLISH_BRANCH,
        help=f'Target publish branch (default: {config.PUBLISH_BRANCH}).',
    )
    parser.add_argument(
        '--title',
        default=config.SITE_TITLE,
        help=f'Site header title (default: {config.SITE_TITLE}).',
    )
    parser.add_argument(
        '--repo-url',
        default=None,
        help='Optional GitHub repo URL in topbar (pass "" to omit).',
    )
    args = parser.parse_args(argv)

    try:
        res = publisher.publish_static_site(
            site_title=args.title,
            repo_url=args.repo_url,
            remote=args.remote,
            branch=args.branch,
            refresh_citations=args.refresh_citations,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f'Publish failed: {exc}', file=sys.stderr)
        return 1

    audit = res['privacy']
    mb = audit['total_bytes'] / (1024 * 1024)
    if res['dry_run']:
        print(
            f'Dry run passed: {res["days"]} days, {res["indexed_papers"]} papers, '
            f'{audit["files_checked"]} files ({mb:.1f} MB), 0 privacy violations.'
        )
    else:
        print(
            f'Published to {res["remote"]}/{res["branch"]} at {(res["commit"] or "")[:7]}: '
            f'{res["days"]} days, {res["indexed_papers"]} papers, '
            f'{audit["files_checked"]} files ({mb:.1f} MB).'
        )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
