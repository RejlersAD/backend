"""Files for Claude the way Claude itself reads them: the original PDF (every page as text and picture) and images.

Claude shrinks each PDF page to a small picture, which is enough for reports but not for the symbols and small text of an
engineering drawing. Drawing sheets are therefore also sent as enlarged, overlapping sections.

Claude's own limits apply (pages, images and size of one request, and its context window). A file that does not fit is
given as far as it fits, its remaining pages as text, and the result says what was not seen.
"""
import base64
import io
import logging
import math
import zipfile
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

IMAGES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp', '.bmp': ''}
OFFICE_MEDIA = {'.docx': 'word/media/', '.pptx': 'ppt/media/', '.xlsx': 'xl/media/', '.xlsm': 'xl/media/'}
MAX_OFFICE_IMAGES = 60        # pictures taken from one Office file
MIN_OFFICE_IMAGE_SIDE = 200   # smaller ones are icons and logos
PAGE_IMAGE_TOKENS = 1568      # most a PDF page's picture can cost
SECTION_WIDTH, SECTION_HEIGHT = 2400, 1560  # pixels of one enlarged section (Claude reads up to 2,576 px and 4,784 tokens)
SECTION_OVERLAP = 0.04        # neighbouring sections share this much, so a symbol on the edge is whole in one of them
DRAWING_DPI = (140, 100)      # sharpness of the sections; the lower one when many sheets have to fit
MAX_SECTIONS = 550            # Claude takes at most 600 images in one request
LARGE_SHEET = 1250            # points: longer than A3 is a drawing sheet
A3_SHEET = 1000
CHARS_PER_TOKEN = 2.5         # engineering text (tags, numbers) uses more tokens than prose


def limits(large):
    """(pages, tokens, bytes) of files that one question may carry for this Claude model."""
    return ((600, getattr(settings, 'RADAI_CLAUDE_FILE_TOKENS', 880000), getattr(settings, 'RADAI_CLAUDE_FILE_BYTES', 80 * 1024 * 1024))
            if large else (90, 110000, 20 * 1024 * 1024))


def viewable(name):
    return Path(name).suffix.lower() in {'.pdf', *IMAGES}


def text_tokens(text):
    return int(len(text) / CHARS_PER_TOKEN) + 1


def _image_tokens(width, height):
    return min(4784, math.ceil(width / 28) * math.ceil(height / 28))


def _is_drawing(page):
    """A sheet whose detail is lost in a small picture: larger than A3, or an A3 sheet that is mostly linework or a scan."""
    side = max(page.rect.width, page.rect.height)
    if side > LARGE_SHEET:
        return True
    return side > A3_SHEET and (len(page.get_text()) < 1500 or len(page.read_contents() or b'') > 60000)


def _grid(page, dpi):
    return (max(1, math.ceil(page.rect.width / 72 * dpi / SECTION_WIDTH)),
            max(1, math.ceil(page.rect.height / 72 * dpi / SECTION_HEIGHT)))


def _sections(page, dpi):
    """(columns, rows, [jpeg]) of a sheet, left to right and top to bottom."""
    import pymupdf
    columns, rows = _grid(page, dpi)
    box, out = page.rect, []
    width, height = box.width / columns, box.height / rows
    for row in range(rows):
        for column in range(columns):
            clip = pymupdf.Rect(box.x0 + (column - SECTION_OVERLAP) * width, box.y0 + (row - SECTION_OVERLAP) * height,
                                box.x0 + (column + 1 + SECTION_OVERLAP) * width, box.y0 + (row + 1 + SECTION_OVERLAP) * height) & box
            zoom = min(2570 / clip.width, 2570 / clip.height, math.sqrt(4700 * 784 / (clip.width * clip.height)))
            out.append(page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False).tobytes('jpeg', jpg_quality=82))
    return columns, rows, out


def _picture(data, media_type='image/jpeg'):
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': media_type, 'data': base64.b64encode(data).decode('ascii')}}


def _text(value):
    return {'type': 'text', 'text': value}


def _image_blocks(data, label):
    """(blocks, tokens, bytes) of one image: whole, and in enlarged sections when it is larger than Claude can see at once."""
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(data)) as source:
        picture = ImageOps.exif_transpose(source).convert('RGB')
    columns, rows = math.ceil(picture.width / 2570), math.ceil(picture.height / 2570)
    if columns * rows == 1 and picture.width * picture.height > 4700 * 784 * 1.3:
        rows = 2
    if columns * rows > 9:  # a very large scan: bring it to a size nine sections can show
        picture = picture.resize([int(side * min(1, 7700 / max(picture.size))) for side in picture.size])
        columns, rows = math.ceil(picture.width / 2570), math.ceil(picture.height / 2570)
    crops = [picture]
    if columns * rows > 1:
        width, height = picture.width / columns, picture.height / rows
        crops += [picture.crop((int(max(0, (c - SECTION_OVERLAP) * width)), int(max(0, (r - SECTION_OVERLAP) * height)),
                                int(min(picture.width, (c + 1 + SECTION_OVERLAP) * width)),
                                int(min(picture.height, (r + 1 + SECTION_OVERLAP) * height))))
                  for r in range(rows) for c in range(columns)]
    blocks, tokens, size = [_text(label if len(crops) == 1 else
                                  f'{label}: first the whole picture, then {columns * rows} enlarged sections ({columns} across, '
                                  f'{rows} down; left to right, top to bottom; neighbours overlap)')], 0, 0
    for crop in crops:
        crop.thumbnail((2570, 2570))
        out = io.BytesIO()
        crop.save(out, 'JPEG', quality=88)
        blocks.append(_picture(out.getvalue()))
        tokens += _image_tokens(*crop.size)
        size += len(out.getvalue())
    return blocks, tokens, size


def _office_images(name, data):
    suffix = Path(name).suffix.lower()
    if suffix not in OFFICE_MEDIA:
        return []
    from PIL import Image
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = sorted((item for item in archive.infolist() if item.filename.startswith(OFFICE_MEDIA[suffix])
                          and Path(item.filename).suffix.lower() in IMAGES and item.file_size < 40 * 1024 * 1024),
                         key=lambda item: (len(item.filename), item.filename))
        for item in members:
            try:
                raw = archive.read(item)
                with Image.open(io.BytesIO(raw)) as picture:
                    big = min(picture.size) >= MIN_OFFICE_IMAGE_SIDE
            except Exception:  # noqa: BLE001 - one unreadable picture must not lose the others
                continue
            if big:
                out.append(raw)
            if len(out) >= MAX_OFFICE_IMAGES:
                break
    return out


def visual_files(files, *, large=True, reserved_tokens=0):
    """(blocks, results) for Claude. `files`: [{'key', 'name', 'label', 'load': callable, 'parts': [(location, text)]}].

    results[key] = {'total', 'read', 'seen', 'enlarged'}: pages of the file, pages given in any form, pages given as a
    picture and sheets given enlarged. A key that is missing was not handled here, so its text has to be given instead.
    """
    import pymupdf
    max_pages, max_tokens, max_bytes = limits(large)
    room = max(0, max_tokens - reserved_tokens)
    blocks, results, opened, extra = [], {}, [], []
    used_bytes = sections_used = 0
    for item in files:
        suffix = Path(item['name']).suffix.lower()
        if suffix != '.pdf' and suffix not in IMAGES and suffix not in OFFICE_MEDIA:
            continue
        data = item['load']()
        if not data:
            continue
        try:
            if suffix in IMAGES:
                made, tokens, size = _image_blocks(data, f"IMAGE {item['label']}")
                if tokens <= room and used_bytes + size <= max_bytes:
                    blocks += made
                    room, used_bytes = room - tokens, used_bytes + size
                    results[item['key']] = {'total': 1, 'read': 1, 'seen': 1, 'enlarged': int(len(made) > 2)}
            elif suffix == '.pdf':
                document = pymupdf.open(stream=data, filetype='pdf')
                if document.needs_pass or not len(document):
                    continue
                opened.append((item, data, document))
            else:
                extra.append((item, _office_images(item['name'], data)))
        except Exception as exc:  # noqa: BLE001 - its text is still given
            logger.info('Could not prepare %s for viewing: %s', item['key'], type(exc).__name__)
    pages_left, plans = max_pages, []
    for item, data, document in opened:
        count = 0
        for page in document:
            cost = PAGE_IMAGE_TOKENS + text_tokens(page.get_text())
            if count >= pages_left or cost > room:
                break
            count, room = count + 1, room - cost
        locked = bool((document.metadata or {}).get('encryption'))
        if count and (count < len(document) or locked):
            part = pymupdf.open()
            part.insert_pdf(document, from_page=0, to_page=count - 1)
            data = part.tobytes(garbage=3, deflate=True)
        if count and used_bytes + len(data) > max_bytes:
            count = 0
        if count:
            used_bytes += len(data)
            pages_left -= count
        plans.append((item, data, document, count))
    sheets = {item['key']: [index for index in range(count) if _is_drawing(document[index])] for item, _data, document, count in plans}

    def cost_of(dpi):
        grids = [_grid(document[index], dpi) for item, _data, document, _count in plans for index in sheets[item['key']]]
        number = sum(columns * rows for columns, rows in grids)
        return number, number * 4784
    dpi = next((value for value in DRAWING_DPI if cost_of(value)[0] <= MAX_SECTIONS and cost_of(value)[1] <= room), DRAWING_DPI[-1])
    for item, data, document, count in plans:
        total, label = len(document), item['label']
        result = {'total': total, 'read': count, 'seen': count, 'enlarged': 0, 'drawings': len(sheets[item['key']])}
        if count:
            blocks.append({'type': 'document', 'title': label[:200],
                           'source': {'type': 'base64', 'media_type': 'application/pdf', 'data': base64.b64encode(data).decode('ascii')}})
        for index in sheets[item['key']]:
            columns, rows = _grid(document[index], dpi)
            if columns * rows * 4784 > room or sections_used + columns * rows > MAX_SECTIONS:
                break
            columns, rows, pictures = _sections(document[index], dpi)
            size = sum(len(picture) for picture in pictures)
            if used_bytes + size > max_bytes:
                break
            blocks.append(_text(f'ENLARGED SHEET {label} page {index + 1}: {columns * rows} sections ({columns} across, {rows} '
                                'down; left to right, top to bottom; neighbours overlap, so count an item on an edge once)'))
            blocks += [_picture(picture) for picture in pictures]
            room, used_bytes, sections_used = room - columns * rows * 4784, used_bytes + size, sections_used + len(pictures)
            result['enlarged'] += 1
        if count < total:  # the pages Claude cannot take as pictures are given as text
            lines = []
            for index in range(count, total):
                text = f'[{label} page {index + 1}] {document[index].get_text().strip()}'
                if text_tokens(text) > room:
                    break
                room -= text_tokens(text)
                lines.append(text)
                result['read'] += 1
            if lines:
                blocks.append(_text('\n\n'.join(lines)))
        if result['read']:
            results[item['key']] = result
        document.close()
    for item, pictures in extra:
        for number, raw in enumerate(pictures, start=1):
            made, tokens, size = _image_blocks(raw, f"PICTURE {number} inside {item['label']}")
            if tokens > room or used_bytes + size > max_bytes:
                break
            blocks += made
            room, used_bytes = room - tokens, used_bytes + size
    return blocks, results


def visual_note(results, names):
    """What the model is told about the files it can see."""
    if not results:
        return ''
    note = (' The files in the ATTACHED FILES message are the originals: read the text, tables, symbols, diagrams, title '
            'blocks, legends, clouds and handwriting on every page. For drawings use the enlarged sections, compare symbols '
            'with the legend, and say when something cannot be read instead of guessing. Cite the file and page. Extract '
            'everything that was asked for: do not shorten a list or stop at examples. ')
    for key, row in results.items():
        if row['seen'] < row['total']:
            note += (f" {names[key]}: pages 1 to {row['seen']} are supplied as pictures and text"
                     + (f", then up to page {row['read']} as text only" if row['read'] > row['seen'] else '')
                     + f", of {row['total']} pages; say so in the answer.")
        if row.get('drawings', 0) > row['enlarged']:
            note += (f" {names[key]}: only {row['enlarged']} of {row['drawings']} drawing sheets are enlarged; small symbols on the "
                     'others may not be readable, so say which sheets need a separate question.')
    return note
