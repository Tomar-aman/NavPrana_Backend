"""
Panel URL map.

Static routes are declared before the ``<slug:resource>`` catch-alls so a
resource key can never shadow ``login``, ``search`` or ``activity``. Unknown
resource keys 404 in :class:`~admin_panel.mixins.ResourceViewMixin`.
"""

from django.urls import path

from . import views


app_name = 'admin_panel'

urlpatterns = [
    # Session
    path('login/', views.PanelLoginView.as_view(), name='login'),
    path('logout/', views.PanelLogoutView.as_view(), name='logout'),

    # Overview
    path('', views.DashboardView.as_view(), name='dashboard'),
    path('search/', views.GlobalSearchView.as_view(), name='search'),
    path('activity/', views.ActivityLogView.as_view(), name='activity'),

    # Own account
    path('account/', views.PanelProfileView.as_view(), name='profile'),
    path('account/password/', views.PanelPasswordChangeView.as_view(), name='password_change'),

    # Order-specific actions, all posted from the order detail page
    path('orders/<int:pk>/status/', views.OrderStatusUpdateView.as_view(), name='order_status'),
    path('orders/<int:pk>/items/', views.OrderItemsUpdateView.as_view(), name='order_items'),
    path('orders/<int:pk>/payment-method/', views.OrderPaymentMethodUpdateView.as_view(),
         name='order_payment_method'),
    path('orders/<int:pk>/email/', views.OrderEmailSendView.as_view(), name='order_email'),

    # Billing & GST. Declared before the generic routes so offline-orders/new/
    # and /edit/ use the order-with-lines form rather than the generic one.
    path('offline-orders/new/', views.OfflineOrderCreateView.as_view(),
         {'resource': 'offline-orders'}, name='offline_order_add'),
    path('offline-orders/<int:pk>/edit/', views.OfflineOrderUpdateView.as_view(),
         {'resource': 'offline-orders'}, name='offline_order_edit'),
    path('offline-orders/<int:pk>/invoice/', views.OfflineOrderInvoiceView.as_view(), name='offline_order_invoice'),
    path('offline-orders/<int:pk>/paid/', views.OfflineOrderPaidView.as_view(), name='offline_order_paid'),
    path('offline-orders/<int:pk>/cancel/', views.OfflineOrderCancelView.as_view(), name='offline_order_cancel'),
    path('invoices/<int:pk>/pdf/', views.InvoicePdfView.as_view(), name='invoice_pdf'),
    path('invoices/<int:pk>/credit-note/', views.CreditNoteCreateView.as_view(), name='invoice_credit_note'),
    path('orders/<int:pk>/invoice/', views.OrderInvoiceIssueView.as_view(), name='order_invoice'),
    path('gst-report/', views.GstReportView.as_view(), name='gst_report'),

    # User-specific action
    path('users/<int:pk>/set-password/', views.UserSetPasswordView.as_view(), name='user_set_password'),

    # WhatsApp inbox
    path('whatsapp/', views.WhatsAppInboxView.as_view(), name='whatsapp'),
    path('whatsapp/<int:pk>/', views.WhatsAppInboxView.as_view(), name='whatsapp_thread'),
    path('whatsapp/<int:pk>/reply/', views.WhatsAppReplyView.as_view(), name='whatsapp_reply'),
    path('whatsapp/media/<int:pk>/', views.WhatsAppMediaView.as_view(), name='whatsapp_media'),

    # Generic resource CRUD
    path('<slug:resource>/', views.resource_list, name='resource_list'),
    path('<slug:resource>/export/', views.ResourceExportView.as_view(), name='resource_export'),
    path('<slug:resource>/new/', views.ResourceCreateView.as_view(), name='resource_add'),
    path('<slug:resource>/<int:pk>/', views.resource_detail, name='resource_detail'),
    path('<slug:resource>/<int:pk>/edit/', views.ResourceUpdateView.as_view(), name='resource_edit'),
    path('<slug:resource>/<int:pk>/delete/', views.ResourceDeleteView.as_view(), name='resource_delete'),
]
