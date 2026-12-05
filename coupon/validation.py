"""
One set of coupon rules, used both when the coupon is applied in the cart and
when the order is actually placed. The order API used to accept any code that
existed, skipping expiry, limits and the minimum cart amount.
"""

from decimal import Decimal

from django.utils import timezone


class CouponRejected(ValueError):
    """The coupon cannot be used; the message is safe to show the customer."""


def check_coupon(coupon, user, order_total):
    today = timezone.localdate()
    if not coupon.status:
        raise CouponRejected('This coupon is not active')
    if coupon.start_date and coupon.start_date > today:
        raise CouponRejected('This coupon is not valid yet')
    if coupon.end_date and coupon.end_date < today:
        raise CouponRejected('This coupon has expired')
    if coupon.used >= coupon.max_use:
        raise CouponRejected('This coupon has reached its usage limit')
    if coupon.minimum_cart_amount and Decimal(coupon.minimum_cart_amount) > Decimal(order_total):
        raise CouponRejected('Your order amount is low for this coupon')
    from .models import CouponUsage
    usage = CouponUsage.objects.filter(user=user, coupon=coupon).first()
    if usage and usage.used_count >= coupon.uses_per_user:
        raise CouponRejected('You have reached the usage limit for this coupon')


def check_temp_coupon(temp, user):
    today = timezone.localdate()
    if temp.user_id != user.pk:
        raise CouponRejected('This coupon is not valid for your account')
    if temp.is_used:
        raise CouponRejected('This coupon has already been used')
    if temp.start_date and temp.start_date > today:
        raise CouponRejected('This coupon is not valid yet')
    if temp.end_date and temp.end_date < today:
        raise CouponRejected('This coupon has expired')
