from rest_framework.response import Response
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import IsAuthenticated
from django.db.models import Q, Prefetch
from config.pagination import CustomPageNumberPagination
from .models import Order, OrderItem
from .serializers import OrderListSerializer, OrderDetailSerializer
import logging

logger = logging.getLogger(__name__)


def _own_orders(request):
    """The signed-in user's orders; a guest checkout session sees only its own."""
    from users.guest_scope import scope_to_guest_session
    return scope_to_guest_session(request, Order.objects.filter(user=request.user))


class MyOrdersView(GenericAPIView):
    """
    Get user's orders with pagination and search
    
    GET /api/orders/my-orders/
    Query params:
        - search: Search by order ID, product name, or transaction ID
        - status: Filter by order status (pending, processing, completed, cancelled)
        - payment_status: Filter by payment status (pending, paid, failed, refunded)
        - page: Page number (default: 1)
        - page_size: Items per page (default: 10)
    """
    serializer_class = OrderListSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = CustomPageNumberPagination
    
    def get_queryset(self):
        """Get orders for current user with search and filtering"""
        user = self.request.user
        
        # Optimize queries with select_related and prefetch_related
        from users.guest_scope import scope_to_guest_session
        queryset = scope_to_guest_session(self.request, Order.objects.filter(user=user)).select_related(
            'address', 'coupon'
        ).prefetch_related(
            Prefetch(
                'items', 
                queryset=OrderItem.objects.select_related(
                    'product__category'
                ).prefetch_related('product__images')
            )
        ).order_by('-created_at')
        
        # Search functionality
        search_query = self.request.query_params.get('search', None)
        if search_query:
            queryset = queryset.filter(
                Q(id__icontains=search_query) |
                Q(order_number__icontains=search_query) |
                Q(items__product__name__icontains=search_query) |
                Q(status__icontains=search_query) |
                Q(transaction_id__icontains=search_query)
            ).distinct()
        
        # Filter by status
        status_filter = self.request.query_params.get('status', None)
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        # Filter by payment status
        payment_status_filter = self.request.query_params.get('payment_status', None)
        if payment_status_filter:
            queryset = queryset.filter(payment_status=payment_status_filter)
        
        return queryset
    
    def get(self, request, *args, **kwargs):
        """Get paginated and filtered list of user's orders"""
        try:
            queryset = self.get_queryset()
            
            # Apply pagination
            paginated_queryset = self.paginate_queryset(queryset)
            if paginated_queryset is not None:
                serializer = self.get_serializer(
                    paginated_queryset, 
                    many=True,
                    context={'request': request}
                )
                return self.get_paginated_response(serializer.data)
            
            serializer = self.get_serializer(
                queryset, 
                many=True,
                context={'request': request}
            )
            return Response(serializer.data, status=status.HTTP_200_OK) 
        
        except Exception:
            logger.exception('Order view failed')
            return Response({
                'error': 'Something went wrong. Please try again.'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class OrderDetailView(GenericAPIView):
    """
    Get detailed information for a specific order
    
    GET /api/orders/<order_id>/
    """
    serializer_class = OrderDetailSerializer
    permission_classes = [IsAuthenticated]
    
    def get(self, request, order_id, *args, **kwargs):
        """Get detailed order information"""
        try:
            # Get order with optimized queries
            order = Order.objects.select_related(
                'address', 'coupon', 'user'
            ).prefetch_related(
                Prefetch(
                    'items', 
                    queryset=OrderItem.objects.select_related(
                        'product__category'
                    ).prefetch_related('product__images')
                ),
                'transaction_logs'
            ).filter(pk__in=_own_orders(request).values('pk')).get(id=order_id)
            
            serializer = self.get_serializer(order, context={'request': request})
            
            return Response(serializer.data, status=status.HTTP_200_OK)
            
        except Order.DoesNotExist:
            return Response({
                'error': 'Order not found'
            }, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            logger.exception('Order view failed')
            return Response({
                'error': 'Something went wrong. Please try again.'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class DownloadInvoiceView(GenericAPIView):
    """
    Download invoice PDF for an order
    
    GET /api/orders/<order_id>/invoice/
    """
    permission_classes = [IsAuthenticated]
    
    def get(self, request, order_id, *args, **kwargs):
        """Download invoice PDF"""
        try:
            # Get order for current user
            order = _own_orders(request).get(id=order_id)

            # A GST invoice, once issued, is always available (COD orders get
            # theirs when they ship, before any payment is collected).
            from invoicing.views import signed_download_url
            invoice = order.tax_invoice
            if invoice is None and order.payment_status == 'paid':
                # Logs and returns None rather than raising if it cannot issue.
                from invoicing.services import sync_order_documents
                invoice = sync_order_documents(order)
            if invoice is not None:
                return Response({
                    'invoice_url': signed_download_url(invoice, request),
                    'invoice_number': invoice.number,
                    'success': True
                }, status=status.HTTP_200_OK)

            # Check if order is paid
            if order.payment_status != 'paid':
                return Response({
                    'success': False,
                    'error': 'Invoice is only available for paid orders'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Orders from before GST invoicing keep their legacy PDF; newer ones
            # must never fall back to the old INV-100 document.
            from invoicing.models import InvoiceSettings
            cutoff = InvoiceSettings.load().auto_issue_from
            if not order.invoice and cutoff and order.created_at >= cutoff:
                return Response({
                    'success': False,
                    'error': 'Your invoice is being prepared. Please try again in a few minutes.'
                }, status=status.HTTP_409_CONFLICT)
            if not order.invoice:
                try:
                    from .invoice_utils import generate_invoice_pdf
                    pdf_file = generate_invoice_pdf(order)
                    order.invoice.save(pdf_file.name, pdf_file, save=True)
                except Exception:
                    logger.exception('Legacy invoice generation failed for order %s', order.pk)
                    return Response({
                        'success': False,
                        'error': 'The invoice could not be generated. Please contact support.'
                    }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            
            # Return file response

            return Response({
                'invoice_url': request.build_absolute_uri(order.invoice.url),
                'success': True
            }, status=status.HTTP_200_OK)

        except Order.DoesNotExist:
            return Response({
                'success': False,
                'error': 'Order not found'
            }, status=status.HTTP_404_NOT_FOUND)
