"""Forms for the Billing & GST section: offline orders, credit notes."""

from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.forms import BaseInlineFormSet, inlineformset_factory

from invoicing.gst import is_valid_gstin, normalise_gstin
from invoicing.models import PAYMENT_MODE_CHOICES, OfflineOrder, OfflineOrderItem
from product.models import Product

from .forms import PanelFormMixin, PanelModelForm


class OfflineOrderForm(PanelModelForm):
    class Meta:
        model = OfflineOrder
        fields = (
            'customer_name', 'phone', 'email', 'buyer_gstin',
            'address_line1', 'address_line2', 'city', 'state_code', 'postal_code',
            'payment_mode', 'payment_reference', 'extra_discount', 'delivery_charge', 'notes',
        )

    FIELDSETS = (
        ('Customer', ('customer_name', 'phone', 'email', 'buyer_gstin')),
        ('Billing address', ('address_line1', 'address_line2', 'city', 'state_code', 'postal_code')),
        ('Payment and charges', ('payment_mode', 'payment_reference', 'extra_discount', 'delivery_charge')),
        ('Internal', ('notes',)),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['notes'].widget.attrs['rows'] = 3
        self.fields['phone'].widget.attrs['inputmode'] = 'tel'
        self.fields['buyer_gstin'].widget.attrs['placeholder'] = 'Leave blank unless the buyer is a business'
        self.fields['customer_name'].widget.attrs['placeholder'] = 'Walk-in customer'
        self.fields['state_code'].choices = [('', 'Choose state')] + list(self.fields['state_code'].choices)[1:]

    def clean_buyer_gstin(self):
        gstin = normalise_gstin(self.cleaned_data.get('buyer_gstin'))
        if gstin and not is_valid_gstin(gstin):
            raise ValidationError('This GSTIN is not valid. Check the 15 characters.')
        return gstin

    def clean(self):
        cleaned = super().clean()
        gstin = cleaned.get('buyer_gstin')
        if gstin and cleaned.get('state_code') and gstin[:2] != cleaned['state_code']:
            self.add_error('state_code', 'The state must match the first two digits of the GSTIN.')
        return cleaned

    def visible_fieldsets(self, fieldsets=None):
        return super().visible_fieldsets(fieldsets or self.FIELDSETS)


class OfflineOrderItemForm(PanelFormMixin, forms.ModelForm):
    """One line. Price defaults to the catalog price; staff may change it."""

    class Meta:
        model = OfflineOrderItem
        fields = ('product', 'quantity', 'unit_price')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['product'].queryset = Product.objects.filter(is_active=True).order_by('name', 'size')
        self.fields['product'].label_from_instance = (
            lambda p: f'{p.name or "Product"}{f" ({p.size})" if p.size else ""} · ₹{p.price}'
        )
        self.fields['quantity'].widget.attrs.update({'min': '1', 'step': '1'})
        self.fields['unit_price'].required = False
        self.fields['unit_price'].widget.attrs['placeholder'] = 'Catalog price'
        if self.instance.pk is None:
            self.initial.pop('quantity', None)

    def clean_quantity(self):
        quantity = self.cleaned_data.get('quantity')
        if quantity is not None and quantity < 1:
            raise ValidationError('Quantity must be at least 1.')
        return quantity

    def clean(self):
        cleaned = super().clean()
        product = cleaned.get('product')
        if product and cleaned.get('unit_price') in (None, ''):
            cleaned['unit_price'] = product.price
        if product and not cleaned.get('quantity') and not cleaned.get('DELETE'):
            self.add_error('quantity', 'Enter a quantity.')
        return cleaned

    def save(self, commit=True):
        item = super().save(commit=False)
        if item.unit_price is None:
            item.unit_price = item.product.price
        if item.pk is None or 'product' in self.changed_data:
            item.catalog_price = item.product.price
        if commit:
            item.save()
        return item


class BaseOfflineItemFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        kept = [
            form for form in self.forms
            if form.cleaned_data.get('product') and not form.cleaned_data.get('DELETE')
        ]
        if not kept:
            raise ValidationError('Add at least one product.')


OfflineOrderItemFormSet = inlineformset_factory(
    OfflineOrder,
    OfflineOrderItem,
    form=OfflineOrderItemForm,
    formset=BaseOfflineItemFormSet,
    extra=3,
    can_delete=True,
)


class MarkPaidForm(PanelFormMixin, forms.Form):
    payment_mode = forms.ChoiceField(label='Paid by', choices=[c for c in PAYMENT_MODE_CHOICES if c[0] != 'credit'])
    payment_reference = forms.CharField(label='Reference (UPI / bank)', required=False, max_length=100)


class CreditNoteForm(PanelFormMixin, forms.Form):
    amount = forms.DecimalField(
        label='Amount to credit (incl. GST)', required=False, min_value=Decimal('0.01'),
        max_digits=12, decimal_places=2,
        help_text='Leave empty to credit the whole remaining amount.',
    )
    reason = forms.CharField(label='Reason', max_length=200)
