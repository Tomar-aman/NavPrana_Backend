"""
Re-render stored invoice PDFs, e.g. after the PDF layout changes.

Only the PDF file is replaced; the invoice's numbers, amounts and buyer
snapshot are never touched, so the document says exactly what it said before.

    python manage.py rebuild_invoice_pdfs                    # all documents
    python manage.py rebuild_invoice_pdfs NP261200001        # just these
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from invoicing.models import Invoice
from invoicing.pdf import ensure_pdf


class Command(BaseCommand):
    help = 'Re-render the PDF of issued invoices and credit notes.'

    def add_arguments(self, parser):
        parser.add_argument('numbers', nargs='*', help='Document numbers; default is every document.')

    def handle(self, *args, **options):
        documents = Invoice.objects.order_by('pk')
        if options['numbers']:
            documents = documents.filter(number__in=options['numbers'])
        count = 0
        for invoice in documents.iterator():
            old = invoice.pdf.name if invoice.pdf else ''
            with transaction.atomic():
                fresh = Invoice.objects.select_for_update().get(pk=invoice.pk)
                fresh.pdf = None
                fresh.save(update_fields=['pdf'])
            ensure_pdf(Invoice.objects.get(pk=invoice.pk))
            if old:
                Invoice._meta.get_field('pdf').storage.delete(old)
            count += 1
            self.stdout.write(f'Rebuilt {invoice.number}')
        self.stdout.write(self.style.SUCCESS(f'{count} PDF(s) rebuilt.'))
