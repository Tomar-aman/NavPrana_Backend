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
    from .models import CouponUsage, TempCoupon
    # A spin-wheel coupon becomes a normal Coupon row at first checkout; it
    # still belongs only to the customer who won it.
    owner = TempCoupon.objects.filter(coupon_code=coupon.coupon_code).values_list('user_id', flat=True).first()
    if owner is not None and owner != user.pk:
        raise CouponRejected('This coupon is not valid for your account')

    # Uses are counted when an order is paid (COD: placed), so prepaid orders
    # still waiting for payment hold the coupon too. Otherwise several pending
    # orders could each pass the limit and then all be paid.
    held = _held_by_pending_orders(coupon)
    if coupon.used + held.count() >= coupon.max_use:
        raise CouponRejected('This coupon has reached its usage limit')
    if coupon.minimum_cart_amount and Decimal(coupon.minimum_cart_amount) > Decimal(order_total):
        raise CouponRejected('Your order amount is low for this coupon')
    usage = CouponUsage.objects.filter(user=user, coupon=coupon).first()
    used_by_user = (usage.used_count if usage else 0) + held.filter(user=user).count()
    if used_by_user >= coupon.uses_per_user:
        raise CouponRejected('You have reached the usage limit for this coupon')


#: An unpaid prepaid order stops holding its coupon after this long (the
#: customer closed the payment page; Cashfree reports no drop for that).
PENDING_HOLD_MINUTES = 15


def _held_by_pending_orders(coupon):
    from datetime import timedelta
    from orders.models import Order
    return (
        Order.objects.filter(coupon=coupon, coupon_usage_recorded=False,
                             created_at__gte=timezone.now() - timedelta(minutes=PENDING_HOLD_MINUTES))
        .exclude(status__in=('failed', 'cancelled'))
        .exclude(payment_status__in=('failed', 'refunded'))
    )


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
