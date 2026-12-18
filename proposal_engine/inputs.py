"""Allowed inputs of the tailored proposal engine (DEC-TP-004, Step A: stop copying).

The tailored engine writes each proposal from this tender only. Its allowed inputs are:

1. this opportunity's tender documents and bulletins (the latest bulletin prevails);
2. company data (the Rejlers company record in the proposal configuration);
3. Employee Master Data;
4. approved Company Evidence Library documents (certificates, references, CVs, procedures)
   and the evidence the bid team selects for this proposal;
5. the Rejlers template (cover, letter, contents, divider, header, footer, fonts, spacing);
6. reviewer edits made in the same proposal.

Everything that copies an earlier proposal is refused while a tailored run is active:
the stored "standard methodology" paragraphs (taken from an earlier bid), quoted tender clauses
used as proposal text, imported approved proposal text, past-bid Technical Proposal folders and
the default supporting documents imported from past bids. The refusal is a hard error, so a
code path that reaches one of them fails loudly instead of copying quietly.

Pure module (no Django): shared by the engine and the Sales service layer.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager

_TAILORED = contextvars.ContextVar('radai_tailored_engine', default=False)

ALLOWED_INPUTS = (
    'Tender documents and bulletins of this opportunity',
    'Company data',
    'Employee Master Data',
    'Approved Company Evidence Library documents and evidence selected by the bid team',
    'Rejlers template',
    'Reviewer edits made in the same proposal',
)


class ProhibitedInput(RuntimeError):
    """A tailored run reached an input that copies an earlier proposal."""


@contextmanager
def tailored_run():
    """Mark the current run (thread or task) as tailored: copy sources are refused inside it."""
    token = _TAILORED.set(True)
    try:
        yield
    finally:
        _TAILORED.reset(token)


def is_tailored():
    return _TAILORED.get()


def refuse(name):
    """Called at the entry of every copy source. Raises inside a tailored run, else returns."""
    if _TAILORED.get():
        raise ProhibitedInput(f'{name} is not an allowed input of the tailored proposal engine (DEC-TP-004).')
