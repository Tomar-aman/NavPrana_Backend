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
        self.assertRegex(invoice.number, r'^NP/\d\d-\d\d/000001$')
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
        self.assertRegex(note.number, r'^CN/\d\d-\d\d/000001$')
        self.assertEqual(note.grand_total, invoice.grand_total)
        self.assertEqual(note.cgst, invoice.cgst)
        self.assertEqual(invoice.creditable_amount(), 0)

    def test_old_orders_are_left_alone(self):
        order = self.make_order(payment_status='paid')
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(days=30))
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
