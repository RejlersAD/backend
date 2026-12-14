"""Import an immutable release of default Sales proposal supporting PDFs."""
from hashlib import sha256
from pathlib import PurePosixPath
from stat import S_ISLNK
from uuid import uuid4
from zipfile import BadZipFile, ZipFile
import json
import re

import pymupdf
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.sales.attachment_storage import attachment_storage
from apps.sales.proposal_supporting_documents import PREFIX, blob_name, catalog


ROUTES = (
    (r'^0[_ .-]*cover', 'Cover Letter', 'cover', 'formatting'),
    (r'previous experience', 'Relevant Project References', 'experience', 'support'),
    (r'organization and resources', 'Project Organization Chart', 'resources', 'support'),
    (r'key personnel', 'Key Personnel & CVs', 'personnel', 'support'),
    (r'hse management', 'Project Execution Plan', 'hse', 'support'),
    (r'^3[_ .-]*bv', 'Appendices', r'\bbusiness ventures?\b', 'declaration'),
    (r'^4[_ .-]*investment plan', 'Appendices', r'^investment plan$', 'declaration'),
    (r'^5[_ .-]*ta', 'Appendices', r'ta.{0,3}ziz industrial park', 'declaration'),
    (r'^6[_ .-]*investment plan', 'Appendices', r'investment plan.*manufacturing entity', 'declaration'),
)


class Command(BaseCommand):
    help = 'Import the default proposal PDFs into private storage for the existing Technical Proposal topics.'

    def add_arguments(self, parser):
        parser.add_argument('zip_path')

    def handle(self, *args, **options):
        from proposal_engine.config import load_config

        from proposal_engine.authored import load_authored_config
        from proposal_engine.client_content import _stamp_digests

        layout = load_config(None)['thomas_layout']
        topics = set(layout['topic_folders'])
        references = layout.get('supporting_default_references') or {}
        stamp_digests = _stamp_digests(load_authored_config())
        storage, _ = attachment_storage()
        previous = catalog(storage)
        records, names, skipped = [], set(), []

        def register(name, topic, role, kind, selected, data, pages, source=None):
            key = (topic, name.casefold())
            if key in names:
                raise CommandError(f'Duplicate default document name: {name}.')
            names.add(key)
            slot = sha256('/'.join(key).encode()).hexdigest()[:24]
            digest = sha256(data).hexdigest()
            if previous.get(slot, {}).get('sha256') == digest:
                return
            target = blob_name(digest)
            if not storage.exists(target) and storage.save(target, ContentFile(data)) != target:
                raise CommandError('The private store did not preserve the immutable object name.')
            records.append(dict(slot=slot, name=name, topic=topic, role=role, kind=kind,
                                selected=selected, pages=pages, sha256=digest, size=len(data), **(source or {})))
        try:
            with ZipFile(options['zip_path']) as archive:
                entries = archive.infolist()
                if len(entries) > 300 or sum(item.file_size for item in entries) > 250 * 1024 * 1024:
                    raise CommandError('The default collection exceeds the archive limits.')
                for info in entries:
                    if info.is_dir():
                        continue
                    path = PurePosixPath(info.filename)
                    if (path.is_absolute() or '..' in path.parts or '\\' in info.filename
                            or S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1):
                        raise CommandError('The collection contains an unsafe archive member.')
                    if path.name.startswith('~$'):
                        skipped.append(path.name)
                        continue
                    route = next((row for row in ROUTES if any(re.search(row[0], name, re.I)
                                 for name in path.parts[:-1])), None)
                    if not route or route[1] not in topics or path.suffix.casefold() != '.pdf':
                        raise CommandError(f'No existing proposal topic is configured for {path.name}.')
                    _, topic, role, kind = route
                    key = (topic, path.name.casefold())
                    data = archive.read(info)
                    digest = sha256(data).hexdigest()
                    slot = sha256('/'.join(key).encode()).hexdigest()[:24]
                    reference_rows = references.get(digest, [])
                    if previous.get(slot, {}).get('sha256') == digest and not reference_rows:
                        if key in names:
                            raise CommandError(f'Duplicate default document name: {path.name}.')
                        names.add(key)
                        continue
                    with pymupdf.open(stream=data, filetype='pdf') as pdf:
                        if not len(pdf) or pdf.needs_pass or pdf.is_repaired:
                            raise CommandError(f'The supporting PDF is unreadable: {path.name}.')
                        selected = kind == 'support' and key != ('Project Organization Chart', 'resources section cover page.pdf')
                        register(path.name, topic, role, kind, selected, data, len(pdf))
                        for item in reference_rows:
                            first, last = item['pages']
                            source = {'source_name': path.name, 'source_sha256': digest, 'source_pages': f'{first}-{last}'}
                            ref_key = (topic, item['name'].casefold())
                            ref_slot = sha256('/'.join(ref_key).encode()).hexdigest()[:24]
                            if all(previous.get(ref_slot, {}).get(k) == v for k, v in source.items()):
                                if ref_key in names:
                                    raise CommandError(f"Duplicate default document name: {item['name']}.")
                                names.add(ref_key)
                                continue
                            body = self.company_reference(pdf, first, last, stamp_digests)
                            register(item['name'], topic, role, 'company_reference', True, body, last - first + 1, source)
        except (BadZipFile, OSError, pymupdf.FileDataError) as error:
            raise CommandError(f'Unable to read the default collection ({type(error).__name__}).') from error
        if records:
            label = timezone.now().strftime('%Y%m%d%H%M%S%f') + '-' + uuid4().hex
            name = f'{PREFIX}catalog/{label}.json'
            if storage.save(name, ContentFile(json.dumps(records, ensure_ascii=False).encode())) != name:
                raise CommandError('The immutable supporting document release could not be registered.')
        self.stdout.write(f'Registered {len(records)} supporting document versions. Ignored {len(skipped)} Office lock files.')

    @staticmethod
    def company_reference(source, first, last, stamp_digests):
        if not 1 <= first <= last <= len(source):
            raise CommandError('The company reference page range does not match the pinned source.')
        with pymupdf.open() as reference:
            reference.insert_pdf(source, from_page=first - 1, to_page=last - 1)
            removed = set()
            for page in reference:
                for image in page.get_image_info(hashes=True, xrefs=True):
                    if image['digest'] not in stamp_digests or image['xref'] in removed:
                        continue
                    if not image['xref']:
                        raise CommandError('The archived seal cannot be separated from the company reference.')
                    page.delete_image(image['xref'])
                    removed.add(image['xref'])
            return reference.tobytes(garbage=4, deflate=True)
