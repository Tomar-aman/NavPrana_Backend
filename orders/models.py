from django.db import models, transaction
from django.db.models import Sum
from decimal import Decimal
from api_settings.models import PricingSettings
from config import settings
from django.utils.translation import gettext_lazy as _
from coupon.models import Coupon
from product.models import Product
from users.models import UserAddress
from .couriers import COURIER_CHOICES, build_tracking_url, get_courier

#: No 0/O or 1/I, so a number read out over the phone cannot be misheard.
ORDER_NUMBER_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'


def generate_order_number(moment=None):
    """A fresh, unused order number: OD + YYMM + 6 random characters."""
    import secrets
    from django.utils import timezone

    from zoneinfo import ZoneInfo
    moment = timezone.localtime(moment or timezone.now(), ZoneInfo('Asia/Kolkata'))
    stem = f'OD{moment:%y%m}'
    while True:
        candidate = stem + ''.join(secrets.choice(ORDER_NUMBER_ALPHABET) for _ in range(6))
        if not Order.objects.filter(order_number=candidate).exists():
            return candidate


class Order(models.Model):
    # Fees and thresholds used to live here as constants, with the storefront
    # keeping its own copy of each — they had drifted apart once already. They
    # now come from PricingSettings, which staff edit in the admin and the
    # storefront reads over /api/v1/public/pricing/, so there is one number.

    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('accepted', 'Accepted'),
        ('processing', 'Processing'),
        ('failed', 'Failed'),
        ('shipped', 'Shipped'),
        ('delivered', 'Delivered'),
        ('cancelled', 'Cancelled'),
        ('returned', 'Returned'),
    )

    PAYMENT_STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('paid', 'Paid'),
        ('failed', 'Failed'),
        ('refunded', 'Refunded'),
    )

    PAYMENT_METHOD_CHOICES = (
        ('upi', 'UPI'),
        ('netbanking', 'Net Banking'),
        ('card', 'Card Payment'),
        ('cod', 'Cash on Delivery'),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='orders',
        verbose_name=_('user'),
        help_text=_('User who placed the order')
    )
    address = models.ForeignKey(
        UserAddress,
        on_delete=models.SET_NULL,
        null=True,
        related_name='orders',
        verbose_name=_('address'),
    )
 
    status = models.CharField(
        _('status'),
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending',
        help_text=_('Current status of the order'),
        db_index=True
    )

    total_amount = models.DecimalField(
        _('total amount'),
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text=_('Total amount of the order')
    )
    
    notes = models.TextField(
        _('notes'),
        blank=True,
        null=True,
        help_text=_('Additional notes for the order')
    )
    
    coupon = models.ForeignKey(
        Coupon,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='orders',
        verbose_name=_('coupon'),
        help_text=_('Coupon applied to this order')
    )
    
    discount_amount = models.DecimalField(
        _('discount amount'),
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text=_('Calculated discount amount from coupon')
    )
    
    payment_status = models.CharField(
        _('payment status'),
        max_length=20,
        choices=PAYMENT_STATUS_CHOICES,
        default='pending',
        help_text=_('Current payment status of the order'),
        db_index=True
    )
    payment_method = models.CharField(
        _('payment method'),
        max_length=20,
        choices=PAYMENT_METHOD_CHOICES,
        default='upi',
        help_text=_('Payment method selected for this order'),
        db_index=True
    )
    tax_percentage = models.DecimalField(
        _('tax percentage'),
        max_digits=5,
        decimal_places=2,
        default=0.00,
        null=True,
        blank=True,
        help_text=_('Percentage of tax to be applied')
    )
    
    tax_amount = models.DecimalField(
        _('tax amount'),
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text=_('Calculated tax amount')
    )

    shipping_fee = models.DecimalField(
        _('shipping fee'),
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text=_('Shipping charge applied to this order')
    )

    # Both of these are snapshots taken when the order is created. They are
    # stored rather than recomputed so that changing PricingSettings tomorrow
    # cannot alter what a customer was charged today.
    handling_fee = models.DecimalField(
        _('handling fee'),
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text=_('COD handling fee charged on this order, as it stood when the order was placed')
    )

    prepaid_discount = models.DecimalField(
        _('prepaid discount'),
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text=_('Discount given for paying online, as it stood when the order was placed')
    )

    final_amount = models.DecimalField(
        _('final amount'),
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text=_('Final amount after discount and tax')
    )
    
    created_at = models.DateTimeField(
        _('created at'),
        auto_now_add=True,
        db_index=True
    )
    
    updated_at = models.DateTimeField(
        _('updated at'),
        auto_now=True
    )
    
    # What customers, emails, invoices and the gateway see. The numeric pk
    # stays internal: it gives away order volume and is trivially guessable.
    order_number = models.CharField(
        _('order number'), max_length=16, unique=True, editable=False,
        help_text=_('OD + YYMM + 6 random letters/digits, e.g. OD2612K7Q4XZ'),
    )

    # Set once the coupon's use has been counted (see record_coupon_usage).
    coupon_usage_recorded = models.BooleanField(default=False, editable=False)

    transaction_id = models.CharField(
        _('transaction ID'),
        max_length=255,
        blank=True,
        null=True,
        unique=True,
        help_text=_('Unique identifier for the payment transaction')
    )
    
    invoice = models.FileField(
        _('invoice'),
        upload_to='invoices/%Y/%m/',
        blank=True,
        null=True,
        help_text=_('Legacy INV-100… PDF from before GST invoicing. New invoices are Invoice records.')
    )

    # --- Shipping / tracking (filled in by staff from the admin) ---
    courier = models.CharField(
        _('courier'),
        max_length=32,
        choices=COURIER_CHOICES,
        blank=True,
        help_text=_('Shipping partner carrying this order')
    )
    awb_number = models.CharField(
        _('AWB / tracking number'),
        max_length=64,
        blank=True,
        help_text=_('Tracking number printed on the shipping label'),
        db_index=True
    )

    class Meta:
        verbose_name = _('Order')
        verbose_name_plural = _('Orders')
        ordering = ['-created_at']
    
    def __str__(self):
        return f"Order {self.order_number} - {self.user.username} - ₹{self.final_amount} - {self.status}"
    
    def calculate_discount(self):
        """Calculate discount amount based on coupon"""
        if not self.coupon:
            return 0
        if self.coupon.percent > 0:
            discount = round((self.total_amount * self.coupon.percent) / 100)
        else:
            discount = self.coupon.amount
        # Never more than the goods are worth.
        return min(Decimal(discount), Decimal(self.total_amount))
    
    def calculate_tax(self):
        """
        GST contained in the goods, after the coupon.

        Storefront prices include GST, so the tax is taken out of the amount
        (amount x rate / (100 + rate)) rather than added on top. This figure is
        only a summary for the order page and emails; the invoice works the
        tax out line by line and is the record that counts.
        """
        if not self.tax_percentage:
            return Decimal('0.00')
        discounted_amount = Decimal(self.total_amount) - Decimal(self.discount_amount or 0)
        if discounted_amount <= 0:
            return Decimal('0.00')
        rate = Decimal(self.tax_percentage)
        return (discounted_amount * rate / (Decimal('100') + rate)).quantize(Decimal('0.01'))
    
    def calculate_shipping(self, pricing=None):
        """
        Shipping charge for this order, against today's PricingSettings.

        Free on an empty cart, above the free shipping threshold, or when the
        applied coupon grants free shipping. Otherwise the flat shipping fee.
        """
        if self.total_amount <= 0:
            return Decimal('0.00')
        pricing = pricing or PricingSettings.load()
        if self.total_amount > pricing.free_shipping_threshold:
            return Decimal('0.00')
        if self.coupon_id and getattr(self.coupon, 'free_shipping', False):
            return Decimal('0.00')
        return pricing.shipping_fee

    def calculate_handling_fee(self, pricing=None):
        """
        COD handling fee for this order, against today's PricingSettings.

        Nothing is charged while the prepaid discount is running: that setting
        moves the same gap onto the other side, and charging both would double
        it behind the shopper's back.
        """
        if self.payment_method != 'cod':
            return Decimal('0.00')
        pricing = pricing or PricingSettings.load()
        if pricing.prepaid_discount_enabled:
            return Decimal('0.00')
        return pricing.cod_handling_fee

    def calculate_prepaid_discount(self, pricing=None):
        """Discount for paying online, against today's PricingSettings."""
        if self.payment_method == 'cod':
            return Decimal('0.00')
        pricing = pricing or PricingSettings.load()
        if not pricing.prepaid_discount_enabled:
            return Decimal('0.00')
        return pricing.prepaid_discount

    def calculate_final_amount(self):
        """Calculate final amount after discount, shipping and fees"""
        amount_after_discount = self.total_amount - self.discount_amount
        final = Decimal(str(round(amount_after_discount)))

        final += self.shipping_fee
        final += self.handling_fee
        final -= self.prepaid_discount

        # final = amount_after_discount + self.tax_amount
        return max(final, Decimal('0.00'))

    def get_handling_fee(self):
        """
        The handling fee this order was charged.

        Reads the stored column, not the current settings — an order placed at
        ₹49 stays a ₹49 order after the fee is raised.
        """
        return self.handling_fee

    @property
    def courier_label(self):
        """Display name of the shipping partner, e.g. 'Delhivery'."""
        return get_courier(self.courier)['label'] if self.courier else ''

    @property
    def tracking_url(self):
        """Courier's own tracking page for this AWB, or '' if unavailable."""
        return build_tracking_url(self.courier, self.awb_number)

    def price(self):
        """Work out every money column on this order from the current settings."""
        # Fetched once and passed down: the three calculators below would
        # otherwise each read the settings row separately, and an order priced
        # across a staff member's save could take two figures from either side
        # of the change.
        pricing = PricingSettings.load()

        self.discount_amount = self.calculate_discount()
        self.tax_amount = self.calculate_tax()
        # Shipping, handling and the prepaid discount all feed the final
        # amount, so they have to be settled before it is worked out.
        self.shipping_fee = self.calculate_shipping(pricing)
        self.handling_fee = self.calculate_handling_fee(pricing)
        self.prepaid_discount = self.calculate_prepaid_discount(pricing)
        self.final_amount = self.calculate_final_amount()

    @property
    def is_editable(self):
        """
        Whether staff may still change what this order contains.

        Once money has changed hands, editing the contents would leave the
        order and the payment disagreeing with no record of the gap, so paid
        and refunded orders are frozen. Shipped, delivered, cancelled and
        returned orders are frozen too: the goods have already gone or the
        order is closed, and re-pricing either is meaningless.
        """
        return (
            self.payment_status not in ('paid', 'refunded')
            and self.status not in ('shipped', 'delivered', 'cancelled', 'returned')
        )

    def recalculate_subtotal(self):
        """Re-sum ``total_amount`` from the line items currently attached."""
        total = self.items.aggregate(total=Sum('total_price'))['total']
        self.total_amount = total or Decimal('0.00')
        return self.total_amount

    def resync_from_items(self, save=True):
        """
        Re-sum the subtotal from the line items, then re-price the order.

        ``reprice()`` on its own is not enough here: ``total_amount`` is a
        stored column rather than a derived one, and every other money field
        is worked out from it, so changing the items without this leaves the
        whole summary quietly wrong.
        """
        self.recalculate_subtotal()
        self.price()
        if save:
            self.save(update_fields=[
                'total_amount', 'discount_amount', 'tax_amount', 'shipping_fee',
                'handling_fee', 'prepaid_discount', 'final_amount', 'updated_at',
            ])

    def reprice(self, save=True):
        """
        Deliberately re-price an order against today's settings.

        The escape hatch for an order that has genuinely changed — never call
        it on one the customer has already paid or been quoted, which is the
        whole reason save() stopped doing this on its own.
        """
        self.price()
        if save:
            self.save(update_fields=[
                'discount_amount', 'tax_amount', 'shipping_fee',
                'handling_fee', 'prepaid_discount', 'final_amount', 'updated_at',
            ])

    def save(self, *args, **kwargs):
        if self.awb_number:
            self.awb_number = self.awb_number.strip().upper()

        # Pricing is settled once, as the order is first written. Every save
        # after that is a status, tracking or transaction-id update, and
        # re-running the sums there would quietly re-price a placed order
        # against whatever the fees have since been changed to — mark_as_paid,
        # mark_as_shipped and the Cashfree webhooks all save existing orders.
        # Use reprice() when a recalculation is genuinely what you want.
        if self._state.adding:
            self.price()
        if not self.order_number:
            self.order_number = generate_order_number()

        super().save(*args, **kwargs)

        # Issue the GST invoice or credit note the order's new state calls
        # for, once this save is committed. Idempotent and never raises.
        from invoicing.services import schedule_order_sync
        schedule_order_sync(self)

    @classmethod
    def create_order(
        cls,
        user,
        address,
        products_data,
        coupon_code=None,
        tax_percentage=None,
        notes=None,
        payment_method='upi',
        initial_status='pending'
    ):
        """
        Class method to create an order with items
        
        Args:
            user: User instance
            products_data: List of dicts [{'product_id': 1, 'quantity': 2}, ...]
            coupon_code: Optional coupon code string
            tax_percentage: Optional tax percentage
            notes: Optional order notes
            
        Returns:
            Order instance
        """
        from decimal import Decimal
        
        # Calculate total from products
        total_amount = Decimal('0.00')
        order_items_data = []
        
        for item_data in products_data:
            product = Product.objects.filter(id=item_data['product_id'], is_active=True).first()
            if product is None:
                raise ValueError("A product in your cart is no longer available")
            quantity = int(item_data['quantity'])
            if quantity < 1:
                raise ValueError("Quantity must be at least 1")
            if product.max_quantity and quantity > product.max_quantity:
                raise ValueError(
                    f"You can order at most {product.max_quantity} of {product.name}"
                )
            item_total = product.price * quantity
            total_amount += item_total
            order_items_data.append({
                'product': product,
                'quantity': quantity,
                'price': product.price
            })
        
        # Get coupon if provided. Every rule is checked again here: the cart's
        # "apply" call is only a preview, and this API can be called directly.
        from coupon.validation import check_coupon, check_temp_coupon
        applied_coupon = None
        if coupon_code:
            coupon_code = coupon_code.upper().strip()
            try:
                # Locked: two checkouts with the same coupon take turns, so
                # both cannot pass a limit that has room for only one.
                applied_coupon = Coupon.objects.select_for_update().get(coupon_code=coupon_code)
                check_coupon(applied_coupon, user, total_amount)
            except Coupon.DoesNotExist:
                from coupon.models import TempCoupon
                try:
                    temp = TempCoupon.objects.select_for_update().get(coupon_code=coupon_code, user=user)
                    check_temp_coupon(temp, user)
                    # Convert TempCoupon to a permanent database Coupon to satisfy the Order ForeignKey schema
                    if temp.coupon_code.startswith("NAV-FREE500-"):
                        # One free 500 ml jar: worth the 500 ml product in
                        # this order, and no coupon at all without one.
                        jars = [i for i in order_items_data if (i['product'].size or '').lower() == '500ml']
                        if not jars:
                            raise ValueError("This coupon is only valid when a 500ml product is in your order")
                        discount_val = jars[0]['price']
                        applied_coupon = Coupon.objects.create(
                            coupon_code=coupon_code,
                            discount_type='amount',
                            amount=discount_val,
                            max_use=1,
                            uses_per_user=1,
                            status=True
                        )
                    else:
                        applied_coupon = Coupon.objects.create(
                            coupon_code=coupon_code,
                            discount_type=temp.discount_type,
                            amount=temp.amount,
                            percent=temp.percent,
                            free_shipping=temp.free_shipping,
                            max_use=1,
                            uses_per_user=1,
                            status=True
                        )
                    # Mark temp coupon as used
                    temp.is_used = True
                    temp.save()
                except TempCoupon.DoesNotExist:
                    raise ValueError("Invalid coupon code")
        
        # Resolve address
        if isinstance(address, int):
            shipping_address = user.addresses.filter(id=address).first()
            if shipping_address is None:
                raise ValueError("Choose a delivery address from your account")
        elif address:
            shipping_address = address
        else:
            shipping_address = user.addresses.filter(is_default=True).first()
            
        if not shipping_address:
            raise ValueError("No valid address found for order")
        
        # GST comes from the products' categories, never from the request:
        # the API used to accept a tax_percentage from the browser.
        from product.models import Category
        rates = [
            Category.gst_for(item['product'].category)['gst_rate']
            for item in order_items_data
        ]
        tax_percentage = max(rates) if rates else Category.DEFAULT_GST['gst_rate']

        # Create order
        order = cls.objects.create(
            user=user,
            address=shipping_address,
            total_amount=total_amount,
            coupon=applied_coupon,
            tax_percentage=tax_percentage,
            notes=notes,
            status=initial_status or 'pending',
            payment_status='pending',
            payment_method=payment_method or 'cashfree'
        )
        
        # Create order items
        for item_data in order_items_data:
            OrderItem.objects.create(
                order=order,
                product=item_data['product'],
                quantity=item_data['quantity'],
                price=item_data['price']
            )

        # COD is never "paid" at checkout, so its coupon use counts now;
        # prepaid orders count theirs when the payment lands.
        if order.payment_method == 'cod':
            order.record_coupon_usage()

        return order

    def record_coupon_usage(self):
        """Count this order's coupon once, however often it is called."""
        if not self.coupon_id or self.coupon_usage_recorded:
            return
        from django.db.models import F
        with transaction.atomic():
            claimed = Order.objects.filter(pk=self.pk, coupon_usage_recorded=False).update(
                coupon_usage_recorded=True
            )
            if not claimed:
                return
            # F(): concurrent orders cannot both read 4 and write 5.
            Coupon.objects.filter(pk=self.coupon_id).update(used=F('used') + 1)
            from coupon.models import CouponUsage
            usage, _ = CouponUsage.objects.get_or_create(coupon_id=self.coupon_id, user=self.user)
            CouponUsage.objects.filter(pk=usage.pk).update(used_count=F('used_count') + 1)
        self.coupon_usage_recorded = True
    
    def mark_as_paid(self, transaction_id):
        """Mark order as paid and generate invoice"""
        # Payment webhooks are retried by the gateway, so this can run more than
        # once for the same order. Read the stored status before overwriting it
        # so the customer emails only go out on the first successful call.
        already_paid = self.pk and Order.objects.filter(
            pk=self.pk, payment_status='paid'
        ).exists()

        self.payment_status = 'paid'
        self.status = 'accepted'
        self.transaction_id = transaction_id
        
        # The save above schedules the tax invoice (invoicing.services), so
        # nothing is generated here any more.
        self.save()

        if not already_paid:
            self.send_payment_emails(transaction_id)
        
        self.record_coupon_usage()
    
    def send_payment_emails(self, transaction_id):
        """Queue the payment confirmation and invoice emails for this order."""
        from orders.tasks import send_payment_success_email, send_invoice_email

        # OTP sign-up leaves email optional; there is nowhere to send these.
        if not self.user.email:
            return

        order_id = self.pk

        def _dispatch():
            send_payment_success_email.delay(order_id, transaction_id)
            send_invoice_email.delay(order_id)

        transaction.on_commit(_dispatch)

    def mark_as_failed(self):
        """Mark order as failed"""
        self.payment_status = 'failed'
        self.status = 'failed'
        self.save()
    
    def mark_as_shipped(self):
        """Mark order as shipped"""
        self.status = 'shipped'
        self.save()
    
    def mark_as_delivered(self):
        """Mark order as delivered"""
        self.status = 'delivered'
        self.save()
    
    @property
    def tax_invoice(self):
        """The GST tax invoice issued for this order, or None."""
        from invoicing.models import Invoice
        return Invoice.objects.filter(order=self, doc_type=Invoice.TYPE_INVOICE).first()

    def generate_invoice(self, issued_by=None):
        """Issue this order's tax invoice now (staff action). Returns it."""
        from invoicing.services import issue_order_invoice
        return issue_order_invoice(self, issued_by=issued_by, manual=True)


class OrderItem(models.Model):
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='items',
        verbose_name=_('order'),
        help_text=_('Order this item belongs to')
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='order_items',
        verbose_name=_('product'),
        help_text=_('Product being ordered')
    )
    quantity = models.PositiveIntegerField(
        _('quantity'),
        default=1,
        help_text=_('Quantity of the product')
    )
    price = models.DecimalField(
        _('price'),
        max_digits=10,
        decimal_places=2,
        help_text=_('Price of the product at time of order')
    )
    total_price = models.DecimalField(
        _('total price'),
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text=_('Total price for this item (price * quantity)')
    )
    created_at = models.DateTimeField(
        _('created at'),
        auto_now_add=True
    )

    class Meta:
        verbose_name = _('order item')
        verbose_name_plural = _('order items')
        ordering = ['order', 'created_at']

    def __str__(self):
        return f"{self.quantity}x {self.product.name} in Order {self.order.order_number}"

    def save(self, *args, **kwargs):
        if self.quantity < 1:
            raise ValueError(_("Quantity must be positive"))
        self.total_price = self.price * self.quantity
        super().save(*args, **kwargs)



class OrderEmailLog(models.Model):
    """
    One customer email about an order's status, and what became of it.

    Written when the email is queued and updated by the task that sends it, so
    the order page can show what the customer was told and offer a retry when
    a send failed.
    """

    TRIGGER_CHOICES = (
        ('auto', 'Automatic'),
        ('manual', 'Sent by staff'),
    )
    STATE_CHOICES = (
        ('queued', 'Queued'),
        ('sent', 'Sent'),
        ('failed', 'Failed'),
    )

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='email_logs',
        verbose_name=_('order'),
    )
    status = models.CharField(
        _('order status'),
        max_length=20,
        choices=Order.STATUS_CHOICES,
        help_text=_('The status this email told the customer about'),
    )
    recipient = models.EmailField(_('recipient'))
    trigger = models.CharField(_('trigger'), max_length=10, choices=TRIGGER_CHOICES)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name=_('sent by'),
    )
    state = models.CharField(_('state'), max_length=10, choices=STATE_CHOICES, default='queued')
    error = models.TextField(_('error'), blank=True)
    created_at = models.DateTimeField(_('created at'), auto_now_add=True)
    sent_at = models.DateTimeField(_('sent at'), null=True, blank=True)

    class Meta:
        verbose_name = _('order email')
        verbose_name_plural = _('order emails')
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.get_status_display()} email for Order {self.order.order_number} ({self.state})'
