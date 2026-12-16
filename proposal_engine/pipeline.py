"""End-to-end build: scan → plan → extract → validate → render → (compare) → report."""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .config import load_config
from .convert import Converter
from .extract import extract_facts
from .plan import build_plan
from .scan import open_source, scan
from .plan import plan_summary
from .validate import ORDER, validate, write_report


def _safe(text):
    return re.sub(r'[^A-Za-z0-9_.-]+', '-', text).strip('-') or 'proposal'


def build_proposal(sources, out_dir, *, config_path=None, quote_ref=None, reference_pdf=None,
                   converter_backend='auto', render=True, review_render=True, reproduce_reference=False):
    """Build the master DOCX, client PDF binder, facts.json and build_report.md.

    `sources` – directories or ZIPs (e.g. 03_Proposal and 04_Internal).
    `quote_ref` – the bid being produced. When omitted it is taken from the documents (majority vote).
    `review_render` – also render the master DOCX to PDF for visual review (skip on servers).
    Returns output paths, finding counts, findings, plan summary, facts and the optional comparison.
    """
    config = load_config(config_path)
    reference = None
    if reproduce_reference:
        from .reference import load_reference

        reference = load_reference(config, quote_ref, reference_pdf)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / '_work'
    work.mkdir(exist_ok=True)
    roots, temps = [], []
    try:
        for source in sources:
            root, temp = open_source(source, workdir=work)
            roots.append((root, '') if temp else (root, root.name))
            if temp:
                temps.append(temp)
        inventory = scan(roots, config, quote_ref)
        plan, selections = build_plan(config, inventory)
        if reference:
            from .reference import apply_reference

            apply_reference(reference, plan, inventory, selections)
        facts = extract_facts(config, selections, inventory['files'], quote_ref)
        quote = quote_ref or (facts['facts'].get('quote_ref') or {}).get('value')
        if not quote_ref and quote:
            # Re-scan path names for foreign bids now that the bid reference is known.
            inventory = scan(roots, config, quote)
            plan, selections = build_plan(config, inventory)
        findings = validate(config, inventory, plan, selections, facts, quote)
        title = f"{quote or 'UNKNOWN'} Technical Proposal Rev {(facts['facts'].get('revision') or {}).get('value', '0')}"
        config['_title'] = title
        outputs, comparison, files = {}, None, {}
        if render:
            from .binder import build_binder
            from .master import build_master

            converter = Converter(work / 'cache', converter_backend)
            try:
                binder_pdf = out_dir / f'{_safe(title)} - Client.pdf'
                page_map = build_binder(plan, config, converter, work, binder_pdf, findings,
                                        archived_frontmatter=bool(reference))
                master_docx = out_dir / f'{_safe(title)} - Master.docx'
                build_master(plan, config, facts, selections, inventory['files'], master_docx, findings)
                outputs['Client PDF (compiled binder)'] = binder_pdf.name
                outputs['Master DOCX (editable)'] = master_docx.name
                files.update(client_pdf=str(binder_pdf), master_docx=str(master_docx))
                try:
                    if not review_render:
                        raise LookupError('skipped')
                    master_pdf = out_dir / '_work' / 'master_render.pdf'
                    shutil.copyfile(converter.to_pdf(master_docx, update_fields=True), master_pdf)
                    outputs['Master DOCX rendered for review'] = str(master_pdf.relative_to(out_dir))
                except LookupError:
                    pass
                except Exception as error:
                    findings.append(('WARN', 'MASTER_RENDER_FAILED', str(error)))
                (out_dir / 'page_map.json').write_text(json.dumps(page_map, indent=1), encoding='utf-8')
                outputs['Page map'] = 'page_map.json'
                if reference_pdf:
                    from .compare import compare

                    comparison = compare(binder_pdf, reference_pdf, plan)
            finally:
                converter.close()
        (out_dir / 'facts.json').write_text(json.dumps(facts, indent=1, ensure_ascii=False), encoding='utf-8')
        outputs['Facts with provenance'] = 'facts.json'
        counts = write_report(out_dir / 'build_report.md', config=config, inventory=inventory, plan=plan,
                              facts=facts, findings=findings, outputs=outputs, comparison=comparison,
                              quote_ref=quote)
        files['build_report'] = str(out_dir / 'build_report.md')
        return {'outputs': outputs, 'counts': counts, 'comparison': comparison, 'quote_ref': quote,
                'report': str(out_dir / 'build_report.md'), 'files': files,
                'findings': [{'severity': s, 'code': c, 'message': m}
                             for s, c, m in sorted(set(findings), key=lambda f: (ORDER[f[0]], f[1], f[2]))],
                'plan': plan_summary(plan), 'facts': facts['facts'],
                'table_counts': {name: len(rows) for name, rows in facts['tables'].items()},
                'title': title}
    finally:
        for temp in temps:
            shutil.rmtree(temp, ignore_errors=True)


def _section_components(sections, flag):
    for section in sections or []:
        if section.get(flag):
            yield from section.get('components') or []
        yield from _section_components(section.get('children'), flag)


def template_facts(root, config):
    """Identification of the bid a Technical Proposal folder was prepared for: {name: value}."""
    inventory = scan([(Path(root), Path(root).name)], config, None)
    _, selections = build_plan(config, inventory)
    facts = extract_facts(config, selections, inventory['files'])['facts']
    found = {name: fact['value'] for name, fact in facts.items()}
    if not found.get('quote_ref') or not found.get('rft_number'):
        # Folder layouts differ between bids ("0_Cover" / "0 Cov page"): fall back to the
        # references the folder's own Office files and file names use most often.
        from collections import Counter

        from .readers import file_text

        quotes, tenders = Counter(), Counter()
        for path in Path(root).rglob('*'):
            if not path.is_file():
                continue
            quotes.update(f'Q-{digits}' for digits in QUOTE_REFERENCE.findall(path.name))
            if path.suffix.casefold() in ('.docx', '.pptx', '.xlsx'):
                try:
                    text = '\n'.join(t for location, t in file_text(path)['locations'] if '(hidden)' not in location)
                except Exception:
                    continue
                quotes.update(f'Q-{digits}' for digits in QUOTE_REFERENCE.findall(text))
                tenders.update(RFT_REFERENCE.findall(text))
        if not found.get('quote_ref') and quotes:
            found['quote_ref'] = quotes.most_common(1)[0][0]
        if not found.get('rft_number') and tenders:
            found['rft_number'] = tenders.most_common(1)[0][0]
    return found


def update_proposal_folder(source, out_dir, new, *, config_path=None, old=None, deliverables=None, sections=None):
    """Update the Technical Proposal folder in place into `out_dir` (DEC-TP-001 gap 2).

    `source` – the Technical Proposal folder (the master template); it is never modified.
    `new` – identification of the bid being produced: quote_ref, rft_number, rft_title,
    client, validity_days (any may be missing; missing values are not replaced).
    `old` – identification of the folder's previous bid; read from the folder when omitted.
    `sections` – the proposal version's sections: each configured `writeback` target's drafted
    part is written into its document at the anchor heading (writeback.py).
    `deliverables` – drafted, tender-cited deliverable packages (registers.deliverable_packages);
    when given, the Deliverables Register and the unpriced Schedule of Fees are rewritten in
    their template format. The Schedule of Fees is always checked for prices.
    Writes the updated folder tree, CHANGELOG.md and update_report.json to `out_dir`.
    """
    from .inplace import change_log, fact_checks, findings as update_findings, update_folder
    from .readers import file_text

    config = load_config(config_path)
    source, out_dir = Path(source), Path(out_dir)
    old = dict(old) if old is not None else template_facts(source, config)
    components = config.get('components') or {}
    not_applicable = [components[name]['match'] for name in _section_components(config.get('sections'), 'not_applicable')
                      if name in components]
    excluded = [item['match'] for item in config.get('reference_only') or []]

    def pdf_text(path):
        return '\n'.join(text for location, text in file_text(path)['locations'] if '(hidden)' not in location)

    # Component patterns are written for paths that start inside the Technical Proposal folder.
    results = update_folder(source, out_dir / source.name, old, new, not_applicable=not_applicable,
                            excluded=excluded, pdf_text=pdf_text)
    found = fact_checks(old, new) + update_findings(results)
    found += _update_registers(config, results, out_dir / source.name, deliverables, source)
    if sections is not None:
        from .writeback import write_back

        found += write_back(results, out_dir / source.name, sections, config.get('writeback') or [],
                            config.get('variant_markers') or [])
    found += consistency_findings(results, out_dir / source.name, old, new)
    from .quality import folder_blank_row_findings

    found += folder_blank_row_findings(results, out_dir / source.name)   # DEC-TP-002
    (out_dir / 'CHANGELOG.md').write_text(change_log(results), encoding='utf-8')
    report = {
        'old': old, 'new': new,
        'files': [{'path': r.path, 'status': r.status, 'output': r.output, 'changes': r.changes,
                   'remaining': r.remaining, 'note': r.note} for r in results],
        'findings': [{'severity': s, 'code': c, 'message': m} for s, c, m in found],
    }
    (out_dir / 'update_report.json').write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding='utf-8')
    return report


def _update_registers(config, results, out_root, deliverables, source_root):
    """Deliverables Register and unpriced Schedule of Fees, in place in the updated folder.

    The Schedule of Fees is checked as it is stored now (a price there blocks submission until
    it is removed) and as it would be stored after the update.
    """
    from .registers import validate_unpriced, write_deliverables_register, write_fee_schedule

    rules = config.get('registers') or {}
    found = []
    for key, writer in (('deliverables', write_deliverables_register), ('schedule_of_fees', write_fee_schedule)):
        rule = rules.get(key)
        if not rule:
            continue
        matches = [r for r in results if r.status in ('updated', 'retained') and re.search(rule['match'], r.path, re.I)]
        if not matches:
            found.append(('WARN', 'REGISTER_NOT_FOUND', f"{rule['label']}: no file in the Technical Proposal folder "
                                                         f"matches; add the company template if the tender requires it"))
            continue
        for result in matches:
            path = out_root / result.output
            if key == 'schedule_of_fees':
                found += [(severity, code, f'{message} (current file)') for severity, code, message
                          in validate_unpriced(source_root / result.path) if code == 'SOF_CONTAINS_PRICING']
            if deliverables is not None and path.suffix.casefold() == '.docx':
                messages = writer(path, path, deliverables)
                found += messages
                if any(code in ('REGISTER_UPDATED', 'SOF_UPDATED') for _, code, _ in messages):
                    result.status = 'updated'
                    result.changes.append({'location': 'package tables', 'field': key, 'old': 'previous bid',
                                           'new': f'{len(deliverables)} package(s) from the drafted deliverables'})
            if key == 'schedule_of_fees':
                found += validate_unpriced(path)
    return found


QUOTE_REFERENCE = re.compile(r'\bQ-?(\d{6})\b')
RFT_REFERENCE = re.compile(r'(?:RFT|Tender|Enquiry)\s*(?:No\.?|Number|Ref(?:erence)?\.?)\s*[:.#]?\s*(\d{8,12})\b', re.I)


def consistency_findings(results, out_root, old, new):
    """Identification consistent across the package (Thomas: proposal number, references).

    Every file of the package (PDFs included) is read; a quote or tender reference other than this bid's is
    an ERROR. References to the template's own previous bid are already reported per file as
    LEGACY_REFERENCE_REMAINS, so only other bids' references are reported here.
    """
    from .readers import file_text

    quote = re.sub(r'\D', '', new.get('quote_ref') or '')
    previous = re.sub(r'\D', '', old.get('quote_ref') or '')
    own = {f'Q-{quote}', f'Q-{previous}'} | ({f"Q-{re.sub(r'[^0-9]', '', new['display_reference'])}"}
                                               if new.get('display_reference') else set())
    rft, old_rft = str(new.get('rft_number') or ''), str(old.get('rft_number') or '')
    found = []
    for result in results:
        if result.status not in ('updated', 'retained', 'stale_twin', 'not_editable') or not result.output:
            continue
        try:
            text = '\n'.join(t for location, t in file_text(out_root / result.output)['locations']
                             if '(hidden)' not in location)
        except Exception:
            continue
        others = sorted({f'Q-{m}' for m in QUOTE_REFERENCE.findall(text)} - own) if quote else []
        tenders = sorted(set(RFT_REFERENCE.findall(text)) - {rft, old_rft}) if rft else []
        if others or tenders:
            found.append(('ERROR', 'IDENTIFICATION_INCONSISTENT',
                          f"{result.path}: refers to {', '.join(others + tenders)}, not this bid "
                          f"({new.get('quote_ref')}{', RFT ' + rft if rft else ''}); correct or remove it"))
    return found
