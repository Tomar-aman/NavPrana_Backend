import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3)
def build_invoice_pdf(self, invoice_id):
    """Render an issued invoice or credit note to PDF, once."""
    from .models import Invoice
    from .pdf import ensure_pdf

    invoice = Invoice.objects.filter(pk=invoice_id).first()
    if invoice is None:
        logger.error('Invoice %s not found for PDF build', invoice_id)
        return False
    try:
        ensure_pdf(invoice)
        return True
    except Exception as exc:
        logger.exception('PDF build failed for invoice %s', invoice_id)
        raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))


@shared_task
def issue_missing_invoices(limit=200):
    """
    Hourly safety net: issue every website invoice that is due but missing.

    The on-commit hook normally issues them; this catches the ones it could
    not (broker or database hiccup, an address state fixed later).
    """
    from .services import orders_missing_invoice, sync_order_documents

    issued = 0
    for order in orders_missing_invoice().select_related('user', 'address')[:limit]:
        if sync_order_documents(order) is not None:
            issued += 1
    if issued:
        logger.info('Issued %s missing invoices', issued)
    return issued
