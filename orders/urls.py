from django.urls import path
from .views import MyOrdersView, OrderDetailView, DownloadInvoiceView

urlpatterns = [
    # Order Management
    path('my-orders/', MyOrdersView.as_view(), name='my_orders'),
    path('<int:order_id>/', OrderDetailView.as_view(), name='order_detail'),
    path('<int:order_id>/invoice/', DownloadInvoiceView.as_view(), name='download_invoice'),

]