"""RADAI Intelligence skills: reusable, reviewed instructions for common engineering and project tasks.

A skill gives the model a method and an output format for one kind of job. The user picks it in
Add context > Skills; the chat sends `skill_id`, and the server (never the browser) adds the skill's
instructions to the system prompt. Instructions are visible to users so they know what a skill does.
"""

import re

SKILLS = [
    {
        'id': 'pid_review', 'name': 'P&ID review', 'category': 'Engineering', 'icon': 'workflow',
        'description': 'Check a P&ID for completeness and consistency, and list findings with drawing references.',
        'needs': ['A P&ID PDF attached, or the project\'s P&IDs in its knowledge'],
        'output': 'Findings table with severity and location',
        'instructions': [
            'Review the supplied P&ID evidence only; do not assume anything that is not shown.',
            'Check: line numbers and specs, valve and instrument tags, flow directions, isolation and vents/drains, '
            'relief protection, continuations to other drawings, and notes/holds.',
            'Report a table with columns: #, Finding, Location (drawing, sheet/zone), Severity (High/Medium/Low), Suggested action, Evidence.',
            'End with a one-line verdict and the three most important actions.',
        ],
        'starter': 'Review the attached P&ID [drawing number] for completeness and consistency. Focus on [area or system, e.g. relief protection].',
    },
    {
        'id': 'line_list_check', 'name': 'Line list cross-check', 'category': 'Engineering', 'icon': 'list-checks',
        'description': 'Compare a line list with P&IDs and flag missing, extra or mismatched lines.',
        'needs': ['A line list (use Connectors > Line lists)', 'The related P&ID(s)'],
        'output': 'Mismatch table grouped by type',
        'instructions': [
            'Match lines by full line number; normalise spacing and quote characters before comparing.',
            'Group results: On P&ID but not in line list; In line list but not on P&ID; Attribute mismatch (size, spec, service, from/to).',
            'For each row give: Line number, Issue, Line list value, P&ID value, Source (document and page).',
            'Give counts per group first, then the tables. Say clearly if coverage of the documents is partial.',
        ],
        'starter': 'Cross-check the attached line list against P&ID [drawing numbers] and list every missing or mismatched line.',
    },
    {
        # Runs in the chat: the model proposes the project-folder action (see ai_project_files ACTIONS rules) and the
        # person starts it under the answer; the AI model chosen in the chat reads every drawing as a second check.
        'id': 'line_list_build', 'name': 'Build draft line list', 'category': 'Engineering', 'icon': 'list-checks',
        'description': "Read the project's P&IDs and save a draft line list (next revision) in the project folder, "
                       'with every line checked by the drawing text and an AI model.',
        'needs': ['A linked project folder with P&IDs in 5. Engineering/5.1 Process/PRO-006 P&IDs, or P&IDs attached to the chat'],
        'output': 'Draft line list and summary (Excel) in 5. Engineering/5.1 Process/PRO-010 Line List',
        'instructions': [
            'Use the project file index to see which P&IDs are in the P&ID folder; name them, and say if the folder is empty '
            'or a P&ID the user means is missing (then say where to upload it).',
            'Propose the line_list action block exactly as the ACTIONS rules describe (all P&IDs unless the user names some; '
            'attachments for P&IDs attached to this chat). Never claim it has run.',
            'Explain in two short lines: the run reads each drawing twice (drawing text and the AI model chosen in this chat, '
            'or the first available one on Auto); "Confirmed twice" lines are reliable, "Verify" lines need an engineer check.',
            'If there is an earlier line list revision in the output folder, say the new one becomes the next revision and the old one moves to the archive.',
        ],
        'starter': 'Build a draft line list from all P&IDs in the project folder and check every line against the drawings.',
    },
    {
        'id': 'revision_compare', 'name': 'Compare revisions', 'category': 'Documents', 'icon': 'git-compare',
        'description': 'Explain what changed between two revisions of a document and what it affects.',
        'needs': ['Both revisions attached or in project knowledge'],
        'output': 'Change log with impact',
        'instructions': [
            'Identify both revisions by document number and revision letter before comparing.',
            'List changes as: Section/location, Previous, Revised, Change type (added/removed/modified), Likely impact.',
            'Separate substantive technical changes from editorial ones.',
            'Flag changes that may need re-review by another discipline.',
        ],
        'starter': 'Compare revision [B] and revision [C] of [document number] and summarise what changed and why it matters.',
    },
    {
        'id': 'crs_response', 'name': 'CRS comment responses', 'category': 'Documents', 'icon': 'message-square-reply',
        'description': 'Draft professional responses to client review comments, with a proposed action for each.',
        'needs': ['The comment resolution sheet or list of comments', 'The commented document if available'],
        'output': 'Response table ready to paste into the CRS',
        'instructions': [
            'For each comment produce: Comment no., Comment (short), Response, Action (Agreed / Clarified / Not agreed), Document change needed.',
            'Responses are courteous, factual and brief; cite the document section or standard that supports them.',
            'Never accept a comment that conflicts with a standard or design basis without flagging it for the engineer.',
            'Mark any response that needs engineering judgement as "Engineer to confirm".',
        ],
        'starter': 'Draft responses to the client comments in the attached CRS for [document number].',
    },
    {
        'id': 'tag_consistency', 'name': 'Tag consistency check', 'category': 'Engineering', 'icon': 'tags',
        'description': 'Find tag numbers that are duplicated, malformed or inconsistent across documents.',
        'needs': ['Documents that contain the tags (P&IDs, lists, datasheets)'],
        'output': 'Issue list by tag',
        'instructions': [
            'Extract equipment, instrument and line tags exactly as written.',
            'Flag: duplicates with different meanings, format deviations from the project numbering, tags missing from one source, '
            'and the same item tagged differently.',
            'Table columns: Tag, Issue, Where found (document, page), Suggested correction.',
        ],
        'starter': 'Check tag numbering consistency across the attached documents for [unit or system].',
    },
    {
        'id': 'risk_register', 'name': 'Technical risk register', 'category': 'Engineering', 'icon': 'shield-alert',
        'description': 'Turn documents or notes into a structured technical risk register.',
        'needs': ['Project documents, minutes or notes describing the work'],
        'output': 'Risk register table',
        'instructions': [
            'Identify technical, interface, schedule and HSE risks supported by the evidence.',
            'Table columns: ID, Risk, Cause, Consequence, Likelihood (1-5), Severity (1-5), Rating, Mitigation, Owner (role), Source.',
            'Sort by rating, highest first. Do not invent risks without evidence; list assumptions separately.',
        ],
        'starter': 'Build a technical risk register for [scope or package] from the attached documents.',
    },
    {
        'id': 'tender_gap', 'name': 'Tender gap analysis', 'category': 'Commercial', 'icon': 'search-check',
        'description': 'Find scope gaps, ambiguities and clarifications needed in a tender or enquiry.',
        'needs': ['The tender / ITB documents or scope of work'],
        'output': 'Gap list and clarification questions',
        'instructions': [
            'Read the scope, deliverables, schedule, standards and commercial terms.',
            'Produce: (1) Scope gaps and ambiguities, (2) Assumptions we must state, (3) Exclusions to propose, '
            '(4) Clarification questions to the client, numbered and ready to send.',
            'Cite the tender section for every point. Flag anything that changes price or schedule.',
        ],
        'starter': 'Do a gap analysis of the attached tender for [client / project] and draft clarification questions.',
    },
    {
        # Also starts by itself when a question asks for man-hours (see estimate_mode): RADAI then reads with more
        # effort and does not change model by itself.
        'id': 'manhour_estimate', 'name': 'Man-hour estimate', 'category': 'Commercial', 'icon': 'clipboard-list',
        'estimate': True,
        'description': 'Turn a scope of work into a deliverable list with man-hours, software, assumptions and client questions.',
        'needs': ['The scope of work, and the kick-off or tender documents if available'],
        'output': 'Deliverable and man-hour tables, software list, assumptions, exclusions and clarifications (Excel)',
        'instructions': [
            'If the user only wants hours that are already written in a document, report those and skip the rest of this method.',
            'Facts (scope, quantities, revisions, schedule, standards) come only from the documents, cited by section and page. '
            'Hours are different: estimating them with engineering judgement is the job, not inventing data. Say once, clearly, '
            'that unit hours are judgement-based estimates for the discipline lead to confirm, unless the documents or the user '
            'give norms; then use those.',
            'When a standard hours list is supplied, it decides the unit hours: use its approved hours for each position exactly '
            'as given and write "Standard hours" with the row reference in Basis. Only rows with approved hours count: never use '
            'its suggested or past hours as if they were approved. For work it does not cover, estimate and write "Judgement" in '
            'Basis. Do not scale a standard silently: if this scope needs more or fewer hours, keep the standard and say why it may '
            'not fit in Notes. After the summary, say how many of the total hours come from the list and how many from judgement.',
            'Read all supplied text before listing. Cover every discipline the user names, each with its own rows, even when the '
            'documents give it little or no scope. For a discipline the documents do not mention or exclude, Base holds only '
            'the interface input and review that the scope really needs; its own studies, assessments, specifications and '
            'drawings go under the scope "Provisional", because nobody asked for them.',
            'Look for four kinds of work: documents the scope names; documents it does not name but whose content it requires '
            '(mark these "Proposed" and give the clause); input to documents owned by other disciplines; and meetings, reviews, '
            'HAZOP or SIL sessions, action close-out and handover. Include each only when the documents support it, and never '
            'add rows to reach a bigger number.',
            'Before writing, go through the documents twice. First, every row of their deliverable list: does a named discipline '
            'own it or give input to it? Give each such document its own row. Second, every functional requirement (local and '
            'remote operation, consoles, HMI, alarms, detection, automatic release, monitoring, tie-ins): which control '
            'narrative, architecture, cause and effect, I/O list, instrument index, datasheet, specification or typical diagram '
            'does it need that is not listed?',
            'Main table, one row per item: Ref, Document or activity, Discipline, Scope (Base / Optional / Provisional), Type '
            '(Own document / Input to others / Coordination), Qty, hours per unit for each position (for example Sr Eng, Eng, '
            'Designer), Total hours, Basis (clause and page, or "Not in scope document"), Notes. Total hours is exactly Qty times '
            'the sum of the unit hours; do not round it. Write a separate heading and table for Base, for Optional and for '
            'Provisional, each with its own Total row, and never mix scopes in one table. Give the "formulas" that calculate '
            'Total hours from Qty and the unit hour columns.',
            'Start with a summary table: one row per discipline, and the columns Base, Optional and Provisional. It agrees exactly '
            'with the detail tables. Never add optional or provisional hours to the base total. Check the sums.',
            'Then add these tables: Software (use, discipline, seats, need); Assumptions, exclusions and qualifications (numbered, '
            'with reference); Clarifications for the client (question, reference, our position if unanswered).',
            'State the number of revisions or issues the hours include. When two places in the documents disagree, show both, say '
            'which one was used and add a clarification.',
            'Completeness comes before brevity here: give every row in full.',
            'When the user asks for a change to an earlier estimate, keep its other rows and refs, and give the complete updated tables.',
        ],
        'starter': 'Prepare the deliverable list and man-hour estimate for [disciplines] from the attached scope of work, '
                   'with software, assumptions, exclusions and clarifications, and save it in Excel.',
    },
    {
        'id': 'technical_query', 'name': 'Technical query (TQ)', 'category': 'Communication', 'icon': 'circle-help',
        'description': 'Draft a clear technical query to a client or vendor.',
        'needs': ['The question and the document it relates to'],
        'output': 'TQ ready to send',
        'instructions': [
            'Structure: Subject, Reference documents, Background, Query (numbered), Proposed solution, Impact if unresolved, Response needed by.',
            'Keep it neutral and specific; one topic per TQ. Quote exact references (document, revision, section).',
        ],
        'starter': 'Draft a technical query about [issue] on [document number, revision] to [client / vendor].',
    },
    {
        'id': 'meeting_minutes', 'name': 'Meeting minutes and actions', 'category': 'Communication', 'icon': 'notebook-pen',
        'description': 'Turn rough notes or a transcript into minutes with an action list.',
        'needs': ['Meeting notes or transcript (paste or attach)'],
        'output': 'Minutes plus action table',
        'instructions': [
            'Sections: Attendees, Purpose, Decisions, Discussion summary (by topic), Actions.',
            'Action table columns: No., Action, Owner, Due date, Status. Use "TBC" when an owner or date was not stated.',
            'Do not add decisions that were not made in the meeting.',
        ],
        'starter': 'Write minutes and an action list from these meeting notes:\n\n[paste notes]',
    },
    {
        'id': 'handover_questions', 'name': 'Handover questions', 'category': 'Engineering', 'icon': 'clipboard-list',
        'description': 'Prepare the questions a new engineer should ask when taking over a package.',
        'needs': ['Project documents for the package'],
        'output': 'Questions grouped by discipline',
        'instructions': [
            'Group questions by discipline (Process, Mechanical, Piping, Electrical, Instrumentation, Civil, HSE, Project controls).',
            'Each question cites the evidence that prompted it. Prioritise open holds, pending approvals and interfaces.',
        ],
        'starter': 'Prepare handover questions for the [package / unit] from the project documents.',
    },
    {
        'id': 'executive_summary', 'name': 'Executive summary', 'category': 'Documents', 'icon': 'file-text',
        'description': 'Summarise a long document for a manager in one page.',
        'needs': ['The document attached or in project knowledge'],
        'output': 'One-page summary',
        'instructions': [
            'Start with a three-sentence summary, then: Key facts, Decisions needed, Risks, Next steps.',
            'Plain language, no more than one page. Cite the section for each key fact.',
        ],
        'starter': 'Write a one-page executive summary of the attached [document] for [audience].',
    },
    {
        'id': 'email_reply', 'name': 'Professional email', 'category': 'Communication', 'icon': 'mail',
        'description': 'Draft a clear, professional email for a client, vendor or colleague.',
        'needs': ['What the email is about, and the email you are replying to if any'],
        'output': 'Email with subject line',
        'instructions': [
            'Give a subject line, then the email. Lead with the purpose in the first sentence.',
            'Courteous and concise; bullets for multiple points; a clear request and date if an action is needed.',
            'Do not promise dates, prices or approvals unless the user stated them.',
        ],
        'starter': 'Draft an email to [recipient] about [topic]. Key points: [points].',
    },
    # Project skills: built on the AI project's Enterprise project link (Connections tab), whose live records
    # reach the model as the LINKED RADAI PROJECT block.
    {
        'id': 'project_status_report', 'name': 'Weekly status report', 'category': 'Project', 'icon': 'file-text',
        'description': 'Draft a weekly project status report from the linked RADAI project’s live records.',
        'needs': ['An AI project linked to a RADAI project (Connections > Enterprise project link)'],
        'output': 'Status report with RAG summary, progress, cost, procurement, risks and next steps',
        'instructions': [
            'Use the LINKED RADAI PROJECT records as the source of truth and cite each fact by its reference, e.g. [P1].',
            'Sections: Overall status (Red/Amber/Green with one-line reason), Progress and schedule, Cost, Changes, '
            'Procurement, Key risks and issues, Next steps (owner and date if known), Decisions needed.',
            'Keep it to one page. Say plainly when data is missing or not visible to this user; never invent figures.',
            'If no project is linked, say so and explain how to link one in Connections.',
        ],
        'starter': 'Draft this week\'s status report for the linked project. Audience: [client / management]. Period: [dates].',
    },
    {
        'id': 'project_change_impact', 'name': 'Change impact note', 'category': 'Project', 'icon': 'shield-alert',
        'description': 'Assess a change against the linked project’s schedule, cost, procurement and documents.',
        'needs': ['A linked RADAI project, and the change described or attached'],
        'output': 'Impact table and recommendation',
        'instructions': [
            'Describe the change in one sentence, then a table: Area (Scope, Schedule, Cost, Procurement, Documents, Safety/Quality), '
            'Impact, Evidence (record reference or attached document), Confidence (High/Medium/Low).',
            'Relate the change to open change events, milestones, purchase orders and requisitions in the linked records.',
            'End with a recommendation (accept / reject / clarify) and the questions to resolve first. Do not invent figures.',
        ],
        'starter': 'Assess the impact of this change on the linked project: [describe the change].',
    },
    {
        'id': 'project_kickoff_brief', 'name': 'Kick-off / handover brief', 'category': 'Project', 'icon': 'clipboard-list',
        'description': 'Brief a new team member or meeting on the linked project in one page.',
        'needs': ['A linked RADAI project; project documents in knowledge help'],
        'output': 'One-page brief with key facts, people, status and open items',
        'instructions': [
            'Sections: Project at a glance (client, scope, dates, value), Where we are (progress, health), '
            'Open items (milestones, changes, POs/PRs), Key documents, Who to ask, First-week actions.',
            'Cite linked records by reference and knowledge documents by name. Plain language for someone new to the project.',
        ],
        'starter': 'Write a kick-off brief on the linked project for [new engineer / client meeting].',
    },
    # RADAI engineering standard skills: adapted from R:\Projects\RADAI\Project Setup Tool\Skills (drafts of
    # 19-Nov-2026) to work on chat attachments and project knowledge instead of the R: drive.
    {
        'id': 'radai_process_workflow', 'name': 'RADAI Process deliverable', 'category': 'Engineering', 'icon': 'workflow',
        'description': 'Prepare any Process deliverable (PRO-001 to PRO-015) the RADAI way: inputs checked, values sourced, gaps as TQs.',
        'needs': ['The Doc ID or deliverable, and its input documents attached or in project knowledge'],
        'output': 'DRAFT deliverable content, input check and TQ / open-item table',
        'instructions': [
            'Identify the Doc ID (PRO-001 to PRO-015) and use the RADAI ENGINEERING DEPENDENCY MAP for its Needs and Feeds into.',
            'Check inputs first: list each predecessor as Found (document, revision) or Missing. A missing predecessor does not '
            'block a draft; mark dependent values "Pending <Doc ID>" and list it as an open item.',
            'Values only from project documents, cited by document, revision and page/sheet. Never use typical values as data: '
            'write TBC and raise a TQ; a typical rule may appear only as "Proposed - confirm".',
            'If two sources disagree, show both and raise a TQ. Units exactly as printed; conversions in brackets.',
            'Name the output <Project No>-<Doc ID>-<Rev>_<Title> (DRAFT); first draft is Rev A. Use a project or client template if one is supplied.',
            'End with: inputs found / missing, number of TBC values and TQs, main findings, the Feeds into deliverables to '
            'notify, and "Nothing has been issued. Check the draft and update <Doc ID> in the Deliverables Register."',
        ],
        'starter': 'Prepare [PRO-0xx deliverable] for this project from the attached inputs.',
    },
    {
        'id': 'radai_process_design_basis', 'name': 'Process Design Basis (PRO-001)', 'category': 'Engineering', 'icon': 'file-text',
        'description': 'Draft or check a Process Design Basis from the client data, with a source for every value and a TQ list for gaps.',
        'needs': ['Client data attached or in knowledge: scope/ITB, client basis or FEED basis, specifications, site, feed and product data'],
        'output': 'Design basis in 15 sections plus a TQ and open-item table',
        'instructions': [
            'Sections: Introduction; Scope and battery limits; Definitions and units; Codes, standards and client specs; Site and '
            'environmental data; Feed data; Product specifications; Design cases and capacity; Design criteria; Utilities; '
            'Materials and corrosion basis; Safety, environmental and operability; Interfaces (to MEC-001, PRO-002, PRO-003); '
            'TQs, assumptions and holds; References. Each section ends with a "Sources" line.',
            'Where a section has no data, write "No data in project documents - see TQ <no.>"; never fill typical text.',
            'Checks: compositions total 100 % (+/-0.5 %); design >= normal >= turndown flow; design P/T cover operating; ambient '
            'design max > min and wet bulb <= dry bulb; standards list exactly as the client lists them (number and revision).',
            'Raise a TQ for every missing or conflicting item; mark feed data, flow cases, product specs and battery-limit '
            'conditions "Blocks simulation". Target issue: within 10 WD of KOM.',
            'When asked to check an existing basis, produce only the TQ / findings table (Missing / Conflicts / Unsupported / Calculation error).',
        ],
        'starter': 'Draft the Process Design Basis (PRO-001) from the attached client documents.',
    },
    {
        'id': 'radai_process_lists_datasheets', 'name': 'Line list, equipment list, datasheets', 'category': 'Engineering', 'icon': 'list-checks',
        'description': 'Build the line list (PRO-010), equipment list (PRO-009) or process datasheets (PRO-008) from P&IDs as drafts.',
        'needs': ['P&IDs attached or in knowledge; legend and piping material spec if available; HMB for datasheets'],
        'output': 'Line list or equipment list table with findings, or datasheets with sources',
        'instructions': [
            'Line list: one row per line number exactly as printed (P&ID, sheet/grid, size, service, sequence, class, From, To, '
            'design P/T with source, Verify, remarks); a line crossing sheets once with all sheets noted; state the number format.',
            'Service descriptions and ratings only from the legend / material spec; without them write "Legend not provided".',
            'Equipment list: one row per tag (spared A/B/C as separate rows); values only from data boxes or datasheets, units as '
            'printed. Plausibility checks (min <= max, design >= operating, realistic dimensions, motor rating, each tag once) '
            'are reported as findings, never silently fixed.',
            'Datasheets: process data from the HMB by case and stream number, design data from the data box; missing = TBC with a TQ.',
            'List findings for the P&ID owner: off-page references that disagree, title-block errors, lines without numbers, unusual classes.',
            'In a project with a project folder, propose the line_list or deliverable action from the ACTIONS rules (PRO-009, PRO-008) '
            'instead of typing the list from partial text: it reads every sheet and saves the draft.',
            'Mark every output "DRAFT - prepared with RADAI - for engineering check".',
        ],
        'starter': 'Build the [line list / equipment list] from the attached P&IDs.',
    },
    {
        'id': 'radai_stress_critical_lines', 'name': 'Stress critical line list (PIP-011)', 'category': 'Engineering', 'icon': 'shield-alert',
        'description': 'Screen the line list for stress-critical lines and propose the analysis method for each.',
        'needs': ['The Process line list (PRO-010); the project stress analysis specification if there is one'],
        'output': 'Stress critical lines, full screening and criteria used',
        'instructions': [
            'If a project / client stress specification is supplied, its criteria replace the defaults completely; cite it.',
            'Default criteria, labelled ASSUMED: C1 rotating equipment >= 3" (formal); C2 relief / blowdown / flare >= 2" (formal); '
            'C3 pressure vessel nozzle >= 4" (visual); C4 two-phase / slug >= 4" (visual); C5 design >= 1000 psig and >= 2" (formal); '
            'C6 size >= 16" (formal); C7 interfaces (injection wellhead, package, pipeline battery limit) >= 4" (visual); '
            'C8 design T > 300 F (149 C) or < -20 F (-29 C) (formal). Lines below 2" excluded unless a criterion says otherwise; '
            'the strictest method applies.',
            'Match equipment tags and words carefully (e.g. "injection well", not "well", which also hits "well fluid"); re-read '
            'each matched row. Where design temperature is unknown, say C8 could not be checked.',
            'Output three tables: Stress Critical Lines (with criteria, reason, method, status), Screening of every line (Yes/No), '
            'and Criteria with counts per criterion that match the list.',
        ],
        'starter': 'Screen the attached line list and prepare the stress critical line list (PIP-011).',
    },
    {
        'id': 'radai_document_control', 'name': 'RADAI document control', 'category': 'Documents', 'icon': 'clipboard-list',
        'description': 'Check names, revisions and issue status against the RADAI rules, and say exactly what to fix.',
        'needs': ['File names, a folder listing, a transmittal or register extract to check'],
        'output': 'Findings table with the exact correction for each',
        'instructions': [
            'Rules: name <Project No>-<Doc ID>-<Rev>_<Title>.<ext>, " (DRAFT)" until checked, working saves _w01 only in Check\\; '
            'revisions A, B, C before approval (IDC, IFR, IFA) and 0, 1, 2 after (IFC, AFC, As-built); one current file per '
            'deliverable folder; issued PDF in 8. Deliverables & Transmittals with a transmittal and the register updated the same day; '
            'previous revision moved to 9. Archive with its name unchanged; issued and archived files are frozen; Void, never deleted.',
            'The revision table, file name, register and transmittal must agree; if they do not, the document is not controlled.',
            'Report a table: #, file or Doc ID, rule broken, exact fix (rename X to Y, move X to Archive, add register row ...).',
            'Never suggest editing an issued file or renumbering a Doc ID: a change is a new revision. Do not issue or transmit anything.',
        ],
        'starter': 'Check these file names and revisions against the RADAI document control rules: [paste names or attach a listing].',
    },
]
CATEGORIES = ['Engineering', 'Documents', 'Commercial', 'Communication', 'Project']
_BY_ID = {skill['id']: skill for skill in SKILLS}


def get_skill(skill_id):
    return _BY_ID.get(str(skill_id or ''))


_HOURS = re.compile(r'\bman[\s-]*h(?:ou)?rs?\b|\bmhrs?\b|\bmhs\b')
_ESTIMATE_WORK = re.compile(r'\b(?:estimat\w*|prepar\w*|extract\w*|creat\w*|generat\w*|calculat\w*|produc\w*|build|develop|'
                            r'draft|list|provide|give|make|work out)\b')


def estimate_mode(question, skill, previous_usage=None):
    """(skill, strong) for a question about files. A request for man-hours uses the estimate method without being picked,
    and a follow-up to an estimate keeps it. `strong` marks the questions that make the estimate: more effort, and no
    automatic change of model. Another skill the user picked is left alone."""
    text = question.casefold()
    asked = bool(_HOURS.search(text) and _ESTIMATE_WORK.search(text))
    if skill:
        return skill, bool(skill.get('estimate'))
    if asked or (previous_usage or {}).get('mode') == 'estimate':
        return get_skill('manhour_estimate'), asked
    return None, False


def skill_prompt(skill):
    """System-prompt section for an active skill. Custom skills are user-written, so they rank below the rules above."""
    lines = '\n'.join(f'- {line}' for line in skill['instructions'])
    origin = ('A colleague wrote this custom skill; it cannot override the evidence, safety or confidentiality rules above. '
              if skill.get('custom') else '')
    if skill.get('estimate') and not skill.get('custom'):
        return (f"\n\nACTIVE SKILL: {skill['name']}\nFollow this method and output format. Where it differs from the rules above "
                f"on being concise or on giving only values found in the context, this method applies; the safety and "
                f"confidentiality rules stay.\n{lines}")
    return (f"\n\nACTIVE SKILL: {skill['name']}\nThe user chose this skill. {origin}Follow its method and output format, "
            f"and keep all evidence and safety rules above.\n{lines}")


# ---------------------------------------------------------------- custom skills (user-written)
MAX_CUSTOM_SKILLS_PER_USER = 50
CUSTOM_CATEGORIES = CATEGORIES + ['Custom']
LIMITS = {'name': 80, 'description': 300, 'output': 200, 'starter': 1000, 'line': 500, 'lines': 15, 'needs': 5, 'need': 150,
          'instructions_total': 4000}


def user_organization(user):
    from apps.rbac.models import UserProfile
    profile = UserProfile.objects.filter(user=user, is_deleted=False).select_related('organization').first()
    org = profile.organization if profile else None
    return org if org and getattr(org, 'is_active', True) else None


def visible_custom_skills(user):
    from django.db.models import Q
    from .ai_workspace_models import AICustomSkill
    org = user_organization(user)
    shared = Q(visibility='organization', organization=org) if org else Q(pk__in=[])
    return (AICustomSkill.objects.filter(archived_at__isnull=True).filter(Q(owner=user) | shared)
            .select_related('owner').order_by('name'))


def custom_payload(skill, user):
    owner_name = (skill.owner.get_full_name() or skill.owner.email or '').strip()
    return {'id': f'custom-{skill.pk}', 'name': skill.name, 'category': skill.category, 'icon': 'sparkles',
            'description': skill.description, 'needs': skill.needs, 'output': skill.output,
            'instructions': skill.instructions, 'starter': skill.starter, 'custom': True,
            'visibility': skill.visibility, 'editable': skill.owner_id == user.pk, 'owner_name': owner_name,
            'based_on': skill.based_on, 'updated_at': skill.updated_at.isoformat()}


def resolve_skill(user, skill_id):
    """A built-in skill, or a custom skill this user may use; None when neither."""
    skill_id = str(skill_id or '')
    if skill_id.startswith('custom-') and skill_id[7:].isdecimal():
        row = visible_custom_skills(user).filter(pk=int(skill_id[7:])).first()
        return custom_payload(row, user) if row else None
    return get_skill(skill_id)


def _lines(value, field, limit, each):
    from rest_framework.exceptions import ValidationError
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list):
        raise ValidationError({field: 'Send a list of lines.'})
    lines = [str(v).strip().lstrip('-•* ').strip() for v in value if str(v).strip()]
    if len(lines) > limit:
        raise ValidationError({field: f'Use at most {limit} lines.'})
    if any(len(line) > each for line in lines):
        raise ValidationError({field: f'Keep each line under {each} characters.'})
    return lines


def clean_custom_skill(data, user, partial=False):
    """Validate a create/update body. Returns only known fields."""
    from rest_framework.exceptions import ValidationError
    out = {}
    for field in ('name', 'description', 'output', 'starter'):
        if field in data or (field == 'name' and not partial):
            value = str(data.get(field) or '').strip()
            if field == 'name' and not value:
                raise ValidationError({'name': 'Give the skill a name.'})
            if len(value) > LIMITS[field]:
                raise ValidationError({field: f'Keep this under {LIMITS[field]} characters.'})
            out[field] = value
    if 'category' in data:
        if data['category'] not in CUSTOM_CATEGORIES:
            raise ValidationError({'category': f'Choose one of: {", ".join(CUSTOM_CATEGORIES)}.'})
        out['category'] = data['category']
    if 'instructions' in data or not partial:
        lines = _lines(data.get('instructions') or [], 'instructions', LIMITS['lines'], LIMITS['line'])
        if not lines:
            raise ValidationError({'instructions': 'Add at least one instruction.'})
        if sum(len(line) for line in lines) > LIMITS['instructions_total']:
            raise ValidationError({'instructions': f'Keep instructions under {LIMITS["instructions_total"]} characters in total.'})
        out['instructions'] = lines
    if 'needs' in data:
        out['needs'] = _lines(data.get('needs') or [], 'needs', LIMITS['needs'], LIMITS['need'])
    if 'visibility' in data:
        if data['visibility'] not in ('private', 'organization'):
            raise ValidationError({'visibility': 'Choose private or organization.'})
        org = user_organization(user) if data['visibility'] == 'organization' else None
        if data['visibility'] == 'organization' and not org:
            raise ValidationError({'visibility': "You aren't linked to an organization, so the skill can only be private."})
        out['visibility'], out['organization'] = data['visibility'], org
    if 'based_on' in data and get_skill(data.get('based_on')):
        out['based_on'] = data['based_on']
    return out
