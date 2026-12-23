"""PDF work for e-signature: inspection, page images, field auto-placement, final stamping and the certificate.

Coordinates of fields are PDF points in the page *as displayed* (rotation applied), measured from the top-left corner.
Stamping converts them back into each page's own coordinate space, so rotated and offset pages are handled.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import os
import re
import subprocess
import tempfile
import threading
import zoneinfo
from pathlib import Path

from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.errors import PdfReadError
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

MAX_PAGES = 200
INK = colors.HexColor('#1D2B64')
MUTED = colors.HexColor('#5B6475')

_FONT_DIRS = ('/usr/share/fonts/truetype/liberation2', '/usr/share/fonts/truetype/liberation')
_fonts = None


def fonts():
    """Regular/bold TrueType fonts with wide Latin coverage; Helvetica only if none is installed."""
    global _fonts
    if _fonts is None:
        _fonts = ('Helvetica', 'Helvetica-Bold')
        for folder in _FONT_DIRS:
            regular, bold = Path(folder) / 'LiberationSans-Regular.ttf', Path(folder) / 'LiberationSans-Bold.ttf'
            if regular.is_file() and bold.is_file():
                pdfmetrics.registerFont(TTFont('TFSCSans', str(regular)))
                pdfmetrics.registerFont(TTFont('TFSCSans-Bold', str(bold)))
                _fonts = ('TFSCSans', 'TFSCSans-Bold')
                break
    return _fonts


def _safe_text(value: str, font: str) -> str:
    text = ''.join(ch for ch in str(value) if ch in ' \n' or ch.isprintable())
    if font.startswith('Helvetica'):
        text = text.encode('latin-1', 'replace').decode('latin-1')
    return text


# ------------------------------------------------------------------ inspection and page images
def _opens_without_password(reader) -> bool:
    """A PDF with only an owner ("permissions") password opens for everyone without asking: it is not really locked."""
    try:
        return bool(reader.decrypt(''))
    except Exception:  # noqa: BLE001  (unsupported encryption: treat as locked)
        return False


def normalize(raw: bytes) -> bytes:
    """The PDF as stored for an envelope: without encryption, and with each page's media box equal to what viewers show.

    A PDF can show less than its full page (a "crop box"). Viewers show the crop box; the field editor, the signing page and
    the stamps work on the media box. Making the two the same keeps every field and the Envelope ID line where people see them.
    A PDF that needs neither change is returned as it is, byte for byte.
    """
    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
        unlocked = False
        if reader.is_encrypted:
            if not _opens_without_password(reader):
                return raw
            unlocked = True
        cropped = False
        for page in reader.pages:
            media, crop = page.mediabox, page.cropbox
            if any(abs(float(a) - float(b)) > 0.5 for a, b in zip((media.left, media.bottom, media.right, media.top), (crop.left, crop.bottom, crop.right, crop.top))):
                cropped = True
                break
        if not cropped and not unlocked:
            return raw
        writer = PdfWriter()
        for page in reader.pages:
            crop = page.cropbox
            box = [float(crop.left), float(crop.bottom), float(crop.right), float(crop.top)]
            writer.add_page(page)
            added = writer.pages[-1]
            for name in ('/MediaBox', '/CropBox', '/TrimBox', '/BleedBox', '/ArtBox'):
                if name == '/MediaBox' or name in added:
                    from pypdf.generic import ArrayObject, FloatObject
                    from pypdf.generic import NameObject as _Name
                    added[_Name(name)] = ArrayObject([FloatObject(v) for v in box])
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except ValueError:
        raise
    except Exception:  # noqa: BLE001  (leave an unusual file to inspect(), which reports it properly)
        return raw


def inspect(raw: bytes) -> list[list[float]]:
    """Validate a PDF and return [[width, height, rotation], ...] of each page as displayed."""
    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
        if reader.is_encrypted and not _opens_without_password(reader):
            raise ValueError('This PDF is password-protected. Remove the password and upload it again.')
        count = len(reader.pages)
        if not 1 <= count <= MAX_PAGES:
            raise ValueError(f'A document must have between 1 and {MAX_PAGES} pages.')
        sizes = []
        for page in reader.pages:
            box = page.mediabox
            width, height = float(box.width), float(box.height)
            rotation = int(page.rotation or 0) % 360
            if rotation not in (0, 90, 180, 270):
                raise ValueError('A page has an unsupported rotation.')
            if not (36 <= width <= 5000 and 36 <= height <= 5000):
                raise ValueError('A page has an unsupported size.')
            sizes.append([round(height, 2), round(width, 2), rotation] if rotation in (90, 270) else [round(width, 2), round(height, 2), rotation])
        return sizes
    except ValueError:
        raise
    except (PdfReadError, KeyError, TypeError, AttributeError, OSError) as exc:
        raise ValueError('This file is not a readable PDF.') from exc


def render_page(raw: bytes, page: int, dpi: int, cache: Path | None = None) -> bytes:
    """PNG of one page (poppler's pdftoppm), cached on disk when a cache path is given."""
    if cache and cache.is_file():
        return cache.read_bytes()
    tool = os.getenv('PDFTOPPM_BIN', 'pdftoppm')
    with tempfile.TemporaryDirectory(prefix='tfsc-page-') as folder:
        source = Path(folder) / 'in.pdf'
        source.write_bytes(raw)
        try:
            result = subprocess.run([tool, '-f', str(page), '-l', str(page), '-r', str(dpi), '-png', '-singlefile', str(source), str(Path(folder) / 'out')],
                                    capture_output=True, timeout=60)
        except FileNotFoundError:
            raise RuntimeError('The page renderer (poppler-utils) is not installed on this server.') from None
        except subprocess.TimeoutExpired:
            raise RuntimeError('This page took too long to display.') from None
        out = Path(folder) / 'out.png'
        if result.returncode or not out.is_file():
            raise RuntimeError('This page could not be displayed.')
        png = out.read_bytes()
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        temp = cache.with_suffix('.tmp')
        temp.write_bytes(png)
        temp.replace(cache)
    return png


_render_locks: dict[str, threading.Lock] = {}
_render_guard = threading.Lock()


def render_pages(raw: bytes, first: int, last: int, dpi: int, folder: Path) -> bytes:
    """PNG of page `first`; pages first..last are drawn by one run of the renderer and kept in `folder` (<page>.png)."""
    with _render_guard:
        lock = _render_locks.setdefault(str(folder), threading.Lock())
    with lock:          # two people opening the same new document draw it once
        wanted = folder / f'{first}.png'
        if wanted.is_file():
            return wanted.read_bytes()
        tool = os.getenv('PDFTOPPM_BIN', 'pdftoppm')
        with tempfile.TemporaryDirectory(prefix='tfsc-page-') as work:
            source = Path(work) / 'in.pdf'
            source.write_bytes(raw)
            try:
                result = subprocess.run([tool, '-f', str(first), '-l', str(last), '-r', str(dpi), '-png', str(source), str(Path(work) / 'p')], capture_output=True, timeout=90)
            except FileNotFoundError:
                raise RuntimeError('The page renderer (poppler-utils) is not installed on this server.') from None
            except subprocess.TimeoutExpired:
                raise RuntimeError('This page took too long to display.') from None
            made = {}
            for path in Path(work).glob('p-*.png'):
                try:
                    made[int(path.stem.rsplit('-', 1)[1])] = path
                except ValueError:
                    continue
            if result.returncode or first not in made:
                raise RuntimeError('This page could not be displayed.')
            folder.mkdir(parents=True, exist_ok=True)
            png = made[first].read_bytes()
            for number, path in made.items():
                target = folder / f'{number}.png'
                if not target.is_file():
                    temp = target.with_suffix(f'.{os.getpid()}.tmp')
                    temp.write_bytes(path.read_bytes())
                    temp.replace(target)
        with _render_guard:
            _render_locks.pop(str(folder), None)
        return png


# ------------------------------------------------------------------ automatic field placement for generated agreements
def _spans(page) -> list[tuple[float, float, str]]:
    spans = []

    def visit(text, cm, tm, font, size):
        if text.strip():
            a, b, c, d, e, f = tm
            A, B, C, D, E, F = cm
            spans.append((e * A + f * C + E, e * B + f * D + F, text.strip()))
    page.extract_text(visitor_text=visit)
    return spans


def execution_anchors(raw: bytes) -> dict | None:
    """Find the signature table of a generated agreement: the last page with two "Signature:" labels.

    Returns {'page': n, 'company': {...}, 'client': {...}} with each label's left x, baseline (display space, from the
    top) and the text after the label, or None when the layout is not one this application generated.
    """
    reader = PdfReader(io.BytesIO(raw), strict=False)
    for index in range(len(reader.pages) - 1, max(-1, len(reader.pages) - 4), -1):
        page = reader.pages[index]
        if int(page.rotation or 0) % 360:
            continue
        height = float(page.mediabox.height)
        bottom = float(page.mediabox.bottom)
        spans = _spans(page)
        labels = [s for s in spans if s[2].startswith('Signature:')]
        pairs = [(a, b) for a in labels for b in labels if a[0] < b[0] - 50 and abs(a[1] - b[1]) < 1]
        if not pairs:
            continue
        left, right = min(pairs, key=lambda pair: pair[0][1])  # the lowest pair on the page is the signature table
        company_x, client_x, baseline = left[0], right[0], left[1]
        sides = {}
        for side, x in (('company', company_x), ('client', client_x)):
            found = {}
            for sx, sy, text in spans:
                if abs(sx - x) > 2 or sy > baseline + 1 or sy < baseline - 160:
                    continue
                for key, label in (('signature', 'Signature:'), ('name', 'Name:'), ('title', 'Title:'), ('date', 'Date:')):
                    if text.startswith(label) and key not in found:
                        rest = text[len(label):].strip()
                        found[key] = {'x': sx, 'baseline': height - (sy - bottom), 'label': label, 'blank': not rest.strip('_ ')}
            if {'signature', 'date'} <= set(found):
                sides[side] = found
        if {'company', 'client'} <= set(sides):
            return {'page': index + 1, **sides}
    return None


def label_width(label: str, size: float = 11) -> float:
    return pdfmetrics.stringWidth(label + ' ', 'Times-Roman', size)


def placement(anchor: dict, kind: str) -> dict:
    """Field box beside a signature-table label (display space)."""
    x = anchor['x'] + label_width(anchor['label']) + 2
    base = anchor['baseline']
    if kind == 'signature':
        return {'x': round(x, 1), 'y': round(base - 46, 1), 'w': 170.0, 'h': 42.0}
    return {'x': round(x, 1), 'y': round(base - 13, 1), 'w': 150.0, 'h': 16.0}


def fee_option_spots(raw: bytes, prefix: str = 'Fee option selected by Client for') -> list[dict]:
    """Where a Services Agreement asks the client to mark the fee option they accept: one line per service that offers
    several options ("Fee option selected by Client for <service>: ______"). Display space, like execution_anchors."""
    reader = PdfReader(io.BytesIO(raw), strict=False)
    out = []
    for index, page in enumerate(reader.pages):
        if int(page.rotation or 0) % 360:
            continue
        height, bottom = float(page.mediabox.height), float(page.mediabox.bottom)
        width = float(page.mediabox.width)
        spans = _spans(page)
        for sx, sy, text in spans:
            if not text.startswith(prefix):
                continue
            label = text.split(':', 1)[0] + ':'
            service = label[len(prefix):].strip(' :')
            x = sx + label_width(label) + 2
            base = height - (sy - bottom)
            if x + 150 > width - 36:          # the blank wrapped onto the next line
                x, base = sx, base + 15
            out.append({'page': index + 1, 'service': service, 'box': {'x': round(x, 1), 'y': round(base - 13, 1), 'w': 150.0, 'h': 16.0}})
    return out


# ------------------------------------------------------------------ suggested fields for any document
# Labels that mark where a signer acts. A label counts when its line is short and leaves room to fill in (a colon, a run of
# underscores, or nothing after it); "Name: Naeem Abbas" is already filled and is skipped.
_LABELS = (
    ('signature', re.compile(r"(?:(?:client|customer|provider|company|authori[sz]ed|recipient|signer|patient|employee|member|witness|owner)(?:'s)?\s+)?"
                             r"(?:signature|sign\s+here|signed\s+by)\b", re.I)),
    ('initials', re.compile(r'(?:(?:client|customer)(?:\'s)?\s+)?initials?\b', re.I)),
    ('name', re.compile(r'(?:(?:print(?:ed)?|full|typed)\s+)?name\b', re.I)),
    ('title', re.compile(r'(?:title|position|designation)\b', re.I)),
    ('date_signed', re.compile(r'(?:date(?:\s+signed)?|signed\s+on)\b', re.I)),
)
FIELD_BOX = {'signature': (170.0, 40.0), 'initials': (52.0, 24.0), 'name': (150.0, 15.0), 'title': (150.0, 15.0), 'date_signed': (110.0, 15.0)}
INITIALS = FIELD_BOX['initials']


def _text_boxes(page) -> list[dict]:
    """Lines of text in display space (from the top): x, top, right, baseline, size and text. Widths are estimates."""
    height, bottom, left = float(page.mediabox.height), float(page.mediabox.bottom), float(page.mediabox.left)
    out = []

    def visit(text, cm, tm, font, size):
        text = text.strip()
        if not text:
            return
        a, b, c, d, e, f = tm
        A, B, C, D, E, F = cm
        x, y = e * A + f * C + E, e * B + f * D + F
        scale = (abs(a * A + b * C) or 1.0)
        fs = max(4.0, min(72.0, float(size or 11) * scale))
        width = pdfmetrics.stringWidth(text.encode('latin-1', 'replace').decode('latin-1'), 'Helvetica', fs)
        base = height - (y - bottom)
        out.append({'x': x - left, 'right': x - left + width, 'top': base - fs * 0.85, 'base': base, 'size': fs, 'text': text})
    page.extract_text(visitor_text=visit)
    return out


def _overlaps(box: dict, lines: list[dict], pad: float = 3) -> bool:
    for t in lines:
        if box['x'] - pad < t['right'] and t['x'] < box['x'] + box['w'] + pad and box['y'] - pad < t['base'] + t['size'] * 0.25 and t['top'] < box['y'] + box['h'] + pad:
            return True
    return False


def _label(text: str):
    """(kind, label length, blank) when the line starts with a signing label."""
    clean = text.strip()
    if len(clean) > 70:
        return None
    for kind, pattern in _LABELS:
        m = pattern.match(clean)
        if not m:
            continue
        rest = clean[m.end():]
        if rest[:1] not in ('', ':', '_', ' ', '.', '-'):
            return None
        after = rest.lstrip(' :.-')
        blank = not after.strip('_ ')
        if not blank and not (':' in rest[:3] or '_' in rest):
            return None             # body text that merely starts with "Date" or "Name"
        return kind, m.end() + (len(rest) - len(rest.lstrip(' :.-'))), blank
    return None


def _field_at(kind: str, line: dict, label_len: int, page_w: float) -> dict:
    w, h = FIELD_BOX[kind]
    label = line['text'][:label_len]
    x = line['x'] + pdfmetrics.stringWidth(label.encode('latin-1', 'replace').decode('latin-1') + ' ', 'Helvetica', line['size']) + 2
    if x + w > page_w - 18:
        w = max(min(w, 80.0), page_w - 18 - x)
    y = line['base'] - h + (2 if kind == 'signature' else 3)
    return {'kind': kind, 'x': round(x, 1), 'y': round(y, 1), 'w': round(w, 1), 'h': h}


def _page_number(lines: list[dict], height: float) -> dict | None:
    for t in lines:
        if t['base'] > height * 0.8 and re.match(r'page\b', t['text'], re.I):
            return t
    return None


INK_DPI = 36
INK_PAGES = 80


def page_ink(raw: bytes, count: int) -> dict:
    """{page number: greyscale image at INK_DPI} for the first pages: what is drawn on them (logos, letterhead bands, lines,
    stamps), which the text layer does not show. Empty when the renderer is not available: then only text is avoided."""
    from PIL import Image as PILImage
    count = min(count, INK_PAGES)
    if count < 1:
        return {}
    tool = os.getenv('PDFTOPPM_BIN', 'pdftoppm')
    try:
        with tempfile.TemporaryDirectory(prefix='tfsc-ink-') as work:
            source = Path(work) / 'in.pdf'
            source.write_bytes(raw)
            result = subprocess.run([tool, '-f', '1', '-l', str(count), '-r', str(INK_DPI), '-gray', str(source), str(Path(work) / 'p')], capture_output=True, timeout=90)
            if result.returncode:
                return {}
            out = {}
            for path in Path(work).glob('p-*.pgm'):
                with PILImage.open(path) as im:
                    out[int(path.stem.rsplit('-', 1)[1])] = im.convert('L').copy()
            return out
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def _inked(image, size: list[float], box: dict, pad: float = 4) -> bool:
    """True when anything is drawn under the box (or within `pad` points of it)."""
    if image is None:
        return False
    k = image.width / size[0]
    area = (max(0, int((box['x'] - pad) * k)), max(0, int((box['y'] - pad) * k)),
            min(image.width, int((box['x'] + box['w'] + pad) * k) + 1), min(image.height, int((box['y'] + box['h'] + pad) * k) + 1))
    if area[2] <= area[0] or area[3] <= area[1]:
        return True
    return image.crop(area).getextrema()[0] < 225


def initials_spot(page, size: list[float], lines: list[dict], generated: bool, slot: int = 0, ink=None) -> dict:
    """A free spot for one signer's initials on a page, never on the letterhead.

    Agreements generated here (and recognized copies of them): in the band between the body text and the footer, on the side
    away from the page counter. Every other document, and whenever that band is not clear: the lowest spot, bottom right
    first, where nothing is written or drawn (text, letterhead artwork, logos, lines), so the initials sit in the clear band
    just above a footer, never on it."""
    width, height = size[0], size[1]
    w, h = INITIALS

    def free(box):
        return not _overlaps(box, lines) and not _inked(ink, size, box)
    if generated:
        number = _page_number(lines, height)
        if number:
            body = [t for t in lines if t['base'] < number['base'] - 4]
            lowest = max((t['base'] for t in body), default=height * 0.75)
            left = min((t['x'] for t in body), default=54.0)
            bottom = number['base'] + 4
            top = max(lowest + 6, bottom - h)                     # clear of the last line's descenders
            box = {'x': round(left + slot * (w + 8), 1), 'y': round(top, 1), 'w': w, 'h': round(max(16.0, min(h, bottom - top)), 1)}
            if (number['x'] > width / 2 or box['x'] + w < number['x'] - 6) and not _inked(ink, size, box, pad=0):
                return box
    right, left = width - 28 - w - slot * (w + 8), 28 + slot * (w + 8)
    y = height - 30 - h
    while y > height * 0.5:
        for x in (right, left):
            box = {'x': round(x, 1), 'y': round(y, 1), 'w': w, 'h': h}
            if free(box):
                return box
        y -= 4
    for x, y in ((right, 24), (left, 24)):
        box = {'x': round(x, 1), 'y': round(y, 1), 'w': w, 'h': h}
        if free(box):
            return box
    return {'x': round(right, 1), 'y': round(height - 30 - h, 1), 'w': w, 'h': h}


def suggest(raw: bytes, generated: bool, signers: int = 1) -> dict:
    """Where signers should act on a document: signing blocks (signature, name, title, date) and initials for each page.

    blocks: one per signer in reading order, each a list of fields on one page. For agreements generated here the
    block is the client's column of the signature table (the company side is already signed). initials[i][p] is a spot
    for signer i on page p+1.
    """
    reader = PdfReader(io.BytesIO(raw), strict=False)
    pages = []
    for page in reader.pages[:MAX_PAGES]:
        rotation = int(page.rotation or 0) % 360
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        size = [h, w] if rotation in (90, 270) else [w, h]
        pages.append((page, size, _text_boxes(page) if not rotation else []))
    blocks = []
    anchors = execution_anchors(raw) if generated else None
    if anchors:
        side = anchors['client']
        fields = [dict(placement(side['signature'], 'signature'), kind='signature')]
        for kind, key in (('name', 'name'), ('title', 'title'), ('date_signed', 'date')):
            if key in side and (side[key]['blank'] or key == 'date'):
                fields.append(dict(placement(side[key], kind), kind=kind, w=110.0 if kind == 'date_signed' else 150.0))
        blocks.append({'page': anchors['page'], 'fields': fields})
    elif not generated:
        for number, (page, size, lines) in enumerate(pages, start=1):
            found = []
            for line in lines:
                hit = _label(line['text'])
                if hit:
                    found.append((hit[0], line, hit[1], hit[2]))
            for kind, line, length, blank in sorted(found, key=lambda f: (f[1]['base'], f[1]['x'])):
                if kind != 'signature' or not blank:
                    continue
                fields, filled = [_field_at('signature', line, length, size[0])], False
                for other, oline, olength, oblank in found:
                    if other in ('name', 'title', 'date_signed') and abs(oline['x'] - line['x']) < 40 and 0 < oline['base'] - line['base'] < 150:
                        if not oblank:
                            filled = True       # e.g. "Name: Naeem Abbas": the other party's column, already completed
                        elif not any(f['kind'] == other for f in fields):
                            fields.append(_field_at(other, oline, olength, size[0]))
                blocks.append({'page': number, 'fields': fields, 'prefilled': filled})
        # Columns waiting for someone come first; one that already names its signer goes last.
        blocks.sort(key=lambda b: b.get('prefilled', False))
        if not blocks and pages:
            # No signature line in the document: a signature and date for each signer in the free space at the end.
            number = len(pages)
            page, size, lines = pages[-1]
            lowest = max((t['base'] for t in lines), default=60.0)
            left = min((t['x'] for t in lines), default=54.0)
            for i in range(max(1, signers)):
                top = min(lowest + 30 + i * 62, size[1] - 70)
                blocks.append({'page': number, 'fields': [{'kind': 'signature', 'x': round(left, 1), 'y': round(top, 1), 'w': 170.0, 'h': 40.0},
                                                          {'kind': 'date_signed', 'x': round(left + 196, 1), 'y': round(top + 24, 1), 'w': 110.0, 'h': 15.0}]})
    ink = page_ink(raw, len(pages))
    initials = [[initials_spot(page, size, lines, generated, slot, ink.get(number)) for number, (page, size, lines) in enumerate(pages, start=1)]
                for slot in range(max(1, signers))]
    return {'blocks': blocks, 'initials': initials, 'generated': bool(anchors)}


def initials_box(size: list[float], bottom_margin: float | None) -> dict:
    """Default spot for per-page initials: left of the footer page counter, just below the body text."""
    width, height = size[0], size[1]
    if bottom_margin:
        return {'x': 54.0, 'y': round(height - bottom_margin + 10, 1), 'w': 64.0, 'h': 24.0}
    return {'x': round(width - 100, 1), 'y': round(height - 50, 1), 'w': 64.0, 'h': 24.0}


# ------------------------------------------------------------------ stamping the completed documents
def _display_to_user(rotation: int, width: float, height: float, llx: float, lly: float) -> Transformation:
    """Map the overlay drawn in display space (origin bottom-left) onto the page's user space.

    width/height are the page's media box size (unrotated). /Rotate turns the page clockwise when displayed.
    """
    if rotation == 90:
        return Transformation((0, 1, -1, 0, width + llx, lly))
    if rotation == 180:
        return Transformation((-1, 0, 0, -1, width + llx, height + lly))
    if rotation == 270:
        return Transformation((0, -1, 1, 0, llx, height + lly))
    return Transformation((1, 0, 0, 1, llx, lly))


# ------------------------------------------------------------------ long typed values stay whole
# A value wider than its box (a long title or company name) is never cut off. The signing page (sign.js, which receives
# these constants as state.fit) and the signed PDF apply the same rule: the text starts at the box's left edge and may run
# right, up to FIT_RIGHT_MARGIN from the page's right edge or the next field on the same line; beyond that the font
# shrinks to fit: to FIT_MIN_SCALE of its normal size for any realistic value, smaller only when nothing else keeps a very
# long value whole (never below FIT_FLOOR points).
FIT_RIGHT_MARGIN = 54.0     # points from the right edge of the page (0.75 in), inside every letterhead's text margin
FIT_MIN_SCALE = 0.6
FIT_GAP = 2.0               # points kept clear before the next field on the line
FIT_FLOOR = 4.0


def fit_constants() -> dict:
    return {'right_margin': FIT_RIGHT_MARGIN, 'min_scale': FIT_MIN_SCALE, 'gap': FIT_GAP, 'floor': FIT_FLOOR}


def fit_limit(field: dict, fields: list[dict], page_width: float) -> float:
    """The right edge (display points) a field's text may reach: the page's right margin, or just before the next field on
    its line. Never left of the field's own box."""
    x, y, w, h = float(field['x']), float(field['y']), float(field['w']), float(field['h'])
    limit = page_width - FIT_RIGHT_MARGIN
    for other in fields:
        if other is field or other.get('kind') == 'note' or int(other.get('page', 0)) != int(field.get('page', 0)):
            continue
        ox, oy, oh = float(other['x']), float(other['y']), float(other['h'])
        if ox >= x + w - 0.5 and oy < y + h and oy + oh > y:
            limit = min(limit, ox - FIT_GAP)
    return max(limit, x + w)


def fit_value(text: str, font: str, size: float, box_w: float, room_w: float) -> tuple[str, float, bool]:
    """(text, font size, fitted) for a value drawn from the box's left edge. A value that fits its box is unchanged; a longer
    one uses the room up to the limit and then a smaller font; only beyond FIT_FLOOR is it shortened, with an ellipsis."""
    width = pdfmetrics.stringWidth(text, font, size)
    if width <= box_w:
        return text, size, False
    if width > room_w:
        size = max(FIT_FLOOR, int(size * room_w / width * 10) / 10)
        while text and pdfmetrics.stringWidth(text, font, size) > room_w:
            text = text[:-2].rstrip() + '…' if len(text) > 1 else ''
    return text, size, True


def _draw_image(c, png: bytes, x, y, w, h, left=False):
    image = ImageReader(io.BytesIO(png))
    iw, ih = image.getSize()
    scale = min(w / iw, h / ih)
    dw, dh = iw * scale, ih * scale
    c.drawImage(image, x if left else x + (w - dw) / 2, y + (h - dh) / 2, dw, dh, mask='auto')


STAMP_LINE = colors.HexColor('#4C2BD1')     # the violet "Signed by:" bracket, as on the signing page
STAMP_TEXT = colors.HexColor('#4C2BD1')
STAMP_ID = colors.HexColor('#6B6A8A')
SIGNATURE_INK_MAX = 24.0     # points: about a third of an inch, as in the familiar e-signature stamp
INITIALS_INK_MAX = 15.0


def _bracket(c, x, y, h, tick=4.0):
    c.setStrokeColor(STAMP_LINE)
    c.setLineWidth(0.6)
    c.line(x, y + 1, x, y + h - 1)
    c.line(x, y + h - 1, x + tick, y + h - 1)
    c.line(x, y + 1, x + tick, y + 1)


def stamp(raw: bytes, ref: str, fields: list[dict], signers: dict[str, dict]) -> bytes:
    """Return the completed PDF: every field drawn on its page and the envelope ID along the left margin of each page.

    fields: dicts with page, kind, x, y, w, h, value, recipient_id; signers: recipient_id -> {name, signature_png,
    initials_png, signature_id}.
    """
    regular, bold = fonts()
    reader = PdfReader(io.BytesIO(raw), strict=False)
    writer = PdfWriter()
    writer.append(reader)
    by_page: dict[int, list[dict]] = {}
    for f in fields:
        by_page.setdefault(int(f['page']), []).append(f)
    for number, page in enumerate(writer.pages, start=1):
        box = page.mediabox
        rotation = int(page.rotation or 0) % 360
        width, height = float(box.width), float(box.height)
        dw, dh = (height, width) if rotation in (90, 270) else (width, height)
        buffer = io.BytesIO()
        c = canvas.Canvas(buffer, pagesize=(dw, dh))
        # The envelope ID runs up the left margin at mid-page: always on white paper, clear of any letterhead artwork at the
        # top or bottom and of the agreement text.
        c.saveState()
        c.setFillColor(MUTED)
        c.setFont(regular, 6.5)
        c.translate(22, dh / 2)
        c.rotate(90)
        # A reference with its company's prefix (HORM-1A2B3C4D-5E6F, package 5.6.0-legal.4) names the company itself; an older
        # bare reference keeps the line it always had.
        label = 'Envelope ID' if re.fullmatch(r'[A-Z0-9]{2,6}-[0-9A-F]{8}-[0-9A-F]{4}', ref or '') else 'TFSC Envelope ID'
        c.drawCentredString(0, 0, _safe_text(f'{label}: {ref}', regular))
        c.restoreState()
        page_fields = by_page.get(number, [])
        for f in page_fields:
            value = f.get('value')
            if value in (None, ''):
                continue
            x, w, h = float(f['x']), float(f['w']), float(f['h'])
            y = dh - float(f['y']) - h
            signer = signers.get(f['recipient_id'], {})
            kind = f['kind']
            if kind == 'signature' and signer.get('signature_png'):
                # A thin violet bracket, "Signed by:" above the ink and the signature ID below it, the ink at a natural size.
                _bracket(c, x, y, h)
                c.setFillColor(STAMP_TEXT)
                c.setFont(regular, 5)
                c.drawString(x + 4.5, y + h - 6, 'Signed by:')
                c.setFillColor(STAMP_ID)
                c.drawString(x + 4.5, y + 2.2, _safe_text(signer.get('signature_id', '')[:16].upper() + '...', regular))
                ink = min(h - 15, SIGNATURE_INK_MAX)
                _draw_image(c, signer['signature_png'], x + 5, y + 7.5 + (h - 15 - ink) / 2, min(w - 9, 150), ink, left=True)
            elif kind == 'initials' and signer.get('initials_png'):
                # Initials are plain ink, no bracket.
                ink = min(h - 4, INITIALS_INK_MAX)
                _draw_image(c, signer['initials_png'], x + 2, y + (h - ink) / 2, w - 4, ink, left=True)
            elif kind == 'note':
                continue
            elif kind == 'radio':
                radius = min(w, h, 13) / 2
                cx, cy = x + radius, y + h / 2
                c.setStrokeColor(INK)
                c.setLineWidth(0.8)
                c.circle(cx, cy, radius - 0.5)
                if value == 'true':
                    c.setFillColor(INK)
                    c.circle(cx, cy, radius * 0.5, stroke=0, fill=1)
            elif kind == 'checkbox':
                side = min(w, h, 14)
                c.setStrokeColor(INK)
                c.setLineWidth(0.8)
                c.rect(x, y + (h - side) / 2, side, side)
                if value == 'true':
                    by = y + (h - side) / 2
                    c.line(x + 2.5, by + 2.5, x + side - 2.5, by + side - 2.5)
                    c.line(x + 2.5, by + side - 2.5, x + side - 2.5, by + 2.5)
            else:
                room = fit_limit(f, page_fields, dw) - x
                text, size, _ = fit_value(_safe_text(value, regular).replace('\n', ' '), regular, min(float(f.get('font_size') or 10.5), h * 0.8), w - 2, room - 2)
                c.setFillColor(INK)
                c.setFont(regular, size)
                c.drawString(x + 1, y + (h - size) / 2 + size * 0.22, text)
        c.save()
        overlay = PdfReader(io.BytesIO(buffer.getvalue())).pages[0]
        page.merge_transformed_page(overlay, _display_to_user(rotation, width, height, float(box.left), float(box.bottom)))
    writer.add_metadata({'/Producer': 'TFSC Agreements e-signature', '/Subject': f'Envelope {ref}'})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ------------------------------------------------------------------ uploads in other formats
OFFICE_SUFFIXES = ('.docx', '.doc', '.odt', '.rtf', '.txt')
IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg')


def kind_of(name: str, raw: bytes) -> str:
    """pdf | image | office, judged by the file's content (the name only tells apart formats that share a container)."""
    suffix = Path(name or '').suffix.lower()
    if raw.startswith(b'%PDF'):
        return 'pdf'
    if raw.startswith(b'\x89PNG\r\n\x1a\n') or raw.startswith(b'\xff\xd8\xff'):
        return 'image'
    if raw.startswith(b'PK\x03\x04') and suffix in ('.docx', '.odt'):
        return 'office'
    if raw.startswith(b'\xd0\xcf\x11\xe0') and suffix == '.doc':
        return 'office'
    if raw.startswith(b'{\\rtf') and suffix == '.rtf':
        return 'office'
    if suffix == '.txt':
        try:
            raw.decode('utf-8')
            return 'office'
        except UnicodeDecodeError:
            pass
    raise ValueError('Upload a PDF, a Word document (DOCX, DOC, ODT, RTF), a text file or a PNG or JPEG image.')


def image_to_pdf(raw: bytes) -> bytes:
    """Place an image on a Letter page with half-inch margins, scaled to fit and never enlarged beyond 150 dpi."""
    from PIL import Image as PILImage
    try:
        with PILImage.open(io.BytesIO(raw)) as image:
            # The size comes from the file header. It is checked BEFORE the pixels are decoded: a small file can declare
            # a huge picture, and decoding it would take hundreds of megabytes of memory.
            if image.width * image.height > 40_000_000:
                raise ValueError('The image is too large.')
            image.load()
            image = image.convert('RGB')
            png = io.BytesIO()
            image.save(png, format='PNG')
            width, height = image.size
    except ValueError:
        raise
    except Exception:  # noqa: BLE001  (Pillow raises many kinds of errors for broken images)
        raise ValueError('The image could not be read.') from None
    page_w, page_h = LETTER if height >= width else (LETTER[1], LETTER[0])
    box_w, box_h = page_w - 72, page_h - 72
    scale = min(box_w / width, box_h / height, 72 / 150)
    w, h = width * scale, height * scale
    out = io.BytesIO()
    c = canvas.Canvas(out, pagesize=(page_w, page_h))
    c.drawImage(ImageReader(io.BytesIO(png.getvalue())), (page_w - w) / 2, page_h - 36 - h, w, h)
    c.showPage()
    c.save()
    return out.getvalue()


def office_to_pdf(raw: bytes, suffix: str, timeout: int = 120) -> bytes:
    """Convert a Word, OpenDocument, RTF or text file with LibreOffice (headless, fresh profile, time limit)."""
    import shutil
    tool = shutil.which(os.environ.get('LIBREOFFICE_BIN', 'soffice'))
    if not tool:
        raise ValueError('This installation cannot convert Word documents. Save the document as PDF and upload the PDF.')
    with tempfile.TemporaryDirectory(prefix='tfsc-upload-') as temporary:
        temp = Path(temporary)
        source = temp / ('document' + suffix)
        source.write_bytes(raw)
        try:
            result = subprocess.run([tool, '-env:UserInstallation=' + (temp / 'profile').as_uri(), '--headless', '--norestore', '--convert-to', 'pdf',
                                     '--outdir', str(temp / 'out'), str(source)], capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ValueError('The document took too long to convert. Save it as PDF and upload the PDF.') from None
        produced = temp / 'out' / 'document.pdf'
        if result.returncode or not produced.is_file():
            raise ValueError('The document could not be converted. Save it as PDF and upload the PDF.')
        return produced.read_bytes()


def to_pdf(name: str, raw: bytes) -> tuple[bytes, str]:
    """Any supported upload as PDF bytes, with the file name ending in .pdf."""
    kind = kind_of(name, raw)
    stem = Path(name or 'Document').stem or 'Document'
    if kind == 'image':
        pdf = image_to_pdf(raw)
    elif kind == 'office':
        pdf = office_to_pdf(raw, Path(name).suffix.lower())
    else:
        pdf = normalize(raw)
    inspect(pdf)
    return pdf, stem + '.pdf'


def combine(parts: list[bytes]) -> bytes:
    writer = PdfWriter()
    for part in parts:
        writer.append(PdfReader(io.BytesIO(part), strict=False))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ------------------------------------------------------------------ certificate of completion
def when(ts: float | None, tz: str) -> str:
    if not ts:
        return ''
    moment = dt.datetime.fromtimestamp(ts, dt.UTC)
    local = moment.astimezone(zoneinfo.ZoneInfo(tz))
    return f"{local.strftime('%b %d, %Y %I:%M:%S %p')} {local.tzname()} ({moment.strftime('%Y-%m-%d %H:%M:%S')} UTC)"


def certificate(env: dict, entity: dict, docs: list[dict], recipients: list[dict], events: list[dict], sender: dict, ersd: str, origin: str) -> bytes:
    regular, bold = fonts()
    tz = entity['timezone']
    styles = {
        'title': ParagraphStyle('t', fontName=bold, fontSize=17, leading=21, textColor=INK, spaceAfter=4),
        'h': ParagraphStyle('h', fontName=bold, fontSize=10.5, leading=13, textColor=INK, spaceBefore=12, spaceAfter=5),
        'p': ParagraphStyle('p', fontName=regular, fontSize=8, leading=10.5, textColor=colors.black, alignment=TA_LEFT),
        'small': ParagraphStyle('s', fontName=regular, fontSize=7, leading=9, textColor=MUTED),
        'cell': ParagraphStyle('c', fontName=regular, fontSize=7.6, leading=9.6),
        'cellb': ParagraphStyle('cb', fontName=bold, fontSize=7.6, leading=9.6),
    }

    def p(text, style='cell'):
        from xml.sax.saxutils import escape
        return Paragraph(escape(_safe_text(str(text), regular)).replace('\n', '<br/>'), styles[style])

    def table(rows, widths, header=True):
        t = Table(rows, colWidths=widths, repeatRows=1 if header else 0)
        style = [('VALIGN', (0, 0), (-1, -1), 'TOP'), ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#D5DAE3')),
                 ('LEFTPADDING', (0, 0), (-1, -1), 4), ('RIGHTPADDING', (0, 0), (-1, -1), 4)]
        if header:
            style.append(('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#EEF2F8')))
        t.setStyle(TableStyle(style))
        return t

    story = []
    logo = Path(__file__).resolve().parent / 'assets' / 'brand' / entity.get('logo', '')
    if entity.get('logo') and logo.is_file():
        lw, lh = ImageReader(str(logo)).getSize()
        story += [Image(str(logo), lw * 34 / lh, 34, hAlign='LEFT'), Spacer(1, 8)]
    story += [p('Certificate of Completion', 'title'),
              p(f"{entity['name']} · issued by TFSC Agreements e-signature ({origin})", 'small'), Spacer(1, 8)]
    status = env['status'].capitalize()
    story.append(table([
        [p('Envelope ID', 'cellb'), p(env['ref']), p('Status', 'cellb'), p(status)],
        [p('Subject', 'cellb'), p(env['subject']), p('Envelope originator', 'cellb'), p(f"{sender['name']}\n{sender['email']}")],
        [p('Documents', 'cellb'), p(str(len(docs))), p('Pages', 'cellb'), p(str(sum(d['pages'] for d in docs)))],
        [p('Created', 'cellb'), p(when(env['created'], tz)), p('Sent', 'cellb'), p(when(env['sent_at'], tz))],
        [p('Completed', 'cellb'), p(when(env.get('completed_at'), tz)), p('Time zone', 'cellb'), p(tz)],
    ], [80, 175, 85, 180], header=False))

    story.append(p('Documents', 'h'))
    rows = [[p('Document', 'cellb'), p('Pages', 'cellb'), p('SHA-256 as sent', 'cellb'), p('SHA-256 completed', 'cellb')]]
    for d in docs:
        rows.append([p(d['name']), p(str(d['pages'])), p(d['sha256']), p(d.get('final_sha256') or '')])
    story.append(table(rows, [130, 35, 177, 178]))

    story.append(p('Recipient events', 'h'))
    for r in recipients:
        role = {'signer': 'Signer', 'in_person': 'Signer (in person)', 'viewer': 'Needs to view', 'cc': 'Receives a copy'}[r['role']]
        if r.get('status') == 'reassigned':
            role += f" · assigned to {r.get('reassigned_name') or 'someone else'}"
        left = [p(f"{r['name']}\n{r['email']}".strip(), 'cellb'), p(f"{role} · routing order {r['routing_order']}"),
                p(f"Security level: email link{', access code' if r.get('access_code') else ''}"
                  + (f"\nAuthentication: {r['auth_method']}" if r.get('auth_method') else ''))]
        if r.get('signature_png'):
            image = ImageReader(io.BytesIO(r['signature_png']))
            iw, ih = image.getSize()
            scale = min(150 / iw, 40 / ih)
            left += [Image(io.BytesIO(r['signature_png']), iw * scale, ih * scale),
                     p(f"Signature adoption: {(r.get('signature_kind') or '').capitalize()}\nSignature ID: {r.get('signature_id', '')[:32].upper()}")]
        if r.get('ip'):
            left.append(p(f"Using IP address: {r['ip']}"))
        right = [p(line) for line in (
            f"Sent: {when(r.get('sent_at'), tz)}", f"Viewed: {when(r.get('delivered_at'), tz)}",
            f"Electronic record and signature disclosure accepted: {when(r.get('consent_at'), tz)}",
            (f"Signed: {when(r.get('signed_at'), tz)}" if r['role'] in ('signer', 'in_person') else f"Completed: {when(r.get('signed_at'), tz)}"),
            (f"Declined: {when(r.get('declined_at'), tz)} · reason: {r.get('decline_reason')}" if r.get('declined_at') else ''),
        ) if line and line.split(': ', 1)[1]]
        story.append(KeepTogether(table([[left, right]], [260, 260], header=False)))
        story.append(Spacer(1, 4))

    story.append(p('Audit trail', 'h'))
    story.append(p('Each event is chained to the previous one with SHA-256, so a changed or removed event breaks the chain.', 'small'))
    rows = [[p('Time', 'cellb'), p('Event', 'cellb'), p('By', 'cellb'), p('IP address', 'cellb'), p('Event hash', 'cellb')]]
    for e in events:
        rows.append([p(when(e['at'], tz)), p(e['label']), p(e['actor']), p(e['ip']), p(e['hash'][:20] + '…')])
    story.append(table(rows, [118, 150, 120, 62, 70]))

    story.append(p('Electronic record and signature disclosure', 'h'))
    for para in ersd.split('\n\n')[1:]:  # the first paragraph is the title, already shown as the heading
        story.append(p(para, 'p'))
        story.append(Spacer(1, 3))

    out = io.BytesIO()

    def footer(c, document):
        c.saveState()
        c.setFont(regular, 7)
        c.setFillColor(MUTED)
        c.drawString(0.6 * inch, 0.45 * inch, f"Envelope {env['ref']} · Certificate of Completion")
        c.drawRightString(LETTER[0] - 0.6 * inch, 0.45 * inch, f'Page {document.page}')
        c.restoreState()
    doc = SimpleDocTemplate(out, pagesize=LETTER, leftMargin=0.6 * inch, rightMargin=0.6 * inch, topMargin=0.6 * inch, bottomMargin=0.7 * inch,
                            title=f"Certificate of Completion {env['ref']}", author=entity['name'])
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()
