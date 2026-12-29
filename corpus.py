"""CLI tool for bootstrapping, searching, and ranking the local arXiv Lens corpus."""

import argparse
import sys

from core import config, corpus, discovery, paper_updates, render
from core.features import get_feature_index
from core.io_utils import parse_iso_date


def _print_cards(items: list[dict], show_score: bool = True) -> None:
    if not items:
        print('No matching papers found.')
        return
    for i, item in enumerate(items, start=1):
        score_text = f' [{item["score"]}]' if show_score and 'score' in item else ''
        date_text = item['report_date'] or 'unlisted'
        title = item['title_zh'] or item['title']
        print(f'{i:2d}. [{date_text}] {item["arxiv_id"]}{score_text}  {title}')
        if item.get('title_zh') and item.get('title'):
            print(f'    EN: {item["title"]}')
        if item.get('matched_terms'):
            print(f'    Why: {", ".join(item["matched_terms"])}')
        if item.get('shared_terms'):
            print(f'    Shared: {", ".join(item["shared_terms"])}')
        if item.get('nearest_positive'):
            nearest_saved = item['nearest_positive']
            print(
                f'    Nearest saved: [{nearest_saved["pid"]}] {nearest_saved["title"]} '
                f'(sim={nearest_saved["similarity"]:.2f})'
            )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='arXiv Lens corpus & recommendation CLI')
    subparsers = parser.add_subparsers(dest='cmd', required=True)

    boot_parser = subparsers.add_parser(
        'bootstrap', help='Import caches, extract fragments, build TF-IDF index'
    )
    boot_parser.add_argument(
        '--rerender',
        action='store_true',
        help='Also re-render all daily reports and starred.html in place',
    )

    subparsers.add_parser('stats', help='Show indexed corpus and owner positive stats')

    search_parser = subparsers.add_parser(
        'search', help='Bilingual full-text search across the corpus'
    )
    search_parser.add_argument('query', help='Query string (English, Chinese, or object name)')
    search_parser.add_argument(
        '--days', type=int, default=0, help='Restrict to last N days (0=all)'
    )
    search_parser.add_argument('--topic', default='', help='Filter by topic slug')
    search_parser.add_argument('--method', default='', help='Filter by method tag')
    search_parser.add_argument('--status', default='', help='Filter by publication status')
    search_parser.add_argument('--limit', type=int, default=20, help='Maximum matches to print')

    similar_parser = subparsers.add_parser(
        'similar', help='Find corpus papers similar to a given arXiv ID'
    )
    similar_parser.add_argument('arxiv_id', help='Seed arXiv ID (bare or versioned)')
    similar_parser.add_argument(
        '--days', type=int, default=0, help='Restrict candidates to last N days (0=all)'
    )
    similar_parser.add_argument('--limit', type=int, default=15, help='Maximum matches to print')

    recommend_parser = subparsers.add_parser(
        'recommend', help='Personalized LinearSVC recommendations'
    )
    recommend_parser.add_argument(
        '--source',
        choices=['all', 'starred', 'obsidian'],
        default='all',
        help='Positive sample source',
    )
    recommend_parser.add_argument('--days', type=int, default=30, help='Candidate window in days')
    recommend_parser.add_argument(
        '--include-positives',
        action='store_true',
        help='Include already saved papers in output',
    )
    recommend_parser.add_argument(
        '--limit', type=int, default=20, help='Maximum recommendations to print'
    )

    rerender_parser = subparsers.add_parser(
        'rerender', help='Re-render daily HTML reports from fragments'
    )
    rerender_parser.add_argument('--date', default='', help='Single YYYY-MM-DD report date')

    subparsers.add_parser(
        'migrate-topics',
        help='Offline-remap stored fragments to the active topic taxonomy and rerender HTML',
    )

    updates_parser = subparsers.add_parser(
        'refresh-updates',
        help='Check Starred and Obsidian saved papers for newer arXiv versions or pub status',
    )
    updates_parser.add_argument(
        '--stale-days',
        type=float,
        default=7.0,
        help='Re-query saved papers checked more than this many days ago (default: 7)',
    )
    updates_parser.add_argument(
        '--max-requests',
        type=int,
        default=10,
        help='Maximum Export API batch requests to issue (default: 10)',
    )
    updates_parser.add_argument('--all', action='store_true', help='Ignore staleness window')
    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch CLI subcommands for corpus management and exploration.

    Args:
        argv: Optional command-line arguments list (defaults to ``sys.argv[1:]``).

    Returns:
        ``0`` on success, ``1`` on validation, config, or lookup error.
    """
    args = _build_parser().parse_args(argv)

    try:
        config.require_valid_config()
    except (ValueError, RuntimeError) as exc:
        print(f'Invalid configuration: {exc}', file=sys.stderr)
        return 1

    if args.cmd == 'bootstrap':
        summary = corpus.bootstrap_corpus()
        idx = get_feature_index(force_rebuild=True)
        print(
            f'Bootstrapped: {summary["cache_files"]} cache files, '
            f'{summary["reports"]} reports ({summary["fragments_extracted"]} fragments extracted), '
            f'{summary["total_papers"]} total papers ({summary["digest_papers"]} with digests), '
            f'feature shape={idx["matrix"].shape}'
        )
        if args.rerender:
            rerendered_count = render.rerender_all_reports()
            print(f'Re-rendered {rerendered_count} daily report HTML files + starred.html')
        return 0

    if args.cmd == 'stats':
        stats = corpus.get_corpus_stats()
        positives = discovery.collect_owner_positives()
        print(
            f'Corpus: {stats["total_papers"]} papers ({stats["digest_papers"]} digested across '
            f'{stats["report_days"]} report days, {stats["min_date"]} .. {stats["max_date"]})'
        )
        print(
            f'Owner positives: {positives["combined_count"]} unique '
            f'(starred={positives["starred_count"]}, obsidian={positives["obsidian_count"]})'
        )
        print('Methods:', stats['method_counts'])
        return 0

    if args.cmd == 'search':
        try:
            res = discovery.search_papers(
                args.query,
                days=args.days,
                topic=args.topic,
                method=args.method,
                status=args.status,
                limit=args.limit,
            )
        except ValueError as exc:
            print(f'Search failed: {exc}', file=sys.stderr)
            return 1
        print(f'Found {res["total"]} matches in {res["elapsed_ms"]} ms:')
        _print_cards(res['items'])
        return 0

    if args.cmd == 'similar':
        try:
            res = discovery.find_similar_papers(args.arxiv_id, days=args.days, limit=args.limit)
        except ValueError as exc:
            print(f'Similar search failed: {exc}', file=sys.stderr)
            return 1
        if not res['seed']:
            print(f'Seed paper {args.arxiv_id} not found in corpus.', file=sys.stderr)
            return 1
        print(
            f'Seed: [{res["seed"]["arxiv_id"]}] {res["seed"]["title_zh"] or res["seed"]["title"]}'
        )
        _print_cards(res['items'])
        return 0

    if args.cmd == 'recommend':
        try:
            res = discovery.recommend_papers(
                source=args.source,
                days=args.days,
                exclude_positives=not args.include_positives,
                limit=args.limit,
            )
        except ValueError as exc:
            print(f'Recommendation failed: {exc}', file=sys.stderr)
            return 1
        print(
            f'Recommender mode={res["mode"]} '
            f'({res["matched_positives"]}/{res["total_positives"]} positives matched) '
            f'in {res["elapsed_ms"]} ms'
        )
        if res['top_positive_features']:
            top_weights = ', '.join(
                f'{feat["term"]}({feat["weight"]:+.2f})'
                for feat in res['top_positive_features'][:8]
            )
            print(f'Top interest terms: {top_weights}')
        _print_cards(res['items'])
        return 0

    if args.cmd == 'rerender':
        if args.date:
            parsed_date = parse_iso_date(args.date)
            if parsed_date is None:
                print(f'Invalid --date {args.date!r} (expected YYYY-MM-DD).', file=sys.stderr)
                return 1
            try:
                out = render.rerender_report(parsed_date.isoformat())
            except (FileNotFoundError, ValueError) as exc:
                print(f'Rerender failed: {exc}', file=sys.stderr)
                return 1
            print(f'Re-rendered {out}')
        else:
            rerendered_count = render.rerender_all_reports()
            print(f'Re-rendered {rerendered_count} daily report HTML files + starred.html')
        return 0

    if args.cmd == 'migrate-topics':
        migration = corpus.migrate_all_fragments(reports_dir=config.REPORTS_DIR)
        idx = get_feature_index(force_rebuild=True)
        rerendered_count = render.rerender_all_reports()
        print(
            f'Migrated {migration["fragments_migrated"]} fragments '
            f'({migration["fragments_changed"]} changed, {migration["papers_updated"]} papers), '
            f'feature shape={idx["matrix"].shape}, '
            f're-rendered {rerendered_count} daily report HTML files + starred.html'
        )
        return 0

    if args.cmd == 'refresh-updates':
        try:
            res = paper_updates.refresh_tracked_paper_updates(
                stale_days=0.0 if args.all else args.stale_days,
                max_requests=args.max_requests,
            )
        except (paper_updates.PaperUpdateError, ValueError) as exc:
            print(f'Saved paper update refresh failed: {exc}', file=sys.stderr)
            return 1
        print(
            f'Tracked papers: {res["tracked"]} | stale={res["stale"]} | '
            f'attempted={res["attempted"]}, queried={res["queried"]}, missing={res["missing"]} '
            f'in {res["requests"]} reqs | '
            f'updated={res["updated"]}, version_bumped={res["version_bumped"]}, '
            f'status_changed={res["status_changed"]}, withdrawn={res["withdrawn"]}, '
            f'remaining={res["remaining"]}' + (' (rate limited)' if res['rate_limited'] else '')
        )
        return 0

    return 1


if __name__ == '__main__':
    raise SystemExit(main())
