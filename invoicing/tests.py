from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from orders.models import Order, OrderItem
from product.models import Category, Product
from users.models import User, UserAddress

from . import tax
from .gst import is_valid_gstin, state_code_from_name
from .models import Invoice, InvoiceSettings, OfflineOrder, OfflineOrderItem
from .pdf import amount_in_words, number_to_words, render_invoice_pdf
from .services import (
    InvoiceError,
    financial_year_for,
    issue_credit_note,
    issue_offline_invoice,
    issue_order_invoice,
    sync_order_documents,
)
from .views import signed_download_path

D = Decimal


def make_product(name='A2 Gir Cow Ghee', size='1L', max_price='1499.00', category=None):
    return Product.objects.create(
        name=name, size=size, max_price=D(max_price), discount_precent=D('0'),
        price=D(max_price), max_quantity=100, available_quantity=50, category=category,
    )


def line(price, qty=1, rate='5', kind='goods', desc='Ghee'):
    return tax.LineInput(description=desc, quantity=D(qty), unit_price=D(price),
                         gst_rate=D(rate), hsn_code='04059020', kind=kind)


class TaxEngineTests(TestCase):
    def test_sample_order_matches_the_design(self):
        """1499 + 799, ₹150 of discounts, 5% inclusive, MP buyer."""
        result = tax.compute([line('1499'), line('799')], discount=D('150'), intra_state=True)
        self.assertEqual([l.discount for l in result.lines], [D('97.85'), D('52.15')])
        self.assertEqual([l.taxable_value for l in result.lines], [D('1334.43'), D('711.29')])
        self.assertEqual(result.taxable_value, D('2045.72'))
        self.assertEqual(result.total_tax, D('102.28'))
        self.assertEqual(result.cgst, D('51.14'))
        self.assertEqual(result.sgst, D('51.14'))
        self.assertEqual(result.igst, D('0'))
        self.assertEqual(result.grand_total, D('2148.00'))
        self.assertEqual(result.round_off, D('0.00'))

    def test_inter_state_puts_everything_in_igst(self):
        result = tax.compute([line('1499'), line('799')], discount=D('150'), intra_state=False)
        self.assertEqual(result.igst, D('102.28'))
        self.assertEqual(result.cgst + result.sgst, D('0'))

    def test_tax_is_taken_out_of_the_price_not_added(self):
        result = tax.compute([line('1050')])
        self.assertEqual(result.taxable_value, D('1000.00'))
        self.assertEqual(result.total_tax, D('50.00'))
        self.assertEqual(result.grand_total, D('1050'))

    def test_charges_take_the_goods_rate_and_no_discount(self):
        result = tax.compute([line('1000', rate='12'), line('50', kind='charge', rate='18')],
                             discount=D('100'))
        charge = result.lines[1]
        self.assertEqual(charge.gst_rate, D('12'))
        self.assertEqual(charge.discount, D('0'))
        self.assertEqual(result.lines[0].discount, D('100'))

    def test_discount_never_exceeds_goods(self):
        result = tax.compute([line('100'), line('50', kind='charge')], discount=D('500'))
        self.assertEqual(result.lines[0].total, D('0'))
        self.assertEqual(result.grand_total, D('50'))

    def test_round_off_and_target_total(self):
        result = tax.compute([line('99.40')])
        self.assertEqual(result.grand_total, D('99'))
        self.assertEqual(result.round_off, D('-0.40'))
        pinned = tax.compute([line('99.40')], target_total=D('100'))
        self.assertEqual(pinned.round_off, D('0.60'))
        with self.assertRaises(tax.TaxError):
            tax.compute([line('99.40')], target_total=D('150'))

    def test_exclusive_prices_add_tax(self):
        result = tax.compute([tax.LineInput('Oil', D('1'), D('1000'), D('18'), prices_include_gst=False)])
        self.assertEqual(result.total_tax, D('180.00'))
        self.assertEqual(result.grand_total, D('1180'))

    def test_every_paisa_adds_up(self):
        for prices, discount in ((['333.33', '333.33', '333.34'], '10'), (['1', '2', '3', '997'], '7.77')):
            result = tax.compute([line(p) for p in prices], discount=D(discount))
            self.assertEqual(sum(l.discount for l in result.lines), D(discount))
            self.assertEqual(result.taxable_value + result.total_tax + result.round_off, result.grand_total)


class HelperTests(TestCase):
    def test_financial_year(self):
        self.assertEqual(financial_year_for(date(2026, 4, 1)), '26-27')
        self.assertEqual(financial_year_for(date(2027, 3, 31)), '26-27')
        self.assertEqual(financial_year_for(date(2027, 4, 1)), '27-28')

    def test_words(self):
        self.assertEqual(number_to_words(2148), 'Two Thousand One Hundred Forty Eight')
        self.assertEqual(number_to_words(1234567), 'Twelve Lakh Thirty Four Thousand Five Hundred Sixty Seven')
        self.assertEqual(amount_in_words(D('102.28')), 'Rupees One Hundred Two and Twenty Eight Paise Only')

    def test_states_and_gstin(self):
        self.assertEqual(state_code_from_name('M.P.'), '23')
        self.assertEqual(state_code_from_name('New Delhi'), '07')
        self.assertTrue(is_valid_gstin('23CKSPT8311D1ZZ'))
        self.assertFalse(is_valid_gstin('23CKSPT8311D1ZA'))


class InvoiceFixtureMixin:
    @classmethod
    def setUpTestData(cls):
        settings_obj = InvoiceSettings.load()
        settings_obj.auto_issue_from = timezone.now() - timedelta(days=1)
        settings_obj.save()
        cls.category = Category.objects.create(name='Ghee')
        cls.p1 = make_product(category=cls.category)
        cls.p2 = make_product(size='500ml', max_price='799.00', category=cls.category)
        cls.user = User.objects.create_user('ritu@example.com', 'pw-Str0ng!123', first_name='Ritu', last_name='Sharma')
        cls.user.phone_number = '9800000010'
        cls.user.save()
        cls.mp = UserAddress.objects.create(user=cls.user, address_line1='12 Arera Colony', city='Bhopal',
                                            state='Madhya Pradesh', postal_code='462016', country='India')
        cls.delhi = UserAddress.objects.create(user=cls.user, address_line1='B-44 Lajpat Nagar', city='Delhi',
                                               state='New Delhi', postal_code='110024', country='India')

    def make_order(self, address=None, method='upi', **fields):
        order = Order.objects.create(user=self.user, address=address or self.mp, total_amount=D('2298.00'),
                                     payment_method=method, tax_percentage=D('5'))
        OrderItem.objects.create(order=order, product=self.p1, quantity=1, price=D('1499.00'))
        OrderItem.objects.create(order=order, product=self.p2, quantity=1, price=D('799.00'))
        for key, value in fields.items():
            setattr(order, key, value)
        if fields:
            Order.objects.filter(pk=order.pk).update(**fields)
        return order


class WebsiteOrderInvoiceTests(InvoiceFixtureMixin, TestCase):
    def test_paid_order_gets_an_invoice_matching_what_was_paid(self):
        order = self.make_order(payment_status='paid', status='accepted')
        with self.captureOnCommitCallbacks(execute=True):
            invoice = issue_order_invoice(order)
        self.assertRegex(invoice.number, r'^NP\d{4}00001$')
        self.assertTrue(invoice.number.isalnum())
        self.assertEqual(invoice.grand_total, order.final_amount)
        self.assertEqual(invoice.supply_type, 'intra')
        self.assertEqual(invoice.lines.count(), 2)
        self.assertEqual(invoice.lines.first().hsn_code, '04059020')
        self.assertEqual(invoice.cgst, invoice.sgst)
        self.assertEqual(invoice.buyer_state_code, '23')

    def test_delhi_buyer_gets_igst(self):
        order = self.make_order(address=self.delhi, payment_status='paid')
        invoice = issue_order_invoice(order)
        self.assertEqual(invoice.supply_type, 'inter')
        self.assertGreater(invoice.igst, 0)
        self.assertEqual(invoice.place_of_supply, '07')

    def test_saving_a_paid_order_issues_the_invoice_once(self):
        order = self.make_order()
        with self.captureOnCommitCallbacks(execute=True):
            order.payment_status = 'paid'
            order.save()
        with self.captureOnCommitCallbacks(execute=True):
            order.save()
        self.assertEqual(Invoice.objects.filter(order=order).count(), 1)

    def test_unpaid_cod_waits_until_shipped(self):
        order = self.make_order(method='cod', status='accepted')
        self.assertIsNone(sync_order_documents(order))
        order.status = 'shipped'
        invoice = sync_order_documents(order)
        self.assertIsNotNone(invoice)
        self.assertIn('Cash on delivery', invoice.payment_note)

    def test_cancelling_an_invoiced_order_issues_a_full_credit_note(self):
        order = self.make_order(payment_status='paid')
        invoice = issue_order_invoice(order)
        order.status = 'cancelled'
        sync_order_documents(order)
        sync_order_documents(order)  # idempotent
        notes = Invoice.objects.credit_notes().filter(original_invoice=invoice)
        self.assertEqual(notes.count(), 1)
        note = notes.get()
        self.assertRegex(note.number, r'^CN\d{4}00001$')
        self.assertEqual(note.grand_total, invoice.grand_total)
        self.assertEqual(note.cgst, invoice.cgst)
        self.assertEqual(invoice.creditable_amount(), 0)

    def test_old_orders_are_left_alone(self):
        order = self.make_order(payment_status='paid')
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(days=40))
        order.refresh_from_db()
        self.assertIsNone(issue_order_invoice(order))
        self.assertIsNotNone(issue_order_invoice(order, manual=True))

    def test_unknown_state_is_reported_not_guessed(self):
        bad = UserAddress.objects.create(user=self.user, address_line1='x', city='x', state='Atlantis',
                                         postal_code='1', country='India')
        order = self.make_order(address=bad, payment_status='paid')
        with self.assertRaises(InvoiceError):
            issue_order_invoice(order, manual=True)
        self.assertIsNone(sync_order_documents(order))

    def test_invoices_are_frozen(self):
        invoice = issue_order_invoice(self.make_order(payment_status='paid'))
        invoice.buyer_name = 'Someone else'
        with self.assertRaises(ValidationError):
            invoice.save()
        with self.assertRaises(ValidationError):
            invoice.delete()

    def test_numbers_are_consecutive(self):
        numbers = [issue_order_invoice(self.make_order(payment_status='paid')).sequence for _ in range(3)]
        self.assertEqual(numbers, [1, 2, 3])

    def test_create_order_ignores_a_tax_rate_from_the_request(self):
        order = Order.create_order(self.user, self.mp, [{'product_id': self.p1.pk, 'quantity': 1}],
                                   tax_percentage=D('0'))
        self.assertEqual(order.tax_percentage, D('5.00'))
        self.assertEqual(order.tax_amount, D('71.38'))  # 1499 x 5/105


class OfflineInvoiceTests(InvoiceFixtureMixin, TestCase):
    def make_offline(self, **fields):
        data = dict(customer_name='Gupta Provision Store', phone='9826012345', address_line1='14 Sadar Bazaar',
                    city='Gwalior', state_code='23', postal_code='474001')
        data.update(fields)
        offline = OfflineOrder.objects.create(**data)
        OfflineOrderItem.objects.create(offline_order=offline, product=self.p1, quantity=10,
                                        unit_price=D('1350'), catalog_price=D('1499'))
        OfflineOrderItem.objects.create(offline_order=offline, product=self.p2, quantity=6,
                                        unit_price=D('720'), catalog_price=D('799'))
        offline.recalculate()
        return offline

    def test_draft_takes_no_number_until_invoiced(self):
        offline = self.make_offline()
        self.assertFalse(Invoice.objects.exists())
        invoice = issue_offline_invoice(offline)
        offline.refresh_from_db()
        self.assertEqual(offline.status, 'confirmed')
        self.assertEqual(invoice.channel, 'offline')
        self.assertEqual(invoice.grand_total, D('17820.00'))
        # 10 x 1350 + 6 x 720 at 5%: equal CGST/SGST halves of 424.29 each.
        self.assertEqual(invoice.taxable_value, D('16971.42'))
        self.assertEqual(invoice.cgst, D('424.29'))
        self.assertEqual(invoice.sgst, D('424.29'))
        self.assertEqual(issue_offline_invoice(offline).pk, invoice.pk)
        self.assertFalse(offline.is_editable)

    def test_business_buyer_is_b2b(self):
        offline = self.make_offline(buyer_gstin='27AAPFU0939F1ZV', state_code='27')
        invoice = issue_offline_invoice(offline)
        self.assertTrue(invoice.is_b2b)
        self.assertEqual(invoice.supply_type, 'inter')

    def test_gstin_state_must_match(self):
        offline = OfflineOrder(customer_name='x', phone='1', address_line1='x', city='x', postal_code='1',
                               state_code='23', buyer_gstin='27AAPFU0939F1ZV')
        with self.assertRaises(ValidationError):
            offline.clean()

    def test_partial_credit_note(self):
        invoice = issue_offline_invoice(self.make_offline())
        note = issue_credit_note(invoice, amount=D('1350'), reason='One jar damaged')
        self.assertEqual(note.grand_total, D('1350.00'))
        self.assertEqual(note.taxable_value + note.total_tax + note.round_off, D('1350.00'))
        self.assertEqual(invoice.creditable_amount(), D('16470.00'))
        with self.assertRaises(InvoiceError):
            issue_credit_note(invoice, amount=D('20000'))

    def test_cancelled_order_cannot_be_invoiced(self):
        offline = self.make_offline(status='cancelled')
        with self.assertRaises(InvoiceError):
            issue_offline_invoice(offline)

    def test_back_dating_before_the_last_invoice_is_refused(self):
        issue_offline_invoice(self.make_offline())
        with self.assertRaises(InvoiceError):
            issue_offline_invoice(self.make_offline(), issue_date=date.today() - timedelta(days=400))


class PdfAndDownloadTests(InvoiceFixtureMixin, TestCase):
    def test_pdf_renders(self):
        invoice = issue_order_invoice(self.make_order(payment_status='paid'))
        data = render_invoice_pdf(invoice)
        self.assertTrue(data.startswith(b'%PDF'))

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_signed_link_downloads_and_bad_link_does_not(self):
        invoice = issue_order_invoice(self.make_order(payment_status='paid'))
        response = self.client.get(signed_download_path(invoice))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(self.client.get(reverse('invoice_download', args=['forged'])).status_code, 404)

    def test_order_api_returns_a_signed_invoice_link(self):
        order = self.make_order(payment_status='paid')
        invoice = issue_order_invoice(order)
        api = APIClient()
        api.force_authenticate(self.user)
        response = api.get(f'/api/v1/order/{order.pk}/invoice/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['invoice_number'], invoice.number)
        self.assertIn('/invoices/download/', response.data['invoice_url'])


class PanelBillingTests(InvoiceFixtureMixin, TestCase):
    """The Billing & GST section of /panel/, end to end."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.admin = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        cls.viewer = User.objects.create_user('viewer@example.com', 'pw-Str0ng!123')
        cls.viewer.is_active = True  # create_user leaves accounts inactive until verified
        cls.viewer.is_staff = True
        cls.viewer.save()

    def setUp(self):
        self.client.force_login(self.admin)

    def offline_payload(self, **extra):
        data = {
            'customer_name': 'Gupta Provision Store', 'phone': '9826012345', 'email': '',
            'buyer_gstin': '', 'address_line1': '14 Sadar Bazaar', 'address_line2': '', 'city': 'Gwalior',
            'state_code': '23', 'postal_code': '474001', 'payment_mode': 'upi', 'payment_reference': '',
            'extra_discount': '0', 'delivery_charge': '0', 'notes': '',
            'items-TOTAL_FORMS': '3', 'items-INITIAL_FORMS': '0', 'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-product': str(self.p1.pk), 'items-0-quantity': '10', 'items-0-unit_price': '1350',
            'items-1-product': str(self.p2.pk), 'items-1-quantity': '6', 'items-1-unit_price': '',
            'items-2-product': '', 'items-2-quantity': '', 'items-2-unit_price': '',
        }
        data.update(extra)
        return data

    def create_offline(self, **extra):
        response = self.client.post(reverse('admin_panel:offline_order_add'), self.offline_payload(**extra))
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context.get('form').errors)
        return OfflineOrder.objects.latest('pk')

    def test_pages_render(self):
        for url in (
            reverse('admin_panel:resource_list', args=['offline-orders']),
            reverse('admin_panel:offline_order_add'),
            reverse('admin_panel:resource_list', args=['invoices']),
            reverse('admin_panel:gst_report'),
            reverse('admin_panel:resource_edit', args=['categories', self.category.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertContains(self.client.get(reverse('admin_panel:resource_edit', args=['categories', self.category.pk])), 'name="hsn_code"')
        settings_page = self.client.get(reverse('admin_panel:resource_list', args=['invoice-settings']), follow=True)
        self.assertContains(settings_page, 'name="gstin"')

    def test_offline_order_draft_then_invoice(self):
        offline = self.create_offline()
        self.assertEqual(offline.status, 'draft')
        self.assertEqual(offline.items.count(), 2)
        self.assertEqual(offline.items.get(product=self.p2).unit_price, D('799.00'))  # catalog default
        self.assertEqual(offline.total_amount, D('18294'))
        self.assertFalse(Invoice.objects.exists())

        detail = self.client.get(reverse('admin_panel:resource_detail', args=['offline-orders', offline.pk]))
        self.assertContains(detail, 'Generate invoice')
        self.assertContains(detail, 'Invoice total')

        self.client.post(reverse('admin_panel:offline_order_invoice', args=[offline.pk]))
        invoice = offline.invoices.get()
        self.assertEqual(invoice.grand_total, D('18294.00'))
        self.assertEqual(invoice.issued_by, self.admin)

        # Invoiced: the draft editor is closed.
        self.assertEqual(self.client.get(reverse('admin_panel:offline_order_edit', args=[offline.pk])).status_code, 403)

        page = self.client.get(reverse('admin_panel:resource_detail', args=['invoices', invoice.pk]))
        self.assertContains(page, invoice.number)
        pdf = self.client.get(reverse('admin_panel:invoice_pdf', args=[invoice.pk]))
        self.assertEqual(pdf['Content-Type'], 'application/pdf')

    def test_mark_paid_issues_the_invoice(self):
        offline = self.create_offline(payment_mode='credit')
        self.client.post(reverse('admin_panel:offline_order_paid', args=[offline.pk]),
                         {'payment_mode': 'bank_transfer', 'payment_reference': 'NEFT123'})
        offline.refresh_from_db()
        self.assertEqual(offline.payment_status, 'paid')
        self.assertEqual(offline.payment_mode, 'bank_transfer')
        self.assertIn('NEFT123', offline.invoices.get().payment_note)

    def test_cancel_invoiced_offline_order_issues_credit_note(self):
        offline = self.create_offline()
        self.client.post(reverse('admin_panel:offline_order_invoice', args=[offline.pk]))
        self.client.post(reverse('admin_panel:offline_order_cancel', args=[offline.pk]))
        offline.refresh_from_db()
        self.assertEqual(offline.status, 'cancelled')
        note = Invoice.objects.credit_notes().get()
        self.assertEqual(note.grand_total, offline.invoices.invoices().get().grand_total)

    def test_partial_credit_note_from_invoice_page(self):
        offline = self.create_offline()
        self.client.post(reverse('admin_panel:offline_order_invoice', args=[offline.pk]))
        invoice = offline.invoices.get()
        self.client.post(reverse('admin_panel:invoice_credit_note', args=[invoice.pk]),
                         {'amount': '1350', 'reason': 'One jar damaged'})
        self.assertEqual(invoice.credit_notes.get().grand_total, D('1350.00'))

    def test_invalid_gstin_is_rejected(self):
        response = self.client.post(reverse('admin_panel:offline_order_add'),
                                    self.offline_payload(buyer_gstin='23ABCDE1234F1Z0'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(OfflineOrder.objects.exists())

    def test_website_order_generate_invoice_button(self):
        waiting = self.make_order(method='cod', status='accepted')
        page = self.client.get(reverse('admin_panel:resource_detail', args=['orders', waiting.pk]))
        self.assertNotContains(page, 'Generate invoice')
        order = self.make_order(method='cod', status='shipped')
        page = self.client.get(reverse('admin_panel:resource_detail', args=['orders', order.pk]))
        self.assertContains(page, 'Generate invoice')
        self.client.post(reverse('admin_panel:order_invoice', args=[order.pk]))
        self.assertTrue(Invoice.objects.filter(order=order).exists())

    def test_gst_report_download(self):
        offline = self.create_offline(buyer_gstin='27AAPFU0939F1ZV', state_code='27')
        invoice = issue_offline_invoice(offline)
        issue_order_invoice(self.make_order(payment_status='paid'))
        month = invoice.issue_date.strftime('%Y-%m')
        page = self.client.get(reverse('admin_panel:gst_report'), {'month': month})
        self.assertContains(page, '27AAPFU0939F1ZV')
        self.assertContains(page, '23-Madhya Pradesh')
        xlsx = self.client.get(reverse('admin_panel:gst_report'), {'month': month, 'download': '1'})
        self.assertEqual(xlsx.status_code, 200)
        self.assertTrue(xlsx.content.startswith(b'PK'))

    def test_staff_without_permission_is_refused(self):
        self.client.force_login(self.viewer)
        offline = OfflineOrder.objects.create(customer_name='x', phone='1', address_line1='x', city='x',
                                              state_code='23', postal_code='1')
        self.assertEqual(self.client.get(reverse('admin_panel:gst_report')).status_code, 403)
        self.assertEqual(self.client.post(reverse('admin_panel:offline_order_invoice', args=[offline.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('admin_panel:offline_order_add')).status_code, 403)


class ReviewFixTests(InvoiceFixtureMixin, TestCase):
    """Behaviour added after the independent review."""

    def make_txn(self, order, status='pending'):
        from transactions.models import TransactionLog
        return TransactionLog.objects.create(
            user=self.user, order=order, payment_method='cashfree', amount=order.final_amount,
            status=status, transaction_order_id=f'NP-T-{order.pk}',
        )

    def webhook(self):
        from transactions.cashfree_webhook import CashfreeWebhookView
        return CashfreeWebhookView()

    def success_payload(self, txn, amount):
        return {'order': {'order_id': txn.transaction_order_id, 'order_amount': str(amount)},
                'payment': {'payment_amount': str(amount), 'cf_payment_id': '1', 'payment_group': 'upi'}}

    def test_paise_rounding_is_not_an_amount_mismatch(self):
        order = self.make_order()
        txn = self.make_txn(order)
        self.webhook()._handle_payment_success(self.success_payload(txn, order.final_amount + D('0.40')))
        txn.refresh_from_db()
        self.assertEqual(txn.status, 'success')

    def test_real_amount_mismatch_is_not_marked_paid(self):
        order = self.make_order()
        txn = self.make_txn(order)
        self.webhook()._handle_payment_success(self.success_payload(txn, order.final_amount - D('100')))
        txn.refresh_from_db()
        self.assertNotEqual(txn.status, 'success')
        self.assertTrue(txn.error_message.startswith('Amount mismatch'))

    def test_late_failure_after_success_is_ignored(self):
        order = self.make_order()
        txn = self.make_txn(order, status='success')
        self.webhook()._handle_payment_failed(
            {'order': {'order_id': txn.transaction_order_id}, 'payment': {'payment_message': 'declined'}})
        self.webhook()._handle_payment_dropped({'order': {'order_id': txn.transaction_order_id}})
        txn.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(txn.status, 'success')
        self.assertNotEqual(order.status, 'cancelled')

    def test_partial_gateway_refund_credits_only_the_refund(self):
        order = self.make_order(payment_status='paid')
        invoice = issue_order_invoice(order)
        txn = self.make_txn(order, status='success')
        txn.payment_details = {}
        txn.save()
        payload = {'refund': {'order_id': txn.transaction_order_id, 'refund_status': 'SUCCESS',
                              'refund_id': 'rf_1', 'refund_amount': 500}}
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook()._handle_refund_status(payload)
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook()._handle_refund_status(payload)  # Cashfree retries
        notes = list(invoice.credit_notes.all())
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].grand_total, D('500.00'))
        self.assertEqual(notes[0].reason, 'Refund rf_1')

    def test_orders_shortly_before_go_live_are_still_invoiced(self):
        order = self.make_order(payment_status='paid')
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(days=10))
        order.refresh_from_db()
        self.assertIsNotNone(issue_order_invoice(order))

    def test_offline_rounding_matches_the_order_total(self):
        offline = OfflineOrder.objects.create(customer_name='Walk-in', phone='9826000000', address_line1='x',
                                              city='Gwalior', state_code='23', postal_code='474001')
        OfflineOrderItem.objects.create(offline_order=offline, product=self.p1, quantity=2,
                                        unit_price=D('501.25'), catalog_price=D('1499'))
        offline.recalculate()
        invoice = issue_offline_invoice(offline)
        offline.refresh_from_db()
        self.assertEqual(invoice.grand_total, offline.total_amount)
        self.assertEqual(invoice.taxable_value + invoice.total_tax + invoice.round_off, invoice.grand_total)

    def test_final_partial_credit_settles_tax_exactly(self):
        order = self.make_order(payment_status='paid')
        invoice = issue_order_invoice(order)
        first = issue_credit_note(invoice, amount=D('333.33'))
        second = issue_credit_note(invoice, amount=invoice.creditable_amount())
        self.assertEqual(invoice.creditable_amount(), 0)
        self.assertEqual(first.cgst + second.cgst, invoice.cgst)
        self.assertEqual(first.sgst + second.sgst, invoice.sgst)
        self.assertEqual(first.taxable_value + second.taxable_value, invoice.taxable_value)

    def test_hourly_sweep_issues_missing_invoices(self):
        from .services import orders_missing_invoice
        from .tasks import issue_missing_invoices
        order = self.make_order(payment_status='paid')  # .update() skips the save hook
        self.assertIn(order.pk, orders_missing_invoice().values_list('pk', flat=True))
        self.assertEqual(issue_missing_invoices(), 1)
        self.assertFalse(orders_missing_invoice().exists())
        self.assertEqual(issue_missing_invoices(), 0)

    def test_large_inter_state_b2c_invoice_goes_to_b2cl(self):
        from .reports import summarise
        offline = OfflineOrder.objects.create(customer_name='Delhi Retail', phone='9811000000',
                                              address_line1='x', city='Delhi', state_code='07', postal_code='110024')
        OfflineOrderItem.objects.create(offline_order=offline, product=self.p1, quantity=100,
                                        unit_price=D('1350'), catalog_price=D('1499'))
        offline.recalculate()
        invoice = issue_offline_invoice(offline)
        issue_credit_note(invoice, amount=D('1350'))
        today = date.today()
        data = summarise(today.year, today.month)
        self.assertEqual([r['number'] for r in data['b2cl']], [invoice.number])
        self.assertEqual(data['b2cs'], [])
        self.assertEqual(len(data['cdnur_b2cl']), 1)
        self.assertEqual(data['cdnur'], [])

    def test_long_prefix_is_refused(self):
        settings_obj = InvoiceSettings.load()
        settings_obj.invoice_prefix = 'NAVP'
        with self.assertRaises(ValidationError):
            settings_obj.full_clean()


class InvoiceLayoutTests(TestCase):
    def test_size_already_in_the_name_is_not_repeated(self):
        from .services import _size_key
        self.assertIn(_size_key('1L'), _size_key('Desi Cow A2 Bilona Ghee (1 Ltr)'))
        self.assertIn(_size_key('500ml'), _size_key('Ghee (500 ml)'))
        self.assertNotIn(_size_key('500ml'), _size_key('Desi Cow A2 Bilona Ghee (1 Ltr)'))

    def test_rupee_font_is_bundled(self):
        from .pdf import _font_paths
        self.assertIsNotNone(_font_paths())


class RebuildPdfCommandTests(InvoiceFixtureMixin, TestCase):
    def test_rebuild_replaces_only_the_pdf(self):
        from django.core.management import call_command
        from .pdf import ensure_pdf
        invoice = ensure_pdf(issue_order_invoice(self.make_order(payment_status='paid')))
        old_name, total = invoice.pdf.name, invoice.grand_total
        call_command('rebuild_invoice_pdfs', invoice.number, stdout=open('/dev/null', 'w'))
        invoice.refresh_from_db()
        self.assertTrue(invoice.pdf.name)
        self.assertNotEqual(invoice.pdf.name, old_name)
        self.assertEqual(invoice.grand_total, total)



class MonthlyNumberingTests(InvoiceFixtureMixin, TestCase):
    def test_counter_restarts_each_month(self):
        from .services import _create_document, _format_number, period_for
        self.assertEqual(period_for(date(2026, 12, 5)), '2612')
        self.assertEqual(_format_number('NP', '2612', 1), 'NP261200001')
        offline_a = OfflineOrder.objects.create(state_code='23')
        OfflineOrderItem.objects.create(offline_order=offline_a, product=self.p1, quantity=1, unit_price=D('1499'))
        offline_a.recalculate()
        offline_b = OfflineOrder.objects.create(state_code='23')
        OfflineOrderItem.objects.create(offline_order=offline_b, product=self.p1, quantity=1, unit_price=D('1499'))
        offline_b.recalculate()
        today = date.today()
        first_of_month = today.replace(day=1)
        last_month = first_of_month - timedelta(days=1)
        older = issue_offline_invoice(offline_a, issue_date=last_month)
        newer = issue_offline_invoice(offline_b, issue_date=today)
        self.assertEqual(older.number, f'NP{period_for(last_month)}00001')
        self.assertEqual(newer.number, f'NP{period_for(today)}00001')

    def test_prefix_must_be_letters(self):
        settings_obj = InvoiceSettings.load()
        settings_obj.invoice_prefix = 'N1'
        with self.assertRaises(ValidationError):
            settings_obj.full_clean()


class WalkInOfflineTests(InvoiceFixtureMixin, TestCase):
    def test_walk_in_customer_needs_nothing_but_products(self):
        offline = OfflineOrder.objects.create()
        OfflineOrderItem.objects.create(offline_order=offline, product=self.p1, quantity=2, unit_price=D('1499'))
        offline.recalculate()
        invoice = issue_offline_invoice(offline)
        self.assertEqual(invoice.buyer_name, 'Walk-in customer')
        self.assertEqual(invoice.supply_type, 'intra')
        self.assertFalse(invoice.is_b2b)
        self.assertTrue(render_invoice_pdf(invoice).startswith(b'%PDF'))

    def test_big_b2c_bill_needs_name_and_address(self):
        offline = OfflineOrder.objects.create()
        OfflineOrderItem.objects.create(offline_order=offline, product=self.p1, quantity=40, unit_price=D('1499'))
        offline.recalculate()
        with self.assertRaises(InvoiceError):
            issue_offline_invoice(offline)
        offline.customer_name, offline.address_line1, offline.city = 'Sharma Sweets', '4 MG Road', 'Gwalior'
        offline.save()
        self.assertIsNotNone(issue_offline_invoice(offline))


class OrderNumberTests(InvoiceFixtureMixin, TestCase):
    def test_orders_get_a_non_numeric_public_number(self):
        order = self.make_order(payment_status='paid')
        self.assertRegex(order.order_number, r'^OD\d{4}[A-HJ-NP-Z2-9]{6}$')
        self.assertNotEqual(order.order_number, self.make_order().order_number)
        invoice = issue_order_invoice(order)
        self.assertEqual(invoice.source_reference, f'Order {order.order_number}')
        self.assertNotIn(str(order.pk), invoice.source_reference.replace(order.order_number, ''))

    def test_number_survives_later_saves(self):
        order = self.make_order()
        number = order.order_number
        order.status = 'processing'
        order.save()
        order.refresh_from_db()
        self.assertEqual(order.order_number, number)


class ManualInvoiceRuleTests(InvoiceFixtureMixin, TestCase):
    def test_staff_cannot_invoice_an_unpaid_prepaid_order(self):
        with self.assertRaises(InvoiceError):
            issue_order_invoice(self.make_order(), manual=True)

    def test_staff_can_invoice_a_shipped_cod_order(self):
        order = self.make_order(method='cod', status='shipped')
        self.assertIsNotNone(issue_order_invoice(order, manual=True))
