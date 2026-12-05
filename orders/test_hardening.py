"""Payment, coupon, order and guest-checkout hardening."""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from coupon.models import Coupon, CouponUsage, TempCoupon
from orders.models import Order
from product.models import Category, Product
from users.models import User, UserAddress

D = Decimal


def make_user(email, **extra):
    user = User.objects.create_user(email, 'pw-Str0ng!123', **extra)
    user.is_active = True
    user.save()
    return user


class HardeningFixture:
    @classmethod
    def setUpTestData(cls):
        cat = Category.objects.create(name='Ghee')
        cls.litre = Product.objects.create(name='Ghee', size='1L', max_price=D('1499'), discount_precent=0,
                                           price=D('1499'), max_quantity=10, available_quantity=5, category=cat)
        cls.half = Product.objects.create(name='Ghee', size='500ml', max_price=D('799'), discount_precent=0,
                                          price=D('799'), max_quantity=10, available_quantity=5, category=cat)
        cls.user = make_user('buyer@example.com', first_name='Asha')
        cls.address = UserAddress.objects.create(user=cls.user, address_line1='1 MG Road', city='Bhopal',
                                                 state='Madhya Pradesh', postal_code='462001', country='India')

    def place(self, items=None, coupon=None, method='upi'):
        return Order.create_order(
            self.user, self.address.pk, items or [{'product_id': self.litre.pk, 'quantity': 1}],
            coupon_code=coupon, payment_method=method,
        )


class OrderCreationTests(HardeningFixture, TestCase):
    def test_inactive_product_cannot_be_ordered(self):
        Product.objects.filter(pk=self.litre.pk).update(is_active=False)
        with self.assertRaises(ValueError):
            self.place()

    def test_quantity_above_the_product_limit_is_refused(self):
        with self.assertRaises(ValueError):
            self.place([{'product_id': self.litre.pk, 'quantity': 11}])

    def test_someone_elses_address_is_refused(self):
        other = make_user('other@example.com')
        theirs = UserAddress.objects.create(user=other, address_line1='x', city='x', state='Delhi',
                                            postal_code='1', country='India')
        with self.assertRaises(ValueError):
            Order.create_order(self.user, theirs.pk, [{'product_id': self.litre.pk, 'quantity': 1}])


class CouponAtCheckoutTests(HardeningFixture, TestCase):
    def coupon(self, **fields):
        data = dict(coupon_code='SAVE100', amount=D('100'), max_use=5, uses_per_user=1)
        data.update(fields)
        return Coupon.objects.create(**data)

    def test_expired_coupon_is_refused_at_checkout(self):
        self.coupon(start_date=timezone.localdate() - timedelta(days=10),
                    end_date=timezone.localdate() - timedelta(days=1))
        with self.assertRaises(ValueError):
            self.place(coupon='SAVE100')

    def test_minimum_cart_and_disabled_coupons_are_refused(self):
        self.coupon(minimum_cart_amount=D('5000'))
        with self.assertRaises(ValueError):
            self.place(coupon='save100')
        Coupon.objects.filter(coupon_code='SAVE100').update(minimum_cart_amount=0, status=False)
        with self.assertRaises(ValueError):
            self.place(coupon='SAVE100')

    def test_coupon_counts_once_however_often_payment_is_confirmed(self):
        coupon = self.coupon()
        order = self.place(coupon='SAVE100')
        order.mark_as_paid('T1')
        order.mark_as_paid('T1')
        coupon.refresh_from_db()
        self.assertEqual(coupon.used, 1)
        self.assertEqual(CouponUsage.objects.get(coupon=coupon, user=self.user).used_count, 1)
        # Per-user limit now reached.
        with self.assertRaises(ValueError):
            self.place(coupon='SAVE100')

    def test_cod_coupon_counts_at_checkout(self):
        coupon = self.coupon()
        self.place(coupon='SAVE100', method='cod')
        coupon.refresh_from_db()
        self.assertEqual(coupon.used, 1)

    def test_discount_never_exceeds_the_goods(self):
        self.coupon(amount=D('5000'))
        order = self.place(coupon='SAVE100')
        self.assertLessEqual(order.discount_amount, order.total_amount)

    def test_free_jar_coupon_needs_a_jar_in_the_order(self):
        TempCoupon.objects.create(coupon_code='NAV-FREE500-AB12', user=self.user, amount=D('1'),
                                  end_date=timezone.localdate() + timedelta(days=3))
        with self.assertRaises(ValueError):
            self.place(coupon='NAV-FREE500-AB12')
        order = self.place([{'product_id': self.litre.pk, 'quantity': 1},
                            {'product_id': self.half.pk, 'quantity': 1}], coupon='NAV-FREE500-AB12')
        self.assertEqual(order.discount_amount, D('799.00'))


class PaymentEndpointTests(HardeningFixture, TestCase):
    def test_customers_cannot_refund_themselves(self):
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.post('/api/v1/transaction/cashfree/refund/', {'order_id': 'X'}, format='json')
        self.assertEqual(response.status_code, 403)

    def test_active_cashfree_order_is_not_paid(self):
        from transactions.cashfree_service import CashfreePaymentService
        fake = mock.Mock(status_code=200)
        fake.json.return_value = {'order_id': 'OD1', 'order_status': 'ACTIVE', 'order_amount': 10}
        fake.raise_for_status.return_value = None
        with mock.patch('transactions.cashfree_service.requests.get', return_value=fake):
            result = CashfreePaymentService().verify_payment('OD1')
        self.assertFalse(result['payment_status'])

    def test_simulate_flag_no_longer_skips_the_admin_check(self):
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.get('/api/v1/coupon/admin/spins/?simulate=true')
        self.assertEqual(response.status_code, 403)


class GuestCheckoutTests(HardeningFixture, TestCase):
    URL = '/api/v1/user/guest-checkout/'

    def payload(self, **fields):
        data = dict(first_name='Ravi', email='ravi@example.com', phone_number='9811111111',
                    address_line1='5 Park St', city='Indore', state='Madhya Pradesh', postal_code='452001')
        data.update(fields)
        return data

    def test_registered_account_is_never_signed_in(self):
        response = APIClient().post(self.URL, self.payload(email='buyer@example.com'), format='json')
        self.assertEqual(response.status_code, 409)

    def test_returning_guest_session_cannot_see_earlier_orders(self):
        first = APIClient().post(self.URL, self.payload(), format='json')
        self.assertEqual(first.status_code, 200)
        guest = User.objects.get(email='ravi@example.com')
        old = Order.create_order(guest, first.data['address_id'], [{'product_id': self.litre.pk, 'quantity': 1}])
        Order.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=2))
        UserAddress.objects.filter(user=guest).update(created_at=timezone.now() - timedelta(days=2))

        second = APIClient().post(self.URL, self.payload(address_line1='9 New Rd'), format='json')
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {second.data["access"]}')
        self.assertEqual(client.get(f'/api/v1/order/{old.pk}/').status_code, 404)
        listing = client.get('/api/v1/user/addresses/')
        self.assertNotIn('5 Park St', str(listing.data))

    def test_phone_of_another_guest_does_not_rewrite_that_account(self):
        APIClient().post(self.URL, self.payload(), format='json')
        response = APIClient().post(self.URL, self.payload(email='attacker@example.com'), format='json')
        self.assertEqual(response.status_code, 200)
        victim = User.objects.get(phone_number='9811111111')
        self.assertEqual(victim.email, 'ravi@example.com')


class RateLimitTests(HardeningFixture, TestCase):
    def test_login_attempts_are_rate_limited(self):
        from django.core.cache import cache
        from rest_framework.throttling import ScopedRateThrottle
        cache.clear()
        rates = dict(ScopedRateThrottle.THROTTLE_RATES, auth='3/min')
        with mock.patch.object(ScopedRateThrottle, 'THROTTLE_RATES', rates):
            client = APIClient()
            codes = [client.post('/api/v1/user/login/', {'email': 'buyer@example.com', 'password': 'wrong'},
                                 format='json').status_code for _ in range(4)]
        cache.clear()
        self.assertNotEqual(codes[0], 429)
        self.assertEqual(codes[-1], 429)


class AccountSecurityTests(HardeningFixture, TestCase):
    def test_resend_unlocks_but_sends_are_capped(self):
        from rest_framework.exceptions import Throttled
        from users.models import OTP
        otp = OTP.issue_for(self.user)
        OTP.objects.filter(pk=otp.pk).update(attempt_count=5)
        fresh = OTP.issue_for(self.user)
        self.assertEqual(fresh.attempt_count, 0)  # a new code is usable again
        self.assertEqual(len(fresh.otp_code), 6)
        for _ in range(OTP.MAX_SENDS_PER_WINDOW - 2):
            OTP.issue_for(self.user)
        with self.assertRaises(Throttled):
            OTP.issue_for(self.user)

    def test_reviews_show_a_name_not_an_email(self):
        from product.models import ProductReview
        from product.serializers import ProductReviewSerializer
        User.objects.filter(pk=self.user.pk).update(last_name='Sharma')
        self.user.refresh_from_db()
        review = ProductReview.objects.create(user=self.user, product=self.litre, rating=5, review='Great')
        data = ProductReviewSerializer(review).data
        self.assertNotIn('user_email', data)
        self.assertEqual(data['user_name'], 'Asha S.')
        self.assertNotIn('buyer@example.com', str(data))

    def test_review_upload_must_be_a_real_image(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from product.serializers import ProductReviewSerializer
        fake = SimpleUploadedFile('photo.jpg', b'<script>alert(1)</script>', content_type='image/jpeg')
        serializer = ProductReviewSerializer()
        from rest_framework.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            serializer.validate_media_files([fake])

    def test_unverified_google_email_is_refused(self):
        from users.serializers import GoogleAuthSerializer
        userinfo = mock.Mock(status_code=200)
        userinfo.json.return_value = {'email': 'buyer@example.com', 'email_verified': False, 'sub': '1'}
        with mock.patch('users.serializers.requests.get', return_value=userinfo):
            serializer = GoogleAuthSerializer(data={'token': 't'})
            self.assertFalse(serializer.is_valid())

    def test_google_token_for_another_app_is_refused(self):
        from django.test import override_settings
        from users.serializers import GoogleAuthSerializer
        userinfo = mock.Mock(status_code=200)
        userinfo.json.return_value = {'email': 'buyer@example.com', 'email_verified': True, 'sub': '1'}
        tokeninfo = mock.Mock(status_code=200)
        tokeninfo.json.return_value = {'aud': 'someone-else', 'azp': 'someone-else'}
        with override_settings(GOOGLE_CLIENT_ID='ours'), \
                mock.patch('users.serializers.requests.get', side_effect=[userinfo, tokeninfo]):
            self.assertFalse(GoogleAuthSerializer(data={'token': 't'}).is_valid())

    def test_facebook_login_is_off_without_app_credentials(self):
        from users.serializers import FacebookAuthSerializer
        with mock.patch('users.serializers.requests.get') as get:
            self.assertFalse(FacebookAuthSerializer(data={'token': 't'}).is_valid())
            get.assert_not_called()


class ReviewFollowUpTests(HardeningFixture, TestCase):
    GUEST = '/api/v1/user/guest-checkout/'

    def guest(self, **fields):
        data = dict(first_name='Ravi', email='ravi@example.com', phone_number='9811111111',
                    address_line1='5 Park St', city='Indore', state='Madhya Pradesh', postal_code='452001')
        data.update(fields)
        return APIClient().post(self.GUEST, data, format='json')

    def test_guest_whose_phone_is_on_another_guest_can_still_pay(self):
        self.guest()
        response = self.guest(email='ravi.new@example.com')
        user = User.objects.get(email='ravi.new@example.com')
        self.assertIsNone(user.phone_number)
        address = UserAddress.objects.get(pk=response.data['address_id'])
        self.assertEqual(address.phone, '9811111111')
        from transactions.cashfree_views import _delivery_phone
        self.assertEqual(_delivery_phone(user, address.pk), '9811111111')

    def test_returning_guest_with_a_new_phone_keeps_account_number(self):
        self.guest()
        response = self.guest(phone_number='9822222222', address_line1='7 Lake Rd')
        user = User.objects.get(email='ravi@example.com')
        self.assertEqual(user.phone_number, '9811111111')  # never rewritten from a form
        self.assertEqual(UserAddress.objects.get(pk=response.data['address_id']).phone, '9822222222')

    def test_pending_prepaid_orders_hold_the_coupon(self):
        Coupon.objects.create(coupon_code='ONCE', amount=D('100'), max_use=5, uses_per_user=1)
        self.place(coupon='ONCE')  # unpaid, not counted yet
        with self.assertRaises(ValueError):
            self.place(coupon='ONCE')

    def test_abandoned_payment_releases_the_coupon_after_a_while(self):
        Coupon.objects.create(coupon_code='ONCE', amount=D('100'), max_use=5, uses_per_user=1)
        first = self.place(coupon='ONCE')
        Order.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(minutes=30))
        self.assertIsNotNone(self.place(coupon='ONCE'))

    def test_won_coupon_belongs_to_its_winner(self):
        TempCoupon.objects.create(coupon_code='SPIN-AB12', user=self.user, amount=D('50'),
                                  end_date=timezone.localdate() + timedelta(days=3))
        self.place(coupon='SPIN-AB12')  # converts it to a Coupon row
        thief = make_user('thief@example.com')
        addr = UserAddress.objects.create(user=thief, address_line1='x', city='x', state='Delhi',
                                          postal_code='1', country='India')
        with self.assertRaises(ValueError):
            Order.create_order(thief, addr.pk, [{'product_id': self.litre.pk, 'quantity': 1}],
                               coupon_code='SPIN-AB12')

    def test_refund_retry_reuses_the_same_refund_id(self):
        from transactions.models import TransactionLog
        staff = make_user('staff@example.com', is_staff=True)
        order = self.place()
        TransactionLog.objects.create(user=self.user, order=order, payment_method='cashfree',
                                      amount=order.final_amount, status='success',
                                      transaction_order_id=order.order_number, payment_details={})
        client = APIClient()
        client.force_authenticate(staff)
        ids = []

        def fake_refund(self_, order_id, refund_amount, refund_id, refund_note=''):
            ids.append(refund_id)
            return {'success': False, 'error': 'timeout'}

        with mock.patch('transactions.cashfree_views.CashfreePaymentService.refund_payment', fake_refund), \
                mock.patch('transactions.cashfree_views.CashfreePaymentService.__init__', return_value=None):
            for _ in range(2):
                client.post('/api/v1/transaction/cashfree/refund/',
                            {'order_id': order.order_number, 'refund_amount': '500'}, format='json')
            other = client.post('/api/v1/transaction/cashfree/refund/',
                                {'order_id': order.order_number, 'refund_amount': '200'}, format='json')
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(other.status_code, 409)
