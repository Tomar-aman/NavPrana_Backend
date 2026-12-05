"""
Issuing tax invoices and credit notes.

Everything that creates an :class:`~invoicing.models.Invoice` goes through
this module, so the numbering, the snapshots and the tax rules live in one
place.

When documents are issued
-------------------------
Website orders (automatic, via :func:`sync_order_documents`):

* a tax invoice once the order is paid, or, for COD, once it ships;
* a credit note for whatever is still uncredited once an invoiced order is
  cancelled, returned or refunded.

Offline orders: only when staff press "Generate invoice" or mark the order
paid (:func:`issue_offline_invoice`).

Staff can also issue a missing website invoice by hand
(:func:`issue_order_invoice` with ``manual=True``).
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q

from . import tax
from .gst import STATE_NAMES, state_code_from_name, state_label
from .models import (
    Invoice,
    InvoiceLine,
    InvoiceSequence,
    InvoiceSettings,
    OfflineOrder,
    today_ist,
)

logger = logging.getLogger(__name__)

PAID_ORDER_STATUSES_BLOCKED = ('failed', 'cancelled', 'returned')
REVERSED_ORDER_STATUSES = ('cancelled', 'returned')

#: Orders placed this long before go-live that only become due afterwards
#: (a pending payment completing, a COD order shipping) still get a GST
#: invoice automatically. Anything older is history.
LEGACY_GRACE = timedelta(days=30)


class InvoiceError(Exception):
    """A document cannot be issued; the message is safe to show staff."""


# ---------------------------------------------------------------------------
# Numbering
# ---------------------------------------------------------------------------

def financial_year_for(day):
    """'26-27' for any date from 1 Apr 2026 to 31 Mar 2027."""
    start = day.year if day.month >= 4 else day.year - 1
    return f'{start % 100:02d}-{(start + 1) % 100:02d}'


def _next_sequence(series, financial_year):
    """
    Take the next number in a series. Must run inside ``transaction.atomic``.

    The sequence row is locked until the surrounding transaction ends, so two
    documents issued at the same moment queue up rather than share a number,
    and a rolled-back issue gives its number back instead of leaving a gap.
    """
    try:
        with transaction.atomic():
            InvoiceSequence.objects.get_or_create(series=series, financial_year=financial_year)
    except IntegrityError:
        pass  # created by a concurrent issue; the lock below waits for it
    seq = InvoiceSequence.objects.select_for_update().get(series=series, financial_year=financial_year)
    seq.last_number += 1
    seq.save(update_fields=['last_number'])
    return seq.last_number


def period_for(day):
    """'2612' for any date in December 2026."""
    return f'{day.year % 100:02d}{day.month:02d}'


def _format_number(prefix, period, sequence):
    """Letters and digits only: NP + 2612 + 00001 → NP261200001."""
    if sequence > 99999:
        raise InvoiceError('More than 99,999 documents in one month; the number would not fit.')
    return f'{prefix}{period}{sequence:05d}'


def _check_date_order(doc_type, issue_date, financial_year):
    """GST expects numbers and dates to run in the same order, and no future dates."""
    if issue_date > today_ist():
        raise InvoiceError('An invoice cannot be dated in the future.')
    latest = (
        Invoice.objects.filter(doc_type=doc_type)
        .order_by('-issue_date').values_list('issue_date', flat=True).first()
    )
    if latest and issue_date < latest:
        raise InvoiceError(
            f'The date {issue_date:%d %b %Y} is earlier than the last document in this series '
            f'({latest:%d %b %Y}). Use {latest:%d %b %Y} or later.'
        )


# ---------------------------------------------------------------------------
# Building a document
# ---------------------------------------------------------------------------

_SIZE_WORDS = (('litres', 'l'), ('litre', 'l'), ('liters', 'l'), ('liter', 'l'), ('ltr', 'l'),
               ('grams', 'g'), ('gram', 'g'), ('gms', 'g'), ('gm', 'g'))


def _size_key(text):
    """'1 Ltr' and '1L' compare equal, so a size already in the name is not repeated."""
    text = text.lower()
    for word, short in _SIZE_WORDS:
        text = text.replace(word, short)
    return ''.join(ch for ch in text if ch.isalnum())


def _product_line(product, quantity, unit_price, force_inclusive=False):
    from product.models import Category
    gst = Category.gst_for(product.category if product else None)
    if force_inclusive:
        # The storefront charges the listed price as it stands, so for a
        # website order that price always contains the GST.
        gst['prices_include_gst'] = True
    name = (product.name or f'Product #{product.pk}') if product else 'Product'
    size = getattr(product, 'size', '') if product else ''
    if size and _size_key(size) not in _size_key(name):
        name = f'{name} ({size})'
    return tax.LineInput(
        description=name,
        quantity=Decimal(quantity),
        unit_price=Decimal(unit_price),
        gst_rate=Decimal(gst['gst_rate']),
        hsn_code=gst['hsn_code'],
        uqc=gst['uqc'],
        prices_include_gst=gst['prices_include_gst'],
        product_id=product.pk if product else None,
    )


def _charge_line(description, amount):
    from product.models import Category
    gst = Category.DEFAULT_GST
    return tax.LineInput(
        description=description,
        quantity=Decimal('1'),
        unit_price=Decimal(amount),
        gst_rate=Decimal(gst['gst_rate']),  # replaced by the goods rate in compute()
        hsn_code=gst['hsn_code'],
        uqc='NOS',
        kind='charge',
    )


def _create_document(*, doc_type, channel, issue_date, buyer, result, issued_by=None,
                     order=None, offline_order=None, original_invoice=None, reason='',
                     payment_note='', source_reference=''):
    """Write one Invoice and its lines. Caller holds ``transaction.atomic``."""
    settings_obj = InvoiceSettings.load()
    if not settings_obj.gstin:
        raise InvoiceError('Seller GSTIN is missing. Fill in Billing → Invoice settings first.')

    financial_year = financial_year_for(issue_date)
    _check_date_order(doc_type, issue_date, financial_year)
    prefix = settings_obj.invoice_prefix if doc_type == Invoice.TYPE_INVOICE else settings_obj.credit_note_prefix
    period = period_for(issue_date)
    sequence = _next_sequence(f'{doc_type}:{period}', financial_year)

    invoice = Invoice.objects.create(
        doc_type=doc_type,
        number=_format_number(prefix, period, sequence),
        financial_year=financial_year,
        period=period,
        sequence=sequence,
        issue_date=issue_date,
        channel=channel,
        order=order,
        offline_order=offline_order,
        original_invoice=original_invoice,
        reason=reason[:255],
        seller=settings_obj.snapshot(),
        buyer_name=buyer['name'][:200],
        buyer_phone=buyer.get('phone', '')[:30],
        buyer_email=buyer.get('email', '') or '',
        buyer_gstin=buyer.get('gstin', ''),
        buyer_address=buyer['address'],
        buyer_state_code=buyer['state_code'],
        place_of_supply=buyer['state_code'],
        supply_type='intra' if result.intra_state else 'inter',
        payment_note=payment_note[:120],
        source_reference=source_reference[:40],
        taxable_value=result.taxable_value,
        cgst=result.cgst,
        sgst=result.sgst,
        igst=result.igst,
        discount=result.discount,
        round_off=result.round_off,
        grand_total=result.grand_total,
        issued_by=issued_by,
    )
    InvoiceLine.objects.bulk_create([
        InvoiceLine(
            invoice=invoice,
            position=index,
            kind=line.kind,
            product_id=line.product_id,
            description=line.description[:255],
            hsn_code=line.hsn_code,
            uqc=line.uqc,
            quantity=line.quantity,
            unit_price=line.unit_price,
            gross=line.gross,
            discount=line.discount,
            taxable_value=line.taxable_value,
            gst_rate=line.gst_rate,
            cgst=line.cgst,
            sgst=line.sgst,
            igst=line.igst,
            total=line.total,
        )
        for index, line in enumerate(result.lines, start=1)
    ])

    invoice_id = invoice.pk
    transaction.on_commit(lambda: _queue_pdf(invoice_id))
    return invoice


def _queue_pdf(invoice_id):
    try:
        from .tasks import build_invoice_pdf
        build_invoice_pdf.delay(invoice_id)
    except Exception:  # broker down: the PDF is built on first download instead
        logger.warning('Could not queue PDF build for invoice %s', invoice_id, exc_info=True)


def _seller_state():
    return InvoiceSettings.load().state_code


# ---------------------------------------------------------------------------
# Website orders
# ---------------------------------------------------------------------------

def _order_buyer(order):
    address = order.address
    user = order.user
    if address is None:
        raise InvoiceError(f'Order {order.order_number} has no shipping address.')
    state_code = address.state_code or state_code_from_name(address.state)
    if state_code not in STATE_NAMES:
        raise InvoiceError(
            f'Cannot tell which state "{address.state}" is on order {order.order_number}. '
            'Correct the state on the address, then issue the invoice.'
        )
    lines = [address.address_line1, address.address_line2,
             f'{address.city}, {STATE_NAMES[state_code]} {address.postal_code}'.strip()]
    name = f'{user.first_name} {user.last_name}'.strip() or user.email or user.phone_number or f'Customer #{user.pk}'
    return {
        'name': name,
        'phone': str(address.phone or user.phone_number or ''),
        'email': user.email or '',
        'gstin': '',
        'address': '\n'.join(part for part in lines if part),
        'state_code': state_code,
    }


def _order_payment_note(order):
    if order.payment_method == 'cod':
        return 'Cash on delivery' + (' · paid' if order.payment_status == 'paid' else '')
    return 'Paid online' + (f' · {order.transaction_id}' if order.transaction_id else '')


def order_tax_result(order):
    """The tax breakdown an invoice for this order would carry."""
    items = list(order.items.select_related('product__category'))
    if not items:
        raise InvoiceError(f'Order {order.order_number} has no items.')
    lines = [_product_line(item.product, item.quantity, item.price, force_inclusive=True) for item in items]
    if order.shipping_fee and order.shipping_fee > 0:
        lines.append(_charge_line('Delivery charges', order.shipping_fee))
    if order.handling_fee and order.handling_fee > 0:
        lines.append(_charge_line('COD handling charges', order.handling_fee))
    discount = (order.discount_amount or Decimal('0')) + (order.prepaid_discount or Decimal('0'))
    buyer = _order_buyer(order)
    try:
        return tax.compute(
            lines,
            discount=discount,
            intra_state=buyer['state_code'] == _seller_state(),
            target_total=order.final_amount,
        ), buyer
    except tax.TaxError as exc:
        raise InvoiceError(f'Order {order.order_number}: {exc}') from exc


def order_invoice_due(order):
    """Whether a website order has reached the point where GST needs an invoice."""
    if order.status in PAID_ORDER_STATUSES_BLOCKED or order.payment_status == 'refunded':
        return False
    if order.payment_status == 'paid':
        return True
    return order.payment_method == 'cod' and order.status in ('shipped', 'delivered')


def legacy_exempt_q(cutoff):
    """
    Orders from before go-live that never get an automatic GST invoice.

    An order placed before ``auto_issue_from`` is left alone if it already has
    a legacy INV-100 PDF, was already delivered, or is older than
    :data:`LEGACY_GRACE`. A recent one that becomes due after go-live (pending
    payment completing, COD shipping) is invoiced like any new order.
    """
    if not cutoff:
        return Q(pk__in=[])
    has_legacy = Q(invoice__isnull=False) & ~Q(invoice='')
    return Q(created_at__lt=cutoff) & (
        has_legacy | Q(status='delivered') | Q(created_at__lt=cutoff - LEGACY_GRACE)
    )


def _is_legacy_exempt(order, cutoff):
    if not cutoff or not order.created_at or order.created_at >= cutoff:
        return False
    return bool(order.invoice) or order.status == 'delivered' or order.created_at < cutoff - LEGACY_GRACE


def orders_missing_invoice():
    """Website orders that GST says should have an invoice by now but do not."""
    from orders.models import Order

    cutoff = InvoiceSettings.load().auto_issue_from
    return (
        Order.objects.exclude(status__in=PAID_ORDER_STATUSES_BLOCKED)
        .exclude(payment_status='refunded')
        .filter(Q(payment_status='paid') | Q(payment_method='cod', status__in=('shipped', 'delivered')))
        .exclude(tax_documents__doc_type=Invoice.TYPE_INVOICE)
        .exclude(legacy_exempt_q(cutoff))
    )


def issue_order_invoice(order, issued_by=None, manual=False):
    """
    Issue the tax invoice for a website order, or return the one it has.

    Automatic calls skip orders from before go-live (see
    :func:`legacy_exempt_q`) and orders that are not due yet.
    """
    from orders.models import Order

    existing = Invoice.objects.filter(order=order, doc_type=Invoice.TYPE_INVOICE).first()
    if existing:
        return existing

    if not manual:
        if _is_legacy_exempt(order, InvoiceSettings.load().auto_issue_from):
            return None
        if not order_invoice_due(order):
            return None
    elif order.status == 'failed' or order.status in REVERSED_ORDER_STATUSES:
        raise InvoiceError(f'Order {order.order_number} is {order.get_status_display().lower()}; it cannot be invoiced.')
    elif not order_invoice_due(order):
        # Manual issue only skips the go-live cutoff; GST still wants the
        # invoice at payment, or at dispatch for cash on delivery.
        raise InvoiceError(
            f'Order {order.order_number} is not paid yet. A prepaid order is invoiced once paid; '
            'a COD order once it ships.'
        )

    with transaction.atomic():
        # Lock the order so a webhook retry and a staff click cannot both issue.
        order = Order.objects.select_for_update().get(pk=order.pk)
        existing = Invoice.objects.filter(order=order, doc_type=Invoice.TYPE_INVOICE).first()
        if existing:
            return existing
        result, buyer = order_tax_result(order)
        return _create_document(
            doc_type=Invoice.TYPE_INVOICE,
            channel='website',
            issue_date=today_ist(),
            buyer=buyer,
            result=result,
            issued_by=issued_by,
            order=order,
            payment_note=_order_payment_note(order),
            source_reference=f'Order {order.order_number}',
        )


def sync_order_documents(order):
    """
    Bring a website order's invoice and credit notes in line with its state.

    Safe to call any number of times: it only ever issues what is missing.
    Errors are logged rather than raised, because this runs after an order
    save that must not fail because of invoicing.
    """
    try:
        invoice = issue_order_invoice(order)
        if invoice is None:
            invoice = Invoice.objects.filter(order=order, doc_type=Invoice.TYPE_INVOICE).first()
        reversed_order = order.status in REVERSED_ORDER_STATUSES
        # A gateway refund records its own (possibly partial) credit note; only
        # a refund that arrived without one is credited in full here.
        refunded_uncredited = order.payment_status == 'refunded' and not (
            invoice and invoice.credit_notes.exists()
        )
        if invoice and (reversed_order or refunded_uncredited):
            if invoice.creditable_amount() > 0:
                reason = {
                    'cancelled': 'Order cancelled',
                    'returned': 'Goods returned',
                }.get(order.status, 'Payment refunded')
                issue_credit_note(invoice, reason=reason)
        return invoice
    except InvoiceError as exc:
        logger.error('Invoice not issued for order %s: %s', order.pk, exc)
    except Exception:
        logger.exception('Invoice sync failed for order %s', order.pk)
    return None


def schedule_order_sync(order):
    """Run :func:`sync_order_documents` once the current transaction commits."""
    order_id = order.pk

    def _run():
        from orders.models import Order
        fresh = Order.objects.select_related('user', 'address').filter(pk=order_id).first()
        if fresh is not None:
            sync_order_documents(fresh)

    transaction.on_commit(_run)


# ---------------------------------------------------------------------------
# Offline orders
# ---------------------------------------------------------------------------

#: Rule 46(1)(e): an unregistered buyer's name and address must be on the
#: invoice when its value is Rs 50,000 or more. Below that they are optional.
B2C_ADDRESS_LIMIT = Decimal('50000.00')


def _offline_buyer(offline):
    if offline.state_code not in STATE_NAMES:
        raise InvoiceError('Choose the customer\'s state before issuing the invoice.')
    if (not offline.buyer_gstin and (offline.total_amount or 0) >= B2C_ADDRESS_LIMIT
            and not (offline.customer_name.strip() and offline.address_line1.strip())):
        raise InvoiceError(
            'For a bill of ₹50,000 or more, GST needs the customer\'s name and address on the invoice. '
            'Add them to the order first.'
        )
    city_line = ', '.join(part for part in (offline.city.strip(), STATE_NAMES[offline.state_code]) if part)
    lines = [offline.address_line1, offline.address_line2, f'{city_line} {offline.postal_code}'.strip()]
    if not (offline.address_line1.strip() or offline.city.strip() or offline.postal_code.strip()):
        lines = []  # counter sale: the State line below the address says it all
    return {
        'name': offline.customer_name.strip() or 'Walk-in customer',
        'phone': offline.phone,
        'email': offline.email,
        'gstin': offline.buyer_gstin,
        'address': '\n'.join(part for part in lines if part),
        'state_code': offline.state_code,
    }


def offline_tax_result(offline):
    items = list(offline.items.select_related('product__category'))
    if not items:
        raise InvoiceError('Add at least one product before issuing the invoice.')
    lines = [_product_line(item.product, item.quantity, item.unit_price) for item in items]
    if offline.delivery_charge and offline.delivery_charge > 0:
        lines.append(_charge_line('Delivery charges', offline.delivery_charge))
    buyer = _offline_buyer(offline)
    try:
        result = tax.compute(
            lines,
            discount=offline.extra_discount or Decimal('0'),
            intra_state=buyer['state_code'] == _seller_state(),
            target_total=offline.total_amount if offline.total_amount else None,
        )
    except tax.TaxError as exc:
        raise InvoiceError(str(exc)) from exc
    return result, buyer


def issue_offline_invoice(offline, issued_by=None, issue_date=None):
    """Issue the tax invoice for an offline order, or return the one it has."""
    with transaction.atomic():
        offline = OfflineOrder.objects.select_for_update().get(pk=offline.pk)
        existing = offline.invoices.filter(doc_type=Invoice.TYPE_INVOICE).first()
        if existing:
            return existing
        if offline.status == 'cancelled':
            raise InvoiceError('A cancelled offline order cannot be invoiced.')
        offline.recalculate(save=False)
        result, buyer = offline_tax_result(offline)
        payment = offline.get_payment_mode_display()
        if offline.payment_status == 'paid':
            payment += ' · paid'
        elif offline.payment_mode == 'credit':
            payment += ' · due'
        if offline.payment_reference:
            payment += f' · {offline.payment_reference}'
        invoice = _create_document(
            doc_type=Invoice.TYPE_INVOICE,
            channel='offline',
            issue_date=issue_date or today_ist(),
            buyer=buyer,
            result=result,
            issued_by=issued_by,
            offline_order=offline,
            payment_note=payment,
            source_reference=offline.reference,
        )
        offline.status = 'confirmed'
        offline.save(update_fields=['status', 'subtotal', 'total_amount', 'updated_at'])
        return invoice


# ---------------------------------------------------------------------------
# Credit notes
# ---------------------------------------------------------------------------

def issue_credit_note(invoice, amount=None, reason='', issued_by=None):
    """
    Reverse all, or ``amount`` rupees, of an invoice.

    A full credit note copies the invoice's lines. A partial one shares the
    amount over the lines in proportion and re-derives the tax on each.
    """
    if invoice.is_credit_note:
        raise InvoiceError('A credit note cannot be credited again.')

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        remaining = invoice.creditable_amount()
        if remaining <= 0:
            raise InvoiceError(f'{invoice.number} has already been fully credited.')
        amount = remaining if amount is None else tax.q2(amount)
        if amount <= 0:
            raise InvoiceError('The credit amount must be more than zero.')
        if amount > remaining:
            raise InvoiceError(f'Only ₹{remaining} of {invoice.number} is left to credit.')

        originals = list(invoice.lines.all())
        intra = invoice.supply_type == 'intra'
        if amount == invoice.grand_total:
            # Whole invoice: mirror its lines exactly.
            result = tax.TaxResult(intra_state=intra)
            for line in originals:
                result.lines.append(tax.LineResult(
                    description=line.description, kind=line.kind, hsn_code=line.hsn_code,
                    uqc=line.uqc, quantity=line.quantity, unit_price=line.unit_price,
                    gross=line.gross, discount=line.discount, taxable_value=line.taxable_value,
                    gst_rate=line.gst_rate, cgst=line.cgst, sgst=line.sgst, igst=line.igst,
                    total=line.total, product_id=line.product_id,
                ))
            result.taxable_value = invoice.taxable_value
            result.cgst, result.sgst, result.igst = invoice.cgst, invoice.sgst, invoice.igst
            result.round_off = invoice.round_off
            result.grand_total = invoice.grand_total
        else:
            base = sum((line.total for line in originals), Decimal('0'))
            fraction = amount / base if base else Decimal('0')
            scaled = tax.scale(originals, fraction)
            if not scaled:
                raise InvoiceError('The credit amount is too small to share over the lines.')
            # Scaling rounds each line to paise; the last line takes the gap so
            # the lines add up to exactly the amount credited.
            gap = amount - sum((line.unit_price for line in scaled), Decimal('0'))
            scaled[-1].unit_price += gap
            for line in scaled:
                line.description = f'Partial credit: {line.description}'
            try:
                result = tax.compute(scaled, intra_state=intra, target_total=amount)
            except tax.TaxError as exc:
                raise InvoiceError(str(exc)) from exc
            if amount == remaining:
                _settle_final_credit(invoice, result)

        buyer = {
            'name': invoice.buyer_name,
            'phone': invoice.buyer_phone,
            'email': invoice.buyer_email,
            'gstin': invoice.buyer_gstin,
            'address': invoice.buyer_address,
            'state_code': invoice.buyer_state_code,
        }
        return _create_document(
            doc_type=Invoice.TYPE_CREDIT_NOTE,
            channel=invoice.channel,
            issue_date=max(today_ist(), invoice.issue_date),
            buyer=buyer,
            result=result,
            issued_by=issued_by,
            order=invoice.order,
            offline_order=invoice.offline_order,
            original_invoice=invoice,
            reason=reason or 'Credit note',
            payment_note=invoice.payment_note,
            source_reference=invoice.source_reference,
        )


def _settle_final_credit(invoice, result):
    """
    Make the last credit note bring the invoice's tax exactly to zero.

    Each partial credit re-derives its tax and rounds to paise, so several of
    them can drift from the invoice by a few paise. The note that credits the
    remainder absorbs that drift on its last line.
    """
    from django.db.models import Sum

    credited = invoice.credit_notes.aggregate(c=Sum('cgst'), s=Sum('sgst'), i=Sum('igst'))
    want = {
        'cgst': invoice.cgst - (credited['c'] or Decimal('0')),
        'sgst': invoice.sgst - (credited['s'] or Decimal('0')),
        'igst': invoice.igst - (credited['i'] or Decimal('0')),
    }
    last = result.lines[-1]
    for field in ('cgst', 'sgst', 'igst'):
        delta = want[field] - getattr(result, field)
        if delta:
            setattr(last, field, getattr(last, field) + delta)
            last.taxable_value -= delta
            setattr(result, field, want[field])
            result.taxable_value -= delta


def describe_state(code):
    return state_label(code)
