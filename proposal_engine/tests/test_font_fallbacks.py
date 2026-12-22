"""The render server's fontconfig aliases match the reviewed open font fallbacks (convert.py)."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from proposal_engine.convert import OPEN_FONT_FALLBACKS, _font_key

ALIASES = Path(__file__).resolve().parents[2] / 'fontconfig' / '65-radai-open-font-fallbacks.conf'
DOCKERFILE = Path(__file__).resolve().parents[2] / 'Dockerfile'


def aliases():
    text = ALIASES.read_text(encoding='utf-8')
    pairs = re.findall(r'<alias binding="same"><family>([^<]+)</family><accept><family>([^<]+)</family></accept></alias>',
                       text)
    return {_font_key(family): fallback for family, fallback in pairs}


class FontFallbackAliasTests(unittest.TestCase):
    def test_every_reviewed_fallback_has_an_alias_to_that_font(self):
        found = aliases()
        for family, fallback in OPEN_FONT_FALLBACKS.items():
            self.assertEqual(found.get(family), fallback, f'{family} must render as {fallback} on the server')

    def test_no_alias_names_a_font_that_was_not_reviewed(self):
        reviewed = set(OPEN_FONT_FALLBACKS.values())
        self.assertLessEqual(set(aliases().values()), reviewed)

    def test_the_image_installs_the_aliases(self):
        self.assertIn('fontconfig/65-radai-open-font-fallbacks.conf /etc/fonts/conf.d/',
                      DOCKERFILE.read_text(encoding='utf-8'))

    @unittest.skipUnless(shutil.which('fc-match') and shutil.which('fc-list'), 'fontconfig is not installed here')
    def test_fontconfig_resolves_verdana_to_its_reviewed_fallback_when_verdana_is_missing(self):
        installed = subprocess.run(['fc-list', ':family=Liberation Sans', 'family'], capture_output=True, text=True,
                                   timeout=60).stdout
        if 'Liberation Sans' not in installed:
            self.skipTest('Liberation Sans is not installed here')
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / 'fonts.conf'
            # Verdana itself is hidden, as on a server without the template's fonts.
            config.write_text(
                '<?xml version="1.0"?><fontconfig><include ignore_missing="yes">/etc/fonts/fonts.conf</include>'
                f'<include>{ALIASES.as_posix()}</include><cachedir>{Path(folder).as_posix()}</cachedir>'
                '<selectfont><rejectfont><pattern><patelt name="family"><string>Verdana</string></patelt>'
                '</pattern></rejectfont></selectfont></fontconfig>', encoding='utf-8')
            family = subprocess.run(['fc-match', '-f', '%{family}', 'Verdana'], capture_output=True, text=True,
                                    env={'FONTCONFIG_FILE': str(config), 'PATH': '/usr/bin:/bin'}, timeout=60).stdout
        self.assertIn('Liberation Sans', family)


if __name__ == '__main__':
    unittest.main()
