"""CLI: python -m proposal_engine build <source>... --out <dir> [--quote Q-xxxxxx] [--reference rev0.pdf]
     python -m proposal_engine update <Technical Proposal folder> --out <dir> --quote Q-xxxxxx [...]"""
from __future__ import annotations

import argparse
import sys

from .docxkit import curate_template
from .pipeline import build_proposal, update_proposal_folder


def main(argv=None):
    parser = argparse.ArgumentParser(prog='proposal_engine', description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    build = sub.add_parser('build', help='build master DOCX, client PDF binder and build_report.md')
    build.add_argument('sources', nargs='+', help='bid folders or ZIP files (e.g. 03_Proposal 04_Internal)')
    build.add_argument('--out', required=True)
    build.add_argument('--config', help='proposal standard YAML (default: Rejlers ADNOC standard)')
    build.add_argument('--quote', help='quote reference of the bid being produced, e.g. Q-102134')
    build.add_argument('--reference', help='baseline proposal PDF for structural comparison')
    build.add_argument('--reproduce-reference', action='store_true',
                       help='assemble the pinned historical components for the configured reference')
    build.add_argument('--converter', choices=('auto', 'office', 'libreoffice'), default='auto')
    build.add_argument('--no-render', action='store_true', help='scan, extract and validate only')
    curate = sub.add_parser('curate-template', help='make a body template from an approved company document')
    curate.add_argument('source')
    curate.add_argument('target')
    curate.add_argument('--token', action='append', default=[], metavar='OLD=NEW',
                        help='replace bid-specific text with a token, e.g. Q-101505={{quote_ref}}')
    update = sub.add_parser('update', help='update the Technical Proposal folder files in place (into --out)')
    update.add_argument('source', help='the Technical Proposal folder (master template); it is not modified')
    update.add_argument('--out', required=True)
    update.add_argument('--config', help='proposal standard YAML (default: Rejlers ADNOC standard)')
    update.add_argument('--quote', required=True, help='quote reference of the bid being produced')
    update.add_argument('--rft-number', help='tender reference of the bid being produced')
    update.add_argument('--rft-title', help='tender title of the bid being produced')
    update.add_argument('--client', help='client as named in the tender')
    update.add_argument('--validity-days', help='offer validity required by the tender (latest bulletin)')
    update.add_argument('--draft', help='JSON of a proposal version (content with sections) whose drafted '
                                        'parts are written back at the configured anchors')
    update.add_argument('--deliverables', help='JSON file of drafted deliverable packages '
                                               '([{"title", "rows": [{"kind", "title", "remarks"}]}])')
    args = parser.parse_args(argv)
    if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if args.command == 'curate-template':
        curate_template(args.source, args.target, [tuple(item.split('=', 1)) for item in args.token])
        print(f'template written: {args.target}')
        return 0
    if args.command == 'update':
        new = {'quote_ref': args.quote, 'rft_number': args.rft_number, 'rft_title': args.rft_title,
               'client': args.client, 'validity_days': args.validity_days}
        deliverables = None
        if args.deliverables:
            import json
            with open(args.deliverables, encoding='utf-8') as handle:
                deliverables = json.load(handle)
        sections = None
        if args.draft:
            import json
            with open(args.draft, encoding='utf-8') as handle:
                draft = json.load(handle)
            sections = draft.get('sections') if isinstance(draft, dict) else draft
            if deliverables is None:
                from .registers import deliverable_packages
                deliverables = deliverable_packages([b for s in sections for b in s.get('blocks') or []]) or None
        report = update_proposal_folder(args.source, args.out, {k: v for k, v in new.items() if v},
                                        config_path=args.config, deliverables=deliverables, sections=sections)
        statuses = {}
        for item in report['files']:
            statuses[item['status']] = statuses.get(item['status'], 0) + 1
        errors = sum(1 for item in report['findings'] if item['severity'] == 'ERROR')
        print('files: ' + ', '.join(f'{count} {status}' for status, count in sorted(statuses.items())))
        for item in report['findings']:
            print(f"{item['severity']} {item['code']}: {item['message']}")
        print(f"change log: {args.out}/CHANGELOG.md")
        return 1 if errors else 0
    try:
        result = build_proposal(args.sources, args.out, config_path=args.config, quote_ref=args.quote,
                                reference_pdf=args.reference, converter_backend=args.converter,
                                render=not args.no_render, review_render=not args.reproduce_reference,
                                reproduce_reference=args.reproduce_reference)
    except ValueError as error:
        build.error(str(error))
    counts = result['counts']
    print(f"quote: {result['quote_ref']}  findings: {counts['ERROR']} ERROR / {counts['WARN']} WARN / {counts['INFO']} INFO")
    if result['comparison']:
        print(f"structural equivalence vs baseline: {result['comparison']['overall']:.1%}")
    print(f"report: {result['report']}")
    return 1 if counts['ERROR'] else 0


if __name__ == '__main__':
    sys.exit(main())
