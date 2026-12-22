"""Tender analysis for tailored technical proposals (DEC-TP-004, Step 1).

Reads only the selected tender documents (and the tender correspondence that carries them) and
returns, for the review screen:

* ``fields``   - the facts a proposal must answer (client, title, reference, scope, quantities,
                 sites, duration, deliverables, standards, software, manpower, HSE, quality,
                 reporting, review cycle, submission order, forms, mandatory items, evaluation
                 criteria, disqualification rules, validity, closing date), every value with its
                 file, page and authority;
* ``matrix``   - the requirement matrix: requirement, source page, mandatory or not, the proposal
                 section that answers it, the evidence it needs and its status;
* ``issues``   - conflicts, risks and unclear points for the bid team;
* ``source_guard`` - selected files that look like a proposal rather than a tender document.

Pure and deterministic: no Django, no AI service, no earlier proposal. The latest Tender
Bulletin prevails (``precedence.source_rank``). Nothing is invented: a field with no source stays
empty and becomes an unclear point.
"""
from __future__ import annotations

import re
from collections import defaultdict

from .precedence import TIER_LABELS, sort_key, source_rank

SCHEMA = 'tender_analysis_v1'
MAX_VALUES = 12          # values kept per field (the review screen lists the rest as a count)
MAX_SENTENCE = 600
MAX_ISSUES_PER_KIND = 40

FIELD_LABELS = {
    'client': 'Client', 'title': 'Full title', 'reference': 'Tender reference', 'scope': 'Scope of work',
    'quantities': 'Quantities', 'sites': 'Sites and locations', 'duration': 'Duration',
    'deliverables': 'Deliverables', 'standards': 'Standards and specifications', 'software': 'Software',
    'manpower': 'Manpower and personnel', 'hse': 'HSE', 'quality': 'Quality', 'reporting': 'Reporting',
    'review_cycle': 'Client review cycle', 'submission_order': 'Submission order', 'forms': 'Forms to complete',
    'mandatory_items': 'Mandatory items', 'evaluation_criteria': 'Evaluation criteria',
    'disqualification': 'Disqualification rules', 'validity': 'Bid validity', 'closing_date': 'Closing date',
}
# Fields that hold one governing value: different values at the top authority are a conflict.
SINGLE_VALUED = ('title', 'reference', 'duration', 'review_cycle', 'validity', 'closing_date')
# Fields a proposal cannot be planned without: no value is an unclear point.
REQUIRED_FIELDS = ('client', 'title', 'reference', 'scope', 'duration', 'deliverables', 'submission_order',
                   'evaluation_criteria', 'closing_date')

_MONTH = r'(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*'
DATE = re.compile(rf'\b(\d{{1,2}}(?:st|nd|rd|th)?[\s\-/.]+(?:{_MONTH}|\d{{1,2}})[\s\-/.,]+\d{{2,4}}|'
                  rf'(?:{_MONTH})\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}|\d{{4}}-\d{{2}}-\d{{2}})\b', re.I)
PERIOD = (r'\(?(\d{1,4}(?:\.\d)?)\)?\s*(?:\(\s*[a-z\s\-]{2,30}\)\s*)?(?:[A-Za-z]{2,12}\s+(?=(?:calendar|working|business)\s))?'
          r'(calendar\s+|working\s+|business\s+)?(days?|weeks?|months?|years?)')
PERIOD_FIELDS = ('duration', 'review_cycle', 'validity')
MONTHS = {name: number for number, name in enumerate(
    ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'), 1)}
NUMBER_WORDS = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9,
                'ten': 10, 'eleven': 11, 'twelve': 12, 'fifteen': 15, 'twenty': 20, 'thirty': 30}

REFERENCE = re.compile(
    r'\b(?:RFT|RFQ|RFP|ITT|Tender|Enquiry|Inquiry|Bid|Quotation|Call[- ]off)\s*(?:No\.?|Number|Ref(?:erence)?\.?|#)\s*'
    r'[:.#]?\s*\[?\s*([A-Z0-9][A-Z0-9/\-_.]*\d[A-Z0-9/\-_.]*)', re.I)
TITLE = re.compile(r'^\s*(?:RFT|RFQ|RFP|Tender|Contract|Project|Bid|Work|Package)?\s*(?:Title|Subject|Name of (?:the )?'
                   r'(?:Work|Project|Contract|Services))\s*[:\-–]\s*\[?\s*(.{8,220}?)\s*\]?\s*$', re.I | re.M)
SUBJECT_LINE = re.compile(r'^\s*(?:Subject|Re)\s*:\s*(.{8,220})$', re.I | re.M)
VALIDITY = re.compile(rf'\b(?:bid|tender|offer|proposal|quotation)s?\b[^.]{{0,60}}\bvalid(?:ity)?\b[^.]{{0,60}}?\b{PERIOD}|'
                      rf'\bvalid(?:ity)?\b[^.]{{0,40}}?\b{PERIOD}[^.]{{0,40}}\b(?:bid|tender|offer|closing|submission)', re.I)
CLOSING = re.compile(r'\b(?:closing|submission|due|deadline|bid\s+due|tender\s+due|must\s+be\s+(?:submitted|received)|'
                     r'no\s+later\s+than|on\s+or\s+before)\b', re.I)
DURATION = re.compile(rf'\b(?:duration|completion|contract\s+(?:period|term)|period\s+of\s+(?:performance|the\s+contract)|'
                      rf'term\s+of\s+(?:the\s+)?(?:contract|agreement)|call[- ]off\s+period|validity\s+of\s+the\s+contract|'
                      rf'complete(?:d)?\s+within|execution\s+period|schedule\s+shall\s+not\s+exceed)\b[^.;]{{0,90}}?{PERIOD}|'
                      rf'(?<![\w(]){PERIOD}\s+(?:[A-Za-z\-]+\s+){{0,2}}(?:contract|agreement|call[- ]off)\b', re.I)
PER_UNIT = re.compile(r'\s*(?:per|for\s+each|for\s+every|each)\b', re.I)
# A tender's bid validity, not a bond's or guarantee's.
NOT_BID_VALIDITY = re.compile(r'\b(?:guarantee|bond|security|password|link|certificate|card|licen[cs]e|registration)\b', re.I)
REVIEW = re.compile(rf'(?:\b(?:review|comment|approv\w*|return)\w*\b[^.;]{{0,80}}?\b{PERIOD}|'
                    rf'\b{PERIOD}[^.;]{{0,60}}?\b(?:review|comment|approv\w*|return)\w*\b)', re.I)
QUANTITY = re.compile(
    r'\b(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(?:nos?\.?|numbers?\s+of|no\.?\s+of|x)?\s*'
    r'(drawings?|sheets?|documents?|P&IDs?|PFDs?|isometrics?|layouts?|tags?|loops?|lines?|equipment|instruments?|'
    r'valves?|man[- ]?hours?|manhours?|man[- ]?days?|engineers?|draftsm[ae]n|draughtsm[ae]n|designers?|'
    r'personnel|persons?|staff|units?|plants?|trains?|tanks?|vessels?|km|kilometers?|kilometres?|meters?|metres?|'
    r'm2|m²|hectares?|items?|packages?|projects?|sites?|locations?|buildings?|substations?|wells?|pipelines?)\b', re.I)
SITE = re.compile(r'\b(?:site|plant|complex|facilit(?:y|ies)|refinery|terminal|field|yard|platform|location|premises|'
                  r'office|area|unit)\b', re.I)
SITE_NAME = re.compile(r'\b((?:[A-Z][A-Za-z0-9&\'\-]+\s){0,4}(?:Plant|Complex|Facility|Refinery|Terminal|Field|Site|'
                       r'Industrial\s+(?:City|Area|Park)|Platform|Yard|Port|Office))\b')
STANDARD = re.compile(r'\b(?:API|ASME|ANSI|IEC|ISO|BS|EN|NFPA|IEEE|ASTM|NACE|ISA|DIN|AWS|ISO/IEC|OSHA|IP|DEP|UL|'
                      r'NEMA|AGA|MSS|TEMA|IOGP|OGP|ASCE|ACI|AISC)[\s\-]?(?:[A-Z]{1,3}[\s\-]?)?\d[\w\-./:]*\b')
STANDARD_SENTENCE = re.compile(r'\b(?:in accordance with|as per|comply with|compliance with|conform(?:ing)? to)\b[^.;]{0,80}'
                               r'\b(?:standards?|specifications?|codes?|procedures?|guidelines?|practices?)\b', re.I)
# Engineering and project software by product name (a generic dictionary, not tender text).
SOFTWARE = re.compile(
    r'\b(AutoCAD(?:\s+Plant\s+3D)?|MicroStation|SmartPlant(?:\s+\w+)?|SPPID|SP3D|Smart\s?3D|S3D|PDMS|E3D|AVEVA(?:\s+\w+)?|'
    r'Navisworks|Revit|Tekla|CAESAR\s?II|HYSYS|Aspen(?:\s+\w+)?|PIPESIM|OLGA|ETAP|SKM|DIALux|INtools|SPI|SPEL|'
    r'Primavera(?:\s+P6)?|P6|MS\s+Project|Microsoft\s+Project|Documentum|Aconex|SharePoint|ArcGIS|STAAD(?:\.Pro)?|SACS|'
    r'PDS|CADWorx|Bentley(?:\s+\w+)?|ProjectWise|Plant\s?3D|SolidWorks|Inventor|BricsCAD|Excel|DWG|DGN|PDF)\b')
SOFTWARE_CONTEXT = re.compile(r'\b(?:software|format|CAD|native|version|electronic|soft\s+copy|editable|simulat\w*|'
                              r'model(?:led|ling|s)?|using|carried\s+out\s+in|prepared\s+in|developed\s+in|produced\s+in)\b',
                              re.I)
TOPICS = {
    'scope': re.compile(r'\b(?:scope\s+of\s+(?:work|services|supply)|the\s+(?:work|services)\s+(?:shall|will|include|comprise)|'
                        r'(?:contractor|consultant|bidder|tenderer|vendor|supplier)\s+(?:shall|will|is\s+required\s+to)\s+'
                        r'(?:prepare|carry|perform|provide|develop|update|produce|undertake|execute|deliver|verify|survey)|'
                        r'objective\s+of\s+(?:the\s+)?(?:work|project|services))\b', re.I),
    'deliverables': re.compile(r'\b(?:deliverables?|to\s+be\s+(?:submitted|delivered|issued)|shall\s+(?:submit|deliver|issue)|'
                               r'as[- ]built|final\s+(?:drawings?|documents?|reports?)|native\s+files?|hard\s+cop(?:y|ies)|'
                               r'soft\s+cop(?:y|ies))\b', re.I),
    'manpower': re.compile(r'\b(?:manpower|man[- ]?hours?|personnel|key\s+staff|resources?|curriculum\s+vitae|\bCVs?\b|'
                           r'years\s+of\s+experience|qualifications?\s+of|draftsm[ae]n|draughtsm[ae]n|engineers?\s+shall|'
                           r'site\s+supervisor|project\s+manager|deployment|mobili[sz]ation)\b', re.I),
    'hse': re.compile(r'\b(?:HSE|HSSE|safety|health|environment(?:al)?|permit\s+to\s+work|PPE|induction|H2S|hazard|'
                      r'risk\s+assessment|incident|emergency|confined\s+space|work\s+at\s+height)\b', re.I),
    'quality': re.compile(r'\b(?:quality|QA/QC|QA|QC|ISO\s?9001|inspection|audit|non[- ]?conformance|checking|'
                          r'verification|validation|accuracy)\b', re.I),
    'reporting': re.compile(r'\b(?:report(?:s|ing)?|progress\s+meeting|kick[- ]off|weekly|monthly|daily|status\s+update|'
                            r'minutes\s+of\s+meeting|look[- ]ahead|S[- ]curve)\b', re.I),
    'evaluation_criteria': re.compile(r'\b(?:evaluat\w+|criteria|weight(?:ing|age)?|scor(?:e|ing)|\d+\s*(?:points|marks)|'
                                      r'points?\s+(?:system|scale)|technically\s+'
                                      r'(?:acceptable|compliant|qualified)|pass\s*/\s*fail|minimum\s+(?:score|mark)|'
                                      r'lowest\s+(?:price|evaluated|bid))\b', re.I),
    'disqualification': re.compile(r'\b(?:disqualif\w+|rejected|reject(?:ion)?|non[- ]?responsive|not\s+be\s+(?:considered|'
                                   r'evaluated|accepted)|shall\s+be\s+excluded|deemed\s+(?:non|un)\w*|grounds\s+for)\b', re.I),
    'forms': re.compile(r'\b(?:form|schedule|annex(?:ure)?|appendix|attachment|declaration|questionnaire|undertaking|'
                        r'certificate|letter\s+of)\b[^.;]{0,60}\b(?:complet\w+|fill\w*|sign\w*|stamp\w*|submit\w*|enclos\w*|'
                        r'return\w*)\b|\b(?:complet\w+|fill\w*|sign\w*)\b[^.;]{0,40}\b(?:form|schedule|declaration|'
                        r'questionnaire)\b', re.I),
}
OBLIGATION = re.compile(r'\b(?:shall|must|is\s+required\s+to|are\s+required\s+to|mandatory|required)\b', re.I)
# Risk signals: each label names what the bid team must look at; the matched sentence is the evidence.
RISKS = (
    ('Liquidated damages or penalties', r'\bliquidated\s+damages\b|\bpenalt(?:y|ies)\b'),
    ('Liability or indemnity', r'\bunlimited\s+liability\b|\bindemnif\w+\b|\bconsequential\s+(?:loss|damage)'),
    ('Bonds or guarantees', r'\b(?:bid|tender|performance|advance\s+payment)\s+(?:bond|guarantee|security)\b'),
    ('Fixed or lump-sum price exposure', r'\blump[- ]sum\b|\bfixed\s+price\b|\bno\s+(?:price\s+)?(?:escalation|variation)\b'),
    ('Work at the bidder\'s own cost', r"\bat\s+(?:the\s+)?(?:contractor|consultant|bidder|tenderer|vendor|supplier)['’]?s?\s+own\s+(?:cost|expense|risk)\b"),
    ('Site access, shutdown or permit constraints', r'\bshut[- ]?down\b|\bturnaround\b|\bpermit\s+to\s+work\b|\bgate\s+pass\b|\bsecurity\s+clearance\b'),
    ('Mandatory site visit or pre-bid meeting', r'\b(?:mandatory|compulsory)\s+(?:site\s+visit|pre[- ]bid|meeting)\b|\bsite\s+visit\b[^.]{0,40}\bmandatory\b'),
    ('Interviews of proposed staff', r'\binterview\w*\b'),
    ('Local content requirement', r'\b(?:ICV|in[- ]country\s+value|local\s+content|Tawteen|Qatari[sz]ation|Emirati[sz]ation)\b'),
    ('Insurance requirement', r'\binsurance\b'),
    ('Confidentiality or data handling', r'\bconfidential\w*\b|\bnon[- ]disclosure\b|\bdata\s+protection\b|\bDPA\b'),
    ('Retention or payment terms', r'\bretention\b|\bpayment\s+(?:terms|within)\b'),
)
# Always unclear; the weaker wording only when it qualifies an obligation.
UNCLEAR = re.compile(r'\b(?:TBD|TBC|TBA|to\s+be\s+(?:confirmed|determined|advised|decided|finali[sz]ed|agreed)|'
                     r'not\s+(?:yet\s+)?(?:known|defined|finali[sz]ed)|tentative|subject\s+to\s+(?:change|confirmation))\b', re.I)
UNCLEAR_WEAK = re.compile(r'\b(?:not\s+(?:yet\s+)?available|later\s+stage|if\s+required|as\s+required|approximately|'
                          r'approx\.|about\s+\d|estimated)\b', re.I)
# A selected file that reads like a bidder's proposal rather than the client's tender (decision 16).
PROPOSAL_NAME = re.compile(r'\b(?:technical|commercial|price|priced)\s+(?:proposal|offer|bid)\b|\bproposal\s+(?:rev|draft)\b|'
                           r'(?:^|[\s_/\\\-])Q-?1\d{5}(?=$|[\s_.\-])', re.I)
PROPOSAL_TEXT = (
    ('Says the document is a technical or commercial proposal', r'\b(?:technical|commercial)\s+proposal\b'),
    ('Written as a bidder submitting an offer',
     r'\b(?:we|rejlers)\s+(?:are\s+pleased\s+to|hereby)\s+submit\b|\bour\s+(?:technical\s+)?(?:proposal|offer|bid)\b|'
     r'\bthank\s+you\s+for\s+(?:the|your)\s+(?:opportunity|interest|invitation)\b'),
    ('Carries a bidder proposal number', r'\bproposal\s+(?:no\.?|number|ref)\b|(?<![\w-])Q-1\d{5}(?![\w-])'),
)
SECTION_HINTS = (   # requirement wording -> the kind of proposal section that answers it (scored; order breaks ties)
    ('submission', r'envelope|\bariba\b|\bportal\b|sealed|technical\s+submission|'
                   r'\b(?:tender|bid|offer|proposal|quotation)s?\b[^.]{0,60}?\b(?:submi\w+|valid\w*|clos\w+|sign\w*|stamp\w*|copies)|'
                   r'\b(?:submi\w+|sign\w*|stamp\w*)\b[^.]{0,60}?\b(?:tender|bid|offer|proposal|quotation)s?\b'),
    ('hse', r'\bHSE\b|\bHSSE\b|safety|health|environment|permit|\bPPE\b|\bH2S\b|incident|emergency'),
    ('quality', r'quality|QA/QC|ISO\s?9001|inspection|audit|non[- ]?conformance|checking|\bverify\b|accura\w+'),
    ('personnel', r'curriculum|\bCVs?\b|key\s+(?:personnel|staff)|qualification|years\s+of\s+experience|interview|candidate|'
                  r'\bpersonnel\b|replacement|misconduct'),
    ('resources', r'organi[sz]ation\s+chart|manpower|man[- ]?hours|resources|subcontract|deploy|mobili[sz]|kick[- ]?off|'
                  r'officially\s+start|start\s+(?:the\s+)?activities'),
    ('schedule', r'schedule|programme|milestone|duration|deadline|completion\s+(?:date|time|period)|'
                 r'\d+\)?\s*(?:calendar\s+|working\s+)?(?:days|weeks|months)'),
    ('reporting', r'report|meeting|progress|minutes|documentation|close[- ]?out'),
    ('experience', r'experience|reference\s+list|similar\s+(?:projects?|works?)|track\s+record'),
    ('software', r'\bsoftware\b|\bAutoCAD\b|\bAVEVA\b|\bCADWorx\b|\bMicroStation\b|\bSmartPlant\b|licen[cs]ed\s+version|'
                 r'plotters?\b|printers?\b'),
    ('commercial', r'price|pricing|rates?\b|payment|invoice|commercial|bond|guarantee|insurance|\bcosts?\b|expenses?|'
                   r'borne\s+by|compensat\w+|interest'),
    ('method', r'.'),
)
# Text of a client form the bidder signs ("we will…", "the undersigned…"): never answered as proposal text.
FORM_TEXT = re.compile(r'\bwe\s+(?:will|shall|hereby|confirm|undertake|agree|are|have|accept|declare)\b|\bthe\s+undersigned\b|'
                       r'\bour\s+(?:tender|bid|offer)\b', re.I)
HEAD_CHARS = 90   # words in the opening clause carry the subject of a requirement: they count twice
# Submission-item titles that answer a kind when no item shares the requirement's key words
# (patterns in priority order: the most specific first).
TITLE_HINTS = {'method': (r'execution\s+plan', r'methodology|approach', r'scope\s+of\s+work'),
               'reporting': (r'progress\s+report|\breporting\b', r'execution\s+plan'),
               'form': (r'\bform\b|declaration|acknowledg',),
               'personnel': (r'resume|\bCVs?\b|curriculum|personnel', r'manpower'),
               'resources': (r'mobili[sz]', r'capacity|resources|histogram|organi[sz]ation'),
               'quality': (r'quality',), 'hse': (r'\bHSE\s+plan', r'\bHSE\b|safety'),
               'schedule': (r'schedule|programme',), 'experience': (r'experience|reference',),
               'software': (r'software', r'tools')}
EVIDENCE = (   # requirement wording -> evidence the proposal must enclose
    ('Signed client form', r'\b(?:form|declaration|undertaking|questionnaire|schedule)\b[^.]{0,60}\b(?:sign|stamp|complet)|'
                           r'\b(?:sign|stamp|complet)\w*\b[^.]{0,60}\b(?:form|declaration|undertaking|questionnaire)\b'),
    ('Certificate', r'\bcertificat\w*\b|\bISO\s?\d{3,5}\b|\blicen[cs]e\b|\bregistration\b|\baccreditat\w*'),
    ('CVs of proposed staff', r'\bcurriculum\s+vitae\b|\bCVs?\b|\bresumes?\b'),
    ('Project references', r'\breference\s+list\b|\bsimilar\s+(?:projects?|works?)\b|\bexperience\s+(?:list|record)\b|\bclient\s+references?\b'),
    ('Procedure or plan', r'\bprocedure\b|\bplan\b|\bpolicy\b|\bmanual\b|\bmethod\s+statement\b'),
    ('Organisation chart', r'\borgani[sz]ation(?:al)?\s+chart\b|\borganogram\b'),
    ('Schedule', r'\b(?:bar|gantt)\s+chart\b|\bschedule\b|\bprogramme\b'),
)
# The parts of a tender package, recognised from each page's running header (its first characters).
# The earliest phrase on the page wins; a page with none continues the part before it.
PART_RULES = (
    ('instructions', 'Instructions to tenderers',
     r'instructions?\s+to\s+(?:tenderers?|bidders?)|notes\s+to\s+(?:tenderers?|bidders?)|invitation\s+to\s+(?:tender|bid)|'
     r'tenderer\s+data\s+requirements?|bid(?:ding)?\s+instructions|tender\s+instructions'),
    ('commercial', 'Prices and commercial forms',
     r'schedule\s+of\s+(?:prices|rates)|price\s+schedule|bill\s+of\s+quantities|pricing\s+(?:schedule|form)'),
    ('contract', 'Contract conditions',
     r'conditions\s+of\s+(?:the\s+)?contract|general\s+conditions|special\s+conditions|form\s+of\s+agreement|'
     r'contract\s+(?:agreement|release\s+order)|data\s+processing\s+(?:appendix|agreement)|non[- ]disclosure\s+agreement|'
     r'form\s+of\s+discharge|proposed\s+contract|framework\s+agreement\s+for\b|general\s+terms\s+and\s+conditions|'
     r'(?:consultancy|professional|services?)\s+agreement\b'),
    ('form', 'Tender forms',
     r'form\s+of\s+(?:tender|acknowledge?ment|bid|offer)|secrecy\s+declaration|acknowledge?ment\s+of\s+awareness|'
     r'questionnaire|declaration\s+form|form\s+of\s+undertaking'),
    ('scope', 'Scope of work',
     r'scope\s+of\s+(?:work|services|supply)|terms\s+of\s+reference|statement\s+of\s+(?:work|requirements?)|'
     r'job\s+description|contractor\s+resources|technical\s+specification|provided\s+by\s+(?:the\s+)?[a-z]{3,}|'
     r'appendix\s*[-–]?\s*\w{1,3}\s+drawings\b'),
    ('client_standard', 'Client procedures and standards',
     r'\bprocedure\b|rules?\s*(?:&|and)\s*regulations|\binstructions?\s+for\b|\bchecklist\b|code\s+structure|line\s+types|'
     r'drawing\s+formats|folder\s+structure|\bstandards?\b|\bspecifications?\b'),
)
PART_HEAD_CHARS = 220
# A part's name used as a defined term ("SCOPE OF SERVICES" has the meaning …) is not its heading.
DEFINED_TERM = re.compile(r'\s*[”"’]?\s*(?:means|has\s+the\s+meaning|shall\s+mean|is\s+defined)\b', re.I)
# Parts whose requirements the technical proposal answers; the others are accepted (contract,
# client procedures) or priced (commercial), and are never written as proposal text.
ANSWER_ROLES = {'instructions', 'form', 'scope', 'bulletin', 'general'}
ROLE_SECTIONS = {'contract': 'Contract conditions: accept, or list deviations',
                 'client_standard': 'Client procedures and standards: confirm compliance',
                 'commercial': 'Commercial proposal (outside the technical proposal)'}
ROLE_STATUS = {'contract': 'accept_or_deviate', 'client_standard': 'confirm_compliance', 'commercial': 'outside_technical'}
# A controlled client document header: "OT-SO-09 Rev. 07 Contractors Safety Rules & Regulations Page 1 of 53".
CONTROLLED_DOC = re.compile(r'\b([A-Z]{2,}(?:-[A-Z0-9]{1,6}){1,4})\s+Rev\.?\s*\d{1,2}\s+(.{5,90}?)\s+Page\s+\d', re.I)
LIST_MARK = re.compile(r'^\s*(?:\(?[a-z]\)|\(?(?:i|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii)\)|\(?\d{1,2}[.)](?!\d)|[•▪●◦\-–*])\s*\S', re.I)
CONNECTOR_END = re.compile(r'(?:[,&/\-–(]|\b(?:of|and|or|the|a|an|for|to|in|on|with|by|at|from|as|per|than|not|be|shall|'
                           r'must|will|is|are|which|that|its|their|any|all|each|under|into|including))$', re.I)
SUBMISSION_LEAD = re.compile(
    r'technical\s+(?:offer|proposal|bid|envelope|submission)s?\b[^.]{0,80}\b(?:contain|include|comprise|consist|following)|'
    r'(?:following|below)\b[^.]{0,80}\b(?:documents?|information|items?|requirements?)\b[^.]{0,100}'
    r'\b(?:submit\w*|technical\s+(?:offer|proposal|bid))|'
    r'\bsubmit\w*\b[^.]{0,40}\btechnical\b[^.]{0,60}\b(?:proposals?|offers?|bids?)\b', re.I)
MAX_LIST_ITEMS = 40
# What kind of tender it is, from the tender's own wording (generic terms; no client or tender
# names). Counted on the parts a proposal answers; a title mention weighs more than a body one.
WORK_TYPES = (
    ('feed', 'FEED', r'\bFEED\b|front[- ]end\s+engineering(?:\s+design)?'),
    ('epc', 'EPC', r'\bEPCI?\b|engineering,?\s+procurement,?\s+(?:and\s+)?construction'),
    ('detailed_design', 'Detailed design', r'\bdetail(?:ed)?\s+(?:engineering|design)\b'),
    ('drafting', 'Drafting / as-built', r'\bdraft(?:ing|sm[ae]n)\b|\bas[- ]built\b|\bred[- ]?line\b|\bCAD\s+(?:conversion|files?|drawings?)\b'),
    ('inspection', 'Inspection', r'\b(?:third[- ]party\s+)?inspection\s+services\b|\bNDT\b|\bintegrity\s+(?:assessment|inspection)\b'),
    ('manpower', 'Manpower supply', r'\bmanpower\s+(?:supply|services|provision)\b|\bsecondment\b|\bman[- ]?months?\b|\bresident\s+engineers?\b'),
    ('pmc', 'PMC', r'\bPMC\b|project\s+management\s+consultan\w+'),
    ('study', 'Study', r'\b(?:feasibility|conceptual|pre[- ]FEED)\s+stud(?:y|ies)\b|\bstud(?:y|ies)\s+(?:report|scope)\b|'
                       r'\b(?:adequacy|capacity|optimi[sz]ation|technical)\s+(?:check|study|studies|assessment)s?\b'),
    ('hse_assurance', 'HSE assurance', r'\bHSE\s+(?:assurance|integrity|audits?|verification)\b|'
                                       r'\bsafe\s+operations?\s+assurance\b|\bsafety\s+(?:assurance|audits?)\b'),
    ('hse_studies', 'HSE studies / impact assessment',
     r'\bHSEIA\b|\bHSE\s+(?:impact\s+assessments?|stud(?:y|ies))\b|'
     r'\b(?:environmental(?:\s+(?:and|&)\s+social)?|social|health)\s+impact\s+assessments?\b|\bE?SIA\b|\bEIA\b|'
     r'\b(?:QRA|HAZID|HAZOP|ENVID|OHID|LOPA|FERA|EERA|ESSA|PHSER|PSSR)\b|\bquantitative\s+risk\s+assessments?\b|'
     r'\b(?:safety|process[- ]safety|risk|fire\s+and\s+explosion)\s+stud(?:y|ies)\b'),
)
# A project phase named in passing ("projects in FEED (DEFINE), EPC (EXECUTE) phases", "prior to
# the Execute phase") is not the work the tender asks for: such a mention does not vote for it.
PHASE_TYPES = ('feed', 'epc', 'detailed_design')
PHASE_MENTION = re.compile(
    r'(?:\bFEED\b|\bEPCI?\b|front[- ]end\s+engineering(?:\s+design)?|detail(?:ed)?\s+(?:engineering|design))\s*'
    r'(?:\([A-Za-z ]{3,20}\)\s*)?(?:phases?|stages?)\b|'
    r'\b(?:phases?|stages?)\s+(?:such\s+as|like|including|of)\b|'
    r'\((?:DEFINE|EXECUTE|SELECT|ASSESS|OPERATE)\)|\bprior\s+to\s+(?:the\s+)?(?:FEED|EPC|execute)\b', re.I)
# An abbreviations or definitions list names terms ("FEED  Front End Engineering & Design"); it
# says nothing about the work.
GLOSSARY_HEAD = re.compile(r'^(?:acronyms?|abbreviations?|definitions?(?:\s+and\s+abbreviations?)?|'
                           r'list\s+of\s+(?:abbreviations|acronyms)|acronym\s+definition)\b', re.I)
CONTRACT_TYPES = (
    ('call_off', 'Call-off / framework', r'\bcall[- ]off\b|\bcontract\s+release\s+orders?\b|\bframework\s+(?:agreement|contract)\b|\bterm\s+contract\b'),
    ('lump_sum', 'Lump sum', r'\blump[- ]sum\b|\bfixed\s+price\b'),
    ('reimbursable', 'Reimbursable / unit rates', r'\breimbursable\b|\bschedule\s+of\s+rates\b|\bunit\s+rates?\b|\bman[- ]?hour\s+rates?\b'),
)
TENDER_TYPES = (('RFQ', r'\bRFQ\b|request\s+for\s+quotation'), ('RFP', r'\bRFP\b|request\s+for\s+proposal'),
                ('RFT', r'\bRFT\b|request\s+for\s+tender'), ('ITT', r'\bITT\b|invitation\s+to\s+tender'),
                ('EOI', r'\bEOI\b|expression\s+of\s+interest'))
COUNTRIES = ('United Arab Emirates', 'UAE', 'Qatar', 'Saudi Arabia', 'KSA', 'Oman', 'Kuwait', 'Bahrain', 'Iraq', 'Egypt',
             'India', 'Sweden', 'Finland', 'Norway', 'Malaysia', 'Singapore', 'United Kingdom', 'Jordan')
COUNTRY_ALIASES = {'UAE': 'United Arab Emirates', 'KSA': 'Saudi Arabia'}


def _clean(text):
    return ' '.join(str(text or '').split())


def page_of(location):
    match = re.search(r'\bpage\s+(\d+)', str(location or ''), re.I)
    return int(match.group(1)) if match else None


def _path(source):
    return source.get('source_path') or source.get('source_name') or ''


def _source_text(source):
    return '\n'.join(str(chunk.get('text') or '') for chunk in source.get('chunks') or [] if isinstance(chunk, dict))


def is_tender_source(source):
    return str(source.get('folder') or '').casefold() in {'tender', 'tender documents', 'correspondence'}


def _lines(text):
    """The text's lines with PDF line wraps rejoined: a line continues the one before it when that
    one has no closing punctuation and the new line starts in lower case, the old one ends on a
    connecting word, or the old one is a full-width line. A blank line or a list mark starts anew."""
    out = []
    for raw in str(text or '').split('\n'):
        line = _clean(raw)
        if not line:
            if out and out[-1]:
                out.append('')
            continue
        prev = out[-1] if out else ''
        if prev and not re.search(r'[.:;!?]$', prev) and not LIST_MARK.match(line) and (
                line[0].islower() or CONNECTOR_END.search(prev) or (len(prev) >= 70 and not line.isupper())):
            out[-1] = f'{prev} {line}'
        else:
            out.append(line)
    return [line for line in out if line]


def _part(text, path=''):
    """(role, title) of a page from its running header, or None."""
    head = f"{path} {_clean(text)[:PART_HEAD_CHARS]}" if path else _clean(text)[:PART_HEAD_CHARS]
    best = None
    for role, label, pattern in PART_RULES:
        match = next((found for found in re.finditer(pattern, head, re.I) if not DEFINED_TERM.match(head, found.end())
                      and not re.search(r'[“"‘]\s*$', head[:found.start()])), None)
        if match and (best is None or match.start() < best[0]):
            best = (match.start(), role, label, match.group(0))
    controlled = CONTROLLED_DOC.search(_clean(text)[:PART_HEAD_CHARS])
    if best is None and controlled:      # a controlled client document with no telling title word
        best = (controlled.start(), 'client_standard', 'Client procedures and standards', '')
    if best is None:
        return None
    _, role, label, phrase = best
    title = _clean(phrase).title() if role != 'client_standard' else label
    if controlled and role in {'client_standard', 'contract', 'scope'}:
        title = f'{controlled.group(1)} {_clean(controlled.group(2))}'
    return role, title


def document_parts(sources):
    """{'pages': {path: {page: part}}, 'default': {path: part}, 'ranges': [...]} for the tender
    sources. A bulletin or clarification is one part; correspondence carries the instructions."""
    pages, default, ranges = {}, {}, []
    for source in sources:
        if not is_tender_source(source):
            continue
        path = _path(source)
        rank = source_rank(path, _source_text(source)[:12000])
        if rank['tier'] in (3, 4):
            base = {'role': 'bulletin', 'title': rank['label']}
        elif str(source.get('folder') or '').casefold() == 'correspondence':
            base = {'role': 'instructions', 'title': 'Tender correspondence'}
        else:
            found = _part('', path.rsplit('/', 1)[-1])
            base = {'role': found[0], 'title': found[1]} if found else {'role': 'general', 'title': 'Tender document'}
        default[path] = base
        current, by_page = dict(base), {}
        for chunk in source.get('chunks') or []:
            if not isinstance(chunk, dict):
                continue
            page = page_of(chunk.get('location'))
            if page is None or page in by_page:
                continue
            if base['role'] != 'bulletin':
                found = _part(chunk.get('text'))
                # A plain mention of "standards" or "procedure" near the top of a scope, contract or
                # instructions page does not start a client document; a controlled document header does.
                weak = (found and found[0] == 'client_standard' and current['role'] not in {'client_standard', 'general'}
                        and not CONTROLLED_DOC.search(_clean(chunk.get('text'))[:PART_HEAD_CHARS]))
                if found and not weak:
                    current = {'role': found[0], 'title': found[1]}
            by_page[page] = dict(current)
        pages[path] = by_page
        run = None
        for page in sorted(by_page):
            part = by_page[page]
            if run and (run['role'], run['title']) == (part['role'], part['title']) and page == run['to'] + 1:
                run['to'] = page
            else:
                run = {'source': path, 'role': part['role'], 'title': part['title'], 'from': page, 'to': page}
                ranges.append(run)
        if not by_page:
            ranges.append({'source': path, 'role': base['role'], 'title': base['title'], 'from': None, 'to': None})
    return {'pages': pages, 'default': default, 'ranges': ranges}


def part_of(parts, path, page):
    parts = parts or {}
    found = ((parts.get('pages') or {}).get(path) or {}).get(page)
    return found or (parts.get('default') or {}).get(path) or {'role': 'general', 'title': 'Tender document'}


def sentences(sources, parts=None):
    """Every sentence (or table line) of the tender sources with its file, page, authority and
    the part of the tender package it sits in."""
    parts = parts if parts is not None else document_parts(sources)
    rows = []
    for source in sources:
        if not is_tender_source(source):
            continue
        path = _path(source)
        rank = source_rank(path, _source_text(source)[:12000])
        for chunk in source.get('chunks') or []:
            if not isinstance(chunk, dict):
                continue
            location = str(chunk.get('location') or '')
            page = page_of(location)
            part = part_of(parts, path, page)
            for line in _lines(chunk.get('text')):
                for piece in re.split(r'(?<=[.!?;])\s+(?=[A-Z(\d•])', line):
                    value = _clean(piece)
                    if len(value) < 4:
                        continue
                    rows.append({'text': value[:MAX_SENTENCE], 'source': path, 'source_key': source.get('source_key'),
                                 'location': location, 'page': page, 'rank': rank, 'authority': rank['label'],
                                 'folder': source.get('folder') or '', 'part': part['role'], 'part_title': part['title']})
    return rows


def _value(value, row, **extra):
    return {'value': _clean(value)[:300], 'source': row['source'], 'source_key': row.get('source_key'),
            'location': row['location'], 'page': row['page'], 'authority': row['authority'],
            'tier': row['rank']['tier'], 'excerpt': row['text'][:MAX_SENTENCE],
            **({'bulletin_number': row['rank'].get('number', 0), 'bulletin_date': row['rank'].get('date', '')}
               if row['rank']['tier'] == 4 else {}), **extra}


_PERIOD = re.compile(PERIOD, re.I)


def _period(match):
    """'90 calendar days' from a matched clause: its last stated period."""
    found = _PERIOD.findall(match.group(0))
    if not found:
        return _clean(match.group(0))
    number, qualifier, unit = found[-1]
    return _clean(f'{number} {qualifier.lower()}{unit.lower()}')


def _date_key(value):
    """'2026-12-17' for '17 December 2026', '17th December 2026', 'December 17, 2026' or '17/12/2026'."""
    text = _clean(value).casefold()
    match = re.match(r'(\d{4})-(\d{2})-(\d{2})$', text)
    if match:
        return '-'.join(match.groups())
    match = re.match(r'(\d{1,2})(?:st|nd|rd|th)?[\s\-/.]+([a-z]+|\d{1,2})[\s\-/.,]+(\d{2,4})$', text)
    if match:
        day, month, year = match.groups()
    else:
        match = re.match(r'([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$', text)
        if not match:
            return None
        month, day, year = match.groups()
    month = int(month) if month.isdigit() else MONTHS.get(month[:3])
    if not month or not 1 <= int(month) <= 12 or not 1 <= int(day) <= 31:
        return None
    year = int(year) + (2000 if int(year) < 100 else 0)
    return f'{year:04d}-{int(month):02d}-{int(day):02d}'


def _norm(key, value):
    """The comparison key of a field value: the same date or period written two ways is one value."""
    if key in PERIOD_FIELDS:
        period = _PERIOD.fullmatch(value)
        if period:
            number, qualifier, unit = period.groups()
            qualifier = (qualifier or '').lower().replace('calendar ', '')
            return f"{number} {qualifier}{unit.lower().rstrip('s')}"
    if key == 'quantities':
        return _clean(value).replace(',', '').casefold()
    if key == 'closing_date':
        found = _date_key(value)
        if found:
            return found
    return re.sub(r'[^a-z0-9]', '', str(value).replace('&', ' and ').casefold())


def _same(key, left, right):
    if left == right:
        return True
    # A title cut short at a line or page end is the same title.
    return key == 'title' and min(len(left), len(right)) >= 24 and (left.startswith(right) or right.startswith(left))


class _Fields(defaultdict):
    """The extracted fields, with each value's comparison key kept so that adding a value does not
    compare it again with every value already found (a large tender has thousands)."""

    def __init__(self):
        super().__init__(list)
        self.norms = defaultdict(dict)


def _add(fields, key, entry):
    bucket = fields[key]
    norm = _norm(key, entry['value'])
    norms = getattr(fields, 'norms', None)
    if norms is not None and key != 'title':   # a title also matches a title cut short: compared one by one
        existing = norms[key].get(norm)
        candidates = [existing] if existing is not None else []
    else:
        candidates = bucket
    for existing in candidates:
        if _same(key, _norm(key, existing['value']), norm):
            existing.setdefault('also_in', [])
            replace = (_authority(entry) > _authority(existing) or
                       (key == 'title' and len(entry['value']) > len(existing['value'])
                        and _authority(entry) == _authority(existing)))
            if len(existing['also_in']) < 5 and (entry['source'], entry['page']) != (existing['source'], existing['page']):
                other = existing if replace else entry
                existing['also_in'].append({k: other[k] for k in ('source', 'page', 'authority')})
            if replace:
                previous = existing['also_in']
                existing.clear()
                existing.update(entry, also_in=previous)
            return
    bucket.append(entry)
    if norms is not None:
        norms[key].setdefault(norm, entry)


def _title_ok(value):
    return len(re.findall(r'[A-Za-z]{2,}', value)) >= 4


# The kind of document a cover names under its title ("SCOPE OF WORK (SOW) - REV 0"): not the title.
DOCUMENT_KIND = re.compile(r'^(?:scope\s+of\s+(?:work|services)|statement\s+of\s+work|terms\s+of\s+reference|SOW|TOR|'
                           r'technical\s+specification|rev(?:ision)?\.?\s*\w{0,3}|for|document\s+(?:no|number))\b', re.I)
COVER_NOISE = re.compile(r'classification|confidential|internal|restricted|\bpage\b|\bdate\b|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}', re.I)
SMALL_TITLE_WORDS = {'a', 'an', 'and', 'as', 'at', 'by', 'for', 'from', 'in', 'of', 'on', 'or', 'the', 'to', 'with'}


def cover_title(source, parts):
    """{'value', 'page'}: the title a scope document prints on its cover page, in capitals and before
    its document kind ("SAFETY STUDIES / CONSULTANCY / AGREEMENT / SCOPE OF WORK"), or None.
    Read only from a document that is mostly scope, so a contract or a form never gives the title."""
    path = _path(source)
    pages = (parts.get('pages') or {}).get(path) or {}
    if not pages or sum(1 for part in pages.values() if part['role'] == 'scope') < 0.6 * len(pages):
        return None
    first = min(pages)
    text = next((chunk.get('text') for chunk in source.get('chunks') or []
                 if isinstance(chunk, dict) and page_of(chunk.get('location')) == first), '') or ''
    lines = []
    for raw in str(text).split('\n'):
        line = _clean(raw)
        letters = re.sub(r'[^A-Za-z]', '', line)
        if not line or COVER_NOISE.search(line) or len(letters) < 3:
            continue
        if DOCUMENT_KIND.match(line) or letters != letters.upper():
            if lines:
                break
            continue
        lines.append(line)
        if len(lines) == 4:
            break
    value = _clean(' '.join(lines))
    return {'value': value, 'page': first} if 12 <= len(value) <= 200 and _title_ok(value) else None


def tender_acronyms(rows):
    """Words the tender writes in capitals inside normal sentences ("carry out QRA and FERA studies"),
    and the short terms of its abbreviations lists: acronyms, kept in capitals when a title is re-cased."""
    found = set()
    glossary = {(row['source'], row['page']) for row in rows if GLOSSARY_HEAD.match(row['text'])}
    for row in rows:
        text = row['text']
        letters = re.sub(r'[^A-Za-z]', '', text)
        if (row['source'], row['page']) in glossary and len(text) < 100:
            first = text.split()[0] if text.split() else ''
            if re.fullmatch(r'[A-Z][A-Z0-9&]{1,5}', first):
                found.add(first)
        elif letters and sum(ch.islower() for ch in letters) / len(letters) > 0.6:
            found.update(word for word in re.findall(r'\b[A-Z][A-Z0-9]{1,5}\b', text) if not word.isdigit())
    return found - {word.upper() for word in SMALL_TITLE_WORDS}


def title_case(text, acronyms=frozenset()):
    """A title printed in capitals, in title case: acronyms (in the tender's abbreviations list, or of
    up to three letters) stay in capitals; small words are lower case after the first word."""
    words = []
    for index, word in enumerate(str(text).split()):
        core = re.sub(r'[^A-Za-z]', '', word)
        if not core or not word.isupper() or core in acronyms or len(core) <= 3 and core.casefold() not in SMALL_TITLE_WORDS:
            words.append(word)
        elif index and core.casefold() in SMALL_TITLE_WORDS:
            words.append(word.lower())
        else:
            words.append(word.capitalize())
    return ' '.join(words)


NON_TECHNICAL = re.compile(
    r'\b(?:submit\s+(?:the\s+)?(?:prices?|rates?|a\s+shortlist|a\s+request|CVs?)|'
    r'(?:HSE|safety)\s+(?:documents?|questionnaires?|rules|certificates?)|medical\s+examinations?|'
    r'(?:technical|commercial)\s+(?:proposal|bid)\s+as\s+per|bid\s+(?:bond|security))\b', re.I)


def extract_fields(sources, *, client_record=None, structure=None, facts=None):
    """{field: [values]} from the tender text. `client_record` is the CRM client (name, address);
    `structure` the governing bid structure (submission order); `facts` the engine's existing
    provenance facts (rft number, title, validity, completion period) - used as candidates too."""
    parts = document_parts(sources)
    rows = sentences(sources, parts)
    fields = _Fields()
    for row in rows:
        text = row['text']
        # Contract conditions, client procedures and price schedules are accepted or priced, not
        # answered: they give references, dates, standards and software, not the tender's scope.
        answerable = row['part'] in ANSWER_ROLES
        for match in REFERENCE.finditer(text):
            _add(fields, 'reference', _value(match.group(1).rstrip('.,;:'), row))
        if answerable:
            for match in TITLE.finditer(text):
                title = match.group(1).strip(' .:')
                if _title_ok(title):
                    _add(fields, 'title', _value(title, row))
        if row['folder'] == 'correspondence':
            for match in SUBJECT_LINE.finditer(text):
                _add(fields, 'title', _value(match.group(1).strip(' .:'), row, basis='email subject'))
        if answerable and not NOT_BID_VALIDITY.search(text):
            for match in VALIDITY.finditer(text):
                _add(fields, 'validity', _value(_period(match), row))
        if answerable and CLOSING.search(text):
            for clause in text.split(';'):
                closing = CLOSING.search(clause)
                if not closing or re.search(r'\b(?:clarifications?|queries|questions?)\b', clause, re.I):
                    continue
                dates = list(DATE.finditer(clause, closing.end()))
                if len(dates) > 1 and re.search(r'\b(?:extended|revised|changed|postponed)\b.*\b(?:to|until)\b', clause, re.I):
                    dates = dates[-1:]
                for match in dates:
                    _add(fields, 'closing_date', _value(match.group(1), row))
        if answerable:
            for match in DURATION.finditer(text):
                # A time per unit ("6 days per rig") is a planning figure, not the contract duration.
                if not PER_UNIT.match(text, match.end()):
                    _add(fields, 'duration', _value(_period(match), row))
        # The client's review of deliverables is set by the scope (or a bulletin), not by the
        # instructions' deadlines for returning forms.
        if row['part'] in {'scope', 'bulletin', 'general'}:
            for match in REVIEW.finditer(text):
                _add(fields, 'review_cycle', _value(_period(match), row))
        if answerable or row['part'] == 'commercial':
            for match in QUANTITY.finditer(text):
                if (match.start() == 0 and not match.group(2).lower().endswith('s')
                        and re.match(r'\s+[A-Z]', text[match.end():]) and not OBLIGATION.search(text)):
                    continue
                number = match.group(1).replace(',', '')
                if number in {'0', '1'} and not re.search(r'\b(?:one|1)\s+(?:no|nos)\b', text, re.I):
                    continue
                _add(fields, 'quantities', _value(f'{match.group(1)} {match.group(2)}', row))
        if answerable and SITE.search(text):
            for match in SITE_NAME.finditer(text):
                name = match.group(1).strip()
                if len(name.split()) >= 2:
                    _add(fields, 'sites', _value(name, row))
        for match in STANDARD.finditer(text):
            _add(fields, 'standards', _value(match.group(0), row))
        if answerable and STANDARD_SENTENCE.search(text) and not STANDARD.search(text):
            _add(fields, 'standards', _value(text, row, basis='statement'))
        found_software = SOFTWARE.findall(text)
        if found_software and (SOFTWARE_CONTEXT.search(text) or len(found_software) > 1):
            for name in found_software:
                _add(fields, 'software', _value(name, row))
        if answerable:
            for key, pattern in TOPICS.items():
                if key in {'scope', 'deliverables'} and (row['part'] == 'form' or NON_TECHNICAL.search(text)
                        or re.search(r'\.{3,}\s*\d+\s*$', text)):
                    continue
                if pattern.search(text) and (key in {'evaluation_criteria', 'disqualification', 'forms'}
                                             or OBLIGATION.search(text) or key == 'scope'):
                    _add(fields, key, _value(text, row))
    # The client's own procedures and standards enclosed in the tender are standards to follow.
    for run in parts['ranges']:
        if run['role'] == 'client_standard' and re.match(r'[A-Z]{2,}(?:-[A-Z0-9]{1,6}){1,4}\s', run['title']):
            row = next((item for item in rows if item['source'] == run['source'] and item['page'] == run['from']), None)
            if row is not None:
                _add(fields, 'standards', _value(run['title'], row, basis='client document enclosed in the tender'))
    # The scope document's own cover title ("SAFETY STUDIES CONSULTANCY AGREEMENT").
    acronyms = tender_acronyms(rows)
    for source in sources:
        cover = cover_title(source, parts)
        if cover:
            row = next((item for item in rows if item['source'] == _path(source) and item['page'] == cover['page']), None)
            if row is not None:
                _add(fields, 'title', {**_value(title_case(cover['value'], acronyms), row), 'excerpt': cover['value'],
                                       'basis': 'scope document cover'})
    lists = submission_lists(rows)
    for items in lists:
        for item in items:
            if not (structure or {}).get('sections'):
                fields['submission_order'].append(dict(item))
            if re.search(r'\bmandatory\b', f"{item['value']} {item.get('lead') or ''}", re.I):
                fields['mandatory_items'].append(dict(item))
    # Engine facts (already source-located) are candidates too.
    tender_paths = {_path(source) for source in sources}
    for key, target in (('rft_number', 'reference'), ('rft_title', 'title'), ('tender_title', 'title'),
                        ('validity_days', 'validity'), ('completion_period', 'duration')):
        fact = (facts or {}).get(key) or {}
        if isinstance(fact, dict) and fact.get('value') and fact.get('source'):
            # A fact taken from the opportunity record (not a tender file) has no tender authority.
            name = str(fact['source'])
            in_tender = any(name == path or path.endswith(f'/{name}') or name.endswith(path) for path in tender_paths if path)
            rank = source_rank(name) if in_tender else {'tier': -1, 'label': _clean(name) or 'Opportunity record'}
            row = {'text': _clean(fact.get('excerpt') or fact['value']), 'source': name, 'source_key': None,
                   'location': str(fact.get('location') or ''), 'page': page_of(fact.get('location')), 'rank': rank,
                   'authority': (fact.get('authority') or rank['label']) if in_tender else rank['label']}
            value = f"{fact['value']} days" if key == 'validity_days' and str(fact['value']).isdigit() else fact['value']
            _add(fields, target, _value(value, row, basis='engine fact'))
    if client_record and client_record.get('name'):
        mentions = _mentions(rows, client_record)
        fields['client'].append({'value': client_record['name'], 'source': 'Opportunity client record', 'source_key': None,
                                 'location': client_record.get('address') or '', 'page': None,
                                 'authority': 'CRM client', 'tier': -1, 'excerpt': '',
                                 'tender_mentions': mentions['count'], 'mentioned_in': mentions['sources']})
    for item in (structure or {}).get('sections') or []:
        entry = {'value': f"{item.get('number')}. {_clean(item.get('title'))[:200]}", 'source': item.get('source') or '',
                 'source_key': item.get('source_key'), 'location': item.get('location') or '',
                 'page': page_of(item.get('location')), 'authority': 'Governing bid structure', 'tier': 5,
                 'excerpt': _clean(item.get('instructions'))[:MAX_SENTENCE]}
        fields['submission_order'].append(entry)
        instruction = f"{item.get('title') or ''} {item.get('instructions') or ''}"
        if re.search(r'\bmandatory\b', instruction, re.I) or (structure or {}).get('form') or (
                (structure or {}).get('order_instruction') and not item.get('applicability')):
            fields['mandatory_items'].append(dict(entry))
        if TOPICS['forms'].search(instruction) or re.search(r'\bform\b', instruction, re.I):
            fields['forms'].append(dict(entry))
    for key in list(fields):
        fields[key].sort(key=lambda item: (-item['tier'], item['source'], item['page'] or 0))
    return {key: fields.get(key, []) for key in FIELD_LABELS}


def submission_lists(rows):
    """The lists of items the instructions say go with the technical offer ("the following documents
    shall be submitted with your technical offer: a) ... b) ..."). Candidates only: the governing
    bid structure, when one is read, decides the order."""
    found = []
    for index, row in enumerate(rows):
        if row['part'] not in {'instructions', 'form', 'bulletin', 'general'} or not SUBMISSION_LEAD.search(row['text']):
            continue
        items, gap = [], 0
        for item in rows[index + 1:index + 1 + MAX_LIST_ITEMS * 3]:
            if item['source'] != row['source'] or (item['page'] or 0) > (row['page'] or 0) + 3:
                break
            if LIST_MARK.match(item['text']):
                items.append(_value(item['text'], item, basis='list in the tender instructions', lead=row['text'][:300]))
                gap = 0
                if len(items) >= MAX_LIST_ITEMS:
                    break
                continue
            gap += 1
            # One unmarked line may sit inside a list; up to three (a heading) before its first item.
            if gap > (1 if items else 3):
                break
        if len(items) >= 2:
            found.append(items)
    # A list met again from a later lead (a sub-list) is kept once.
    seen, unique = set(), []
    for items in found:
        fresh = [item for item in items if (item['source'], item['page'], item['value']) not in seen]
        seen.update((item['source'], item['page'], item['value']) for item in items)
        if len(fresh) >= 2:
            unique.append(fresh)
    return unique


LEGAL_SUFFIX = re.compile(r'[\s,]+(?:company|co\.?|corporation|corp\.?|llc|l\.l\.c\.?|ltd\.?|limited|pjsc|p\.j\.s\.c\.?|'
                          r'q\.?p\.?s\.?c\.?|q\.?s\.?c\.?|w\.?l\.?l\.?|inc\.?|plc|s\.?a\.?o\.?g\.?|group)\s*$', re.I)


def client_names(client_record):
    """The client's name, its name without legal suffix and any acronym it carries in brackets."""
    names = set()
    for name in [client_record.get('name') or ''] + list(client_record.get('aliases') or []):
        names.update(re.findall(r'\(([^()]{2,40})\)', name))
        bare = re.sub(r'\([^()]*\)', ' ', name)
        bare = _clean(bare)
        while LEGAL_SUFFIX.search(bare):
            bare = _clean(LEGAL_SUFFIX.sub('', bare))
        names.update({_clean(name), bare})
    return {name for name in names if len(name) >= 3}


def _mentions(rows, client_record):
    names = client_names(client_record)
    acronym = ''.join(word[0] for word in re.findall(r'[A-Za-z]+', client_record['name']) if word[0].isupper())
    if len(acronym) >= 3:
        names.add(acronym)
    patterns = [re.compile(rf'(?<![\w]){re.escape(name)}(?![\w])', re.I) for name in names if len(name) >= 3]
    count, sources = 0, set()
    for row in rows:
        if any(pattern.search(row['text']) for pattern in patterns):
            count += 1
            sources.add(row['source'])
    return {'count': count, 'sources': sorted(sources)[:5]}


# "Full Name Words (ABBR) Legal-suffix": the client's legal name as the tender writes it.
LEGAL_NAME = re.compile(r'((?:[A-Z][A-Za-z&\'\-]+\s+){1,7})\(([A-Z][A-Za-z&]{1,12})\)'
                        r'((?:\s*(?:[A-Z]\.\s?){2,6}[A-Z]?\.?(?=[\s,;]|$)|\s+(?:Ltd\.?|Limited|PLC|Inc\.?|LLC|Co\.)(?=[\s,;]|$))?)')
PO_BOX = re.compile(r'\bP\.?\s?O\.?\s*Box\s*\d+', re.I)
ADDRESS_END = re.compile(r'^\s*(?:tel|phone|telephone|fax|attention|attn|e-?mail|website|www\.|$)', re.I)
ATTENTION = re.compile(r'^\s*(?:attention|attn\.?)\s*[:\-]\s*(.{3,80})$', re.I | re.M)
CONTACT_LABEL = re.compile(r'\bcontact\s+person\s*[:\-]\s*((?:Mr\.?|Ms\.?|Mrs\.?|Dr\.?)?\s*(?:[A-Z][a-z]+\s?){2,4})')
NAME_POSITION = re.compile(r'\bName\s*:\s*((?:[A-Z][A-Za-z\'\-]+\s?){2,4})\s*(?:\n|\s)+\s*(?:Position|Title|Designation)\s*:\s*'
                           r'([A-Z][A-Za-z&/,\- ]{3,60}?)\s*(?:\n|$)')
DEPARTMENT = re.compile(r'\b(?:dept|department|division|section|team|unit|office|committee)\b', re.I)
ROLE_WORD = re.compile(r'\b(?:manager|engineer|officer|director|head|specialist|lead|coordinator|superintendent|'
                       r'sourcing|procurement|contracts?|purchasing|buyer|administrator|chairman|president)\b', re.I)


def _address(lines, at, legal):
    """The address block around a P.O. Box line: from the line after the client's name to the line
    before Tel/Attention/e-mail (a one-word line continues the line before it)."""
    start = at
    while start > 0 and at - start < 3 and lines[start - 1].strip() and not lines[start - 1].rstrip().endswith(':') \
            and not (legal and legal.split('(')[0].strip().casefold() in lines[start - 1].casefold()):
        start -= 1
    out, ended = [], False
    for line in lines[start:at + 6]:
        line = _clean(line)
        if out and ADDRESS_END.match(line) and line:
            ended = True
            break
        if not line:
            continue
        if out and len(line.split()) == 1 and not line.endswith(','):
            out[-1] = f'{out[-1].rstrip(",")} {line}'
        else:
            out.append(line)
    # A postal address block is followed by a telephone, attention or e-mail line; prose is not.
    return ', '.join(_clean(re.sub(r';', '', part)).rstrip(',') for part in out), ended


def client_contact(sources, client_record=None):
    """The client's legal name, postal address and named contact as the tender gives them, each with
    its source and page; '' where the tender gives none (the letter then prints "[Insert …]")."""
    short = {name.casefold() for name in client_names(client_record or {'name': ''})}
    names, addresses, attention, contacts = defaultdict(int), [], [], []
    for source in sources:
        for chunk in source.get('chunks') or []:
            text = str(chunk.get('text') or '')
            page = page_of(chunk.get('location'))
            cite = {'source': _path(source), 'page': page}
            flat = _clean(text)
            for match in LEGAL_NAME.finditer(flat):
                abbr = match.group(2)
                name = re.sub(r'\s*\(', ' (', _clean(f'{match.group(1)}({abbr}){match.group(3)}'))
                name = re.sub(r'^(?:For|By|To|From|Of|The|Dear)\s+', '', name)   # "For NAME (ABBR)" on a signature
                # The CRM client's acronym counts most; the tender's own casing before capitals.
                names[name] += (10 if abbr.casefold() in short else 0) + (2 if not match.group(1).isupper() else 1)
            lines = text.split('\n')
            for index, line in enumerate(lines):
                if PO_BOX.search(line):
                    addresses.append({**cite, 'value': '', 'index': index, 'lines': lines})
            for match in ATTENTION.finditer(text):
                attention.append({**cite, 'value': _clean(match.group(1))})
            for match in CONTACT_LABEL.finditer(text):
                contacts.append({**cite, 'value': _clean(match.group(1)), 'position': '', 'basis': 'contact person'})
            for match in NAME_POSITION.finditer(text):
                contacts.append({**cite, 'value': _clean(match.group(1)), 'position': _clean(match.group(2)),
                                 'basis': 'named in the tender'})
    legal = max(names, key=lambda name: (names[name], len(name))) if names else ''
    for item in addresses:
        item['value'], item['block'] = _address(item.pop('lines'), item.pop('index'), legal)
    # A block ended by a telephone/attention line first, then the fullest (most parts).
    address = max(addresses, key=lambda item: (item['block'], item['value'].count(','), -int(item['page'] or 0)),
                  default=None)
    if address:
        address = {key: address[key] for key in ('value', 'source', 'page')}
    # An attention line names a person only when it is a name, not a department or a job title.
    people = [item for item in attention if not DEPARTMENT.search(item['value']) and not ROLE_WORD.search(item['value'])]
    contact = (people[0] | {'position': '', 'basis': 'attention line'}) if people else (contacts[0] if contacts else None)
    department = next((item for item in attention if DEPARTMENT.search(item['value'])), None)
    return {'legal_name': legal, 'address': address or {}, 'contact': contact or {}, 'attention': department or {}}


def _authority(item):
    return item['tier'], item.get('bulletin_number', 0), item.get('bulletin_date', '')


def governing(values):
    """Never settle equally authoritative alternatives by counting repetitions."""
    if not values:
        return None
    top = max(map(_authority, values))
    leaders = [item for item in values if _authority(item) == top]
    if len(leaders) == 1 and leaders[0].get('verified', True) is True:
        return leaders[0]
    return None


def _section_kind(text):
    """The kind of section that answers a requirement: client-form wording first, then the topic
    with the highest score (a match in the opening clause counts twice); 'method' when none."""
    if FORM_TEXT.search(text):
        return 'form'
    best, top = 'method', 0
    for kind, pattern in SECTION_HINTS[:-1]:
        score = sum(2 if match.start() < HEAD_CHARS else 1 for match in re.finditer(pattern, text, re.I))
        if score > top:
            best, top = kind, score
    return best


def _evidence(text):
    return [label for label, pattern in EVIDENCE if re.search(pattern, text, re.I)]


TITLE_STOP = {'shall', 'should', 'contractor', 'bidder', 'bidders', 'tenderer', 'tender', 'provide', 'submit',
              'submission', 'required', 'requirements', 'documents', 'document', 'drawings', 'company', 'copy',
              'valid', 'details', 'other', 'their', 'which', 'there', 'where', 'along', 'given', 'following'}


def _title_words(text, client_words=frozenset()):
    return {word for word in re.findall(r'[a-z]{5,}', _clean(text).casefold())} - TITLE_STOP - client_words


def _structure_section(kind, text, structure_rows, client_words=frozenset()):
    """The submission item that answers a requirement.

    1. An item whose own title shares at least two distinctive words with the requirement (words in
       more than two item titles, generic tender words and the client's name do not count; the
       item's long instruction text is not used: its common words matched almost any requirement).
    2. Else the item whose title matches the requirement's topic, most specific pattern first; of
       several, the shortest title (the item itself, not a combined item listing it)."""
    titles = [(row, _title_words(row.get('title') or '', client_words)) for row in structure_rows]
    frequency = defaultdict(int)
    for _, words in titles:
        for word in words:
            frequency[word] += 1
    words = _title_words(text, client_words)
    best, score = None, 0
    for row, title_words in titles:
        overlap = len({word for word in words & title_words if frequency[word] <= 2})
        if overlap > score or (overlap == score and best is not None and overlap
                               and len(row.get('title') or '') < len(best.get('title') or '')):
            best, score = row, overlap
    if best is not None and score >= 2:
        return best
    for pattern in TITLE_HINTS.get(kind) or []:
        matches = [row for row in structure_rows if re.search(pattern, _clean(row.get('title')), re.I)]
        if matches:
            return min(matches, key=lambda row: len(row.get('title') or ''))
    return None


SECTION_NAMES = {'form': 'Client form (complete and sign)', 'hse': 'HSE plan', 'quality': 'Quality plan',
                 'personnel': 'Key personnel and CVs',
                 'resources': 'Organisation and resources', 'schedule': 'Work schedule', 'reporting': 'Reporting and communication',
                 'experience': 'Relevant experience', 'commercial': 'Commercial proposal (outside the technical proposal)',
                 'submission': 'Submission instructions (bid preparation)', 'method': 'Methodology and execution',
                 'software': 'Software and tools'}


def requirement_matrix(requirements, structure=None, parts=None, client_record=None):
    """One row per requirement, plus one per submission item.

    `requirements` are catalogued rows (apps.sales.tender_requirement_intelligence.catalogue) or
    plain extracted rows. A requirement with no answering section stays 'unmapped': it never stops
    a draft, but blocks the final version (DEC-TP-004 decision 11). A requirement in the contract
    conditions or the client's procedures is accepted (or a deviation listed), and one in the price
    schedule is priced: neither is written as technical proposal text."""
    structure_rows = list((structure or {}).get('sections') or [])
    client_words = frozenset(word for name in client_names(client_record or {'name': ''})
                             for word in re.findall(r'[a-z]{5,}', name.casefold()))
    # Requirements are matched to the items and their sub-items ("27.a Project execution plan").
    targets = []
    for item in structure_rows:
        targets.append(item)
        targets += [{'number': f"{item.get('number')}.{part.get('label')}", 'title': part.get('title') or ''}
                    for part in item.get('sub_parts') or [] if part.get('title')]
    rows = []
    for item in structure_rows:
        instruction = _clean(f"{item.get('title') or ''}. {item.get('instructions') or ''}").strip('. ')
        evidence = _evidence(instruction)
        rows.append({
            'id': f"SUB-{item.get('number')}", 'requirement': instruction[:MAX_SENTENCE],
            'source': item.get('source') or '', 'page': page_of(item.get('location')),
            'location': item.get('location') or '', 'authority': 'Governing bid structure',
            'mandatory': True, 'applicability': 'mandatory', 'kind': 'submission_item',
            'section': f"{item.get('number')}. {_clean(item.get('title'))[:120]}", 'section_number': str(item.get('number')),
            'evidence_needed': evidence, 'status': 'evidence_required' if evidence else 'to_answer',
            'part': 'submission', 'part_title': 'Governing bid structure',
        })
    for requirement in requirements:
        text = _clean(requirement.get('requirement_text'))
        if not text:
            continue
        mandatory = (requirement.get('applicability') == 'mandatory' if 'applicability' in requirement
                     else requirement.get('mandatory_optional') == 'mandatory')
        kind = requirement.get('kind') or ''
        path = requirement.get('source_path') or requirement.get('source_file') or ''
        part = part_of(parts, path, requirement.get('page'))
        # The requirement's own wording decides; the catalogue kind only marks submission instructions
        # (a 'contractual' or 'commercial' catalogue kind wrongly moved scope and submission rows out).
        hint = _section_kind(text)
        if kind == 'submission_instruction' and hint not in {'form', 'commercial'}:
            hint = 'submission'
        evidence = _evidence(text)
        if part['role'] in ROLE_SECTIONS:
            section, number, status = ROLE_SECTIONS[part['role']], '', ROLE_STATUS[part['role']]
        else:
            # Commercial and bid-preparation rows are never answered inside a technical submission item.
            # Instructions to tenderers describe the bidding process: bid preparation, unless the row
            # names a submission item in its own words (a 'submission' kind has no topic fallback).
            if part['role'] == 'instructions' and hint not in {'form', 'commercial'}:
                hint = 'submission'
            target = (_structure_section(hint, text, targets, client_words)
                      if structure_rows and hint != 'commercial' else None)
            if target is not None:
                section, number = f"{target.get('number')}. {_clean(target.get('title'))[:120]}", str(target.get('number'))
            elif hint in {'commercial', 'submission', 'form'} or not structure_rows:
                section, number = SECTION_NAMES[hint], ''
            else:
                section, number = '', ''
            status = ('unmapped' if not section else 'outside_technical' if hint == 'commercial' and target is None
                      else 'evidence_required' if evidence else 'to_answer')
        rows.append({
            'id': requirement.get('id'), 'requirement': text[:MAX_SENTENCE], 'source': path, 'page': requirement.get('page'),
            'location': requirement.get('source_location') or '', 'clause': requirement.get('clause_location') or '',
            'authority': requirement.get('authority') or '', 'mandatory': bool(mandatory),
            'applicability': requirement.get('applicability') or ('mandatory' if mandatory else 'advisory'),
            'condition': requirement.get('condition') or '', 'kind': kind or hint, 'section': section,
            'section_number': number, 'evidence_needed': evidence, 'status': status,
            'amended_by': requirement.get('amended_by_authority') or [],
            'part': part['role'], 'part_title': part['title'],
        })
    return rows


def _issue(kind, title, detail, rows, severity='WARN'):
    return {'kind': kind, 'severity': severity, 'title': title, 'detail': _clean(detail)[:MAX_SENTENCE],
            'sources': [{'source': row.get('source'), 'page': row.get('page'), 'authority': row.get('authority'),
                         'excerpt': _clean(row.get('excerpt') or row.get('text'))[:MAX_SENTENCE]} for row in rows][:4]}


def find_issues(fields, sources, matrix, precedence=None, structure_error=''):
    """Conflicts, risks and unclear points. Each names its sources; none is a decision."""
    issues = []
    for key in SINGLE_VALUED:
        values = fields.get(key) or []
        if not values:
            continue
        top = max(map(_authority, values))
        if top[0] < 0:
            continue
        distinct = {}
        for item in values:
            if _authority(item) == top:
                distinct.setdefault(_norm(key, item['value']), item)
        if len(distinct) > 1:
            issues.append(_issue('conflict', f"{FIELD_LABELS[key]}: {len(distinct)} different values",
                                 'The tender states different values at the same authority: '
                                 + '; '.join(item['value'] for item in list(distinct.values())[:4])
                                 + '. Confirm which one governs.', list(distinct.values())))
        governing_value = governing(values)
        if not governing_value:
            continue
        lower = [item for item in values if item['tier'] >= 0 and _authority(item) < top]
        changed = [item for item in lower
                   if not _same(key, _norm(key, item['value']), _norm(key, governing_value['value']))]
        if governing_value and changed and governing_value['tier'] == 4:
            issues.append(_issue('conflict', f"{FIELD_LABELS[key]} changed by {governing_value['authority']}",
                                 f"{governing_value['authority']} states {governing_value['value']}; earlier documents state "
                                 + '; '.join(sorted({item['value'] for item in changed})[:3])
                                 + '. The bulletin prevails.', [governing_value] + changed[:2], severity='INFO'))
    for finding in (precedence or {}).get('findings') or []:
        if finding.get('severity') == 'WARN':
            issues.append({'kind': 'unclear', 'severity': 'WARN', 'title': 'Bulletin change not resolved',
                           'detail': finding['message'], 'sources': []})
    rows = sentences(sources)
    seen = defaultdict(int)
    for row in rows:
        for label, pattern in RISKS:
            if seen[label] < 3 and re.search(pattern, row['text'], re.I):
                seen[label] += 1
                issues.append(_issue('risk', label, row['text'], [row]))
        # "As required" in a contract clause or client procedure is the client's discretion, not an
        # open point of this tender; a strong marker (TBC, to be confirmed) counts anywhere.
        if seen['unclear'] < MAX_ISSUES_PER_KIND and (UNCLEAR.search(row['text']) or (
                row.get('part', 'general') in ANSWER_ROLES and UNCLEAR_WEAK.search(row['text'])
                and OBLIGATION.search(row['text']))):
            seen['unclear'] += 1
            issues.append(_issue('unclear', 'Value or obligation not fixed', row['text'], [row]))
    short = [item for item in fields.get('review_cycle') or [] if _days(item['value']) is not None and _days(item['value']) <= 5]
    if short:
        issues.append(_issue('risk', 'Short client review period', f"Review period of {short[0]['value']}.", short[:2]))
    for key in REQUIRED_FIELDS:
        if not fields.get(key):
            issues.append({'kind': 'unclear', 'severity': 'WARN', 'title': f'{FIELD_LABELS[key]} not found',
                           'detail': f'No {FIELD_LABELS[key].lower()} was found in the selected tender documents. '
                                     f'Confirm it with the client or add the document that states it.', 'sources': []})
    if structure_error:
        issues.append({'kind': 'unclear', 'severity': 'WARN', 'title': 'Submission order not read',
                       'detail': structure_error, 'sources': []})
    listed = [item for item in fields.get('submission_order') or [] if item.get('basis') == 'list in the tender instructions']
    if listed:
        issues.append(_issue('unclear', 'Confirm submission checklist',
                             f'No governing bid structure was read. The {len(listed)} item(s) listed in the instructions '
                             'need review. A checklist alone does not prescribe the submission order.',
                             listed[:2]))
    unmapped = [row for row in matrix if row['status'] == 'unmapped']
    if unmapped:
        issues.append({'kind': 'unclear', 'severity': 'WARN', 'title': f'{len(unmapped)} requirement(s) without a proposal section',
                       'detail': 'Each requirement must have a section that answers it. These block the final version '
                                 'until a section is assigned.', 'sources': [
                           {'source': row['source'], 'page': row['page'], 'authority': row['authority'],
                            'excerpt': row['requirement'][:200]} for row in unmapped[:4]]})
    return issues


def _days(value):
    match = re.match(r'(\d+(?:\.\d)?)\s*(?:calendar\s+|working\s+|business\s+)?(day|week|month|year)', value or '', re.I)
    if not match:
        return None
    factor = {'day': 1, 'week': 7, 'month': 30, 'year': 365}[match.group(2).lower()]
    return float(match.group(1)) * factor


def source_guard(sources):
    """Selected files that look like a proposal (decision 16). A warning only: the user confirms
    a tender file that merely looks like one; unconfirmed files are left out of the analysis."""
    flagged = []
    for source in sources:
        path = _path(source)
        text = _source_text(source)[:20000]
        reasons = []
        if PROPOSAL_NAME.search(path):
            reasons.append('File name reads like a proposal')
        for label, pattern in PROPOSAL_TEXT:
            if re.search(pattern, text, re.I):
                reasons.append(label)
        if len(reasons) >= 2 or (reasons and PROPOSAL_NAME.search(path)):
            flagged.append({'source_key': source.get('source_key'), 'source': path, 'folder': source.get('folder') or '',
                            'reasons': reasons})
    return flagged


def _vote(rows, title, options, title_weight=5, skip=None):
    """{'value', 'label', 'confidence', 'score', 'evidence', 'alternatives'} of the best option.
    `title` is one title or a list of titles (the tender title, the scope document's own title);
    `skip(key, row)` leaves a row out of one option's count."""
    scores, evidence = defaultdict(float), defaultdict(list)
    titles = [title] if isinstance(title, str) else [item for item in title or [] if item]
    for key, label, pattern in options:
        compiled = re.compile(pattern, re.I)
        for name in titles:
            if name and compiled.search(name):
                scores[key] += title_weight
                evidence[key].append({'source': 'Tender title', 'page': None, 'excerpt': name[:200]})
        for row in rows:
            if skip is not None and skip(key, row):
                continue
            if compiled.search(row['text']):
                scores[key] += 1
                if len(evidence[key]) < 3:
                    evidence[key].append({'source': row['source'], 'page': row['page'], 'excerpt': row['text'][:200]})
    labels = {key: label for key, label, _ in options}
    ranked = sorted(scores.items(), key=lambda item: -item[1])
    if not ranked:
        return {'value': '', 'label': 'Not found', 'confidence': 'low', 'score': 0, 'evidence': [], 'alternatives': []}
    (best, top), total = ranked[0], sum(scores.values())
    share = top / total
    close = [key for key, score in ranked[1:] if score >= 0.6 * top]
    confidence = 'high' if share >= 0.5 and top >= 5 and not close else 'medium' if share >= 0.35 and top >= 3 else 'low'
    return {'value': best, 'label': labels[best], 'confidence': confidence, 'score': round(share, 2),
            'evidence': evidence[best], 'alternatives': [{'value': key, 'label': labels[key], 'score': round(score / total, 2)}
                                                         for key, score in ranked[1:4]],
            'mixed_with': [labels[key] for key in close]}


def scope_titles(rows):
    """The own titles of the tender's scope documents (a file that is mostly scope): its file name
    and the first lines of its cover page. They say what the work is and weigh like the tender title."""
    by_source = defaultdict(list)
    for row in rows:
        by_source[row['source']].append(row)
    titles = []
    for path, items in by_source.items():
        if sum(1 for row in items if row['part'] == 'scope') < 0.6 * len(items):
            continue
        stem = re.sub(r'\.(?:pdf|docx?|xlsx?)$', '', path.replace('\\', '/').rsplit('/', 1)[-1], flags=re.I)
        titles.append(_clean(re.sub(r'^[0-9a-f]{12}_|^\d{1,3}[_.\s-]+', '', stem).replace('_', ' ')))
        first = min((row['page'] for row in items if row['page'] is not None), default=None)
        cover = [row['text'] for row in items if row['page'] == first][:4]
        if cover:
            titles.append(_clean(' '.join(cover))[:240])
    return titles


def _not_work_evidence(rows):
    """skip(key, row) for the work-type vote: abbreviation-list entries, and FEED / EPC / detailed
    design named only as a project phase or in a list of phases."""
    glossary = {(row['source'], row['page']) for row in rows if GLOSSARY_HEAD.match(row['text'])}
    phases = [(key, re.compile(pattern, re.I)) for key, _, pattern in WORK_TYPES if key in PHASE_TYPES]

    def skip(key, row):
        if (row['source'], row['page']) in glossary and len(row['text']) < 100:
            return True
        if key not in PHASE_TYPES:
            return False
        return bool(PHASE_MENTION.search(row['text'])) or sum(1 for _, p in phases if p.search(row['text'])) >= 2
    return skip


def classify(rows, fields, client_record=None):
    """Work type, contract type, tender type and country, each with a confidence and its evidence.
    A low confidence is never a guess: the review screen asks the user to confirm it."""
    answer_rows = [row for row in rows if row['part'] in ANSWER_ROLES]
    title = (governing(fields.get('title') or []) or {}).get('value') or ''
    work = _vote(answer_rows, [title, *scope_titles(rows)], WORK_TYPES, skip=_not_work_evidence(answer_rows))
    contract = _vote(answer_rows, title, CONTRACT_TYPES)
    tender = _vote(rows, (governing(fields.get('reference') or []) or {}).get('excerpt') or '',
                   [(key, key, pattern) for key, pattern in TENDER_TYPES], title_weight=3)
    counts = defaultdict(int)
    for row in rows:
        for name in COUNTRIES:
            if re.search(rf'\b{re.escape(name)}\b', row['text']):
                counts[COUNTRY_ALIASES.get(name, name)] += 1
    address = ' '.join(str((client_record or {}).get(key) or '') for key in ('address', 'country'))
    for name in COUNTRIES:
        if re.search(rf'\b{re.escape(name)}\b', address, re.I):
            counts[COUNTRY_ALIASES.get(name, name)] += 5
    ranked = sorted(counts.items(), key=lambda item: -item[1])
    country = {'value': ranked[0][0] if ranked else '', 'label': ranked[0][0] if ranked else 'Not found',
               'confidence': ('high' if ranked and ranked[0][1] >= 5 and (len(ranked) == 1 or ranked[1][1] * 3 <= ranked[0][1])
                              else 'medium' if ranked else 'low'),
               'alternatives': [{'value': name, 'mentions': count} for name, count in ranked[1:3]]}
    return {'work_type': work, 'contract_type': contract, 'tender_type': tender, 'country': country}


def verify_values(fields, sources):
    """Mark every extracted value with whether its text is found on the page it cites (the check
    that also guards values an AI service extracts). A value from the opportunity record, the bid
    structure or an engine fact without a page is 'not_applicable'."""
    pages = defaultdict(list)
    for source in sources:
        for chunk in source.get('chunks') or []:
            if isinstance(chunk, dict):
                pages[(_path(source), page_of(chunk.get('location')))].append(chunk.get('text') or '')
    pages = {key: _clean(' '.join(parts)).casefold() for key, parts in pages.items()}
    for key, values in fields.items():
        for item in values:
            if item.get('tier', 0) < 0 or (item['source'], item.get('page')) not in pages:
                item['verified'] = 'not_applicable' if item.get('tier', 0) < 0 or item.get('page') is None else False
                continue
            page = pages[(item['source'], item['page'])]
            probe = _clean(item.get('excerpt') or item['value']).casefold()
            value = _clean(item['value']).casefold()
            if not probe or probe not in page:
                item['verified'] = False
            elif key == 'standards' and item.get('basis') == 'client document enclosed in the tender':
                item['verified'] = any(_clean(f'{m[1]} {m[2]}') == value for m in CONTROLLED_DOC.finditer(page))
            elif key in PERIOD_FIELDS:
                item['verified'] = any(_period(m) == value for m in _PERIOD.finditer(probe))
            elif key == 'quantities':
                item['verified'] = any(f'{m[1]} {m[2]}' == value for m in QUANTITY.finditer(probe))
            else:
                item['verified'] = bool(value and (value == probe or re.search(
                    rf'(?<!\w){re.escape(value)}(?!\w)', probe)))
    return fields


def field_confidence(fields, issues):
    """{field: {'confidence', 'reason'}} for the single-valued and required fields."""
    conflicted = {issue['title'].split(':')[0] for issue in issues if issue['kind'] == 'conflict'}
    result = {}
    for key in dict.fromkeys(SINGLE_VALUED + REQUIRED_FIELDS):
        values = fields.get(key) or []
        if not values:
            result[key] = {'confidence': 'missing', 'reason': 'Not found in the selected tender documents.'}
            continue
        top = governing(values) if key in SINGLE_VALUED else values[0]
        if key == 'client' and top.get('tender_mentions'):
            result[key] = {'confidence': 'high', 'reason': f"The tender names the client {top['tender_mentions']} times."}
        elif FIELD_LABELS[key] in conflicted:
            result[key] = {'confidence': 'low', 'reason': 'The tender states different values.'}
        elif top is None:
            result[key] = {'confidence': 'low', 'reason': 'Confirm the value against the governing tender source.'}
        elif top.get('tier', 0) < 0:
            result[key] = {'confidence': 'low', 'reason': f"Only from {top['authority']}, not from a tender file."}
        elif top.get('verified') is False:
            result[key] = {'confidence': 'low', 'reason': 'The value was not found on the cited page.'}
        elif top.get('basis') == 'list in the tender instructions':
            result[key] = {'confidence': 'medium', 'reason': 'Read from a list in the instructions, not a bid structure.'}
        elif top.get('also_in') or top.get('tier', 0) >= 3 or top.get('authority') == 'Governing bid structure':
            result[key] = {'confidence': 'high', 'reason': 'Stated by the governing document' +
                           (' and repeated elsewhere.' if top.get('also_in') else '.')}
        else:
            result[key] = {'confidence': 'medium', 'reason': 'Stated once in the tender.'}
    return result


def client_questions(fields, issues, classification, confidence):
    """Questions for the bid team to put to the client (clarification requests): open values,
    conflicts and missing required information. Drafts only; the bid team decides what to send."""
    questions = []
    for issue in issues:
        if issue['kind'] == 'conflict' and issue['severity'] == 'WARN':
            questions.append({'topic': issue['title'], 'question': f"Please confirm which value governs: {issue['detail']}",
                              'sources': issue['sources'][:2]})
        elif issue['kind'] == 'unclear' and issue['sources'] and UNCLEAR.search(issue['detail']):
            questions.append({'topic': 'Open value', 'question': f"Please confirm: {issue['detail']}",
                              'sources': issue['sources'][:1]})
    for key, item in confidence.items():
        if item['confidence'] == 'missing' and key not in {'client', 'submission_order'}:
            questions.append({'topic': FIELD_LABELS[key], 'question': f"Please state the {FIELD_LABELS[key].lower()} "
                              'for this tender.', 'sources': []})
    for key, item in classification.items():
        if item['confidence'] == 'low':
            questions.append({'topic': key.replace('_', ' ').capitalize(), 'needs': 'user_confirmation',
                              'question': f"Confirm the {key.replace('_', ' ')} (read as: {item['label']}).", 'sources': []})
    return questions


def submission_manifest(structure, fields, matrix, issues):
    """Review data, never client text. Preserve the outline's reading order, not the fields' rank order."""
    outline = structure or {}
    sections = [{**row, 'page': page_of(row.get('location'))} for row in outline.get('sections') or []]
    return {
        'basis': outline.get('derived') or ('governing_structure' if sections else 'company_standard'),
        'rft_source': outline.get('rft_source', ''),
        'order_instruction': outline.get('order_instruction'),
        'sections': sections,
        'front': outline.get('front') or [],
        'forms': fields['forms'],
        'attachments': [row['id'] for row in matrix if row['mandatory'] and (
            row['evidence_needed'] or re.search(r'\b(?:attach(?:ment)?s?|enclos(?:e|ure)s?)\b', row['requirement'], re.I))],
        'instructions': fields['mandatory_items'],
        'checklist': [] if sections else fields['submission_order'],
        'unresolved': [row['id'] for row in matrix if row['status'] == 'unmapped'],
        'order_issues': [issue for issue in issues if 'submission' in issue['title'].lower()],
    }


def analyse(sources, requirements, *, structure=None, structure_error='', precedence=None, facts=None,
            client_record=None):
    """The whole analysis for one tender selection (JSON-serialisable)."""
    tender = [source for source in sources if is_tender_source(source)]
    parts = document_parts(tender)
    fields = extract_fields(tender, client_record=client_record, structure=structure, facts=facts)
    matrix = requirement_matrix(requirements, structure, parts, client_record)
    verify_values(fields, tender)
    issues = find_issues(fields, tender, matrix, precedence, structure_error)
    rows = sentences(tender, parts)
    classification = classify(rows, fields, client_record)
    confidence = field_confidence(fields, issues)
    summary = {key: (governing(values) if key in SINGLE_VALUED else None) for key, values in fields.items()}
    counts = defaultdict(int)
    for row in matrix:
        counts['requirements'] += 1
        counts['mandatory'] += row['mandatory']
        counts[row['status']] += 1
        counts[f"part:{row['part']}"] += 1
        if row['part'] in ANSWER_ROLES | {'submission'}:
            counts['answered_in_proposal'] += 1
            counts['answered_mandatory'] += row['mandatory']
    whole = {'submission_order', 'mandatory_items'}     # an order is read whole
    return {
        'schema': SCHEMA,
        'submission_manifest': submission_manifest(structure, fields, matrix, issues),
        'fields': {key: values[:MAX_LIST_ITEMS if key in whole else MAX_VALUES] for key, values in fields.items()},
        'parts': parts['ranges'],
        'acronyms': sorted(tender_acronyms(rows))[:400],
        'classification': classification,
        'confidence': confidence,
        'needs_confirmation': sorted([key for key, item in confidence.items() if item['confidence'] in {'low', 'missing'}]
                                     + [key for key, item in classification.items() if item['confidence'] == 'low']),
        'client_questions': client_questions(fields, issues, classification, confidence),
        'client_contact': client_contact(tender, client_record),
        'unverified_values': sum(1 for values in fields.values() for item in values if item.get('verified') is False),
        'field_counts': {key: len(values) for key, values in fields.items()},
        'governing': {key: value for key, value in summary.items() if value},
        'matrix': matrix,
        'matrix_counts': dict(counts),
        'issues': issues,
        'issue_counts': {kind: sum(1 for item in issues if item['kind'] == kind) for kind in ('conflict', 'risk', 'unclear')},
        'sources': [{'source_key': source.get('source_key'), 'source': _path(source), 'folder': source.get('folder') or '',
                     'authority': source_rank(_path(source), _source_text(source)[:12000])['label'],
                     'parse_status': source.get('parse_status') or '', 'pages': len({chunk.get('location') for chunk in
                                                                                     source.get('chunks') or []})}
                    for source in sorted(tender, key=lambda item: sort_key(source_rank(_path(item))))],
        'bulletins': (precedence or {}).get('bulletins') or [],
        'superseded_requirements': len((precedence or {}).get('superseded') or []),
        'authority_order': [TIER_LABELS[tier] for tier in (4, 3, 2, 1, 0)],
    }
