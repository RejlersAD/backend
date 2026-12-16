"""Derive the Rejlers submission layout template from an approved proposal (administrator task).

    python manage.py derive_submission_layout <approved.docx> <out.docx> \
        --field "Q-100001=quote_ref" --field "15 December 2026=date" ...

Keeps the approved document's styles, page setup, header, footer and media plus one cover, one
contents frame, one item divider and one "Upload the …" page as prototypes; every other body
element is removed. Each --field turns a proposal value into a {{token}}. The command prints the
template's remaining text and fails if any given value is still present, so no proposal text is
left in the company template. Record the printed digest in the configuration only once the
layout is approved.
"""
import hashlib

from django.core.management.base import BaseCommand, CommandError

from proposal_engine.submission_document import derive_layout_template


class Command(BaseCommand):
    help = 'Derive the Rejlers submission layout template from an approved proposal.'

    def add_arguments(self, parser):
        parser.add_argument('reference')
        parser.add_argument('out')
        parser.add_argument('--field', action='append', default=[], help='"value=token" (token without braces)')
        parser.add_argument('--forbid', action='append', default=[], help='Text that must not remain (e.g. a client name)')

    def handle(self, reference, out, field, forbid, **options):
        pairs = []
        for item in field:
            value, _, token = item.rpartition('=')
            if not value or not token.isidentifier():
                raise CommandError(f'--field "{item}" must be "value=token".')
            pairs.append((value, '{{%s}}' % token))
        text = derive_layout_template(reference, out, pairs)
        left = [value for value, _ in pairs if value in text] + [value for value in forbid if value.casefold() in text.casefold()]
        self.stdout.write(text)
        if left:
            raise CommandError(f'Proposal text is still in the template: {left}')
        with open(out, 'rb') as handle:
            self.stdout.write(f'\nsha256 {hashlib.sha256(handle.read()).hexdigest()}')
