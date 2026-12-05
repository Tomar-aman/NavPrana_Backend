from django.db import models
from django.utils.translation import gettext_lazy as _
from config.models import BaseModel
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, RegexValidator
from decimal import Decimal

class Category(BaseModel):
    name = models.CharField(
        _('category name'),
        max_length=100,
        unique=True,
        help_text=_('Enter the category name'),
        db_index=True
    )
    description = models.TextField(
        _('description'),
        blank=True,
        help_text=_('Enter the category description')
    )

    # --- GST: every product in the category is invoiced with these ---
    GST_RATE_CHOICES = [
        (Decimal('0.00'), '0%'),
        (Decimal('5.00'), '5%'),
        (Decimal('12.00'), '12%'),
        (Decimal('18.00'), '18%'),
        (Decimal('28.00'), '28%'),
    ]
    UQC_CHOICES = [
        ('NOS', 'NOS - Numbers'),
        ('LTR', 'LTR - Litres'),
        ('MLT', 'MLT - Millilitres'),
        ('KGS', 'KGS - Kilograms'),
        ('GMS', 'GMS - Grams'),
        ('PCS', 'PCS - Pieces'),
        ('BTL', 'BTL - Bottles'),
        ('BOX', 'BOX - Box'),
    ]
    hsn_code = models.CharField(
        _('HSN code'),
        max_length=8,
        default='04059020',
        validators=[RegexValidator(r'^(\d{4}|\d{6}|\d{8})$', 'HSN must be 4, 6 or 8 digits.')],
        help_text=_('Printed on every invoice line for products in this category. Ghee: 04059020')
    )
    gst_rate = models.DecimalField(
        _('GST rate'),
        max_digits=5,
        decimal_places=2,
        choices=GST_RATE_CHOICES,
        default=Decimal('5.00'),
        help_text=_('GST charged on products in this category')
    )
    prices_include_gst = models.BooleanField(
        _('prices include GST'),
        default=True,
        help_text=_('On: the product price already contains GST and the invoice takes it out. '
                    'Off: GST is added on top of the price.')
    )
    uqc = models.CharField(
        _('unit (UQC)'),
        max_length=3,
        choices=UQC_CHOICES,
        default='NOS',
        help_text=_('Unit used in the HSN summary of GSTR-1')
    )

    class Meta:
        verbose_name = _('category')
        verbose_name_plural = _('categories')
        ordering = ['name']

    def __str__(self):
        return self.name

    # Used when a product has no category, so it can still be invoiced.
    DEFAULT_GST = {
        'hsn_code': '04059020',
        'gst_rate': Decimal('5.00'),
        'prices_include_gst': True,
        'uqc': 'NOS',
    }

    @classmethod
    def gst_for(cls, category):
        if category is None:
            return dict(cls.DEFAULT_GST)
        return {
            'hsn_code': category.hsn_code,
            'gst_rate': category.gst_rate,
            'prices_include_gst': category.prices_include_gst,
            'uqc': category.uqc,
        }

class Product(models.Model):
    SIZE_CHOICES = [
        ('500ml', '500 milliliters'),
        ('1L', '1 liter'),
    ]
    name = models.CharField(
        _('product name'),
        max_length=255,
        help_text=_('Enter the product name'),
        db_index=True,
        null=True,
        blank=True

    )
    size = models.CharField(
        _('size'),
        max_length=50,
        blank=True,
        choices=SIZE_CHOICES,
        help_text=_('Enter the product size')
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        related_name='products',
        verbose_name=_('category'),
        help_text=_('Select the category for this product')
    )
    details = models.TextField(
        _('product details'),
        blank=True,
        null=True,
        help_text=_('Enter the product details')
    )
    description = models.TextField(
        _('description'),
        blank=True,
        null=True,
        help_text=_('Enter the product description')
    )
    price = models.DecimalField(
        _('price'),
        max_digits=10,
        decimal_places=2,
        help_text=_('Enter the product price')
    )
    max_price = models.DecimalField(
        _('maximum price'),
        max_digits=10,
        decimal_places=2,
        help_text=_('Enter the maximum retail price of the product'),
        null=True,
        blank=True
    )
    discount_precent = models.DecimalField(
        _('discount percent'),
        max_digits=5,
        decimal_places=2,
        default=0.00,
        help_text=_('Enter the discount percentage for the product')
    )
    max_quantity = models.PositiveIntegerField(
        _('maximum quantity'),
        default=25,
        help_text=_('Enter the maximum quantity available for the product') 
    )
    available_quantity = models.PositiveIntegerField(
        _('available quantity'),
        help_text=_('Enter the available quantity for the product')
    )
    is_active = models.BooleanField(
        _('active'),
        default=True,
        help_text=_('Designates whether this product should be treated as active')
    )
    created_at = models.DateTimeField(
        _('created at'),
        auto_now_add=True,
        db_index=True
    )
    updated_at = models.DateTimeField(
        _('updated at'),
        auto_now=True
    )

    class Meta:
        verbose_name = _('product')
        verbose_name_plural = _('products')
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['created_at']),
        ]

    def __str__(self):
        return self.name or str(self.id)
        
    def save(self, *args, **kwargs):
        if self.price < 0:
            raise ValueError(_("Price cannot be negative"))
        if self.available_quantity < 0:
            raise ValueError(_("Available quantity cannot be negative"))
        if self.available_quantity > self.max_quantity:
            raise ValueError(_("Available quantity cannot exceed maximum quantity"))
        if self.discount_precent < 0 or self.discount_precent > 100:
            raise ValueError(_("Discount percent must be between 0 and 100"))
        self.price = round(self.max_price - (self.max_price * self.discount_precent / 100))
        super().save(*args, **kwargs)


class ProductImage(models.Model):
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='images',
        verbose_name=_('product')
    )
    image = models.ImageField(
        _('image'),
        upload_to='products/%Y/%m/%d/',
        help_text=_('Upload a product image')
    )
    alt_text = models.CharField(
        _('alternative text'),
        max_length=255,
        blank=True,
        help_text=_('Alternative text for image accessibility')
    )
    is_feature = models.BooleanField(
        _('feature image'),
        default=False,
        help_text=_('Set this image as a feature image')
    )
    created_at = models.DateTimeField(
        _('created at'),
        auto_now_add=True
    )

    class Meta:
        verbose_name = _('product image')
        verbose_name_plural = _('product images')
        ordering = ['-created_at']

    def __str__(self):
        return f'Image for {self.product.name}'

class ProductReview(BaseModel):
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='reviews',
        verbose_name=_('product')
    )
    user = models.ForeignKey(
        'users.User',
        on_delete=models.CASCADE,
        related_name='product_reviews',
        verbose_name=_('user')
    )
    rating = models.PositiveSmallIntegerField(
        _('rating'),
        help_text=_('Enter a rating between 1 and 5'),
        validators=[
            MinValueValidator(1),
            MaxValueValidator(5)
        ]
    )
    review = models.TextField(
        _('review'),
        blank=True,
        help_text=_('Write your review here')
    )

    class Meta:
        verbose_name = _('product review')
        verbose_name_plural = _('product reviews')
        ordering = ['-created_at']
        unique_together = ('product', 'user')
        indexes = [
            models.Index(fields=['product', 'created_at']),
            models.Index(fields=['user']),
        ]

    def __str__(self):
        return f'Review by {self.user.email} for {self.product.name}'

class ProductReviewMedia(BaseModel):
    MEDIA_TYPE_CHOICES = (
        ('image', 'Image'),
        ('video', 'Video'),
    )

    review = models.ForeignKey(
        ProductReview,
        on_delete=models.CASCADE,
        related_name='media',
        verbose_name=_('product review')
    )

    media_type = models.CharField(
        max_length=10,
        choices=MEDIA_TYPE_CHOICES
    )

    file = models.FileField(
        upload_to='product_reviews/%Y/%m/%d/' ,
        validators=[
            FileExtensionValidator(
                allowed_extensions=['jpg','jpeg','png','webp','mp4','mov','webm']
            )
        ]
    )

    alt_text = models.CharField(
        max_length=255,
        blank=True
    )

    class Meta:
        verbose_name = _('product review media')
        verbose_name_plural = _('product review media')
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['review', 'media_type']),
        ]

    def __str__(self):
        return f"{self.media_type} for review {self.review_id}"

    def clean(self):
        if self.media_type == 'image' and not self.file.name.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
            raise ValidationError("Invalid image format")

        if self.media_type == 'video' and not self.file.name.lower().endswith(('.mp4', '.mov', '.webm')):
            raise ValidationError("Invalid video format")
    
class ProductFeature(BaseModel):
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='features',
        verbose_name=_('product')
    )
    feature = models.CharField(
        _('feature name'),
        max_length=100,
        help_text=_('Enter the feature name')
    )
    class Meta:
        verbose_name = _('product feature')
        verbose_name_plural = _('product features')
        ordering = ['feature']

    def __str__(self):
        return f'{self.feature}'
    
class ProductSpecification(BaseModel):
    product = models.OneToOneField(
        Product,
        on_delete=models.CASCADE,
        related_name='specifications',
        verbose_name=_('product')
    )
    specification = models.TextField(
        _('specification name'),
        help_text=_('Enter the specification name')
    )
    class Meta:
        verbose_name = _('product specification')
        verbose_name_plural = _('product specifications')
        ordering = ['specification']

    def __str__(self):
        return f'{self.pk}'