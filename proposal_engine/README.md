# proposal_engine — template-driven technical proposals (DEC-TP-001)

Builds a technical proposal in the company template's layout; structure and content come from the
tender and company records ([RADAI_PROPOSAL_RULES.md](../../RADAI_PROPOSAL_RULES.md)). Past proposals
are never a source of structure or text. One framework-independent core, two entry points:

| Entry point | Use |
|---|---|
| `python -m proposal_engine build …` | offline build / testing |
| `python manage.py build_technical_proposal --opportunity <quote ref> …` | Django (bid reference from the opportunity record) |

Sales scope drafting combines repeated actions while retaining their requirement references.
Differences in decimal quantities, symbols and drawing identifiers remain separate for review.
The tailored writer groups tender actions into an execution flow, keeps deliverable formats and timing,
adds predecessor controls to proposed schedules and links output-specific QA checks to source requirements.

Sales checks values against the cited clause and page. Later bulletins take precedence; conflicting
or unverified single values stay open for review. A draft may contain `Upload Document` pages.
Sales separates labelled bidder queries from client replies in uploaded PDF tables. Replies retain
page and row references in the requirement matrix. Unreadable response tables require review.

Sales distinguishes draft matches from reviewer decisions. Source-linked clarification and
scope paragraphs are checked against the current text after edits. Direct review citations
must preserve recognized quantities, deadlines, formats and polarity; approved qualifications
remain separate. Review groups and unmatched source counts are not compliance approvals.

For mandatory scope clauses, the deterministic writer links recognized drawing controls,
quality checks, staffing duties and handover formats to the relevant proposal sections.
Short same-page output lists stay with their instruction. Preferred formats are not treated
as mandatory choices. Draft responsibilities do not certify personnel, software ownership
or company credentials.

Unmatched text does not trigger drafting. A compatible multi-sentence passage is shown
for review, not counted as verified. In Section review, an authorized reviewer can return
an authored section with `approved: false` and a `confirmed_gap` requirement decision
(basis: the requirement ID, plus a note). Only an eligible mandatory technical scope item
can unlock this checklist rewrite. The decision remains release-blocking and must be
reassessed when the draft is checked again. Conditional, optional, disputed and unclear
items stay in their review categories.
Tailored builds and edits check both rendered formats for supported clarification conflicts;
these checks supplement, not replace, the human review of each requirement.
The Sales compliance matrix separates draft matches from signed-off decisions. Its review groups
account for every catalogue entry; duplicate, superseded and excluded candidates remain in the
source audit. Unmatched entries include non-technical decisions, not just missing technical text.
The section regenerate action accepts `evidence_only: true` with `expected_version` and `reason`
to insert eligible section uploads into a new version without rewriting text. Missing mandatory
documents still block publication.

Sales tender analysis records a review-only `submission_manifest`. A governing bid structure takes
precedence over an explicit technical submission sequence in the instructions. An unordered checklist
does not set section order. Ambiguous lists require review; drafts use the company standard order.
The planner reuses instruction order only for the same snapshot and selected sources.

Sparse client questionnaires retain their ruled rows and blank response cells, including page
continuations. Unanswered cells are reported for review. Generated upload requests use the same
missing-evidence checks as imported upload pages; wording inside client forms is not an upload request.

Tailored preview and generation use the same bid inclusion and current approval checks before
matching library documents to tender requests. A unique match is enclosed once, with later items
referring to its owner. Ambiguous matches require review. Missing mandatory documents and library
versions that have expired, changed or been withdrawn block publication; regenerate after renewal.

## Outputs

| File | What it is |
|---|---|
| `<Q> Technical Proposal Rev N - Client.pdf` | compiled binder in the standard order: cover, letter, generated TOC, generated dividers, components, annexes; PDF bookmarks per section |
| `<Q> Technical Proposal Rev N - Master.docx` | editable master on the curated body template: section headings, TOC field, merged editable components, annex placeholders for PDF/PPTX components, annex index (repeating header), “Page X of Y” footer |
| `build_report.md` | ERROR / WARN / INFO findings, facts with provenance, assembly plan, baseline comparison |
| `facts.json` | every extracted fact and table row with `source` file and `location` |
| `page_map.json` | binder page → section, component, source file, source page |

## Pipeline

```
scan     folder/ZIP inventory · SHA-256 · explicit folder→component rules · format twins
         (incl. Windows 8.3 aliases) · duplicates · variants · foreign-bid paths · empty folders
plan     configured section tree (explicit numbers) → selected file per component
extract  rule-based facts; signed PDFs read through their editable DOCX twins; no LLM
validate missing facts/sections · hidden legacy references · foreign artifacts · unsupported
         formats · duplicates · empty expected inputs (costing, subcontractor quotes …)
render   Office (COM) or LibreOffice → PDF; binder; master DOCX
compare  optional structural equivalence against the baseline PDF
```

## Configuration

`config/rejlers_adnoc_standard.yaml` holds everything bid- or company-specific: section tree and
numbering, folder→component mapping, format preference per component (signed submissions prefer
PDF, authored documents prefer DOCX/PPTX), page slices, reference-only files, expected inputs, fact
patterns. No tender values are in code.

Templates (`templates/rejlers/`, `.docx` or `.dotx`):

- `body_template.docx` — curated from the approved Execution Plan: styles, numbering, header
  (`Technical Proposal {{quote_ref}} Confidential`) and letterhead footer; body emptied; dormant
  first-page footer (legacy “Neste Engineering Solutions AB”) removed.
- `divider_template.docx` — the company TOC/divider letterhead (`TOC_Rejlers.docx`). Its first page
  is the TOC layout; its first divider block is cloned for every generated divider.

Re-curate a body template: `python -m proposal_engine curate-template <approved.docx> <out.docx> --token <bid ref>={{quote_ref}}`

## Usage

```bash
cd backend
python -m proposal_engine build "<bid>/03_Proposal" "<bid>/04_Internal" --out out/<quote ref> \
    --reference "<issued PDF, comparison only>"
python -m proposal_engine build <sources…> --out out/<quote ref> --quote <quote ref>
python -m unittest proposal_engine.tests.test_engine
```

Exit code is 1 when the build report contains ERROR findings.

### Updating the Technical Proposal folder in place (DEC-TP-001 amendment)

```bash
python -m proposal_engine update "<bid>/03_Proposal/2. Technical Proposal" --out out/<quote ref>-folder \
    --quote <quote ref> --rft-number <tender number> --validity-days <days> [--deliverables packages.json]
python -m unittest proposal_engine.tests.test_inplace proposal_engine.tests.test_registers
```

The source folder is never modified. The previous bid's identification is read from the folder
(`template_facts`); each Office file is copied to `--out` with only its text nodes changed
(`inplace.py`), the Deliverables Register and unpriced Schedule of Fees are rebuilt from the
template's own rows (`registers.py`, from `--deliverables`) and the Schedule of Fees is checked
for prices. `CHANGELOG.md` lists every replacement; `update_report.json` lists every file's
status (updated, retained, not applicable, PDF to regenerate, not editable) and the findings.
Tender figures (`figures.py`) and bulletin precedence (`precedence.py`) are used by the Django
authored builder.

## Requirements

python-docx, PyMuPDF, openpyxl, xlrd, PyYAML (all in `requirements.txt`). Rendering needs Microsoft
Word/PowerPoint (Windows, via pywin32) or LibreOffice (`soffice`) on the PATH. Visio files (`.vsd`)
are not rendered; their PDF twin is used and the `.vsd` is reported.
