"""
Tax invoices, credit notes, their numbering, and offline sales.

An :class:`Invoice` is its own record, separate from the order it bills. It
copies everything it prints (seller, buyer, address, every line and tax figure)
at the moment it is issued and can never be edited afterwards; a correction is
a credit note, which is an Invoice row of type ``credit_note`` pointing at the
original.
"""

from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.functional import LazyObject
from django.utils.translation import gettext_lazy as _

from .gst import STATE_CHOICES, state_label

IST = ZoneInfo('Asia/Kolkata')


def today_ist():
    """The calendar date in India. The server's TIME_ZONE is UTC."""
    return timezone.now().astimezone(IST).date()


class PrivateInvoiceStorage(LazyObject):
    """Invoice PDFs live outside MEDIA_ROOT, which is served to anyone."""

    def _setup(self):
        self._wrapped = FileSystemStorage(
            location=str(settings.PRIVATE_MEDIA_ROOT / 'invoices'),
            base_url=None,
        )


private_invoice_storage = PrivateInvoiceStorage()


def _invoice_pdf_path(instance, filename):
    return f'{instance.financial_year}/{instance.doc_type}/{filename}'


PAYMENT_MODE_CHOICES = (
    ('cash', 'Cash'),
    ('upi', 'UPI'),
    ('bank_transfer', 'Bank transfer'),
    ('card', 'Card'),
    ('credit', 'Credit (pay later)'),
)


class InvoiceSettings(models.Model):
    """The seller's details and numbering options. One row, edited in the panel."""

    SINGLETON_ID = 1

    legal_name = models.CharField(_('legal name'), max_length=200)
    trade_name = models.CharField(_('trade name'), max_length=200, blank=True)
    gstin = models.CharField(
        _('GSTIN'), max_length=15,
        validators=[RegexValidator(r'^\d{2}[A-Z0-9]{13}$', 'Enter a 15-character GSTIN.')],
    )
    address = models.TextField(_('registered address'))
    state_code = models.CharField(_('state'), max_length=2, choices=STATE_CHOICES)
    email = models.EmailField(_('email'), blank=True)
    phone = models.CharField(_('phone'), max_length=30, blank=True)

    # Numbers are letters and digits only: prefix + YYMM + 5-digit counter
    # (NP261200001), well inside GST's 16-character limit.
    invoice_prefix = models.CharField(
        _('invoice prefix'), max_length=3, default='NP',
        validators=[RegexValidator(r'^[A-Z]{1,3}$', 'Use 1-3 capital letters.')],
        help_text=_('Printed before every invoice number, e.g. NP → NP261200001 (Dec 2026, no. 1)'),
    )
    credit_note_prefix = models.CharField(
        _('credit note prefix'), max_length=3, default='CN',
        validators=[RegexValidator(r'^[A-Z]{1,3}$', 'Use 1-3 capital letters.')],
        help_text=_('e.g. CN → CN261200001'),
    )
    auto_issue_from = models.DateTimeField(
        _('issue automatically for orders placed from'),
        null=True, blank=True,
        help_text=_(
            'Website orders placed before this moment keep their old invoice and '
            'never get one automatically. Staff can still issue one by hand.'
        ),
    )
    signatory_name = models.CharField(_('authorised signatory'), max_length=120, blank=True)
    footer_note = models.TextField(
        _('footer note'), blank=True,
        default='This is a computer-generated invoice and does not require a signature.',
    )
    updated_at = models.DateTimeField(_('updated at'), auto_now=True)

    class Meta:
        verbose_name = _('invoice settings')
        verbose_name_plural = _('invoice settings')

    def __str__(self):
        return 'Invoice settings'

    def save(self, *args, **kwargs):
        self.pk = self.SINGLETON_ID
        self.gstin = (self.gstin or '').upper().strip()
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj = cls.objects.filter(pk=cls.SINGLETON_ID).first()
        if obj:
            return obj
        seller = getattr(settings, 'SELLER_DETAILS', {}) or {}
        obj, _created = cls.objects.get_or_create(
            pk=cls.SINGLETON_ID,
            defaults={
                'legal_name': seller.get('legal_name', 'NavPrana Organics'),
                'trade_name': seller.get('trade_name', 'NavPrana'),
                'gstin': seller.get('gstin', ''),
                'address': seller.get('address', ''),
                'state_code': seller.get('state_code', '23'),
                'email': seller.get('email', ''),
                'phone': seller.get('phone', ''),
                'auto_issue_from': timezone.now(),
            },
        )
        return obj

    @property
    def state_display(self):
        return state_label(self.state_code)

    def snapshot(self):
        return {
            'legal_name': self.legal_name,
            'trade_name': self.trade_name,
            'gstin': self.gstin,
            'address': self.address,
            'state_code': self.state_code,
            'state': state_label(self.state_code),
            'email': self.email,
            'phone': self.phone,
            'signatory_name': self.signatory_name,
            'footer_note': self.footer_note,
        }


class InvoiceSequence(models.Model):
    """The last number used in one series for one financial year."""

    series = models.CharField(_('series'), max_length=20)
    financial_year = models.CharField(_('financial year'), max_length=5)  # '26-27'
    last_number = models.PositiveIntegerField(_('last number'), default=0)

    class Meta:
        verbose_name = _('invoice sequence')
        constraints = [
            models.UniqueConstraint(fields=['series', 'financial_year'], name='uniq_invoice_sequence'),
        ]

    def __str__(self):
        return f'{self.series} {self.financial_year}: {self.last_number}'


class OfflineOrder(models.Model):
    """A sale made outside the website: shop counter, phone, WhatsApp, bulk buyer."""

    STATUS_CHOICES = (
        ('draft', 'Draft'),
        ('confirmed', 'Confirmed'),
        ('cancelled', 'Cancelled'),
    )
    PAYMENT_STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('paid', 'Paid'),
        ('refunded', 'Refunded'),
    )

    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='offline_orders', verbose_name=_('linked website customer'),
    )
    customer_name = models.CharField(
        _('customer name'), max_length=200, blank=True,
        help_text=_('Leave blank for a walk-in customer.'),
    )
    phone = models.CharField(_('phone'), max_length=20, blank=True)
    email = models.EmailField(_('email'), blank=True)
    address_line1 = models.CharField(_('address line 1'), max_length=255, blank=True)
    address_line2 = models.CharField(_('address line 2'), max_length=255, blank=True)
    city = models.CharField(_('city'), max_length=100, blank=True)
    state_code = models.CharField(
        _('state'), max_length=2, choices=STATE_CHOICES, default='23',
        help_text=_('Where the goods are delivered. For a counter sale, the shop\'s state.'),
    )
    postal_code = models.CharField(_('PIN code'), max_length=10, blank=True)
    buyer_gstin = models.CharField(
        _('buyer GSTIN (optional)'), max_length=15, blank=True,
        help_text=_('Only if the buyer is a GST-registered business. Leave blank for everyone else.'),
    )

    status = models.CharField(_('status'), max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    payment_mode = models.CharField(_('payment mode'), max_length=20, choices=PAYMENT_MODE_CHOICES, default='cash')
    payment_status = models.CharField(
        _('payment status'), max_length=20, choices=PAYMENT_STATUS_CHOICES, default='pending', db_index=True,
    )
    payment_reference = models.CharField(_('payment reference'), max_length=100, blank=True)
    paid_at = models.DateTimeField(_('paid at'), null=True, blank=True)
    extra_discount = models.DecimalField(
        _('extra discount (incl. GST)'), max_digits=10, decimal_places=2, default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0'))],
    )
    delivery_charge = models.DecimalField(
        _('delivery charge (incl. GST)'), max_digits=10, decimal_places=2, default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0'))],
    )
    subtotal = models.DecimalField(_('items total'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(_('total'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    notes = models.TextField(_('notes'), blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', verbose_name=_('created by'),
    )
    created_at = models.DateTimeField(_('created at'), auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(_('updated at'), auto_now=True)

    class Meta:
        verbose_name = _('offline order')
        verbose_name_plural = _('offline orders')
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.reference} · {self.customer_name or "Walk-in customer"}'

    @property
    def reference(self):
        return f'OFF-{self.pk}' if self.pk else 'OFF-new'

    @property
    def state_display(self):
        return state_label(self.state_code)

    @property
    def is_editable(self):
        """Contents can change only until an invoice exists."""
        return self.status != 'cancelled' and not self.has_invoice

    @property
    def has_invoice(self):
        return self.pk is not None and self.invoices.filter(doc_type=Invoice.TYPE_INVOICE).exists()

    def recalculate(self, save=True):
        subtotal = self.items.aggregate(total=Sum('line_total'))['total'] or Decimal('0.00')
        self.subtotal = subtotal
        discount = min(self.extra_discount or Decimal('0'), subtotal)
        self.total_amount = (subtotal - discount + (self.delivery_charge or Decimal('0'))).quantize(
            Decimal('1'), rounding=ROUND_HALF_UP,
        )
        if save:
            self.save(update_fields=['subtotal', 'total_amount', 'updated_at'])
        return self.total_amount

    def clean(self):
        from .gst import is_valid_gstin, normalise_gstin
        self.buyer_gstin = normalise_gstin(self.buyer_gstin)
        if self.buyer_gstin and not is_valid_gstin(self.buyer_gstin):
            raise ValidationError({'buyer_gstin': 'This GSTIN is not valid. Check the 15 characters.'})
        if self.buyer_gstin and self.buyer_gstin[:2] != self.state_code:
            raise ValidationError({'state_code': 'The state must match the first two digits of the GSTIN.'})


class OfflineOrderItem(models.Model):
    offline_order = models.ForeignKey(OfflineOrder, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('product.Product', on_delete=models.PROTECT, related_name='offline_items')
    quantity = models.PositiveIntegerField(_('quantity'), validators=[MinValueValidator(1)])
    unit_price = models.DecimalField(
        _('price incl. GST'), max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal('0'))],
    )
    catalog_price = models.DecimalField(
        _('catalog price at the time'), max_digits=10, decimal_places=2, default=Decimal('0.00'),
    )
    line_total = models.DecimalField(_('amount'), max_digits=12, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        verbose_name = _('offline order item')
        ordering = ['pk']

    def __str__(self):
        return f'{self.quantity} × {self.product}'

    def save(self, *args, **kwargs):
        self.line_total = (self.unit_price or Decimal('0')) * (self.quantity or 0)
        super().save(*args, **kwargs)

    @property
    def price_changed(self):
        return self.catalog_price and self.unit_price != self.catalog_price


class InvoiceQuerySet(models.QuerySet):
    def invoices(self):
        return self.filter(doc_type=Invoice.TYPE_INVOICE)

    def credit_notes(self):
        return self.filter(doc_type=Invoice.TYPE_CREDIT_NOTE)


class Invoice(models.Model):
    """A tax invoice or credit note, frozen at the moment it is issued."""

    TYPE_INVOICE = 'invoice'
    TYPE_CREDIT_NOTE = 'credit_note'
    DOC_TYPE_CHOICES = (
        (TYPE_INVOICE, 'Tax invoice'),
        (TYPE_CREDIT_NOTE, 'Credit note'),
    )
    CHANNEL_CHOICES = (
        ('website', 'Website'),
        ('offline', 'Offline'),
    )
    SUPPLY_CHOICES = (
        ('intra', 'Intra-state (CGST + SGST)'),
        ('inter', 'Inter-state (IGST)'),
    )

    doc_type = models.CharField(_('type'), max_length=20, choices=DOC_TYPE_CHOICES, default=TYPE_INVOICE, db_index=True)
    number = models.CharField(_('number'), max_length=16, unique=True)
    financial_year = models.CharField(_('financial year'), max_length=5, db_index=True)
    # YYMM of the issue date; the counter restarts every month. Blank on
    # documents issued before month-wise numbering.
    period = models.CharField(_('period'), max_length=4, blank=True, default='')
    sequence = models.PositiveIntegerField(_('sequence'))
    issue_date = models.DateField(_('date'), db_index=True)
    channel = models.CharField(_('channel'), max_length=10, choices=CHANNEL_CHOICES, db_index=True)

    order = models.ForeignKey(
        'orders.Order', on_delete=models.PROTECT, null=True, blank=True, related_name='tax_documents',
    )
    offline_order = models.ForeignKey(
        OfflineOrder, on_delete=models.PROTECT, null=True, blank=True, related_name='invoices',
    )
    original_invoice = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True, related_name='credit_notes',
        verbose_name=_('against invoice'),
    )
    reason = models.CharField(_('reason'), max_length=255, blank=True)

    seller = models.JSONField(_('seller details'), default=dict)
    buyer_name = models.CharField(_('buyer name'), max_length=200)
    buyer_phone = models.CharField(_('buyer phone'), max_length=30, blank=True)
    buyer_email = models.EmailField(_('buyer email'), blank=True)
    buyer_gstin = models.CharField(_('buyer GSTIN'), max_length=15, blank=True)
    buyer_address = models.TextField(_('billing address'))
    buyer_state_code = models.CharField(_('buyer state'), max_length=2, choices=STATE_CHOICES)
    place_of_supply = models.CharField(_('place of supply'), max_length=2, choices=STATE_CHOICES)
    supply_type = models.CharField(_('supply type'), max_length=5, choices=SUPPLY_CHOICES)
    payment_note = models.CharField(_('payment'), max_length=120, blank=True)
    source_reference = models.CharField(_('order reference'), max_length=40, blank=True)

    taxable_value = models.DecimalField(_('taxable value'), max_digits=12, decimal_places=2)
    cgst = models.DecimalField(_('CGST'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    sgst = models.DecimalField(_('SGST'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    igst = models.DecimalField(_('IGST'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    discount = models.DecimalField(_('discount'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    round_off = models.DecimalField(_('round-off'), max_digits=6, decimal_places=2, default=Decimal('0.00'))
    grand_total = models.DecimalField(_('grand total'), max_digits=12, decimal_places=2)

    pdf = models.FileField(_('PDF'), storage=private_invoice_storage, upload_to=_invoice_pdf_path, blank=True)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        verbose_name=_('issued by'),
    )
    created_at = models.DateTimeField(_('issued at'), auto_now_add=True)

    objects = InvoiceQuerySet.as_manager()

    #: The only fields that may change after issue.
    MUTABLE_FIELDS = frozenset({'pdf'})

    class Meta:
        verbose_name = _('invoice')
        verbose_name_plural = _('invoices')
        ordering = ['-issue_date', '-sequence']
        constraints = [
            models.UniqueConstraint(
                fields=['doc_type', 'financial_year', 'period', 'sequence'], name='uniq_invoice_series_number_v2',
            ),
            models.UniqueConstraint(
                fields=['order'], condition=Q(doc_type='invoice', order__isnull=False),
                name='one_invoice_per_order',
            ),
            models.UniqueConstraint(
                fields=['offline_order'], condition=Q(doc_type='invoice', offline_order__isnull=False),
                name='one_invoice_per_offline_order',
            ),
            models.CheckConstraint(
                condition=(
                    Q(order__isnull=False, offline_order__isnull=True)
                    | Q(order__isnull=True, offline_order__isnull=False)
                ),
                name='invoice_has_one_source',
            ),
        ]

    def __str__(self):
        return f'{self.get_doc_type_display()} {self.number}'

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            update_fields = kwargs.get('update_fields')
            if update_fields is None or not set(update_fields) <= self.MUTABLE_FIELDS:
                raise ValidationError('An issued invoice cannot be changed. Issue a credit note instead.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Invoices and credit notes cannot be deleted.')

    @property
    def is_credit_note(self):
        return self.doc_type == self.TYPE_CREDIT_NOTE

    @property
    def total_tax(self):
        return self.cgst + self.sgst + self.igst

    @property
    def is_intra_state(self):
        return self.supply_type == 'intra'

    @property
    def is_b2b(self):
        return bool(self.buyer_gstin)

    @property
    def place_of_supply_display(self):
        return state_label(self.place_of_supply)

    @property
    def buyer_state_display(self):
        return state_label(self.buyer_state_code)

    def credited_total(self):
        """How much of this invoice has been reversed by credit notes."""
        if self.is_credit_note:
            return Decimal('0.00')
        return self.credit_notes.aggregate(total=Sum('grand_total'))['total'] or Decimal('0.00')

    def creditable_amount(self):
        return max(self.grand_total - self.credited_total(), Decimal('0.00'))


class InvoiceLine(models.Model):
    KIND_CHOICES = (
        ('goods', 'Goods'),
        ('charge', 'Charge'),
    )

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='lines')
    position = models.PositiveSmallIntegerField(_('position'))
    kind = models.CharField(_('kind'), max_length=10, choices=KIND_CHOICES, default='goods')
    product = models.ForeignKey('product.Product', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    description = models.CharField(_('description'), max_length=255)
    hsn_code = models.CharField(_('HSN'), max_length=8, blank=True)
    uqc = models.CharField(_('unit'), max_length=3, default='NOS')
    quantity = models.DecimalField(_('quantity'), max_digits=10, decimal_places=2)
    unit_price = models.DecimalField(_('price incl. GST'), max_digits=12, decimal_places=2)
    gross = models.DecimalField(_('gross'), max_digits=12, decimal_places=2)
    discount = models.DecimalField(_('discount'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    taxable_value = models.DecimalField(_('taxable value'), max_digits=12, decimal_places=2)
    gst_rate = models.DecimalField(_('GST %'), max_digits=5, decimal_places=2)
    cgst = models.DecimalField(_('CGST'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    sgst = models.DecimalField(_('SGST'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    igst = models.DecimalField(_('IGST'), max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total = models.DecimalField(_('total'), max_digits=12, decimal_places=2)

    class Meta:
        verbose_name = _('invoice line')
        ordering = ['invoice', 'position']

    def __str__(self):
        return f'{self.description} × {self.quantity}'

    @property
    def tax(self):
        return self.cgst + self.sgst + self.igst

    @property
    def quantity_display(self):
        q = self.quantity
        return str(int(q)) if q == q.to_integral_value() else str(q.normalize())
