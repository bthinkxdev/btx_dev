"""
The PDF version of a list export: the same rows and columns as the CSV and Excel files, laid out as a branded report that reads
well on paper. A4, turned sideways when the columns need the room; the header row repeats on every page; amounts and counts line up
on the right; long text wraps inside its column; every page says which page it is of how many.
"""
from __future__ import annotations

import io
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from django.conf import settings
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .money import format_inr

MAX_ROWS = 2000                       # past this a PDF stops being readable; the menu says so and Excel has the full list
BRAND = colors.HexColor('#465fff')
BRAND_SOFT = colors.HexColor('#eef0ff')
DARK = colors.HexColor('#101828')
GREY = colors.HexColor('#667085')
LINE = colors.HexColor('#e4e7ec')
ZEBRA = colors.HexColor('#f9fafb')
MARGIN = 12 * mm

# A font with the rupee sign and accented letters. DejaVu is on the server; Arial on Windows; Helvetica is the last resort.
_FONT_FILES = [('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'),
               ('C:/Windows/Fonts/arial.ttf', 'C:/Windows/Fonts/arialbd.ttf')]
_fonts: tuple | None = None


def _font_pair() -> tuple[str, str, bool]:
    """(regular, bold, has_rupee). Registered once per process."""
    global _fonts
    if _fonts is None:
        _fonts = ('Helvetica', 'Helvetica-Bold', False)
        for regular, bold in _FONT_FILES:
            if Path(regular).exists() and Path(bold).exists():
                try:
                    pdfmetrics.registerFont(TTFont('ListSans', regular))
                    pdfmetrics.registerFont(TTFont('ListSans-Bold', bold))
                    _fonts = ('ListSans', 'ListSans-Bold', True)
                    break
                except Exception:        # an unreadable font file: keep looking
                    continue
    return _fonts


def _text(value, rupee: bool) -> str:
    s = '' if value is None else str(value)
    return s if rupee else s.replace('₹', 'Rs. ')


def format_value(value) -> tuple[str, bool]:
    """(text, align right). Amounts get Indian grouping, counts line up on the right, dates read as 01-Jan-2027."""
    if value is None or value == '':
        return '', False
    if isinstance(value, bool):
        return ('Yes' if value else 'No'), False
    if isinstance(value, Decimal):
        return format_inr(value, symbol=False), True
    if isinstance(value, (int, float)):
        return f'{value:,}' if isinstance(value, int) else f'{value:,.2f}', True
    if isinstance(value, datetime):
        value = timezone.localtime(value) if timezone.is_aware(value) else value
        return value.strftime('%d-%b-%Y %H:%M'), False
    if isinstance(value, date):
        return value.strftime('%d-%b-%Y'), False
    return str(value), False


class _NumberedCanvas(rl_canvas.Canvas):
    """Draws the footer after the last page is known, so it can say 'Page 2 of 5'."""

    footer_left = ''
    font = 'Helvetica'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pages = []

    def showPage(self):
        self._pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._pages)
        for state in self._pages:
            self.__dict__.update(state)
            w, _ = self._pagesize
            self.setStrokeColor(LINE)
            self.setLineWidth(0.5)
            self.line(MARGIN, 9 * mm, w - MARGIN, 9 * mm)
            self.setFont(self.font, 7)
            self.setFillColor(GREY)
            self.drawString(MARGIN, 5.5 * mm, self.footer_left)
            self.drawRightString(w - MARGIN, 5.5 * mm, f'Page {self._pageNumber} of {total}')
            super().showPage()
        super().save()


def _logo():
    path = settings.BASE_DIR / 'new' / 'assets' / 'images' / 'logo.jpg'
    return Image(str(path), width=9 * mm, height=10.7 * mm) if path.exists() else Spacer(1, 1)


def build(*, title: str, headers: list[str], rows: list[list], total: int, filters: list[str], exported_by: str) -> bytes:
    """`rows` hold raw values (Decimal, int, date, str...). `total` is the full count, which may be more than the rows given."""
    from crm.models import CompanySettings
    regular, bold, rupee = _font_pair()
    company = CompanySettings.get()

    # Format every cell once, then decide which columns are numeric: right-aligned when every filled cell in it is.
    formatted = [[format_value(v) for v in r] for r in rows]
    n = len(headers)
    numeric = []
    for i in range(n):
        filled = [f[i] for f in formatted if f[i][0]]
        numeric.append(bool(filled) and all(right for _, right in filled))

    # Column widths. No column is narrower than its longest word, so phone numbers, amounts and dates never break in the middle;
    # the room left over goes to the columns with longer text. Sideways when the columns need it, and a size smaller for very wide lists.
    def measure(size):
        pad = 11
        low, nat = [], []
        for i in range(n):
            sample = [headers[i]] + [f[i][0] for f in formatted[:300]]
            texts = [_text(t, rupee) for t in sample]
            word = max(pdfmetrics.stringWidth(w, bold if t is texts[0] else regular, size) for t in texts for w in (t.split() or ['']))
            whole = max(pdfmetrics.stringWidth(t[:70], regular, size) for t in texts[1:] or [''])
            head = pdfmetrics.stringWidth(texts[0], bold, size)
            lo = min(word + pad, 45 * mm)
            low.append(lo)
            nat.append(min(max(whole + pad, head * 0.6 + pad, lo, 12 * mm), 75 * mm))
        return low, nat

    size = 7.5
    low, nat = measure(size)
    pagesize = A4 if (n <= 5 and sum(nat) <= A4[0] - 2 * MARGIN) else landscape(A4)
    room = pagesize[0] - 2 * MARGIN
    if sum(low) > room:
        size = 6.5
        low, nat = measure(size)
    if sum(nat) <= room:
        widths = [w * room / sum(nat) for w in nat]
    elif sum(low) <= room:
        spare, want = room - sum(low), sum(nat) - sum(low)
        widths = [lo + (na - lo) * spare / want for lo, na in zip(low, nat)]
    else:
        widths = [lo * room / sum(low) for lo in low]

    leading = size + 2
    cell = ParagraphStyle('cell', fontName=regular, fontSize=size, leading=leading, textColor=DARK)
    cell_r = ParagraphStyle('cell_r', parent=cell, alignment=TA_RIGHT)
    head = ParagraphStyle('head', fontName=bold, fontSize=size, leading=leading, textColor=colors.white)
    head_r = ParagraphStyle('head_r', parent=head, alignment=TA_RIGHT)

    header_row = [Paragraph(escape(_text(h, rupee)), head_r if numeric[i] else head) for i, h in enumerate(headers)]
    body = [[Paragraph(escape(_text(text, rupee)).replace('\n', '<br/>'), cell_r if numeric[i] else cell)
             for i, (text, _) in enumerate(f)] for f in formatted]
    table = Table([header_row] + body, colWidths=widths, repeatRows=1)
    style = [('BACKGROUND', (0, 0), (-1, 0), BRAND), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
             ('TOPPADDING', (0, 0), (-1, -1), 4), ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
             ('LEFTPADDING', (0, 0), (-1, -1), 5), ('RIGHTPADDING', (0, 0), (-1, -1), 5),
             ('LINEBELOW', (0, 1), (-1, -1), 0.4, LINE)]
    style += [('BACKGROUND', (0, r), (-1, r), ZEBRA) for r in range(2, len(body) + 1, 2)]
    table.setStyle(TableStyle(style))

    # The top of the first page: logo and company, then what this is, how many rows, when and by whom.
    now = timezone.localtime()
    name = ParagraphStyle('name', fontName=bold, fontSize=10, leading=12, textColor=DARK)
    small = ParagraphStyle('small', fontName=regular, fontSize=7.5, leading=10, textColor=GREY)
    big = ParagraphStyle('big', fontName=bold, fontSize=15, leading=18, textColor=DARK, alignment=TA_RIGHT)
    small_r = ParagraphStyle('small_r', parent=small, alignment=TA_RIGHT)
    shown = f'{len(rows):,} of {total:,} rows (the first {MAX_ROWS:,}; Excel has all of them)' if total > len(rows) else f'{total:,} rows'
    left = [Paragraph(escape(company.display_name or company.legal_name), name)]
    if company.legal_name and company.legal_name != company.display_name:
        left.append(Paragraph(escape(company.legal_name), small))
    right = [Paragraph(escape(_text(title, rupee)), big),
             Paragraph(escape(f'{shown} · Exported {now:%d-%b-%Y %H:%M} by {exported_by}'), small_r)]
    top = Table([[_logo(), left, right]], colWidths=[12 * mm, (room - 12 * mm) * 0.45, (room - 12 * mm) * 0.55])
    top.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'MIDDLE'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
                             ('RIGHTPADDING', (0, 0), (-1, -1), 0), ('LINEBELOW', (0, 0), (-1, 0), 1.2, BRAND),
                             ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]))
    story = [top, Spacer(1, 4 * mm)]
    if filters:
        chip = ParagraphStyle('chip', fontName=regular, fontSize=7.5, leading=10, textColor=DARK, backColor=BRAND_SOFT,
                              borderPadding=(3, 5, 3, 5))
        story += [Paragraph(escape(_text('Filters: ' + ' · '.join(filters), rupee)), chip), Spacer(1, 4 * mm)]
    story.append(table)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=pagesize, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=MARGIN, bottomMargin=14 * mm,
                            title=title, author=company.legal_name or '')
    canvas_class = type('ListCanvas', (_NumberedCanvas,), {'footer_left': _text(f'{company.display_name} · {title} · Confidential', rupee),
                                                           'font': regular})
    doc.build(story, canvasmaker=canvas_class)
    return buf.getvalue()
