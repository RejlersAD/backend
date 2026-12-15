"""Clouds on drawings (scope, revision, hold) for every Files action: drafts, line list and list checks.

The outlines come from the PDF's line work (apps.valve_mto.scope_clouds), not from AI. What a colour means is read from
the drawing: the sample in its legend ("SCOPE CLOUD") or a note inside the cloud ("cloud portion denotes scope of
work"). Colours the drawing does not explain: with several colours red = scope and blue = revision; a single colour is
just 'cloud' and counts for whichever kind was asked for.

An item is inside a cloud when its printed tag is (text layer or AutoCAD SHX text). Where the tag is not readable as
text, the AI model reads the sheet with the cloud areas shaded and says so itself.
"""
import colorsys
import logging
import re
from collections import Counter, defaultdict

import numpy as np

from apps.valve_mto import scope_clouds as base

logger = logging.getLogger(__name__)

# The choices on the action card. 'all' reads everything and only says which cloud an item is in.
CHOICES = {'all': 'Everything', 'scope': 'Scope clouds only', 'revision': 'Revision clouds only', 'hold': 'Hold clouds only'}
ASSUMED = {'red': 'scope', 'blue': 'revision'}
SHADES = {'scope': (255, 232, 110), 'revision': (150, 205, 255), 'hold': (255, 175, 215), 'cloud': (255, 232, 110)}
MIN_CLOUD_ARCS = 6            # circles (instrument bubbles) and logos have fewer connected arcs
LABEL_GAP = 130.0             # a legend text starts at most this far right of its sample, in points
PAIR_GAP = 32.0               # the two texts of one bubble ("PT" above "105BA") are at most this far apart
VECTOR_PATHS = 50             # a page with fewer paths is a scan: its clouds cannot be read from line work

_WORDS = {'scope': r'SCOPE', 'revision': r'REV(?:ISION|ISED|\.)?|CHANGES?', 'hold': r'HOLDS?'}
_LABEL = {kind: re.compile(rf'\b(?:{words})\b[^;:]{{0,40}}\bCLOUD|\bCLOUD(?:S|ED)?\b[^;:]{{0,60}}\b(?:{words})\b', re.I)
          for kind, words in _WORDS.items()}
_NOT_A_LABEL = re.compile(r'DEMOLI|MOTHBALL', re.I)


def compact(value):
    return re.sub(r'[^A-Z0-9]', '', str(value).upper())


def colour_name(colour):
    """'red', 'blue', ... for a clearly coloured line; '' for black, grey and white."""
    if not colour or len(colour) != 3 or max(colour) - min(colour) < 0.25:
        return ''
    hue = colorsys.rgb_to_hsv(*colour)[0] * 360
    return next(name for limit, name in ((18, 'red'), (45, 'orange'), (70, 'yellow'), (165, 'green'), (200, 'cyan'),
                                         (262, 'blue'), (335, 'magenta'), (361, 'red')) if hue < limit)


def _shx(page):
    """Annotations that keep the text AutoCAD drew as line work (SHX fonts). Reviewers' comments are not drawing text."""
    return [((annot.info or {}).get('content') or '', tuple(annot.rect)) for annot in page.annots() or ()
            if 'SHX' in ((annot.info or {}).get('title') or '')]


def shx_texts(page):
    return [text.strip() for text, _box in _shx(page) if text.strip()]


def page_texts(page):
    """[(text, x, y, left edge)] of every text line, word and SHX text, as displayed."""
    matrix, shift = base._turn(page)
    found = [(line['bbox'], ''.join(span['text'] for span in line['spans']))
             for block in page.get_text('dict', flags=0)['blocks'] for line in block.get('lines', ())]
    found += [(word[:4], word[4]) for word in page.get_text('words')]
    found += [(box, text) for text, box in _shx(page)]
    out = []
    for (x0, y0, x1, y1), text in found:
        if text.strip():
            x, y = np.array([(x0 + x1) / 2, (y0 + y1) / 2]) @ matrix + shift
            (ax, _), (bx, _) = np.array([x0, y0]) @ matrix + shift, np.array([x1, y1]) @ matrix + shift
            out.append((text.strip(), float(x), float(y), float(min(ax, bx))))
    return out


def _clouds(page, arcs, outlines):
    """Arc numbers per separate cloud of one colour."""
    import cv2
    shape = int(page.rect.height) + 1, int(page.rect.width) + 1
    sheet = np.zeros(shape, 'uint8')
    cv2.polylines(sheet, [np.rint(line).astype('int32') for line in outlines], False, 1, 2)
    labels = cv2.connectedComponents(sheet)[1]
    groups = defaultdict(list)
    for index, line in enumerate(outlines):
        x, y = np.rint(line[len(line) // 2]).astype(int)
        if 0 <= y < shape[0] and 0 <= x < shape[1]:
            groups[labels[y, x]].append(index)
    groups.pop(0, None)
    return [group for group in groups.values() if len(group) >= MIN_CLOUD_ARCS]


class Sheet:
    """One drawing sheet: where its clouds are and which items are inside them."""

    def __init__(self, page, arcs, meaning, vector):
        edge = page.rect.width * base.DRAWING_AREA
        self.texts = [(compact(text), x, y) for text, x, y, _left in page_texts(page)]
        self.areas, self.kinds, self.vector = {}, set(), vector
        for colour, (rows, outlines) in arcs.items():
            kind = meaning.get(colour)
            if not kind:
                continue
            area = base.area_of(page, rows, outlines, [True] * len(rows))[0]
            self.areas[kind] = self.areas[kind] | area if kind in self.areas else area
            if any((a + b)[0] / 2 < edge for a, b, _side, _bulge in rows):
                self.kinds.add(kind)  # clouds round the notes or title block alone do not limit the sheet

    def has(self, choice):
        return bool(self.kinds & {choice, 'cloud'})

    def skip(self, choice):
        """Nothing to read on this sheet: it is line work and has no cloud of this kind at all."""
        return choice in ('revision', 'hold') and self.vector and not set(self.areas) & {choice, 'cloud'}

    def spots(self, tag):
        """[(x, y)] where this tag is printed, also when a bubble splits it ("PT" above "105BA")."""
        tag = compact(tag)
        if len(tag) < 3:
            return []
        found = [(x, y) for text, x, y in self.texts if tag in text and len(text) <= len(tag) + 12]
        if found:
            return found
        ends = [(text, x, y) for text, x, y in self.texts if text and tag.endswith(text) and text != tag]
        return [((x + ex) / 2, (y + ey) / 2) for text, x, y in self.texts if text and tag.startswith(text)
                for end, ex, ey in ends if text + end == tag and 0 < np.hypot(ex - x, ey - y) <= PAIR_GAP]

    def at(self, x, y):
        near = int(2 * base.SCALE)
        row, column = int(y * base.SCALE), int(x * base.SCALE)
        return {kind for kind, area in self.areas.items()
                if area[max(0, row - near):row + near + 1, max(0, column - near):column + near + 1].any()}

    def inside(self, tag):
        """Kinds of cloud this tag is printed in, or None when the tag is not readable as text here."""
        spots = self.spots(tag) if tag else []
        return set().union(*(self.at(x, y) for x, y in spots)) if spots else None

    def shaded_png(self, picture, clip, choice):
        """PNG of an RGB rendering of `clip` (displayed points) with the clouds of this choice shaded."""
        import cv2
        image = np.frombuffer(picture.samples, 'uint8').reshape(picture.height, picture.stride)[:, :picture.width * 3]
        image = image.reshape(picture.height, picture.width, 3).copy()
        for kind in (choice, 'cloud'):
            area = self.areas.get(kind)
            if area is None:
                continue
            x0, y0, x1, y1 = (int(value * base.SCALE) for value in clip)
            part = area[max(0, y0):y1, max(0, x0):x1]
            if part.size and part.any():
                mask = cv2.resize(part.astype('uint8'), (image.shape[1], image.shape[0]), interpolation=cv2.INTER_NEAREST) > 0
                image[mask] = (image[mask] * (np.array(SHADES[kind]) / 255)).astype('uint8')
        return cv2.imencode('.png', image[:, :, ::-1])[1].tobytes()


class FileClouds:
    """The clouds of one PDF. `kinds`: all kinds found; `notes`: what had to be assumed."""

    def __init__(self, pdf):
        self.pdf, self.notes, self._arcs, self._vector = pdf, [], [], []
        votes, used = defaultdict(Counter), set()
        for page in pdf:
            drawings = page.get_drawings()
            texts, kept = page_texts(page), {}
            colours = defaultdict(list)
            for path in drawings:
                name = colour_name(path.get('color') or path.get('fill'))
                if name:
                    colours[name].append(path)
            for name, paths in colours.items():
                found = base.arcs_of(page, paths)
                rows = []
                for cloud in _clouds(page, *found) if found[0] else ():
                    points = np.vstack([found[1][index] for index in cloud])
                    (x0, y0), (x1, y1) = points.min(axis=0), points.max(axis=0)
                    label = self._label(texts, x0, y0, x1, y1)
                    if label:
                        votes[name][label] += 1  # a legend sample or the scope note, not a part of the plant
                    else:
                        rows += cloud
                if rows:
                    used.add(name)
                    kept[name] = [found[0][index] for index in rows], [found[1][index] for index in rows]
            self._arcs.append(kept)
            self._vector.append(len(drawings) >= VECTOR_PATHS)
        self.meaning = {name: count.most_common(1)[0][0] for name, count in votes.items()}
        open_colours = sorted(used - set(self.meaning) - {'green'})  # green line work is normally not a cloud
        for name in open_colours:
            several = len(set(open_colours) | set(self.meaning)) > 1
            self.meaning[name] = ASSUMED.get(name, '') if several else 'cloud'
            if self.meaning[name]:
                self.notes.append(f'CHECK: the drawing does not say what its {name} clouds mean; taken as '
                                  f'{self.meaning[name] if several else "the clouds asked for"}')
        self.kinds = {self.meaning[name] for name in used if self.meaning.get(name)}

    @staticmethod
    def _label(texts, x0, y0, x1, y1):
        for text, x, y, left in texts:
            inside = x0 <= x <= x1 and y0 <= y <= y1
            beside = x1 - x0 < 250 and x1 - 5 <= left <= x1 + LABEL_GAP and y0 - 6 <= y <= y1 + 6
            if (inside or beside) and not _NOT_A_LABEL.search(text):
                for kind, pattern in _LABEL.items():
                    if pattern.search(text):
                        return kind
        return ''

    def sheet(self, number):
        """Sheet of a page (from 1). Built on request and not kept: a large sheet takes a lot of memory."""
        return Sheet(self.pdf[number - 1], self._arcs[number - 1], self.meaning, self._vector[number - 1])


def read(pdf):
    """FileClouds of an open PDF; None when it cannot be analysed (the action then goes on without clouds)."""
    try:
        return FileClouds(pdf)
    except Exception as exc:  # noqa: BLE001 - clouds are extra information, never a reason to fail
        logger.warning('Clouds could not be read: %s', exc)
        return None


# --------------------------------------------------------------------------- rows

def mark(row, kinds, whole=False):
    """Add one place of an item: the clouds it is in (None: unknown). whole: a sheet without any scope cloud."""
    clouds = row.setdefault('clouds', {'kinds': set(), 'unknown': True, 'whole': False})
    if kinds is not None:
        clouds['kinds'] |= kinds
        clouds['unknown'] = False
    clouds['whole'] |= whole


def label(row, choice='all'):
    """The text of the Cloud column."""
    clouds = row.get('clouds') or {'kinds': set(), 'unknown': True, 'whole': False}
    if clouds['kinds']:
        return ' + '.join(kind.capitalize() for kind in sorted(clouds['kinds'], key=list(SHADES).index))
    if clouds['whole'] and choice == 'scope':
        return 'No scope cloud on sheet'
    return 'Not located: check' if clouds['unknown'] else 'Outside'


def split(rows, choice, present):
    """(rows to list, rows outside the chosen clouds). `present`: kinds of cloud found in the whole set. An item that
    could not be located is kept and marked. In a set with scope clouds, a sheet without one is all new scope (piping
    team rule, as in Valve MTO). Without any cloud of this kind nothing is left out."""
    if choice == 'all' or not present & {choice, 'cloud'}:
        return rows, []
    inside, outside = [], []
    for row in rows:
        clouds = row.get('clouds')
        keep = not clouds or clouds['unknown'] or clouds['kinds'] & {choice, 'cloud'} or (choice == 'scope' and clouds['whole'])
        (inside if keep else outside).append(row)
    return inside, outside


def basis(choice, present):
    """Line for the 'Basis & Summary' sheet, or None when there is nothing to say."""
    if choice == 'all':
        return ['Clouds', f'Everything is listed. The Cloud column shows the cloud an item is in ({", ".join(sorted(present))}).'] if present else None
    if not present & {choice, 'cloud'}:
        return ['Clouds', f'CHECK: {CHOICES[choice]} was asked for, but no such cloud could be read. Nothing was left out.']
    return ['Clouds', f'{CHOICES[choice]}. Items outside are on the sheet "Outside clouds". "Not located: check" = the tag is not '
            'readable as text, so the engineer must confirm it.'
            + (' Sheets without any scope cloud are counted as all new scope.' if choice == 'scope' else '')]
