"""
Invoice downloads.

PDFs sit in private storage, so nothing can be downloaded by guessing a path.
The storefront asks the order API for an ``invoice_url`` (the request carries
the customer's JWT), and gets back a short-lived signed link it can open in a
new tab without a token.
"""

from django.core import signing
from django.http import FileResponse, Http404
from django.urls import reverse
from django.views import View

from .models import Invoice
from .pdf import ensure_pdf

SIGNING_SALT = 'invoicing.download'
LINK_LIFETIME = 15 * 60  # seconds


def signed_download_path(invoice):
    token = signing.dumps({'i': invoice.pk}, salt=SIGNING_SALT, compress=True)
    return reverse('invoice_download', kwargs={'token': token})


def signed_download_url(invoice, request=None):
    path = signed_download_path(invoice)
    return request.build_absolute_uri(path) if request is not None else path


def pdf_response(invoice, inline=True):
    invoice = ensure_pdf(invoice)
    filename = f'{invoice.number.replace("/", "-")}.pdf'
    response = FileResponse(
        invoice.pdf.open('rb'), content_type='application/pdf',
        as_attachment=not inline, filename=filename,
    )
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


class SignedInvoiceDownloadView(View):
    """GET /invoices/download/<token>/ — the link handed out by the order API."""

    def get(self, request, token):
        try:
            data = signing.loads(token, salt=SIGNING_SALT, max_age=LINK_LIFETIME)
        except signing.BadSignature:
            raise Http404('This invoice link has expired. Open the invoice again from your order.')
        invoice = Invoice.objects.filter(pk=data.get('i')).first()
        if invoice is None:
            raise Http404('Invoice not found.')
        return pdf_response(invoice, inline=True)
