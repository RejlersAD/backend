# Sales Proposal Preview and Commenting

Implemented and tested locally, 1 October 2026. This is internal review feedback,
separate from configured commercial approval and external submission. The source
is canonical `sales.Quote` plus an explicitly bound immutable private RADAI PDF
from the same opportunity's Proposal folder. Legacy `pdf_file_path` and arbitrary
URLs are never preview sources. No proposal status or approval changes are made
by these review commands; no approver/team policy is introduced.

## API contract

All paths below start `/api/v1/sales/quotes/{quote_id}/review/`.

`GET` accepts optional `document_id` and `comments_cursor` and returns:

```text
quote: {id, quote_number, version, status, updated_at, deal_id, deal_code,
        deal_name, client_name, prepared_by: {id,name}|null}
documents: [{id, revision, file_id, name, size, page_count, created_at,
             created_by: {id,name}|null, is_current, feedback_version}]
documents_count: integer
selected_document: same document shape | null
comments: [{id, parent_id, body, kind, page_number, anchor, context, is_resolved,
            resolved_at, resolved_by: {id,name}|null, created_at,
            author: {id,name}|null}]
next_comments_cursor: signed string | null
counts: {all, open, resolved}  # root threads, not replies
submissions: [{id, outcome, note, actor: {id,name}|null, created_at}]
submissions_count: integer
capabilities: {can_preview, can_download, can_bind, can_comment,
               can_resolve, can_submit, deny_reason}
```

Documents/submissions contain the newest 100 records and disclose their total
counts. A selected historical document outside that window is included as a
bounded 101st document. Any authorized historical document remains selectable by
its UUID. Comments are chronological flat one-level threads, paginated 100 rows, with `parent_id` linking
replies. The signed cursor is bound to quote, document and feedback version;
concurrent feedback changes require a fresh listing. The initial empty response
has empty arrays, zero counts and null selected document. No reads create rows.

| Method and suffix | Request/result |
| --- | --- |
| POST `documents/` | `{file_id: "radai-UUID", request_id: UUID, expected_document_id: UUID|null, expected_quote_updated_at: ISO timestamp}` |
| GET `documents/{document_id}/content/` | Authenticated PDF attachment bytes for the existing PDF.js Blob renderer |
| GET `documents/{document_id}/download/` | Authenticated original PDF attachment bytes |
| POST `documents/{document_id}/comments/` | `{body, kind: "comment"|"required_change", page_number: integer|null, anchor: object|null, context: string, parent_id: UUID|null, request_id: UUID, expected_version: integer}` |
| POST `documents/{document_id}/comments/{comment_id}/resolve/` | `{is_resolved: boolean, request_id: UUID, expected_version: integer}` |
| POST `documents/{document_id}/submit/` | `{outcome: "reviewed"|"request_changes", note: string, request_id: UUID, expected_version: integer}` |

Write responses contain `document_id`, `feedback_version`, `request_id`,
`replayed`, and `comment_id` or `submission_id` when applicable. Refresh GET after
success. Keep request UUID/input on uncertain retry; stale 409 responses require
explicit refresh/review before resubmitting. Expected version comes from the
selected document's `feedback_version`. An empty first binding explicitly uses
`expected_document_id: null`. Revision numbers describe review-document bindings,
not inferred families of sibling Quote rows.

Comments have a one-based `page_number`, optional human `context` (200 characters)
and optional `anchor: {rects: [{x,y,width,height}], quote}`. Up to 50 normalized
rectangles stay inside the displayed page; quote text is at most 2,000 characters,
body/note at most 4,000. Page-only comments may use an empty rects array. Replies
belong to the same document and root thread; replies to replies are refused.
The optional kind defaults to comment; required_change is reviewer-selected
feedback classification and creates no approval gate. Replies inherit root kind.

## Scope and durability

Every endpoint requires current Sales proposal read, opportunity read and Deal
visibility. Preview/download retain the existing opportunity export requirement;
read alone never exposes file bytes. Binding requires proposal create/update and
the private file's read/export guards. Comments require proposal create; resolve
and submit require proposal update. Capabilities expose these conditions.
Historical document revisions are readable but fresh feedback writes target only
the current revision; `can_comment`, `can_resolve` and `can_submit` are false with
a reason for historical selection. Binding is blocked once approval/submission
evidence exists or the proposal has a protected lifecycle status.

Each write serializes on Quote then its document. Actor/UUID/payload-bound replay
and feedback-version comparison prevent duplicate or stale effects. State,
durable command result and opportunity audit commit together. The bound upload
UUID/hash/size/name and actual parsed PDF page count are immutable. Reads verify
private content identity and current scope; no public storage URL is exposed.
Binding accepts an actual unencrypted, unrepaired PDF containing 1 to 500 pages,
validated by the existing PyMuPDF dependency. It has no separate 10 MiB review
ceiling: the upload service owns any configured file-size limit. Validation
copies already verified original bytes to a private temporary file in bounded
chunks and parses the disk path, restoring the caller's stream position and
removing temporary files on success or failure. A temporary disk failure returns
503 `pdf_validation_unavailable` without creating a review revision. It does not
convert Office documents or trust a filename/MIME label as proof of valid PDF
content. Compressed private storage is transparent to review: bound name, size,
SHA-256, preview and download all refer to the exact original PDF bytes.
Feedback evidence prevents destructive quote deletion or identity reassignment.

Sales migration `0014_proposal_review` adds document bindings, comments and
durable review command records. Apply it before activating the updated page/API;
reversal refuses while review evidence exists. No live file copying, SharePoint
writes, production deployment or external messages are part of this feature.

## Verification

The larger-upload follow-up passed 23 scoped SQLite cases (20 review API cases
and three disk-validation cases), without skips. It includes a real PDF larger
than 10 MiB that is losslessly compressed in private storage, bound as a review
revision and returned byte-for-byte through preview and download. Invalid and
repaired PDFs, temporary disk failure, bounded input reads, stream position and
temporary-file cleanup are covered. Evidence:
`artifacts/sales-proposal-large-pdf-tests.log`. This functional run does not
certify PostgreSQL concurrency or migrations; combined PostgreSQL verification
is recorded with the opportunity upload follow-up.

The earlier combined disposable PostgreSQL run passed all 105 tests with no skips
in 432.693 seconds: 20 proposal-review tests, 84 existing private/workspace/
document-explorer tests and the existing configured proposal-approval regression.
Evidence: `artifacts/sales-proposal-review-postgresql.log`. Tests use actual
temporary private PDFs and synthetic users; no live SharePoint or application
attachment was created. This includes PostgreSQL competing feedback writes,
scoped content and export denials, source integrity, validated page anchors,
required-change classification, replies/resolution, revision isolation,
idempotent/stale requests, late approval/revocation, audit rollback, chronological
pagination, mixed-read detection and protected proposal identity/deletion.

```powershell
$env:PYTHONUTF8 = '1'
$env:RADAI_CONCURRENCY_PG_PORT = '15451'
$env:RADAI_CONCURRENCY_PG_PASSWORD = 'synthetic-tests-only'
..\.venv\Scripts\python.exe manage.py test apps.sales.tests.test_proposal_review apps.sales.tests.test_private_attachments apps.sales.tests.test_opportunity_workspace apps.sales.tests.test_workspace_documents apps.sales.tests.testintake.ProposalApprovalTests --settings=config.settings_procurement_postgresql_test --noinput --verbosity 1
```

Use only an explicitly provisioned disposable PostgreSQL instance with these
test settings. Their model-sync harness does not validate the migration graph.

The initial isolated SQLite run passed 15 review cases with one PostgreSQL-only
concurrency case skipped (`artifacts/sales-proposal-review-tests.log`). Subsequent
tests add source identity, binding replay/stale checks, mixed projection detection
and a selected revision outside the recent-history window. New source/tests pass
F-code/fatal Python checks; existing changed source passes the repository's fatal
Python lint rules. These functional checks do not certify a migration graph.

The independent real PostgreSQL `0013` to `0014` DDL probe passed: existing Deal,
Quote and private upload rows preserved; empty reversal/reapplication; reversal
refused after document/comment/command evidence; actual unique constraints
verified (`artifacts/sales-proposal-review-migration.log`). This used synthetic
rows in a disposable database, not an application or production database.

The verified additive migration was then applied to the named local `radai_dev`
database and checked successfully: `0014_proposal_review` applied, no pending
migrations across all apps, consistent migration history, no Sales model drift,
review schema/unique constraint present and existing Quote/private attachment
counts unchanged. The local check inserted no review data. Evidence:
`artifacts/sales-proposal-review-local-migration.log`. Production was not migrated.

## Technical Proposal company evidence and house style - 25 November 2026

Evidence sections of the standard Technical Proposal (Previous Experience, Resources, Proposed
Subcontractors) take company evidence inline from Evidence review:

- `GET/POST /api/v1/sales/quotes/{id}/workspace/evidence/{section_key}/` lists or uploads one file
  (`file`, `upload_request_id`); `DELETE .../evidence/{section_key}/{file_id}/` removes one.
  Listing needs proposal read; upload and removal need proposal update and opportunity workspace
  create/update access. Only sections of kind `evidence` accept files; PDF, Word, PowerPoint and
  Excel are accepted, at most 20 per section.
- Files are private RADAI documents in the opportunity's **Internal** folder with source path
  `Proposal evidence/<section_key>/<name>`; the Proposal folder keeps only the deliverable.
- Every build (full or a section rebuild) encloses the current evidence files as that section of
  the PDF instead of the placeholder, records `attachments` on the section, and reports
  `EVIDENCE_ATTACHED` (INFO) instead of `EVIDENCE_REQUIRED` (ERROR).

Rendering follows the company template (RADAI_PROPOSAL_RULES.md): Arial, justified body text with
6 pt spacing, round bullets on a hanging indent, blue bold uppercase headings with Arial numbers,
tables sized to their content with a shaded repeating header row. The signature and company
stamp are placed only when the proposal's signature and stamp switch is ON (default OFF); OFF
leaves the same spaces empty. A missing template font stops the build. Compliance-matrix rows exclude requirement fragments (fewer than six words or not
starting a sentence) and duplicates from documents uploaded twice.

For RFT-driven drafts, the methodology opens with the current bid's five definitions in the
borderless Rejlers form. The methodology contents page follows the reference heading styling.
The governing RFT supplies the bid identity and the scope document covers supply package titles.
Deterministic drafting writes package commitments from validated governing requirements. Source
excerpts and citations are available in review. Missing titles and narrative generate section
findings for editorial review.

For a registered package, the RFT-driven methodology and Appendix II use the same governing
TOR or SOW. Conflicting package documents raise a finding. A full build can record
opportunity-specific draft wording and deliverable names with source keys, page numbers and
exact text anchors. Each generation resolves those anchors against the selected document.
The same tender snapshot and source selection carry the mapping into the next revision.
Engineering review and publication coverage checks still apply to every mapped output.

## Editing a standard Technical Proposal in the review canvas - 25 November 2026

The review canvas (`/sales/proposals/{id}/preview`) has an **Edit content** panel for standard
Technical Proposals (`template_version` `rejlers_authored_v1`). Reviewers edit one authored or
not-applicable section at a time as structured blocks (sub-headings, paragraphs, bullet lists,
tables); method-statement chapter headings are fixed.

- `POST /api/v1/sales/quotes/{id}/workspace/sections/{section_key}/content/` with
  `{expected_version, blocks, reason}` (proposal read+update, opportunity workspace update)
  returns `202 {job}`. Blocks are validated: plain text only, the AI drafting length limits,
  at most 400 blocks; a block that names its original (`ref`) keeps that block's tender
  citations, new blocks are recorded with `source: "reviewer"` and no citations.
- The build job (`summary.mode = "edit"`) needs neither tender access nor the AI provider: it
  re-renders the latest version with the edited section, stores the PDF as the next version of
  the single deliverable, binds it as the next canvas revision and records the next workspace
  version. The edited section returns to draft; other sections keep their approval. If the
  section changed after the edit was made, the job fails with `version_changed`.
- Reviewer-written paragraphs (`kind: "reviewer"`) are attributed to the reviewer and are not
  reported as untraceable to the tender; tender requirements still need cited content.

## Word-style document editing, generated pages and header/footer - 25 November 2026

The canvas opens generated Technical Proposals as an editable document (Tiptap, MIT). Structured
blocks stay the source of truth; the renderer reproduces the reviewer's formatting in the PDF and
the Word file.

- **Formatting fields** (all optional; plain `text`, `items`, `columns` and `rows` are always kept for
  traceability, search and validation):
  - `runs`: `[{text, bold, italic, underline, strike, font, size, color, highlight}]`. Fonts are names
    of letters, digits, spaces and hyphens, sizes are 6-72 pt, and colours are `#RRGGBB`. The plain
    text is the runs joined; runs without formatting are dropped.
  - `align` (`left|center|right|justify`) and `indent` `{left 0-288, first -144-288}` in points.
  - Bullets: `markers` (`bullet|number` per item), `levels` (0-2 per item) and `item_runs`.
  - Tables: `header: false` (no header row), `column_runs`, and `cell_runs` `{"row:column": runs}`.
  - Headings: `level` 1-3.
- **Generated pages:**
  - Covered pages: `cover`, `letter` and `compliance` sections carry their generated text as blocks.
  - Saving blocks for one of them stores a manual version (`override: true`). That version replaces
    the generated page in every later rebuild and AI regeneration.
  - `{expected_version, reason, reset: true}` restores the generated page. The cover override is a
    plain text page that replaces the designed cover.
  - **Documents in authored sections:** an authored section whose config lists `evidence` (2.6 Specific
    HSE Requirements) also accepts uploads through `workspace/evidence/<key>/`. They follow the drafted
    text in the PDF; the text stays editable. The workspace version lists these keys in
    `evidence_sections`. `evidence_mode: replace` (1. Qualification Statement: a signed statement)
    makes the upload replace the drafted text and skips AI drafting; `append` (2.4 Work Schedule,
    2.6 HSE) keeps the text first. Keys that replace are listed in `evidence_replaces`.
  - **Edit and View show the same document (15 December 2026, local):** the canvas editor (Edit)
    lays a section out as the PDF (View) prints it: Arial 11 pt, single spacing, 6 pt before and
    after (added, as in Word), the template's 57 pt / 35.35 pt margins, headings as printed
    (14 pt in sections with `numbered_headings`, listed in the workspace version's
    `numbered_sections`; the numbers themselves are not shown), list markers • – ▪ and 1. at the
    template indents, and tables with their printed column widths, header shading and alignment,
    company-form caption rows and the borderless definitions layout. Saving keeps the stored text
    and layout: spaces are kept as typed (only spaces before a line break are dropped); a table
    without a header row keeps its stored column names; a generated paragraph longer than
    4,000 characters may keep its length. Tender figures show their caption and source; the
    picture itself is printed from the tender in View only.
  - **AI service failures:** a part the AI service cannot draft (`provider_*` errors, after one
    retry for transient errors) keeps the latest version's text with a `PART_KEPT_FROM_PREVIOUS`
    warning. When every AI call of a build fails, the job fails with `ai_provider_unavailable` and
    no version is stored, so the current proposal is never replaced by empty sections.
  - **Client name and scope packages:** the client is addressed as the tender names it (fact
    `company_name`, most frequent mention, e.g. ADNOC Onshore); a different CRM client name raises
    `CLIENT_NAME_MISMATCH`. When the tender files are organised per scope (`N. SOW - Pxxxxx/` folders
    and stand-alone `TOR …` documents) the scope packages are exactly that register, in SOW order;
    RFT-driven builds take titles from governing covers and draft each package from its own evidence. Otherwise packages
    the AI lists without a supporting excerpt are dropped (`SCOPE_PACKAGE_UNCONFIRMED`).
  - **2.3 structure:** sections with `contents_title` and numbered headings start with their own
    numbered contents page (page numbers found by rendering the section once). Appendix I
    (execution overview) is fixed approved wording (`mode: fixed`, `STD-APX-*` in
    `standard_content.json`, no AI). Appendix II lists deliverables per scope as
    `Sr. No / Deliverable Title / Remarks`, grouped by discipline rows (bold).
  - **Planning project:** when the opportunity has a Bid preparation connection (Preparation ›
    Planning workspace), the draft Planning project's phase, location, duration and dates are a
    citable `planning` excerpt (`PLAN-1`) for the work schedule (`PLANNING_CONNECTED`); otherwise
    `PLANNING_NOT_CONNECTED`. Planning access rules apply; no portfolio project is created.
  - **Covering letter source:** the standard builder uses the technical-submission template and
    current proposal facts on generation and edit. A saved reviewer override takes precedence.
    EOI letters stay in Correspondence for the expression-of-interest workflow.
  - **Evidence pre-check:** missing evidence findings for evidence-only sections use the same
    current section and folder uploads as generation. Inspect the enclosed files for suitability
    during review.
- **Section titles:** `title` in the same payload sets a reviewer title (`custom_title`) that the
  contents page and divider use. The controlled `title` stays for approvals and traceability.
- **Header and footer:**
  - Endpoint: `POST /api/v1/sales/quotes/{id}/workspace/layout/` with
    `{expected_version, reason, layout: {header_lines, footer_lines}}` (proposal update).
  - Lines replace the body template's header and footer lines one for one: the same number of lines,
    plain text. The quote reference and page numbers stay automatic.
  - Content keeps `layout` (the effective lines) and `layout_override` (the reviewer's lines). Both
    survive every later rebuild.
- **Not reproduced:** true pagination and page breaks while editing, links, images, track changes,
  and template page margins (the margins are fixed).
- Versions rendered before generated pages were stored as blocks show their cover, letter and
  compliance text (and the template header/footer lines) on read: `with_generated_pages` rebuilds
  them from the version's facts, requirements and traceability without changing the stored version.
  Edits of such a page validate against the same rebuilt blocks.
## RFT-driven generation (Workstream 2)

The standard Sales builder reads the Technical Bid Structure from the selected governing RFT.
Its evidence snapshot retains the section number, title, parent, instructions, applicability
and source location. It applies a complete higher-authority replacement and reports amendment
fragments, competing replacements and unreadable structures for reviewer confirmation.
Named instruction attachments must also be selected. The resulting outline drives the Word master,
PDF, review workspace and publication checks. A Compliance Matrix section is printed only when
included in the source-backed outline. The full matrix remains a workspace artifact.

The pre-generation check returns `rft_structure`, or `structure_error` with selected source keys.
An authorized author can submit `rft_correction` to `POST workspace/generate/` with the
current `snapshot`, `governing_source_key`, `reason`, and ordered `sections`. Each row
contains `number`, `title`, `instructions`, `source_key` and `location`. The worker
rechecks the current source snapshot and source locations before building. The resulting
revision records the correction and reason. The Write panel exposes this command after a
document check.

RFT titles follow the validated structure on edits and rebuilds. Evidence-only sections use
the existing enclosure workflow. Evidence revisions stay pinned through a content edit, and
changed attachments need renewed section review after a rebuild. Incomplete source reading,
unaddressed requirements, missing required evidence and unapproved sections block publication.

### Tender requirement decisions (Workstream 3)

`GET workspace/artifacts/tender-intelligence/` exposes the protected candidate audit, source
processing ledger, canonical requirements and internal compliance matrix for a revision. The
workspace response supplies the canonical requirements and review counts. The candidate audit
resolves consolidated rows through `requirement_id` and their `source_references`.

For an intelligence revision, `POST workspace/review/` accepts `requirement_reviews` alongside
`expected_version`, `section_key`, `approved` and `reason`. Each decision contains
`requirement_id`, `disposition`, `basis` and `note`. The basis is the proposal paragraph ID,
enclosed attachment ID, tender requirement ID for an applicability or clarification decision,
or workflow reference for a commercial or post-award decision. The server validates the
decision against the approved section and computes coverage. Returning or editing a section
invalidates decisions tied to its previous approval. Older versions remain readable.

### Historical evidence and engineering commitments (Workstream 4)

Sales can register verified historical PDF evidence in the existing section evidence service
with its archive origin, source hashes and page ranges. Current RFT-driven revisions retain
those files in review with `reuse_status: pending_approval`. A section approval does not
approve their reuse. Applicable project evidence must be resolved through the existing gate.
The current submission letter is generated from the bid details and the editable company
letter template. Historical letters remain available as internal references.

Project Organization Chart template (14 December 2026, local): RFT-driven builds enclose
`proposal_engine/templates/rejlers/project_organization_chart.docx` first in the Resources
section, with `{{quote_ref}}` / `{{revision}}` filled when printed, in place of another bid's
project organization chart (`pending_approval` default). It counts as this bid's chart. A chart
the bid team provides for this bid (a current-bid file named "Project Organization Chart") is used
instead. Nominated persons read "To be assigned" until the Employee master is connected; the build
reports `ORG_CHART_NOMINATIONS_PENDING` (WARN, not blocking, by user decision) and
`ORG_CHART_TEMPLATE_USED` (INFO). The section evidence list shows it as "Company template".

Retired 17 December 2026 (RADAI_PROPOSAL_RULES.md §6: documents made for another bid are skipped,
company documents are inserted unchanged): the questionnaire below is no longer enclosed; the
tender's questionnaire is built as a client form or asked for as an upload. Previous behaviour:
HSE Bid Technical Evaluation Questionnaire template (15 December 2026, local): RFT-driven builds
enclose `proposal_engine/templates/rejlers/hse_bid_technical_evaluation_questionnaire.pdf` (the
company's signed response, 178 pages) first in Specific HSE Requirements (2.6), in place of another
bid's questionnaire (`pending_approval` default); a current-bid file or folder named "HSE …
Questionnaire" is used instead. Only the page-1 Contract Title changes: it is a scan, so the
current tender title is printed in capitals over the original in its cell. The cell position
belongs to that file (SHA-256 pinned); a revised file is refused until the position is reviewed.
Its other entries, including ADNOC Contract No, signatory and seal, are as signed: the signed copy
is approved for use (`approved_signature`), so the archived-seal check does not apply to it. The
build reports `HSE_QUESTIONNAIRE_TEMPLATE_USED` (INFO). Both templates are defined in
`apps/sales/proposal_company_templates.py`.

`workspace/artifacts/evidence-assembly/` lists pinned evidence, client PDF page ranges and
exclusion reasons. The protected
`workspace/artifacts/engineering-commitments/` record groups related obligations by package,
discipline, topic, requirement type and RFT section. Where the authoring rules can preserve a
complete bidder instruction, the group links to the actual draft response paragraph. The detailed
Compliance Matrix still identifies reviewer-verified dispositions and unresolved obligations.

### Default supporting documents

`python manage.py import_proposal_supporting_defaults <zip-path>` registers a release of
supporting PDFs in the existing private attachment store. On first use of the Proposal folder
or the standard generator, RADAI exposes the defaults in the existing `2. Technical Proposal`
topics. Each opportunity references the shared bytes through its own document and version
records. Uploading a new version changes only that opportunity's document. Later default
releases refresh inherited files while retaining local replacements and selection preferences.

The existing document details pane controls inclusion. Only selected documents mapped to a
section in the governing RFT are enclosed. A historical cover is available as a formatting
reference and the generator renders current bid metadata using the standard cover template.
Historical default evidence and declarations require current-bid approval before enclosure.
Shared reference documents remain outside the writable template set and never enter tender
extraction. The stored PDF and Word revision remain immutable.

For pinned company default bundles, the import also registers verified corporate chart and
procedure pages as separate reusable references in the same topic folders. Each reference
retains its original source hash and page range. The import removes the archived bid seal
from the reference copy. The original bundles, project charts, roster and CVs remain available
for review. The personnel section can use the company's listed disciplines while current-bid
nominations and CVs are pending. Corporate references alone do not establish current-bid approval.

### Client document assembly from the editable master

The standard generator assembles the current cover, letter, RFT contents, dividers and
authored sections in one native Word document. It renders that master locally and replaces
the annex locator pages with controlled evidence. It then checks the contents numbering and
page references against the assembled PDF. RFT identity, issue revision, scheduled submission
and technical bid validity come from the current workspace and its governing tender sources.
Known internal notes, draft fields and foreign-bid references are withheld with review findings.

## Q-101505 Rev 0 reference reproduction

A historical measurement tool only: per RADAI_PROPOSAL_RULES.md its output and components are
never a source of structure or text for a new proposal.

The standard assembly command has an explicit historical mode. From `backend/`, supply
the archived Technical Proposal component folder and the issued reference PDF:

```powershell
python -m proposal_engine build "<component folder>" --out "<local output folder>" --quote Q-101505 --reference "<issued PDF>" --reproduce-reference
```

The [reference manifest](../proposal_engine/config/q101505_rev0.yaml) pins the tender,
revision, section tree, file hashes and page sequence. A changed, missing or ambiguous
component stops the reproduction. The complete issued PDF supplies comparison data only.
The binder uses archived components, and the Word master uses the pinned editable copies
where available with an index for PDF annexes. The report and page map identify source and
binder page ranges. The command runs independently of Sales records and approvals.

The archived cover contains another bid reference. The existing validator records it as
an error in the historical reproduction. For a current submission, resolve the approved
schedule and governing duration, confirm evidence revisions, and complete the existing
Sales review workflow.
