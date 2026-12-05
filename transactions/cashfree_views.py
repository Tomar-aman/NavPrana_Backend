"""
Cashfree Payment Views

Handles:
1. Create Order & Payment Session
2. Payment Verification
3. Payment Status Check
4. Return URL handling
"""

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated, IsAdminUser
from django.db import transaction as db_transaction
from django.shortcuts import redirect
from django.conf import settings
from decimal import Decimal, InvalidOperation
import secrets
import logging
from config.settings import FRONTEND_URL, SITE_URL
from .cashfree_service import CashfreePaymentService
from transactions.models import TransactionLog
from orders.models import Order
from orders.serializers import CreateOrderSerializer

logger = logging.getLogger(__name__)


class CashfreeCreateOrderAndPaymentView(APIView):
    """
    Create order and initiate Cashfree payment
    
    POST /api/payments/cashfree/create-order/
    Body: {
        "products": [
            {"product_id": 1, "quantity": 2},
            {"product_id": 3, "quantity": 1}
        ],
        "coupon_code": "SAVE20",  // optional
        "tax_percentage": 18.0,    // optional
        "notes": "Gift wrap required",  // optional
        "return_url": "https://yourapp.com/payment-success",  // optional
        "notify_url": "https://yourbackend.com/api/payments/cashfree/webhook/"  // optional
    }
    
    Response: {
        "success": true,
        "order_id": "ORD_123",
        "transaction_id": "TXN_123",
        "payment_session_id": "session_xxx",
        "payment_url": "https://cashfree.com/...",
        "order_summary": {...}
    }
    """
    permission_classes = [IsAuthenticated]
    
    def post(self, request, *args, **kwargs):
        user = request.user

        # Fake COD orders come from numbers nobody answers. Checked before the
        # contact check below so a customer with no number at all also gets
        # this code, and the checkout can collect and verify one in place.
        if (
            settings.REQUIRE_PHONE_VERIFICATION_FOR_COD
            and request.data.get('payment_method') == 'cod'
            and not (user.phone_verified and user.phone_number)
        ):
            return Response({
                'success': False,
                'code': 'phone_not_verified',
                'error': 'Please verify your phone number on WhatsApp to place a Cash on Delivery order.',
                'phone_number': user.phone_number,
            }, status=status.HTTP_403_FORBIDDEN)

        # The courier needs a phone. Email is optional since OTP sign-up; order
        # mail is simply skipped for an account without one.
        if not user.phone_number and not _delivery_phone(user, request.data.get('address_id')):
            return Response({
                'success': False,
                'error': 'Please add your phone number before proceeding'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        serializer = CreateOrderSerializer(data=request.data)
        
        if not serializer.is_valid():
            return Response(
                serializer.errors,
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            with db_transaction.atomic():
                # Create order with items
                # print(serializer.validated_data)
                payment_method = serializer.validated_data.get('payment_method', 'upi')
                order = Order.create_order(
                    user=user,
                    address= serializer.validated_data.get('address_id'),
                    products_data=serializer.validated_data['products'],
                    coupon_code=serializer.validated_data.get('coupon_code').upper().strip() if serializer.validated_data.get('coupon_code') else None,
                    tax_percentage=serializer.validated_data.get('tax_percentage'),
                    notes=serializer.validated_data.get('notes'),
                    payment_method=payment_method,
                    initial_status='accepted' if payment_method == 'cod' else 'pending'
                )

                if payment_method == 'cod':
                    transaction_order_id = order.order_number
                    transaction_log = TransactionLog.create_cod_transaction(
                        order=order,
                        order_id=transaction_order_id,
                        amount=order.final_amount
                    )
                    order.transaction_id = transaction_order_id
                    order.save(update_fields=['transaction_id', 'updated_at'])

                    from cart.models import Cart
                    Cart.objects.filter(user=user).delete()

                    return Response({
                        'success': True,
                        'order_id': order.id,
                        'order_number': order.order_number,
                        'transaction_id': transaction_log.transaction_order_id,
                        'payment_method': 'cod',
                        'payment_status': order.payment_status,
                        'requires_online_payment': False,
                        'message': 'COD order created successfully',
                        'order_summary': {
                            'order_number': order.order_number,
                            'total_amount': float(order.total_amount),
                            'discount_amount': float(order.discount_amount),
                            'tax_amount': float(order.tax_amount),
                            # This order's own fee, not whatever the setting
                            # happens to say now — it was a class constant, so
                            # the figure reported here could outrun the figure
                            # actually charged.
                            'handling_fee': float(order.handling_fee),
                            'final_amount': float(order.final_amount),
                            'currency': 'INR',
                            'items_count': order.items.count()
                        }
                    }, status=status.HTTP_201_CREATED)
                
                # Initialize Cashfree service
                cashfree_service = CashfreePaymentService()
                
                # Prepare customer details
                customer_details = {
                    'customer_id': str(user.id),
                    'customer_phone': str(user.phone_number or _delivery_phone(user, order.address_id)),
                    'customer_email': user.email,
                    'customer_name': user.get_full_name() or user.first_name
                }
                # Only our own storefront may be the return page, and the
                # webhook address is never taken from the browser: a caller
                # could otherwise have Cashfree report payments elsewhere.
                return_url = request.data.get('return_url') or ''
                if not return_url.startswith(FRONTEND_URL.rstrip('/') + '/'):
                    return_url = f'{FRONTEND_URL}/payment-status'
                # Prepare order metadata
                order_meta = {
                    'return_url': return_url,
                    'notify_url': f'{SITE_URL}/api/payments/cashfree/webhook/',
                    'payment_methods': 'cc,dc,nb,upi,app'  # Example: credit card, debit card, net banking, UPI, wallet
                }
                
                # Create Cashfree order
                payment_response = cashfree_service.create_order(
                    order_id=order.order_number,
                    # order_id=f"NAV_ORDER_{order.id}_{order.created_at.timestamp()}",
                    amount=order.final_amount,
                    customer_details=customer_details,
                    order_meta=order_meta,
                    order_note=serializer.validated_data.get('notes', '')
                )
                
                if not payment_response.get('success'):
                    # The gateway's error text names URLs and internals; it
                    # goes to the log, the customer gets a plain message.
                    logger.error('Cashfree order creation failed for %s: %s',
                                 order.order_number, payment_response.get('error'))
                    raise ValueError('We could not start the payment. Please try again in a moment.')
                
                # Create transaction log
                transaction_log = TransactionLog.create_cashfree_transaction(
                    order=order,
                    order_id=payment_response['order_id'],
                    amount=order.final_amount,
                    cashfree_order_id=payment_response.get('cf_order_id'),
                    payment_session_id=payment_response['payment_session_id'],
                    order_token=payment_response.get('order_token')
                )
                
                # Update order with transaction ID
                order.transaction_id = payment_response['order_id']
                order.save(update_fields=['transaction_id', 'updated_at'])
                
                # Get payment URL
                # payment_url = cashfree_service.get_payment_url(
                #     payment_response['payment_session_id']
                # )
                
                return Response({
                    'success': True,
                    'order_id': order.id,
                    'order_number': order.order_number,
                    'transaction_id': payment_response['order_id'],
                    'payment_method': 'cashfree',
                    'payment_session_id': payment_response['payment_session_id'],
                    # 'payment_url': payment_url,
                    # 'order_token': payment_response.get('order_token'),  # For SDK integration
                    'order_summary': {
                        'order_number': order.order_number,
                        'total_amount': float(order.total_amount),
                        'discount_amount': float(order.discount_amount),
                        'tax_amount': float(order.tax_amount),
                        'final_amount': float(order.final_amount),
                        'currency': 'INR',
                        'items_count': order.items.count()
                    }
                }, status=status.HTTP_201_CREATED)
                
        except ValueError as e:
            return Response({
                'success': False,
                'error': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Cashfree order creation error: {str(e)}", exc_info=True)
            return Response({
                'success': False,
                'error': 'An error occurred while creating the order'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _delivery_phone(user, address_id):
    """The phone saved on the chosen address (guest checkouts), if any."""
    if not address_id:
        return ''
    from users.models import UserAddress
    return (UserAddress.objects.filter(user=user, pk=address_id).values_list('phone', flat=True).first() or '')


class CashfreePaymentStatusView(APIView):
    """
    Check payment status from Cashfree
    
    GET /api/payments/cashfree/status/<order_id>/
    
    Response: {
        "success": true,
        "order_id": "ORDER_123",
        "payment_status": true,
        "order_status": "PAID",
        "payment_method": "UPI",
        ...
    }
    """
    permission_classes = [IsAuthenticated]
    
    def get(self, request, order_id, *args, **kwargs):
        try:
            # Get transaction log
            transaction_log = TransactionLog.objects.select_related('order').get(
                transaction_order_id=order_id,
                user=request.user
            )
            
            # Initialize Cashfree service
            cashfree_service = CashfreePaymentService()
            
            # Verify payment from Cashfree
            verification_result = cashfree_service.verify_payment(order_id)

            if not verification_result.get('success'):
                return Response({
                    'success': False,
                    'error': 'Payment verification failed'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            return Response({
                'success': True,
                'order_id': order_id,
                'payment_status': verification_result.get('payment_status'),
                'order_status': verification_result.get('order_status'),
                'payment_method': verification_result.get('payment_method'),
                'payment_time': verification_result.get('payment_time'),
                'bank_reference':verification_result.get('bank_reference'),
                'amount': float(transaction_log.amount),
                'transaction_status': transaction_log.status
            }, status=status.HTTP_200_OK)
            
        except TransactionLog.DoesNotExist:
            return Response({
                'success': False,
                'error': 'Transaction not found'
            }, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Payment status check error: {str(e)}", exc_info=True)
            return Response({
                'success': False,
                'error': 'An error occurred while checking payment status'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class CashfreePaymentReturnView(APIView):
    """
    Handle return URL after payment
    User is redirected here after completing payment
    
    GET /api/payments/cashfree/return/?order_id=ORDER_123
    """
    permission_classes = []  # Public endpoint
    authentication_classes = []
    
    def get(self, request, *args, **kwargs):
        order_id = request.GET.get('order_id')
        
        if not order_id:
            return Response({
                'success': False,
                'error': 'Order ID not provided'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            # Get transaction
            transaction_log = TransactionLog.objects.select_related('order').get(
                transaction_order_id=order_id
            )
            
            # Initialize Cashfree service
            cashfree_service = CashfreePaymentService()
            
            # Verify payment
            verification_result = cashfree_service.verify_payment(order_id)
            
            if verification_result.get('success'):
                payment_status = verification_result.get('payment_status')
                order_status = verification_result.get('order_status')
                
                # Redirect to success/failure page based on status
                if payment_status:
                    redirect_url = f"/payment-success?order_id={order_id}&status=success"
                else:
                    redirect_url = f"/payment-failed?order_id={order_id}&status=failed"
                
                return redirect(redirect_url)
            else:
                return redirect(f"/payment-failed?order_id={order_id}&status=error")
                
        except TransactionLog.DoesNotExist:
            return Response({
                'success': False,
                'error': 'Transaction not found'
            }, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Return URL handler error: {str(e)}", exc_info=True)
            return redirect(f"/payment-failed?order_id={order_id}&status=error")


class CashfreeRefundView(APIView):
    """
    Initiate refund for a payment
    
    POST /api/payments/cashfree/refund/
    Body: {
        "order_id": "ORDER_123",
        "refund_amount": 100.00,  // optional, defaults to full amount
        "refund_note": "Customer requested refund"
    }
    """
    # Refunds move money out of the business: staff only, never the customer.
    permission_classes = [IsAuthenticated, IsAdminUser]

    def post(self, request, *args, **kwargs):
        order_id = request.data.get('order_id')
        refund_note = request.data.get('refund_note', '')
        
        if not order_id:
            return Response({
                'success': False,
                'error': 'Order ID is required'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            # Get transaction
            transaction_log = TransactionLog.objects.select_related('order').get(
                transaction_order_id=order_id,
                status='success'
            )
            
            # Check if already refunded
            if transaction_log.status == 'refunded':
                return Response({
                    'success': False,
                    'error': 'Payment already refunded'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Get refund amount
            refund_amount = request.data.get('refund_amount')
            if refund_amount:
                try:
                    refund_amount = Decimal(str(refund_amount)).quantize(Decimal('0.01'))
                except (InvalidOperation, ValueError):
                    return Response({'success': False, 'error': 'Refund amount is not a number'},
                                    status=status.HTTP_400_BAD_REQUEST)
            else:
                refund_amount = transaction_log.amount

            if refund_amount <= 0:
                return Response({'success': False, 'error': 'Refund amount must be more than zero'},
                                status=status.HTTP_400_BAD_REQUEST)
            # Validate refund amount
            if refund_amount > transaction_log.amount:
                return Response({
                    'success': False,
                    'error': 'Refund amount cannot exceed payment amount'
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Initialize Cashfree service
            cashfree_service = CashfreePaymentService()
            
            # One refund id per refund, written down before Cashfree is called.
            # A retry after a timeout, or a second click, reuses it, and
            # Cashfree refuses a refund id it has already seen: no double refund.
            with db_transaction.atomic():
                locked = TransactionLog.objects.select_for_update().get(pk=transaction_log.pk)
                if locked.status != 'success':
                    return Response({'success': False, 'error': 'Payment already refunded'},
                                    status=status.HTTP_400_BAD_REQUEST)
                details = locked.payment_details or {}
                pending = details.get('pending_refund')
                if pending and Decimal(pending['amount']) != refund_amount:
                    return Response({
                        'success': False,
                        'error': f"A refund of Rs {pending['amount']} is already in progress for this "
                                 f"payment ({pending['id']}). Retry with the same amount.",
                    }, status=status.HTTP_409_CONFLICT)
                if pending:
                    refund_id = pending['id']
                else:
                    refund_id = f"RF{transaction_log.order.order_number}{secrets.token_hex(3).upper()}"
                    details['pending_refund'] = {'id': refund_id, 'amount': str(refund_amount)}
                    locked.payment_details = details
                    locked.save(update_fields=['payment_details'])
                transaction_log = locked
            
            # Initiate refund
            refund_result = cashfree_service.refund_payment(
                order_id=order_id,
                refund_amount=refund_amount,
                refund_id=refund_id,
                refund_note=refund_note
            )
            
            if not refund_result.get('success'):
                return Response({
                    'success': False,
                    'error': refund_result.get('error', 'Refund initiation failed')
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Credit note for exactly the refunded amount, before the order is
            # marked refunded (which would otherwise reverse the whole invoice).
            # The refund webhook later finds it by refund id and does not repeat it.
            # The money has gone back already, so nothing here may stop the
            # refund being recorded. If this fails, the refund webhook tries
            # again; failing that, the order hook credits the invoice in full
            # and staff adjust it from the panel.
            from transactions.cashfree_webhook import CashfreeWebhookView
            try:
                CashfreeWebhookView._credit_refund(
                    transaction_log.order, {'refund_id': refund_id, 'refund_amount': str(refund_amount)}
                )
            except Exception:
                logger.exception('Credit note for refund %s failed', refund_id)

            # Mark transaction as refunded
            transaction_log.mark_as_refunded(refund_result.get('cf_refund_id'))
            
            return Response({
                'success': True,
                'refund_id': refund_result.get('refund_id'),
                'cf_refund_id': refund_result.get('cf_refund_id'),
                'refund_status': refund_result.get('refund_status'),
                'refund_amount': float(refund_amount)
            }, status=status.HTTP_200_OK)
            
        except TransactionLog.DoesNotExist:
            return Response({
                'success': False,
                'error': 'Transaction not found or not eligible for refund'
            }, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Refund initiation error: {str(e)}", exc_info=True)
            return Response({
                'success': False,
                'error': 'An error occurred while processing refund'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
