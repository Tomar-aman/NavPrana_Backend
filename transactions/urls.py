from django.urls import path
from .cashfree_views import (
    CashfreeCreateOrderAndPaymentView,
    CashfreePaymentStatusView,
    CashfreePaymentReturnView,
    CashfreeRefundView
)
from .cashfree_webhook import CashfreeWebhookView

urlpatterns = [
    
    # Cashfree payments
    path('cashfree/create-order/', CashfreeCreateOrderAndPaymentView.as_view(), name='cashfree_create_order'),
    path('cashfree/status/<str:order_id>/', CashfreePaymentStatusView.as_view(), name='cashfree_payment_status'),
    path('cashfree/return/', CashfreePaymentReturnView.as_view(), name='cashfree_return'),
    path('cashfree/refund/', CashfreeRefundView.as_view(), name='cashfree_refund'),
    path('cashfree/webhook/', CashfreeWebhookView.as_view(), name='cashfree_webhook'),
]
