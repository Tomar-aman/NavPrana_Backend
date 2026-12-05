"""
Billing & GST: offline orders, invoices, credit notes and the GSTR-1 export.

Every document is created through ``invoicing.services`` so the numbering and
tax rules are the same whether a website order or a staff member triggers it.
"""

from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.generic import TemplateView, View

from invoicing.models import Invoice, InvoiceSettings, OfflineOrder, today_ist
from invoicing.services import (
    InvoiceError,
    issue_credit_note,
    issue_offline_invoice,
    offline_tax_result,
)
from invoicing.views import pdf_response
from users.models import User

from ..audit import log_addition, log_change
from ..billing_forms import CreditNoteForm, MarkPaidForm, OfflineOrderForm, OfflineOrderItemFormSet
from ..metrics import invalidate_alerts
from ..mixins import PanelContextMixin
from ..registry import registry
from ..utils import safe_redirect_target
from .crud import ResourceDetailView, ResourceFormView


def _require(request, perm, message):
    user = request.user
    if not (user.is_authenticated and user.is_active and user.is_staff):
        raise PermissionDenied('An admin panel account is required.')
    if not user.has_perm(perm):
        raise PermissionDenied(message)


# ---------------------------------------------------------------------------
# Offline orders
# ---------------------------------------------------------------------------

class OfflineOrderFormView(ResourceFormView):
    """Create or edit an offline order together with its lines."""

    def get_object(self):
        obj = super().get_object()
        if obj is not None and not obj.is_editable:
            raise PermissionDenied(
                'This offline order already has an invoice or is cancelled, so it cannot be edited. '
                'Issue a credit note from the invoice instead.'
            )
        return obj

    def get_formset(self, data=None):
        return OfflineOrderItemFormSet(data=data, instance=self.object or OfflineOrder(), prefix='items')

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.render_to_response(self.get_context_data(form=self.get_form(), formset=self.get_formset()))

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form(data=request.POST)
        formset = self.get_formset(data=request.POST)
        if not (form.is_valid() and formset.is_valid()):
            messages.error(request, 'Please correct the highlighted fields.')
            return self.render_to_response(self.get_context_data(form=form, formset=formset))

        with transaction.atomic():
            if not self.is_create:
                # Lock the row and re-check: an invoice issued while this form
                # was open freezes the order, and its lines must not change.
                locked = OfflineOrder.objects.select_for_update().get(pk=self.object.pk)
                if not locked.is_editable:
                    raise PermissionDenied(
                        'An invoice was issued for this offline order while you were editing it. '
                        'Issue a credit note from the invoice instead.'
                    )
            offline = form.save(commit=False)
            if self.is_create:
                offline.created_by = request.user
            if offline.customer_id is None and offline.phone:
                digits = ''.join(ch for ch in offline.phone if ch.isdigit())[-10:]
                offline.customer = User.objects.filter(phone_number__endswith=digits).first() if digits else None
            offline.save()
            formset.instance = offline
            formset.save()
            offline.recalculate()

        if self.is_create:
            log_addition(request.user, offline)
            messages.success(request, f'{offline.reference} saved as a draft. Generate the invoice when ready.')
        else:
            log_change(request.user, offline, form.changed_data + (['items'] if formset.has_changed() else []))
            messages.success(request, f'{offline.reference} updated.')
        invalidate_alerts()
        return redirect(self.resource.url('detail', offline.pk))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context.get('form')
        context['fieldsets'] = form.visible_fieldsets() if form else []
        return context


class OfflineOrderCreateView(OfflineOrderFormView):
    required_verb = 'add'
    is_create = True


class OfflineOrderUpdateView(OfflineOrderFormView):
    required_verb = 'change'
    is_create = False


class OfflineOrderDetailView(ResourceDetailView):
    def get_queryset(self):
        return self.resource.get_queryset().prefetch_related('items__product', 'invoices')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        offline = self.object
        user = self.request.user
        documents = list(offline.invoices.order_by('doc_type', 'issue_date', 'sequence'))
        invoice = next((d for d in documents if d.doc_type == Invoice.TYPE_INVOICE), None)
        preview, preview_error = None, ''
        if invoice is None and offline.status != 'cancelled':
            try:
                preview, _buyer = offline_tax_result(offline)
            except InvoiceError as exc:
                preview_error = str(exc)
        context.update({
            'items': list(offline.items.all()),
            'documents': documents,
            'invoice': invoice,
            'preview': preview,
            'preview_error': preview_error,
            'can_issue': user.has_perm('invoicing.add_invoice'),
            'can_edit_order': offline.is_editable and self.resource.user_can(user, 'change'),
            'edit_url': reverse('admin_panel:offline_order_edit', args=[offline.pk]),
            'invoice_url': reverse('admin_panel:offline_order_invoice', args=[offline.pk]),
            'paid_url': reverse('admin_panel:offline_order_paid', args=[offline.pk]),
            'cancel_url': reverse('admin_panel:offline_order_cancel', args=[offline.pk]),
            'paid_form': MarkPaidForm(initial={'payment_mode': offline.payment_mode if offline.payment_mode != 'credit' else 'cash',
                                               'payment_reference': offline.payment_reference}),
            'invoices_resource': registry.get('invoices'),
        })
        return context


class OfflineOrderActionView(View):
    def load(self, request, pk):
        resource = registry.get('offline-orders')
        _require(request, resource.perm('change'), 'You do not have permission to change offline orders.')
        offline = get_object_or_404(OfflineOrder, pk=pk)
        return offline, safe_redirect_target(request, resource.url('detail', pk))


class OfflineOrderInvoiceView(OfflineOrderActionView):
    """POST: issue the tax invoice now."""

    def post(self, request, pk):
        offline, back = self.load(request, pk)
        _require(request, 'invoicing.add_invoice', 'You do not have permission to issue invoices.')
        try:
            invoice = issue_offline_invoice(offline, issued_by=request.user)
        except InvoiceError as exc:
            messages.error(request, str(exc))
            return redirect(back)
        log_change(request.user, offline, ['invoice'])
        messages.success(request, f'Invoice {invoice.number} issued for {offline.reference}.')
        return redirect(back)


class OfflineOrderPaidView(OfflineOrderActionView):
    """POST: record payment; issues the invoice too if it does not exist yet."""

    def post(self, request, pk):
        offline, back = self.load(request, pk)
        form = MarkPaidForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Choose how the customer paid.')
            return redirect(back)
        if offline.status == 'cancelled':
            messages.error(request, 'A cancelled order cannot be marked paid.')
            return redirect(back)
        if offline.payment_status == 'paid':
            messages.info(request, f'{offline.reference} is already marked paid.')
            return redirect(back)

        offline.payment_status = 'paid'
        offline.payment_mode = form.cleaned_data['payment_mode']
        offline.payment_reference = form.cleaned_data['payment_reference'] or offline.payment_reference
        offline.paid_at = timezone.now()
        offline.save(update_fields=['payment_status', 'payment_mode', 'payment_reference', 'paid_at', 'updated_at'])
        log_change(request.user, offline, ['payment_status'])

        message = f'{offline.reference} marked paid.'
        if not offline.has_invoice:
            if request.user.has_perm('invoicing.add_invoice'):
                try:
                    invoice = issue_offline_invoice(offline, issued_by=request.user)
                    message += f' Invoice {invoice.number} issued.'
                except InvoiceError as exc:
                    messages.warning(request, f'Payment saved, but the invoice was not issued: {exc}')
            else:
                message += ' Ask someone who can issue invoices to generate it.'
        messages.success(request, message)
        return redirect(back)


class OfflineOrderCancelView(OfflineOrderActionView):
    """POST: cancel; an invoiced order gets a full credit note."""

    def post(self, request, pk):
        offline, back = self.load(request, pk)
        if offline.status == 'cancelled':
            messages.info(request, f'{offline.reference} is already cancelled.')
            return redirect(back)
        invoice = offline.invoices.filter(doc_type=Invoice.TYPE_INVOICE).first()
        note = None
        try:
            with transaction.atomic():
                if invoice and invoice.creditable_amount() > 0:
                    _require(request, 'invoicing.add_invoice', 'You do not have permission to issue credit notes.')
                    note = issue_credit_note(invoice, reason='Order cancelled', issued_by=request.user)
                offline.status = 'cancelled'
                offline.save(update_fields=['status', 'updated_at'])
        except InvoiceError as exc:
            messages.error(request, str(exc))
            return redirect(back)
        log_change(request.user, offline, ['status'])
        messages.success(
            request,
            f'{offline.reference} cancelled.' + (f' Credit note {note.number} issued.' if note else ''),
        )
        return redirect(back)


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------

class InvoiceDetailView(ResourceDetailView):
    def get_queryset(self):
        return self.resource.get_queryset().prefetch_related('lines', 'credit_notes')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        invoice = self.object
        source_url = ''
        if invoice.order_id:
            source_url = registry.get('orders').url('detail', invoice.order_id)
        elif invoice.offline_order_id:
            source_url = registry.get('offline-orders').url('detail', invoice.offline_order_id)
        context.update({
            'lines': list(invoice.lines.all()),
            'credit_notes': list(invoice.credit_notes.order_by('issue_date', 'sequence')) if not invoice.is_credit_note else [],
            'creditable': invoice.creditable_amount() if not invoice.is_credit_note else 0,
            'can_credit': self.request.user.has_perm('invoicing.add_invoice') and not invoice.is_credit_note,
            'credit_form': CreditNoteForm(),
            'credit_url': reverse('admin_panel:invoice_credit_note', args=[invoice.pk]),
            'pdf_url': reverse('admin_panel:invoice_pdf', args=[invoice.pk]),
            'source_url': source_url,
        })
        return context


class InvoicePdfView(View):
    def get(self, request, pk):
        _require(request, 'invoicing.view_invoice', 'You do not have permission to view invoices.')
        invoice = get_object_or_404(Invoice, pk=pk)
        return pdf_response(invoice, inline=request.GET.get('download') != '1')


class CreditNoteCreateView(View):
    def post(self, request, pk):
        _require(request, 'invoicing.add_invoice', 'You do not have permission to issue credit notes.')
        invoice = get_object_or_404(Invoice, pk=pk)
        back = safe_redirect_target(request, registry.get('invoices').url('detail', pk))
        form = CreditNoteForm(request.POST)
        if not form.is_valid():
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
            return redirect(back)
        try:
            note = issue_credit_note(
                invoice, amount=form.cleaned_data['amount'], reason=form.cleaned_data['reason'],
                issued_by=request.user,
            )
        except InvoiceError as exc:
            messages.error(request, str(exc))
            return redirect(back)
        log_addition(request.user, note)
        messages.success(request, f'Credit note {note.number} issued for ₹{note.grand_total}.')
        return redirect(registry.get('invoices').url('detail', note.pk))


class OrderInvoiceIssueView(View):
    """POST from the website order page: issue its missing tax invoice."""

    def post(self, request, pk):
        from orders.models import Order

        _require(request, 'invoicing.add_invoice', 'You do not have permission to issue invoices.')
        order = get_object_or_404(Order, pk=pk)
        back = safe_redirect_target(request, registry.get('orders').url('detail', pk))
        try:
            invoice = order.generate_invoice(issued_by=request.user)
        except InvoiceError as exc:
            messages.error(request, str(exc))
            return redirect(back)
        messages.success(request, f'Invoice {invoice.number} issued for order #{order.pk}.')
        return redirect(back)


# ---------------------------------------------------------------------------
# GSTR-1
# ---------------------------------------------------------------------------

class GstReportView(PanelContextMixin, TemplateView):
    template_name = 'panel/billing/gst_report.html'
    page_title = 'GST report'
    page_subtitle = 'Monthly figures for GSTR-1, built from issued invoices and credit notes.'
    nav_key = 'gst-report'

    def check_permissions(self, request):
        super().check_permissions(request)
        if not request.user.has_perm('invoicing.view_invoice'):
            raise PermissionDenied('You do not have permission to view invoices.')

    def get_breadcrumbs(self):
        return [('Billing & GST', ''), ('GST report', '')]

    def period(self):
        today = today_ist()
        raw = self.request.GET.get('month', '')
        try:
            year, month = (int(part) for part in raw.split('-'))
            date(year, month, 1)
        except (ValueError, TypeError):
            # Default to last month: that is the one being filed.
            year, month = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
        return year, month

    def get(self, request, *args, **kwargs):
        from invoicing.reports import build_workbook, summarise

        year, month = self.period()
        if request.GET.get('download') == '1':
            data, _summary = build_workbook(year, month, InvoiceSettings.load().gstin)
            response = HttpResponse(
                data, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
            response['Content-Disposition'] = f'attachment; filename="GSTR1-{year}-{month:02d}.xlsx"'
            return response
        context = self.get_context_data(
            summary=summarise(year, month),
            month_value=f'{year}-{month:02d}',
            month_label=date(year, month, 1).strftime('%B %Y'),
        )
        return self.render_to_response(context)
