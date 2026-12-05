"""
Tests for the admin panel.

Focused on the parts that would be expensive to get wrong: access control,
the model-specific form rules, and the query budget of the list pages.
"""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from api_settings.models import OrderEmailSettings, PricingSettings
from orders.models import Order, OrderEmailLog, OrderItem
from orders.notifications import STATUS_EMAILS
from orders.tasks import send_order_status_email
from product.models import Category, Product
from users.models import OTP, UserAddress

from .filters import BooleanFilter, ChoiceFilter, DateRangeFilter, ExpiryFilter
from .registry import registry


User = get_user_model()


def make_product(**overrides):
    defaults = {
        'name': 'Test Ghee',
        'size': '500ml',
        'max_price': Decimal('1000.00'),
        'discount_precent': Decimal('10.00'),
        'max_quantity': 100,
        'available_quantity': 50,
        'price': Decimal('900.00'),
    }
    defaults.update(overrides)
    return Product.objects.create(**defaults)


class PanelAccessTests(TestCase):
    """Only active staff may reach the panel, and only their own sections."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        cls.shopper = User.objects.create_user('shopper@example.com', 'pw-Str0ng!123')
        cls.shopper.is_active = True
        cls.shopper.save()

        cls.editor = User.objects.create_user('editor@example.com', 'pw-Str0ng!123')
        cls.editor.is_active = True
        cls.editor.is_staff = True
        cls.editor.save()
        role = Group.objects.create(name='Catalog editor')
        role.permissions.add(
            *Permission.objects.filter(
                content_type__app_label='product',
                codename__in=['view_product', 'change_product'],
            )
        )
        cls.editor.groups.add(role)

    def test_anonymous_is_redirected_to_login(self):
        response = self.client.get(reverse('admin_panel:dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('admin_panel:login'), response['Location'])

    def test_active_non_staff_is_forbidden(self):
        self.client.force_login(self.shopper)
        self.assertEqual(self.client.get(reverse('admin_panel:dashboard')).status_code, 403)

    def test_non_staff_cannot_sign_in(self):
        response = self.client.post(
            reverse('admin_panel:login'),
            {'username': 'shopper@example.com', 'password': 'pw-Str0ng!123'},
        )
        self.assertContains(response, 'does not have access to the admin panel')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_staff_reaches_only_permitted_sections(self):
        self.client.force_login(self.editor)
        list_url = registry.get('products').url('list')

        self.assertEqual(self.client.get(reverse('admin_panel:dashboard')).status_code, 200)
        self.assertEqual(self.client.get(list_url).status_code, 200)
        # Permission missing -> 403 even though the URL is guessable.
        self.assertEqual(self.client.get(registry.get('orders').url('list')).status_code, 403)
        self.assertEqual(self.client.get(registry.get('users').url('list')).status_code, 403)
        # Holds "change" but not "add" or "delete".
        self.assertEqual(self.client.get(registry.get('products').url('add')).status_code, 403)

    def test_sidebar_omits_forbidden_sections(self):
        self.client.force_login(self.editor)
        body = self.client.get(reverse('admin_panel:dashboard')).content.decode()
        self.assertIn(registry.get('products').url('list'), body)
        self.assertNotIn(registry.get('orders').url('list'), body)

    def test_every_resource_renders_for_a_superuser(self):
        self.client.force_login(self.superuser)
        for resource in registry:
            with self.subTest(resource=resource.key):
                # follow=True so a single-row section, which opens its record
                # instead of listing it, still has to render something.
                response = self.client.get(resource.url('list'), follow=True)
                self.assertEqual(response.status_code, 200)


class SecretExposureTests(TestCase):
    """Credentials must never be rendered, even to a superuser."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_user_detail_hides_the_password_hash(self):
        url = registry.get('users').url('detail', self.superuser.pk)
        self.assertNotContains(self.client.get(url), self.superuser.password)

    def test_user_form_has_no_password_field(self):
        url = registry.get('users').url('edit', self.superuser.pk)
        self.assertNotContains(self.client.get(url), 'name="password"')

    def test_smtp_password_is_write_only(self):
        from api_settings.models import SMTPSettings

        settings_row = SMTPSettings.objects.create(
            host='smtp.example.com', port=587, username='mailer',
            password='super-secret-value', from_email='no-reply@example.com',
        )
        detail = registry.get('email-settings').url('detail', settings_row.pk)
        edit = registry.get('email-settings').url('edit', settings_row.pk)
        self.assertNotContains(self.client.get(detail), 'super-secret-value')
        self.assertNotContains(self.client.get(edit), 'super-secret-value')

        # An empty password box keeps the stored credential.
        self.client.post(edit, {
            'host': 'smtp.example.com', 'port': 587, 'username': 'mailer',
            'password': '', 'from_email': 'no-reply@example.com', 'use_tls': 'on',
        })
        settings_row.refresh_from_db()
        self.assertEqual(settings_row.password, 'super-secret-value')


class ProductFormRuleTests(TestCase):
    """``Product.save()`` raises bare ValueError; the form must catch it first."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        cls.category = Category.objects.create(name='Ghee')
        cls.product = make_product(category=cls.category)

    def setUp(self):
        self.client.force_login(self.superuser)

    def payload(self, **overrides):
        data = {
            'name': 'Test Ghee', 'size': '500ml', 'category': self.category.pk,
            'description': '', 'details': '',
            'max_price': '1000', 'discount_precent': '10',
            'max_quantity': '100', 'available_quantity': '50', 'is_active': 'on',
        }
        data.update(overrides)
        return data

    def test_price_is_not_editable(self):
        response = self.client.get(registry.get('products').url('edit', self.product.pk))
        self.assertNotContains(response, 'name="price"')

    def test_discount_above_100_is_rejected(self):
        url = registry.get('products').url('edit', self.product.pk)
        response = self.client.post(url, self.payload(discount_precent='150'))
        self.assertContains(response, 'Discount must be between 0 and 100')
        self.product.refresh_from_db()
        self.assertEqual(self.product.discount_precent, Decimal('10.00'))

    def test_available_above_maximum_is_rejected(self):
        url = registry.get('products').url('edit', self.product.pk)
        response = self.client.post(url, self.payload(max_quantity='10', available_quantity='99'))
        self.assertContains(response, 'cannot exceed the maximum quantity')

    def test_blank_mrp_is_rejected_rather_than_crashing_save(self):
        url = registry.get('products').url('edit', self.product.pk)
        response = self.client.post(url, self.payload(max_price=''))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)

    def test_valid_save_recomputes_the_selling_price(self):
        url = registry.get('products').url('edit', self.product.pk)
        response = self.client.post(url, self.payload(max_price='2000', discount_precent='25'))
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, Decimal('1500'))


class OrderFulfilmentTests(TestCase):
    """Order money is derived, and shipping needs real tracking details."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        cls.customer = User.objects.create_user('buyer@example.com', 'pw-Str0ng!123')
        cls.address = UserAddress.objects.create(
            user=cls.customer, address_line1='1 Test Road', city='Morena',
            state='Madhya Pradesh', postal_code='476001', country='India',
        )
        cls.product = make_product()
        cls.order = Order.objects.create(
            user=cls.customer, address=cls.address,
            total_amount=Decimal('900.00'), payment_status='paid', status='pending',
        )
        OrderItem.objects.create(
            order=cls.order, product=cls.product, quantity=1, price=Decimal('900.00')
        )

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_orders_cannot_be_created_by_hand(self):
        self.assertFalse(registry.get('orders').can_add)
        self.assertEqual(self.client.get(registry.get('orders').url('add')).status_code, 403)

    def test_money_fields_are_not_editable(self):
        response = self.client.get(registry.get('orders').url('edit', self.order.pk))
        for name in ('final_amount', 'total_amount', 'discount_amount', 'shipping_fee'):
            self.assertNotContains(response, f'name="{name}"')

    def test_the_detail_page_shows_what_the_order_was_charged(self):
        """The money card has to account for every rupee in the total."""
        pricing = PricingSettings.load()
        pricing.prepaid_discount_enabled = True
        pricing.prepaid_discount = Decimal('30.00')
        pricing.save()

        prepaid = Order.objects.create(
            user=self.customer, address=self.address,
            total_amount=Decimal('400.00'), payment_method='cashfree',
        )
        response = self.client.get(registry.get('orders').url('detail', prepaid.pk))
        self.assertContains(response, 'Prepaid discount')
        self.assertContains(response, '30.00')
        self.assertEqual(prepaid.final_amount, Decimal('420.00'))  # 400 + 50 shipping - 30

    def test_the_detail_page_shows_the_cod_fee_the_order_was_quoted(self):
        cod = Order.objects.create(
            user=self.customer, address=self.address,
            total_amount=Decimal('400.00'), payment_method='cod',
        )
        # Raising the fee afterwards must not change what this page reports.
        pricing = PricingSettings.load()
        pricing.cod_handling_fee = Decimal('99.00')
        pricing.save()

        response = self.client.get(registry.get('orders').url('detail', cod.pk))
        self.assertContains(response, 'COD handling')
        self.assertContains(response, '₹49.00')
        cod.refresh_from_db()
        self.assertEqual(cod.handling_fee, Decimal('49.00'))

    def test_shipping_requires_a_tracking_number(self):
        url = registry.get('orders').url('edit', self.order.pk)
        response = self.client.post(url, {
            'status': 'shipped', 'payment_status': 'paid',
            'courier': '', 'awb_number': '', 'notes': '',
        })
        self.assertContains(response, 'Add courier and tracking details')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'pending')

    def test_tracking_number_requires_a_courier(self):
        url = registry.get('orders').url('edit', self.order.pk)
        response = self.client.post(url, {
            'status': 'processing', 'payment_status': 'paid',
            'courier': '', 'awb_number': 'ABC123', 'notes': '',
        })
        self.assertContains(response, 'Choose the shipping partner')

    def test_shipping_succeeds_with_full_details(self):
        url = registry.get('orders').url('edit', self.order.pk)
        response = self.client.post(url, {
            'status': 'shipped', 'payment_status': 'paid',
            'courier': 'delhivery', 'awb_number': 'abc123', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'shipped')
        self.assertEqual(self.order.awb_number, 'ABC123')  # normalised by save()
        self.assertIn('delhivery', self.order.tracking_url)

    def test_quick_status_rejects_shipped_and_unknown_values(self):
        url = reverse('admin_panel:order_status', args=[self.order.pk])
        for value in ('shipped', 'not-a-status'):
            with self.subTest(value=value):
                self.client.post(url, {'status': value})
                self.order.refresh_from_db()
                self.assertEqual(self.order.status, 'pending')

    def test_quick_status_applies_a_valid_move(self):
        self.client.post(reverse('admin_panel:order_status', args=[self.order.pk]),
                         {'status': 'processing'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'processing')

    def test_external_next_is_not_honoured(self):
        response = self.client.post(
            reverse('admin_panel:order_status', args=[self.order.pk]),
            {'status': 'processing', 'next': 'https://evil.example.com/'},
        )
        self.assertFalse(response['Location'].startswith('http'))


class OrderContentEditingTests(TestCase):
    """An unpaid order can be corrected from its detail page; a paid one cannot.

    Every assertion here is really about one thing: ``total_amount`` is a
    stored column, so changing the items has to re-sum it or the money card
    silently keeps quoting the figure from checkout.
    """

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        cls.customer = User.objects.create_user('buyer@example.com', 'pw-Str0ng!123')
        cls.address = UserAddress.objects.create(
            user=cls.customer, address_line1='1 Test Road', city='Morena',
            state='Madhya Pradesh', postal_code='476001', country='India',
        )
        cls.product = make_product()  # max_price 1000 less 10% -> 900
        # Product.save() always derives price, so it is set through max_price
        # rather than passed in directly.
        cls.other = make_product(
            name='Other Ghee', size='1L',
            max_price=Decimal('400.00'), discount_precent=Decimal('0.00'),
        )

    def setUp(self):
        self.client.force_login(self.superuser)
        self.order = Order.objects.create(
            user=self.customer, address=self.address,
            total_amount=Decimal('900.00'), payment_status='pending', status='pending',
        )
        self.item = OrderItem.objects.create(
            order=self.order, product=self.product, quantity=1, price=Decimal('900.00'),
        )

    @property
    def items_url(self):
        return reverse('admin_panel:order_items', args=[self.order.pk])

    @property
    def method_url(self):
        return reverse('admin_panel:order_payment_method', args=[self.order.pk])

    def payload(self, **overrides):
        """A full formset post: the existing line plus the spare blank row."""
        data = {
            'items-TOTAL_FORMS': '2',
            'items-INITIAL_FORMS': '1',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': str(self.item.pk),
            'items-0-product': str(self.product.pk),
            'items-0-quantity': '1',
            'items-1-id': '',
            'items-1-product': '',
            'items-1-quantity': '',
        }
        data.update(overrides)
        return data

    def test_changing_quantity_resums_the_order(self):
        self.client.post(self.items_url, self.payload(**{'items-0-quantity': '3'}))
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_amount, Decimal('2700.00'))
        # Past the free-shipping threshold, so nothing is added on top.
        self.assertEqual(self.order.shipping_fee, Decimal('0.00'))
        self.assertEqual(self.order.final_amount, Decimal('2700.00'))

    def test_swapping_the_product_takes_its_current_price(self):
        self.client.post(self.items_url, self.payload(**{
            'items-0-product': str(self.other.pk),
            'items-0-quantity': '2',
        }))
        self.item.refresh_from_db()
        self.assertEqual(self.item.price, Decimal('400.00'))
        self.assertEqual(self.item.total_price, Decimal('800.00'))
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_amount, Decimal('800.00'))

    def test_a_quantity_only_edit_keeps_the_quoted_price(self):
        """The customer was quoted 900; a later catalogue change must not apply."""
        self.product.max_price = Decimal('2000.00')
        self.product.save()
        self.client.post(self.items_url, self.payload(**{'items-0-quantity': '2'}))
        self.item.refresh_from_db()
        self.assertEqual(self.item.price, Decimal('900.00'))
        self.assertEqual(self.item.total_price, Decimal('1800.00'))

    def test_a_line_can_be_added(self):
        self.client.post(self.items_url, self.payload(**{
            'items-1-product': str(self.other.pk),
            'items-1-quantity': '1',
        }))
        self.order.refresh_from_db()
        self.assertEqual(self.order.items.count(), 2)
        self.assertEqual(self.order.total_amount, Decimal('1300.00'))

    def test_an_order_cannot_be_emptied(self):
        response = self.client.post(self.items_url, self.payload(**{'items-0-DELETE': 'on'}))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.order.items.count(), 1)

    def test_quantity_below_one_is_refused(self):
        self.client.post(self.items_url, self.payload(**{'items-0-quantity': '0'}))
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 1)

    def test_a_paid_order_keeps_its_items(self):
        self.order.payment_status = 'paid'
        self.order.save(update_fields=['payment_status'])
        self.client.post(self.items_url, self.payload(**{'items-0-quantity': '5'}))
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 1)

    def test_a_shipped_order_keeps_its_items(self):
        self.order.status = 'shipped'
        self.order.save(update_fields=['status'])
        self.client.post(self.items_url, self.payload(**{'items-0-quantity': '5'}))
        self.item.refresh_from_db()
        self.assertEqual(self.item.quantity, 1)

    def test_converting_to_cod_charges_the_handling_fee(self):
        self.client.post(self.method_url, {'payment_method': 'cod'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_method, 'cod')
        self.assertEqual(self.order.handling_fee, Decimal('49.00'))
        self.assertEqual(self.order.final_amount, Decimal('949.00'))

    def test_converting_away_from_cod_drops_the_handling_fee(self):
        self.client.post(self.method_url, {'payment_method': 'cod'})
        self.client.post(self.method_url, {'payment_method': 'upi'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.handling_fee, Decimal('0.00'))
        self.assertEqual(self.order.final_amount, Decimal('900.00'))

    def test_an_unknown_payment_method_is_refused(self):
        self.client.post(self.method_url, {'payment_method': 'barter'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_method, 'upi')

    def test_a_paid_order_keeps_its_payment_method(self):
        self.order.payment_status = 'paid'
        self.order.save(update_fields=['payment_status'])
        self.client.post(self.method_url, {'payment_method': 'cod'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_method, 'upi')

    def test_the_editor_is_hidden_once_the_order_is_paid(self):
        detail = registry.get('orders').url('detail', self.order.pk)
        self.assertContains(self.client.get(detail), 'Save items')

        self.order.payment_status = 'paid'
        self.order.save(update_fields=['payment_status'])
        self.assertNotContains(self.client.get(detail), 'Save items')


class PricingSettingsPanelTests(TestCase):
    """One row, edited as a page, and only ever applied to new orders."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        cls.viewer = User.objects.create_user('viewer@example.com', 'pw-Str0ng!123')
        cls.viewer.is_active = True
        cls.viewer.is_staff = True
        cls.viewer.save()
        role = Group.objects.create(name='Pricing viewer')
        role.permissions.add(
            *Permission.objects.filter(
                content_type__app_label='api_settings', codename='view_pricingsettings'
            )
        )
        cls.viewer.groups.add(role)

    def test_the_section_opens_the_row_rather_than_listing_it(self):
        self.client.force_login(self.superuser)
        response = self.client.get(registry.get('pricing').url('list'))
        settings_row = PricingSettings.load()
        self.assertRedirects(response, registry.get('pricing').url('edit', settings_row.pk))

    def test_a_view_only_staffer_lands_on_the_read_only_page(self):
        self.client.force_login(self.viewer)
        response = self.client.get(registry.get('pricing').url('list'))
        settings_row = PricingSettings.load()
        self.assertRedirects(response, registry.get('pricing').url('detail', settings_row.pk))

    def test_the_row_cannot_be_added_to_or_deleted(self):
        resource = registry.get('pricing')
        self.assertFalse(resource.can_add)
        self.assertFalse(resource.can_delete)
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(resource.url('add')).status_code, 403)
        self.assertEqual(
            self.client.get(resource.url('delete', PricingSettings.load().pk)).status_code, 403
        )

    def test_editing_the_fees_prices_the_next_order(self):
        self.client.force_login(self.superuser)
        settings_row = PricingSettings.load()
        response = self.client.post(registry.get('pricing').url('edit', settings_row.pk), {
            'cod_handling_fee': '25.00',
            'shipping_fee': '60.00',
            'free_shipping_threshold': '999.00',
            'prepaid_discount': '0.00',
        })
        self.assertEqual(response.status_code, 302)

        settings_row.refresh_from_db()
        self.assertEqual(settings_row.cod_handling_fee, Decimal('25.00'))
        # The singleton stays a singleton however it is saved.
        self.assertEqual(PricingSettings.objects.count(), 1)

        customer = User.objects.create_user('buyer@example.com', 'pw-Str0ng!123')
        order = Order.objects.create(
            user=customer, total_amount=Decimal('900.00'), payment_method='cod'
        )
        self.assertEqual(order.handling_fee, Decimal('25.00'))
        self.assertEqual(order.shipping_fee, Decimal('60.00'))
        self.assertEqual(order.final_amount, Decimal('985.00'))

    def test_a_placed_order_keeps_the_fee_it_was_quoted(self):
        customer = User.objects.create_user('buyer2@example.com', 'pw-Str0ng!123')
        order = Order.objects.create(
            user=customer, total_amount=Decimal('900.00'), payment_method='cod'
        )
        original_fee, original_total = order.handling_fee, order.final_amount

        self.client.force_login(self.superuser)
        self.client.post(registry.get('pricing').url('edit', PricingSettings.load().pk), {
            'cod_handling_fee': '199.00',
            'shipping_fee': '50.00',
            'free_shipping_threshold': '599.00',
            'prepaid_discount': '0.00',
        })

        # A later save of the order (a status change, say) must not re-price it.
        order.status = 'processing'
        order.save()
        order.refresh_from_db()
        self.assertEqual(order.handling_fee, original_fee)
        self.assertEqual(order.final_amount, original_total)

    def test_a_prepaid_discount_of_zero_is_rejected_while_it_is_switched_on(self):
        self.client.force_login(self.superuser)
        response = self.client.post(registry.get('pricing').url('edit', PricingSettings.load().pk), {
            'cod_handling_fee': '49.00',
            'shipping_fee': '50.00',
            'free_shipping_threshold': '599.00',
            'prepaid_discount_enabled': 'on',
            'prepaid_discount': '0.00',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Set a discount above 0')
        self.assertFalse(PricingSettings.load().prepaid_discount_enabled)


class OTPPanelTests(TestCase):
    """Support can look a code up; the page does not become a credential feed."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        cls.customer = User.objects.create_user('buyer@example.com', 'pw-Str0ng!123')
        now = timezone.now()
        cls.live = OTP.objects.create(
            user=cls.customer, otp_code='112233', expires_at=now + timedelta(minutes=10)
        )
        cls.stale = OTP.objects.create(
            user=cls.customer, otp_code='445566', expires_at=now - timedelta(minutes=10)
        )
        cls.undated = OTP.objects.create(user=cls.customer, otp_code='778899')

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_the_list_shows_the_code_and_its_state(self):
        response = self.client.get(registry.get('otps').url('list'))
        self.assertContains(response, '112233')
        self.assertContains(response, 'Live')
        self.assertContains(response, 'Expired')

    def test_a_code_can_be_searched_for(self):
        response = self.client.get(registry.get('otps').url('list') + '?q=445566')
        self.assertContains(response, '445566')
        self.assertNotContains(response, '112233')

    def test_the_state_filter_treats_a_missing_expiry_as_expired(self):
        expiry = ExpiryFilter('state', 'State', field='expires_at')
        live = expiry.apply(OTP.objects.all(), {'state': 'live'})
        expired = expiry.apply(OTP.objects.all(), {'state': 'expired'})
        self.assertEqual(list(live), [self.live])
        self.assertCountEqual(expired, [self.stale, self.undated])

    def test_codes_are_neither_created_nor_edited_here(self):
        resource = registry.get('otps')
        self.assertEqual(self.client.get(resource.url('add')).status_code, 403)
        self.assertEqual(self.client.get(resource.url('edit', self.live.pk)).status_code, 403)

    def test_the_list_cannot_be_exported(self):
        self.assertFalse(registry.get('otps').can_export)
        self.assertEqual(self.client.get(registry.get('otps').url('export')).status_code, 403)

    def test_purging_expired_codes_leaves_the_live_one(self):
        response = self.client.post(registry.get('otps').url('list'), {
            'action': 'purge_expired',
            'selected': [self.live.pk, self.stale.pk, self.undated.pk],
        }, follow=True)
        self.assertContains(response, '2 expired codes deleted')
        self.assertEqual(list(OTP.objects.all()), [self.live])

    def test_the_page_title_does_not_repeat_the_code(self):
        """The title becomes a breadcrumb and an audit-log line; codes stay out."""
        title = registry.get('otps').object_title(self.live)
        self.assertIn('buyer@example.com', title)
        self.assertNotIn('112233', title)


class ListQueryBudgetTests(TestCase):
    """Row count must not drive query count."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        product = make_product()
        for index in range(12):
            customer = User.objects.create_user(f'buyer{index}@example.com', 'pw-Str0ng!123')
            address = UserAddress.objects.create(
                user=customer, address_line1=f'{index} Test Road', city='Morena',
                state='Madhya Pradesh', postal_code='476001', country='India',
            )
            order = Order.objects.create(
                user=customer, address=address,
                total_amount=Decimal('900.00'), payment_status='paid',
            )
            OrderItem.objects.create(
                order=order, product=product, quantity=1, price=Decimal('900.00')
            )

    def setUp(self):
        self.client.force_login(self.superuser)

    def _count_queries(self, url):
        from django.db import connection, reset_queries
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        reset_queries()
        return len(captured)

    def test_order_list_query_count_is_flat(self):
        """Adding rows must not add queries — proves select_related is working."""
        url = registry.get('orders').url('list')
        with_twelve = self._count_queries(url)

        product = Product.objects.first()
        for index in range(12, 30):
            customer = User.objects.create_user(f'extra{index}@example.com', 'pw-Str0ng!123')
            order = Order.objects.create(
                user=customer, total_amount=Decimal('900.00'), payment_status='paid'
            )
            OrderItem.objects.create(
                order=order, product=product, quantity=1, price=Decimal('900.00')
            )

        self.assertEqual(self._count_queries(url), with_twelve)

    def test_dashboard_query_count_is_bounded(self):
        count = self._count_queries(reverse('admin_panel:dashboard'))
        self.assertLess(count, 40, f'Dashboard issued {count} queries')


class FilterTests(TestCase):
    """Filters must ignore anything they did not offer."""

    @classmethod
    def setUpTestData(cls):
        cls.active = make_product(name='Active', is_active=True)
        cls.hidden = make_product(name='Hidden', is_active=False)

    def test_choice_filter_ignores_unlisted_values(self):
        f = ChoiceFilter('size', 'Size', Product.SIZE_CHOICES)
        base = Product.objects.all()
        self.assertEqual(f.apply(base, {'size': '500ml'}).count(), 2)
        # Not in choices: filter is skipped rather than passed to the ORM.
        self.assertEqual(f.apply(base, {'size': "'; DROP TABLE--"}).count(), 2)

    def test_boolean_filter(self):
        f = BooleanFilter('is_active', 'Active')
        base = Product.objects.all()
        self.assertEqual(f.apply(base, {'is_active': 'yes'}).count(), 1)
        self.assertEqual(f.apply(base, {'is_active': 'no'}).count(), 1)
        self.assertEqual(f.apply(base, {'is_active': 'maybe'}).count(), 2)

    def test_date_range_filter_includes_the_whole_end_day(self):
        f = DateRangeFilter('created', 'Created', field='created_at')
        today = Product.objects.first().created_at.date().isoformat()
        self.assertEqual(
            f.apply(Product.objects.all(), {'created_from': today, 'created_to': today}).count(),
            2,
        )

    def test_unknown_sort_field_falls_back_to_the_default(self):
        resource = registry.get('products')
        ordered = resource.apply_ordering(Product.objects.all(), 'password; DROP TABLE')
        self.assertEqual(ordered.query.order_by, (resource.default_ordering,))


class ExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        make_product(name='Exported', is_active=True)
        make_product(name='Excluded', is_active=False)

    def test_export_applies_the_active_filters(self):
        self.client.force_login(self.superuser)
        response = self.client.get(registry.get('products').url('export') + '?is_active=yes')
        self.assertEqual(response.status_code, 200)
        body = b''.join(response.streaming_content).decode()
        self.assertIn('Exported', body)
        self.assertNotIn('Excluded', body)


class AuditTrailTests(TestCase):
    """Panel writes land in the same LogEntry table the Django admin uses."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')

    def test_create_update_delete_are_logged(self):
        from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry

        self.client.force_login(self.superuser)
        resource = registry.get('categories')

        gst = {'hsn_code': '04059020', 'gst_rate': '5.00', 'prices_include_gst': 'on', 'uqc': 'NOS'}
        self.client.post(resource.url('add'), {'name': 'Audited', 'description': '', 'is_active': 'on', **gst})
        category = Category.objects.get(name='Audited')
        self.assertTrue(LogEntry.objects.filter(object_id=category.pk, action_flag=ADDITION).exists())

        self.client.post(resource.url('edit', category.pk),
                         {'name': 'Audited v2', 'description': 'x', 'is_active': 'on', **gst})
        self.assertTrue(LogEntry.objects.filter(object_id=category.pk, action_flag=CHANGE).exists())

        self.client.post(resource.url('delete', category.pk))
        self.assertTrue(LogEntry.objects.filter(object_id=category.pk, action_flag=DELETION).exists())
        self.assertFalse(Category.objects.filter(pk=category.pk).exists())


class BrokenStrTests(TestCase):
    """A model with a broken ``__str__`` must not take a page down with it."""

    def test_safe_repr_survives_an_exploding_str(self):
        from .columns import safe_repr

        class Exploding:
            pk = 7

            def __str__(self):
                raise AttributeError('no such field')

        self.assertEqual(safe_repr(Exploding()), 'Exploding #7')

    def test_contact_query_str_uses_real_fields(self):
        from contact.models import SendUsQuery

        query = SendUsQuery.objects.create(
            first_name='Asha', last_name='Rao', email='asha@example.com',
            phone_number='+911234567890', subject='Delivery', message='Where is my order?',
        )
        self.assertIn('Asha Rao', str(query))


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class OrderStatusEmailTests(TestCase):
    """Moving one order emails its customer; bulk moves and switched-off statuses do not."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        cls.customer = User.objects.create_user('buyer@example.com', 'pw-Str0ng!123')
        cls.customer.first_name = 'Asha'
        cls.customer.save()
        cls.address = UserAddress.objects.create(
            user=cls.customer, address_line1='1 Test Road', city='Morena',
            state='Madhya Pradesh', postal_code='476001', country='India',
        )
        cls.product = make_product()

    def setUp(self):
        self.client.force_login(self.superuser)
        self.order = Order.objects.create(
            user=self.customer, address=self.address,
            total_amount=Decimal('900.00'), payment_status='paid', status='accepted',
        )
        OrderItem.objects.create(
            order=self.order, product=self.product, quantity=1, price=Decimal('900.00')
        )
        patcher = mock.patch.object(send_order_status_email, 'delay')
        self.delay = patcher.start()
        self.addCleanup(patcher.stop)

    def quick_status(self, status):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse('admin_panel:order_status', args=[self.order.pk]), {'status': status}
            )

    def test_quick_status_change_queues_an_email(self):
        self.quick_status('processing')
        log = OrderEmailLog.objects.get(order=self.order)
        self.assertEqual((log.status, log.trigger, log.recipient), ('processing', 'auto', 'buyer@example.com'))
        self.delay.assert_called_once_with(log.pk)

    def test_returned_is_a_status_and_emails(self):
        self.quick_status('returned')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'returned')
        self.assertTrue(OrderEmailLog.objects.filter(order=self.order, status='returned').exists())

    def test_statuses_without_an_email_send_nothing(self):
        self.quick_status('pending')
        self.assertFalse(OrderEmailLog.objects.exists())

    def test_master_switch_off_sends_nothing(self):
        settings_row = OrderEmailSettings.load()
        settings_row.enabled = False
        settings_row.save()
        self.quick_status('processing')
        self.assertFalse(OrderEmailLog.objects.exists())
        self.delay.assert_not_called()

    def test_one_status_can_be_switched_off(self):
        settings_row = OrderEmailSettings.load()
        settings_row.notify_processing = False
        settings_row.save()
        self.quick_status('processing')
        self.assertFalse(OrderEmailLog.objects.exists())
        self.quick_status('cancelled')
        self.assertTrue(OrderEmailLog.objects.filter(status='cancelled').exists())

    def test_the_order_form_emails_with_tracking_details(self):
        url = registry.get('orders').url('edit', self.order.pk)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {
                'status': 'shipped', 'payment_status': 'paid',
                'courier': 'ekart', 'awb_number': 'ek123', 'notes': '',
            })
        log = OrderEmailLog.objects.get(order=self.order, status='shipped')

        send_order_status_email.apply(args=[log.pk])
        log.refresh_from_db()
        self.assertEqual(log.state, 'sent')
        body = mail.outbox[0].body
        self.assertIn('Ekart', body)
        self.assertIn('EK123', body)
        self.assertIn('ekartlogistics.com/shipmenttrack/EK123', body)

    def test_saving_the_form_without_a_status_change_sends_nothing(self):
        url = registry.get('orders').url('edit', self.order.pk)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {
                'status': 'accepted', 'payment_status': 'paid',
                'courier': '', 'awb_number': '', 'notes': 'Called the customer',
            })
        self.assertFalse(OrderEmailLog.objects.exists())

    def test_bulk_status_changes_never_email(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(registry.get('orders').url('list'), {
                'action': 'mark_delivered', 'selected': [self.order.pk],
            })
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'delivered')
        self.assertFalse(OrderEmailLog.objects.exists())

    def test_saving_an_order_in_code_does_not_email(self):
        """Payment webhooks save orders too; they send their own emails."""
        with self.captureOnCommitCallbacks(execute=True):
            self.order.status = 'processing'
            self.order.save()
        self.assertFalse(OrderEmailLog.objects.exists())

    def test_manual_send_ignores_the_switches(self):
        settings_row = OrderEmailSettings.load()
        settings_row.enabled = False
        settings_row.save()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('admin_panel:order_email', args=[self.order.pk]))
        log = OrderEmailLog.objects.get(order=self.order)
        self.assertEqual((log.status, log.trigger, log.sent_by), ('accepted', 'manual', self.superuser))
        self.delay.assert_called_once_with(log.pk)

    def test_manual_send_needs_an_email_address(self):
        self.customer.email = ''
        self.customer.save()
        self.client.post(reverse('admin_panel:order_email', args=[self.order.pk]))
        self.assertFalse(OrderEmailLog.objects.exists())

    def test_the_detail_page_lists_sent_emails(self):
        OrderEmailLog.objects.create(
            order=self.order, status='accepted', recipient='buyer@example.com',
            trigger='auto', state='failed', error='SMTP refused',
        )
        response = self.client.get(registry.get('orders').url('detail', self.order.pk))
        self.assertContains(response, 'Send Accepted email')
        self.assertContains(response, 'SMTP refused')

    def test_every_status_email_renders(self):
        for status in STATUS_EMAILS:
            with self.subTest(status=status):
                log = OrderEmailLog.objects.create(
                    order=self.order, status=status, recipient='buyer@example.com', trigger='manual',
                )
                send_order_status_email.apply(args=[log.pk])
                log.refresh_from_db()
                self.assertEqual(log.state, 'sent', log.error)
        self.assertEqual(len(mail.outbox), len(STATUS_EMAILS))
        self.assertTrue(all('Asha' in m.body for m in mail.outbox))

    def test_a_failed_send_is_recorded(self):
        log = OrderEmailLog.objects.create(
            order=self.order, status='delivered', recipient='buyer@example.com', trigger='auto',
        )
        with mock.patch('django.core.mail.EmailMultiAlternatives.send', side_effect=OSError('SMTP down')):
            send_order_status_email.apply(args=[log.pk], retries=send_order_status_email.max_retries)
        log.refresh_from_db()
        self.assertEqual(log.state, 'failed')
        self.assertIn('SMTP down', log.error)


class OrderEmailSettingsPanelTests(TestCase):
    def test_the_section_opens_the_settings_row(self):
        superuser = User.objects.create_superuser('root@example.com', 'pw-Str0ng!123')
        self.client.force_login(superuser)
        resource = registry.get('order-emails')
        response = self.client.get(resource.url('list'))
        self.assertRedirects(response, resource.url('edit', OrderEmailSettings.load().pk))
        response = self.client.post(resource.url('edit', 1), {
            'enabled': 'on', 'notify_shipped': 'on',
        })
        self.assertEqual(response.status_code, 302)
        settings_row = OrderEmailSettings.load()
        self.assertTrue(settings_row.sends_for('shipped'))
        self.assertFalse(settings_row.sends_for('processing'))
