"""Rendering an Invoice to PDF, and amounts in words."""

import io
import logging
import secrets
from decimal import Decimal, ROUND_HALF_UP

from django.core.files.base import ContentFile
from django.db import transaction
from django.template.loader import render_to_string
from xhtml2pdf import pisa

from .models import Invoice

logger = logging.getLogger(__name__)

_ONES = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine', 'Ten',
         'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen', 'Seventeen',
         'Eighteen', 'Nineteen']
_TENS = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']


def _two(n):
    return _ONES[n] if n < 20 else _TENS[n // 10] + (f' {_ONES[n % 10]}' if n % 10 else '')


def _three(n):
    head = f'{_ONES[n // 100]} Hundred' if n >= 100 else ''
    tail = _two(n % 100) if n % 100 else ''
    return ' '.join(part for part in (head, tail) if part)


def number_to_words(n):
    """Whole number in the Indian system: 1,23,456 → 'One Lakh Twenty Three Thousand ...'."""
    n = int(n)
    if n == 0:
        return 'Zero'
    parts = []
    crore, n = divmod(n, 10_000_000)
    lakh, n = divmod(n, 100_000)
    thousand, n = divmod(n, 1000)
    if crore:
        parts.append(f'{number_to_words(crore)} Crore')
    if lakh:
        parts.append(f'{_two(lakh)} Lakh')
    if thousand:
        parts.append(f'{_two(thousand)} Thousand')
    if n:
        parts.append(_three(n))
    return ' '.join(parts)


def amount_in_words(amount):
    """'Rupees Two Thousand One Hundred Forty Eight and Fifty Paise Only'."""
    amount = Decimal(amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    rupees = int(amount)
    paise = int((amount - rupees) * 100)
    text = f'Rupees {number_to_words(rupees)}'
    if paise:
        text += f' and {_two(paise)} Paise'
    return text + ' Only'


def tax_summary(invoice):
    """Tax grouped by HSN and rate, as printed under the lines."""
    groups = {}
    for line in invoice.lines.all():
        key = (line.hsn_code, line.gst_rate)
        row = groups.setdefault(key, {
            'hsn_code': line.hsn_code, 'gst_rate': line.gst_rate,
            'taxable_value': Decimal('0'), 'cgst': Decimal('0'), 'sgst': Decimal('0'), 'igst': Decimal('0'),
        })
        row['taxable_value'] += line.taxable_value
        row['cgst'] += line.cgst
        row['sgst'] += line.sgst
        row['igst'] += line.igst
    for row in groups.values():
        row['tax'] = row['cgst'] + row['sgst'] + row['igst']
    return list(groups.values())


def _logo_path():
    from django.conf import settings
    path = settings.BASE_DIR / 'static' / 'logos' / 'logo_navprana.png'
    return str(path) if path.exists() else ''


def _font_paths():
    """Noto Sans (bundled, OFL) so the rupee sign renders; the PDF base fonts lack it."""
    from django.conf import settings
    folder = settings.BASE_DIR / 'static' / 'fonts'
    regular, bold = folder / 'NotoSans-Regular.ttf', folder / 'NotoSans-Bold.ttf'
    if regular.exists() and bold.exists():
        return {'regular': str(regular), 'bold': str(bold)}
    return None


def render_invoice_pdf(invoice):
    fonts = _font_paths()
    lines = list(invoice.lines.all())
    context = {
        'invoice': invoice,
        'cur': '\u20b9' if fonts else 'Rs',
        'seller': invoice.seller,
        'lines': lines,
        'summary': tax_summary(invoice),
        'logo_path': _logo_path(),
        'fonts': fonts,
        'lines_total': sum((line.total for line in lines), Decimal('0.00')),
        'lines_discount': sum((line.discount or Decimal('0.00') for line in lines), Decimal('0.00')),
        'total_quantity': sum((line.quantity for line in lines if line.kind == 'goods'), Decimal('0')),
        'amount_words': amount_in_words(invoice.grand_total),
        'tax_words': amount_in_words(invoice.total_tax),
    }
    html = render_to_string('invoicing/invoice_pdf.html', context)
    buffer = io.BytesIO()
    status = pisa.CreatePDF(html, buffer, encoding='UTF-8')
    if status.err:
        raise RuntimeError(f'PDF rendering failed for {invoice.number}')
    return buffer.getvalue()


def ensure_pdf(invoice):
    """Build and store the PDF if it is missing. Returns the invoice."""
    if invoice.pdf:
        return invoice
    data = render_invoice_pdf(invoice)
    # Random suffix: file names are never guessable, even inside private storage.
    filename = f'{invoice.number.replace("/", "-")}-{secrets.token_hex(6)}.pdf'
    with transaction.atomic():
        fresh = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if fresh.pdf:
            return fresh
        fresh.pdf.save(filename, ContentFile(data), save=False)
        fresh.save(update_fields=['pdf'])
    logger.info('PDF stored for %s', fresh.number)
    return fresh
