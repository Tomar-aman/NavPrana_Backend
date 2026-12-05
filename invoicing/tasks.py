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
