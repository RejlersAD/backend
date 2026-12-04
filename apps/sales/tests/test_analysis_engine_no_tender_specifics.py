"""Analysis engine rule: no tender-specific logic in source code.

The engine must work for any tender, client, portal or contract type. Its code may not
contain client names, tender or opportunity identifiers, email addresses, or clause numbers
and phrases taken from any fixture or corpus tender. Terms come from three places:
  * the invented names in the synthetic fixtures (always checked);
  * the folder names of the git-ignored local corpus (tests/corpus_local/<tender_id>/,
    tests/holdout_local/<tender_id>/), when those folders exist on this machine;
  * tests/corpus_local/forbidden_terms.txt (one term per line), maintained with the corpus.
"""
from pathlib import Path
import re

from django.test import SimpleTestCase

import apps.sales.analysis_engine as engine

from .analysis_engine_fixtures import FIXTURE_TERMS

ENGINE = Path(engine.__file__).resolve().parent
ROOT = ENGINE.parents[2]
CORPUS_FOLDERS = (ROOT / 'tests' / 'corpus_local', ROOT / 'tests' / 'holdout_local')
SOURCE_SUFFIXES = {'.py', '.yaml', '.yml', '.json', '.txt'}

GENERIC = {
    'tender or opportunity identifier': re.compile(r'\b[A-Z]{1,5}-\d{4,}\b'),
    'email address': re.compile(r'\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b'),
    'specific clause reference': re.compile(r'''['"][^'"\n]*\b\d{1,2}\.\d{1,2}(?:\.\d{1,2})*\s*\([a-z]\)'''),
}


def engine_files():
    return [path for path in sorted(ENGINE.rglob('*'))
            if path.is_file() and path.suffix in SOURCE_SUFFIXES and '__pycache__' not in path.parts]


def corpus_terms():
    terms = []
    for folder in CORPUS_FOLDERS:
        if folder.is_dir():
            terms.extend(child.name for child in folder.iterdir() if child.is_dir())
    listed = CORPUS_FOLDERS[0] / 'forbidden_terms.txt'
    if listed.is_file():
        terms.extend(line.strip() for line in listed.read_text(encoding='utf-8').splitlines()
                     if line.strip() and not line.startswith('#'))
    return [term for term in terms if len(term) >= 4]


class NoTenderSpecificLogicTests(SimpleTestCase):
    def test_engine_has_source_files(self):
        self.assertTrue(engine_files())

    def test_no_fixture_or_corpus_terms_in_engine_code(self):
        terms = [*FIXTURE_TERMS, *corpus_terms()]
        found = []
        for path in engine_files():
            text = path.read_text(encoding='utf-8').casefold()
            found.extend(f'{path.relative_to(ROOT)}: {term}' for term in terms if term.casefold() in text)
        self.assertEqual(found, [], 'Tender-specific terms found in analysis engine code')

    def test_no_identifiers_addresses_or_clause_references_in_engine_code(self):
        found = []
        for path in engine_files():
            for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                found.extend(f'{path.relative_to(ROOT)}:{number}: {label}'
                             for label, pattern in GENERIC.items() if pattern.search(line))
        self.assertEqual(found, [], 'Tender-specific values found in analysis engine code')

    def test_local_corpus_folders_are_git_ignored(self):
        ignored = (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()
        for folder in ('tests/corpus_local/', 'tests/holdout_local/'):
            self.assertIn(folder, ignored)
