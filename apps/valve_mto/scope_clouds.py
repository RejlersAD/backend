"""Which part of a P&ID sheet is inside the coloured scope clouds ("cloud portion denotes scope of work").

Read from the PDF's vector line work, without AI. A cloud is a chain of small arcs that bulge outwards, so each arc
says which of its two sides is inside. This also works for the long corridors drawn around pipe runs, for clouds
inside clouds and for areas a corridor happens to surround. Blue revision clouds and green (mothballed) line work
are other colours and are ignored. Scanned sheets and black clouds give no answer (None): scope stays to be checked.

A cloud is not always a new valve: isolation points (IP-nnn, "existing valve shall be closed and spectacle blind
inserted") are clouded too. The nearest mark in the cloud decides: an IP, or a NOTE saying the valve shall be
closed, means an existing valve; a tie-in point (TP-nnn) or no mark means a new one.
"""
import re

import numpy as np

SCALE = 2.0                  # raster pixels per PDF point
DRAWING_AREA = 0.81          # the title block, notes and legend to the right of this are not plant
MIN_ARCS = 8                 # fewer red arcs than this in the drawing area is not a scope cloud
ARC_SIZE = (3.0, 45.0)       # chord of one arc, in points
PROBE = 3.0                  # how far from an arc its two sides are sampled, in points
WALLS = (3, 7, 13, 21)       # line widths in pixels: a cloud with a gap closes at one of the wider ones
STRIP = 8.0                  # depth of the strip filled along an outline that never closes, in points
AGREE = 0.8                  # share of the arcs around an area that must say "inside"
NEAR_MARK = 90.0             # a cloud round just a valve belongs to the TP/IP within this distance, in points


CLOSED_NOTE = re.compile(r'\b(\d+)\.\s+(?:EXISTING\s+)?VALVES?\s+SHALL\s+BE\s+CLOSED', re.I)


def is_scope_colour(colour):
    return bool(colour) and len(colour) == 3 and colour[0] > 0.7 and max(colour[1:]) < 0.35


def _arc(points):
    """(chord start, chord end, unit vector to the bulging side) of one arc, or None if it is not an arc."""
    centre = points.mean(axis=0)
    first = points[np.argmax(((points - centre) ** 2).sum(axis=1))]
    second = points[np.argmax(((points - first) ** 2).sum(axis=1))]
    chord = second - first
    length = float(np.hypot(*chord))
    if not ARC_SIZE[0] <= length <= ARC_SIZE[1]:
        return None
    normal = np.array([-chord[1], chord[0]]) / length
    offsets = (points - (first + second) / 2) @ normal
    bulge = offsets.max() if offsets.max() > -offsets.min() else offsets.min()
    if abs(bulge) < 0.12 * length:
        return None  # a straight line
    return first, second, normal * np.sign(bulge), abs(bulge)


def _pieces(path):
    """Point lists of a path: one for a filled arc outline, one per curve for a stroked cloud (one arc drawn as two
    curves stays one)."""
    curves = [item for item in path['items'] if item[0] == 'c']
    if curves:
        t, lines = np.linspace(0, 1, 9)[:, None], []
        for _kind, a, b, c, d in curves:
            a, b, c, d = (np.array([p.x, p.y]) for p in (a, b, c, d))
            lines.append((1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * b + 3 * (1 - t) * t ** 2 * c + t ** 3 * d)
        yield from [np.vstack(lines)] if len(lines) == 2 and np.allclose(lines[0][-1], lines[1][0], atol=0.1) else lines
        return
    points = [(p.x, p.y) for item in path['items'] if item[0] == 'l' for p in item[1:3]]
    if len(points) >= 8:
        yield np.array(points)


def _marks(page):
    """[(x, y, 'TP' or 'IP')] as displayed, from the text layer and AutoCAD's SHX text annotations.
    A reference to a note that says the valve shall be closed counts as 'IP'."""
    found = [(word[:4], word[4]) for word in page.get_text('words')]
    found += [(line['bbox'], ''.join(span['text'] for span in line['spans']))  # 'NOTE 5' is two words
              for block in page.get_text('dict', flags=0)['blocks'] for line in block.get('lines', ())]
    closed = set(CLOSED_NOTE.findall(page.get_text('text')))
    found += [(annot.rect, (annot.info or {}).get('content') or '') for annot in page.annots() or ()]
    for _box, text in found:
        closed.update(CLOSED_NOTE.findall(text))
    marks = []
    for box, text in found:
        match = re.fullmatch(r'(TP|IP)(?:[-\s]*\d+\w*)?', text.strip(), re.I)
        note = re.fullmatch(r'NOTES?[-\s]*(\d[\d\s,&]*)', text.strip(), re.I)
        if match or (note and closed & set(re.findall(r'\d+', note[1]))):
            x0, y0, x1, y1 = box
            x, y = np.array([(x0 + x1) / 2, (y0 + y1) / 2]) @ _turn(page)[0] + _turn(page)[1]
            marks.append((float(x), float(y), match[1].upper() if match else 'IP'))
    return marks


def _turn(page):
    m = page.rotation_matrix
    return np.array([[m.a, m.b], [m.c, m.d]]), np.array([m.e, m.f])


def arcs_of(page, paths):
    """(arcs, their outlines in points as displayed) of these paths."""
    matrix, shift = _turn(page)
    arcs, outlines = [], []
    for path in paths:
        for points in _pieces(path):
            points = points @ matrix + shift
            arc = _arc(points)
            if arc:  # arcs right of the drawing area still close clouds that end at its edge
                arcs.append(arc)
                outlines.append(points)
    return arcs, outlines


def _arcs(page, drawings=None):
    """(arcs, outlines, which arcs are in the drawing area) of the scope clouds; None: no scope cloud."""
    arcs, outlines = arcs_of(page, (path for path in (page.get_drawings() if drawings is None else drawings)
                                    if is_scope_colour(path.get('color') or path.get('fill'))))
    edge = page.rect.width * DRAWING_AREA
    arcs_inside = [(a + b)[0] / 2 < edge for a, b, _side, _bulge in arcs]
    return (arcs, outlines, arcs_inside) if sum(arcs_inside) >= MIN_ARCS else None


def count_clouds(page, drawings=None):
    """Number of separate scope clouds in the drawing area (quick, for the upload summary)."""
    import cv2
    found = _arcs(page, drawings)
    if not found:
        return 0
    sheet = np.zeros((int(page.rect.height) + 1, int(page.rect.width) + 1), 'uint8')
    cv2.polylines(sheet, [np.rint(line).astype('int32') for line, ok in zip(found[1], found[2]) if ok], False, 1, 2)
    return cv2.connectedComponents(sheet)[0] - 1


def _area(page):
    """(boolean array True inside the clouds, share of the arcs whose inside was found), or None: no scope cloud."""
    found = _arcs(page)
    if not found:
        return None
    area, traced = area_of(page, *found)
    area[:, int(page.rect.width * DRAWING_AREA * SCALE) + 1:] = False
    return area, traced


def area_of(page, arcs, outlines, arcs_inside):
    """(boolean array True inside these clouds, share of the counted arcs whose inside was found)."""
    import cv2
    outlines = [np.rint(line * SCALE).astype('int32') for line in outlines]
    shape = int(page.rect.height * SCALE) + 1, int(page.rect.width * SCALE) + 1
    area = np.zeros(shape, 'uint8')
    for width in WALLS:
        walls = np.full(shape, 255, 'uint8')
        cv2.polylines(walls, outlines, False, 0, width)
        count, labels = cv2.connectedComponents(walls, connectivity=4)
        votes = np.zeros((count, 2))
        for first, second, side, bulge in arcs:
            reach = PROBE + width / 2 / SCALE
            for vote, step in ((1, -reach), (0, bulge + reach)):
                x, y = np.rint(((first + second) / 2 + side * step) * SCALE).astype(int)
                if 0 <= y < shape[0] and 0 <= x < shape[1]:
                    votes[labels[y, x], vote] += 1
        inside = (votes[:, 1] >= 3) & (votes[:, 1] >= AGREE * votes.sum(axis=1))
        inside[0] = inside[labels[0, 0]] = False  # the walls themselves, and the sheet border
        area |= cv2.dilate(inside[labels].astype('uint8'), np.ones((width + 2, width + 2), 'uint8'))
    open_arcs = []
    for ok, (first, second, side, _bulge) in zip(arcs_inside, arcs):
        x, y = np.rint(((first + second) / 2 - side * PROBE) * SCALE).astype(int)
        if ok and not (0 <= y < shape[0] and 0 <= x < shape[1] and area[y, x]):
            open_arcs.append(np.rint(np.array([first, second, second - side * STRIP, first - side * STRIP]) * SCALE))
    for strip in open_arcs:  # an outline left open: only the strip along it is certain
        cv2.fillConvexPoly(area, strip.astype('int32'), 1)
    return area.astype(bool), 1 - len(open_arcs) / sum(arcs_inside)


class SheetScope:
    """The scope clouds of one sheet. `traced`: share (0-1) of the cloud outline whose inside could be found."""

    def __init__(self, area, traced, marks):
        import cv2
        self.area, self.traced = area, traced
        self.count, self._labels, stats, _centres = cv2.connectedComponentsWithStats(area.astype('uint8'))
        self._boxes = stats
        self._marks = [(x, y, kind, self._piece(x, y, 6)) for x, y, kind in marks
                       if x < area.shape[1] / SCALE * DRAWING_AREA]

    def _piece(self, x, y, near):
        """The cloud at this point (or within `near` points of it); 0 when outside."""
        x, y, near = int(x * SCALE), int(y * SCALE), int(near * SCALE)
        if x < 0 or y < 0:
            return 0
        patch = self._labels[max(0, y - near):y + near + 1, max(0, x - near):x + near + 1]
        found = patch[patch > 0]
        return int(np.bincount(found).argmax()) if found.size else 0

    def status(self, box):
        """'new', 'existing' (isolation point) or 'outside' for a valve's box in points, as displayed."""
        x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        piece = self._piece(x, y, 2)
        if not piece:
            return 'outside'
        kinds = {kind for _x, _y, kind, where in self._marks if where == piece}
        if kinds == {'IP'}:
            return 'existing'
        alone = not kinds and max(self._boxes[piece][2:4]) <= NEAR_MARK * SCALE
        if len(kinds) == 2 or alone:
            near = [(np.hypot(mx - x, my - y), kind) for mx, my, kind, where in self._marks if alone or where == piece]
            away, kind = min(near, default=(NEAR_MARK + 1, ''))
            if away <= NEAR_MARK and kind == 'IP':
                return 'existing'
        return 'new'


def is_legend(page):
    """Is this the project's "LEGENDS AND SYMBOLS" sheet, by its title block (bottom right)? Its valves are examples."""
    matrix, shift = _turn(page)
    found = [(word[:4], word[4]) for word in page.get_text('words')]
    found += [(annot.rect, (annot.info or {}).get('content') or '') for annot in page.annots() or ()]
    title = []
    for (x0, y0, x1, y1), text in found:
        x, y = np.array([(x0 + x1) / 2, (y0 + y1) / 2]) @ matrix + shift
        if x > page.rect.width * 0.7 and y > page.rect.height * 0.8:
            title.append(text)
    return bool(re.search(r'\b(?:LEGENDS?\s+(?:AND|&)\s+SYMBOLS?|SYMBOLS?\s+(?:AND|&)\s+LEGENDS?)\b', ' '.join(title), re.I))


def read_sheet(page):
    """SheetScope of a page, or None when it has no (readable) scope cloud in the drawing area."""
    found = _area(page)
    return SheetScope(*found, _marks(page)) if found else None
