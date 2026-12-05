"""
Monthly GSTR-1 workbook.

Built only from issued invoices and credit notes, never from orders, so the
return always matches the documents customers received. Sheets follow the
GSTR-1 sections a small B2C seller files: B2B, B2CS, CDNR (credit notes to
registered buyers), the HSN summary and the documents-issued summary. Credit
notes to unregistered buyers are netted into B2CS and listed separately for
reference only.

Credit notes are reported in the month they are issued. B2CS and the HSN
summary show net figures (invoices minus credit notes) as the portal expects
for unregistered buyers.
"""

import io
from collections import OrderedDict
from datetime import date
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .gst import STATE_NAMES
from .models import Invoice, InvoiceLine

ZERO = Decimal('0.00')

#: An unregistered inter-state invoice above this goes to B2CL, not B2CS
#: (limit lowered from 2.5 lakh to 1 lakh from August 2024).
B2CL_LIMIT = Decimal('100000.00')


def is_b2cl(invoice):
    """Whether an invoice (or the invoice a credit note reverses) is B2C Large."""
    if invoice is None or invoice.buyer_gstin or invoice.supply_type != 'inter':
        return False
    return invoice.grand_total > B2CL_LIMIT
HEAD_FILL = PatternFill('solid', fgColor='1B4332')
HEAD_FONT = Font(bold=True, color='FFFFFF')


def month_bounds(year, month):
    start = date(year, month, 1)
    end = date(year + (month == 12), month % 12 + 1, 1)
    return start, end


def documents_for(year, month):
    start, end = month_bounds(year, month)
    return (
        Invoice.objects.filter(issue_date__gte=start, issue_date__lt=end)
        .select_related('original_invoice')
        .order_by('doc_type', 'issue_date', 'period', 'sequence')
    )


def _pos(code):
    return f'{code}-{STATE_NAMES.get(code, "")}'


def summarise(year, month):
    """Every figure the panel page and the workbook show, as plain data."""
    docs = list(documents_for(year, month))
    invoices = [d for d in docs if d.doc_type == Invoice.TYPE_INVOICE]
    notes = [d for d in docs if d.doc_type == Invoice.TYPE_CREDIT_NOTE]

    lines = list(
        InvoiceLine.objects.filter(invoice__in=docs).select_related('invoice')
    )

    b2b = []
    for inv in invoices:
        if not inv.buyer_gstin:
            continue
        by_rate = OrderedDict()
        for line in (l for l in lines if l.invoice_id == inv.pk):
            row = by_rate.setdefault(line.gst_rate, [ZERO, ZERO, ZERO, ZERO])
            row[0] += line.taxable_value
            row[1] += line.igst
            row[2] += line.cgst
            row[3] += line.sgst
        for rate, (taxable, igst, cgst, sgst) in by_rate.items():
            b2b.append({
                'gstin': inv.buyer_gstin, 'name': inv.buyer_name, 'number': inv.number,
                'date': inv.issue_date, 'value': inv.grand_total, 'pos': _pos(inv.place_of_supply),
                'rate': rate, 'taxable': taxable, 'igst': igst, 'cgst': cgst, 'sgst': sgst,
            })

    # B2CL: large unregistered inter-state invoices, reported one by one.
    b2cl = []
    for inv in invoices:
        if not is_b2cl(inv):
            continue
        by_rate = OrderedDict()
        for line in (l for l in lines if l.invoice_id == inv.pk):
            row = by_rate.setdefault(line.gst_rate, [ZERO, ZERO])
            row[0] += line.taxable_value
            row[1] += line.igst
        for rate, (taxable, igst) in by_rate.items():
            b2cl.append({
                'number': inv.number, 'date': inv.issue_date, 'value': inv.grand_total,
                'pos': _pos(inv.place_of_supply), 'rate': rate, 'taxable': taxable, 'igst': igst,
            })

    def b2cl_doc(doc):
        return is_b2cl(doc.original_invoice if doc.doc_type == Invoice.TYPE_CREDIT_NOTE else doc)

    # B2CS: other unregistered buyers, net of their credit notes, by place of supply and rate.
    b2cs = OrderedDict()
    by_id = {d.pk: d for d in docs}
    for line in lines:
        doc = by_id[line.invoice_id]
        if doc.buyer_gstin or b2cl_doc(doc):
            continue
        sign = -1 if doc.doc_type == Invoice.TYPE_CREDIT_NOTE else 1
        key = (doc.place_of_supply, line.gst_rate)
        row = b2cs.setdefault(key, {
            'pos': _pos(doc.place_of_supply), 'rate': line.gst_rate,
            'type': 'Intra-state' if doc.supply_type == 'intra' else 'Inter-state',
            'taxable': ZERO, 'igst': ZERO, 'cgst': ZERO, 'sgst': ZERO,
        })
        row['taxable'] += sign * line.taxable_value
        row['igst'] += sign * line.igst
        row['cgst'] += sign * line.cgst
        row['sgst'] += sign * line.sgst

    credit_rows = []
    for note in notes:
        credit_rows.append({
            'registered': bool(note.buyer_gstin), 'gstin': note.buyer_gstin, 'name': note.buyer_name,
            'number': note.number, 'date': note.issue_date,
            'original': note.original_invoice.number if note.original_invoice else '',
            'original_date': note.original_invoice.issue_date if note.original_invoice else None,
            'pos': _pos(note.place_of_supply), 'value': note.grand_total, 'taxable': note.taxable_value,
            'igst': note.igst, 'cgst': note.cgst, 'sgst': note.sgst, 'reason': note.reason,
            'b2cl': b2cl_doc(note),
        })

    hsn = OrderedDict()
    for line in lines:
        sign = -1 if line.invoice.doc_type == Invoice.TYPE_CREDIT_NOTE else 1
        key = (line.hsn_code, line.gst_rate, line.uqc)
        row = hsn.setdefault(key, {
            'hsn': line.hsn_code, 'rate': line.gst_rate, 'uqc': line.uqc,
            'qty': ZERO, 'value': ZERO, 'taxable': ZERO, 'igst': ZERO, 'cgst': ZERO, 'sgst': ZERO,
        })
        if line.kind == 'goods' and not line.description.startswith('Partial credit'):
            row['qty'] += sign * line.quantity
        row['value'] += sign * line.total
        row['taxable'] += sign * line.taxable_value
        row['igst'] += sign * line.igst
        row['cgst'] += sign * line.cgst
        row['sgst'] += sign * line.sgst

    doc_summary = []
    # One row per series: the month the switch to month-wise numbers happened
    # has old-style and new-style numbers side by side.
    for label, docs_of_type in (('Invoices for outward supply', invoices), ('Credit notes', notes)):
        series = OrderedDict()
        for doc in sorted(docs_of_type, key=lambda d: (d.financial_year, d.period, d.sequence)):
            series.setdefault((doc.financial_year, doc.period), []).append(doc)
        for group in series.values():
            doc_summary.append({
                'nature': label, 'from': group[0].number, 'to': group[-1].number,
                'total': len(group), 'cancelled': 0,
            })

    def total(rows, key):
        return sum((r[key] for r in rows), ZERO)

    totals = {
        'invoice_count': len(invoices),
        'credit_count': len(notes),
        'invoice_value': total([{'v': i.grand_total} for i in invoices], 'v'),
        'credit_value': total([{'v': n.grand_total} for n in notes], 'v'),
        'taxable': total(list(hsn.values()), 'taxable'),
        'igst': total(list(hsn.values()), 'igst'),
        'cgst': total(list(hsn.values()), 'cgst'),
        'sgst': total(list(hsn.values()), 'sgst'),
    }
    totals['tax'] = totals['igst'] + totals['cgst'] + totals['sgst']

    return {
        'b2b': b2b,
        'b2cl': b2cl,
        'b2cs': list(b2cs.values()),
        'cdnr': [r for r in credit_rows if r['registered']],
        'cdnur': [r for r in credit_rows if not r['registered'] and not r['b2cl']],
        'cdnur_b2cl': [r for r in credit_rows if r['b2cl']],
        'hsn': list(hsn.values()),
        'docs': doc_summary,
        'totals': totals,
    }


def _sheet(wb, title, headers, rows):
    ws = wb.create_sheet(title)
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = HEAD_FILL
        cell.font = HEAD_FONT
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    for row in rows:
        ws.append([float(v) if isinstance(v, Decimal) else v for v in row])
    for index, header in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(index)].width = max(12, min(40, len(header) + 4))
    ws.freeze_panes = 'A2'
    return ws


def build_workbook(year, month, seller_gstin=''):
    data = summarise(year, month)
    wb = Workbook()
    info = wb.active
    info.title = 'Summary'
    info.append(['GSTR-1 working file'])
    info['A1'].font = Font(bold=True, size=14)
    info.append(['GSTIN', seller_gstin])
    info.append(['Period', date(year, month, 1).strftime('%B %Y')])
    t = data['totals']
    for label, value in (
        ('Invoices issued', t['invoice_count']), ('Invoice value', t['invoice_value']),
        ('Credit notes issued', t['credit_count']), ('Credit note value', t['credit_value']),
        ('Net taxable value', t['taxable']), ('Net IGST', t['igst']),
        ('Net CGST', t['cgst']), ('Net SGST', t['sgst']),
    ):
        info.append([label, float(value) if isinstance(value, Decimal) else value])
    info.column_dimensions['A'].width = 26
    info.column_dimensions['B'].width = 22

    _sheet(wb, 'b2b', ['GSTIN of recipient', 'Receiver name', 'Invoice number', 'Invoice date',
                       'Invoice value', 'Place of supply', 'Reverse charge', 'Invoice type', 'Rate',
                       'Taxable value', 'IGST', 'CGST', 'SGST'],
           [[r['gstin'], r['name'], r['number'], r['date'].strftime('%d-%b-%Y'), r['value'], r['pos'],
             'N', 'Regular B2B', r['rate'], r['taxable'], r['igst'], r['cgst'], r['sgst']] for r in data['b2b']])
    _sheet(wb, 'b2cl', ['Invoice number', 'Invoice date', 'Invoice value', 'Place of supply', 'Rate',
                        'Taxable value', 'IGST'],
           [[r['number'], r['date'].strftime('%d-%b-%Y'), r['value'], r['pos'], r['rate'], r['taxable'],
             r['igst']] for r in data['b2cl']])
    _sheet(wb, 'b2cs', ['Type', 'Place of supply', 'Rate', 'Taxable value', 'IGST', 'CGST', 'SGST'],
           [['OE', r['pos'], r['rate'], r['taxable'], r['igst'], r['cgst'], r['sgst']] for r in data['b2cs']])
    note_headers = ['GSTIN of recipient', 'Receiver name', 'Note number', 'Note date', 'Against invoice',
                    'Invoice date', 'Place of supply', 'Note value', 'Taxable value', 'IGST', 'CGST', 'SGST', 'Reason']

    def note_rows(rows):
        return [[r['gstin'], r['name'], r['number'], r['date'].strftime('%d-%b-%Y'), r['original'],
                 r['original_date'].strftime('%d-%b-%Y') if r['original_date'] else '', r['pos'],
                 r['value'], r['taxable'], r['igst'], r['cgst'], r['sgst'], r['reason']] for r in rows]

    _sheet(wb, 'cdnr', note_headers, note_rows(data['cdnr']))
    # Credit notes against B2CL invoices are filed in CDNUR (type B2CL).
    _sheet(wb, 'cdnur', note_headers, note_rows(data['cdnur_b2cl']))
    # Credit notes to unregistered buyers are already netted into b2cs, which
    # is how GSTR-1 wants small B2C returns reported (CDNUR is only for B2CL
    # and exports). Listed here for reference, not to be entered again.
    _sheet(wb, 'b2c_credit_notes (ref)', note_headers, note_rows(data['cdnur']))
    _sheet(wb, 'hsn', ['HSN', 'UQC', 'Total quantity', 'Total value', 'Rate', 'Taxable value',
                       'IGST', 'CGST', 'SGST'],
           [[r['hsn'], r['uqc'], r['qty'], r['value'], r['rate'], r['taxable'], r['igst'], r['cgst'], r['sgst']]
            for r in data['hsn']])
    _sheet(wb, 'docs', ['Nature of document', 'Sr. no. from', 'Sr. no. to', 'Total number', 'Cancelled'],
           [[r['nature'], r['from'], r['to'], r['total'], r['cancelled']] for r in data['docs']])

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue(), data
