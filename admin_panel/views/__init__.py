"""Panel views, plus the dispatcher that lets a resource override a page."""

from .activity import ActivityLogView, GlobalSearchView
from .auth import (
    PanelLoginView,
    PanelLogoutView,
    PanelPasswordChangeView,
    PanelProfileView,
    UserSetPasswordView,
)
from .crud import (
    ResourceCreateView,
    ResourceDeleteView,
    ResourceDetailView,
    ResourceExportView,
    ResourceListView,
    ResourceUpdateView,
    SingletonListView,
)
from .billing import (
    CreditNoteCreateView,
    GstReportView,
    InvoiceDetailView,
    InvoicePdfView,
    OfflineOrderCancelView,
    OfflineOrderCreateView,
    OfflineOrderDetailView,
    OfflineOrderInvoiceView,
    OfflineOrderPaidView,
    OfflineOrderUpdateView,
    OrderInvoiceIssueView,
)
from .dashboard import DashboardView
from .orders import (
    OrderDetailView,
    OrderEmailSendView,
    OrderItemsUpdateView,
    OrderPaymentMethodUpdateView,
    OrderStatusUpdateView,
)
from .whatsapp import WhatsAppInboxView, WhatsAppMediaView, WhatsAppReplyView


#: Resources whose detail page needs more than the generic field dump.
#: Declared here rather than on the resource itself so ``resources.py`` never
#: has to import views (which import resources).
DETAIL_VIEW_OVERRIDES = {
    'orders': OrderDetailView,
    'offline-orders': OfflineOrderDetailView,
    'invoices': InvoiceDetailView,
}

#: Resources whose list page is not a list. Same reasoning as above.
LIST_VIEW_OVERRIDES = {
    'pricing': SingletonListView,
    'order-emails': SingletonListView,
    'invoice-settings': SingletonListView,
}


def resource_list(request, resource):
    """Route to a resource's bespoke list view, or the generic table."""
    view_class = LIST_VIEW_OVERRIDES.get(resource, ResourceListView)
    return view_class.as_view()(request, resource=resource)


def resource_detail(request, resource, pk):
    """Route to a resource's bespoke detail view, or the generic one."""
    view_class = DETAIL_VIEW_OVERRIDES.get(resource, ResourceDetailView)
    return view_class.as_view()(request, resource=resource, pk=pk)


__all__ = [
    'ActivityLogView',
    'DashboardView',
    'GlobalSearchView',
    'OrderDetailView',
    'OrderEmailSendView',
    'OrderItemsUpdateView',
    'OrderPaymentMethodUpdateView',
    'OrderStatusUpdateView',
    'PanelLoginView',
    'PanelLogoutView',
    'PanelPasswordChangeView',
    'PanelProfileView',
    'ResourceCreateView',
    'ResourceDeleteView',
    'ResourceDetailView',
    'ResourceExportView',
    'ResourceListView',
    'ResourceUpdateView',
    'SingletonListView',
    'UserSetPasswordView',
    'WhatsAppInboxView',
    'WhatsAppMediaView',
    'WhatsAppReplyView',
    'resource_detail',
    'resource_list',
]
