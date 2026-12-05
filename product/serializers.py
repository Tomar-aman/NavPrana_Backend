from rest_framework import serializers
from .models import Product, ProductImage, ProductReview, Category, ProductFeature, ProductSpecification ,ProductReview, ProductReviewMedia
from django.db import transaction

class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ['id', 'image', 'alt_text', 'is_feature']

# class ProductReviewSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = ProductReview
#         fields = ['rating', 'review']

class ProductReviewMediaSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductReviewMedia
        fields = (
            'id',
            'media_type',
            'file',
            'alt_text',
        )
        read_only_fields = ('id',)


class ProductReviewSerializer(serializers.ModelSerializer):
    media = ProductReviewMediaSerializer(many=True, read_only=True)
    # A display name, never the email: reviews are public.
    user_name = serializers.SerializerMethodField()
    
    # For creating review with media files
    # Accepts a list of files in the request
    # Multiple file upload
    media_files = serializers.ListField(
        child=serializers.FileField(),
        write_only=True,
        required=False
    )

    class Meta:
        model = ProductReview
        fields = (
            'id',
            'product',
            'rating',
            'review',
            'media',
            'media_files',
            'created_at',
            'user_name',
        )
        read_only_fields = ('id', 'created_at', 'user_name')

    def get_user_name(self, obj):
        first = (obj.user.first_name or '').strip()
        last = (obj.user.last_name or '').strip()
        if not first:
            return 'Verified Customer'
        return f'{first} {last[0]}.' if last else first

    MAX_MEDIA_FILES = 5
    IMAGE_TYPES = ('.jpg', '.jpeg', '.png', '.webp')
    VIDEO_TYPES = ('.mp4', '.mov', '.webm')
    MAX_IMAGE_BYTES = 10 * 1024 * 1024  # phone photos are often 5-8 MB
    MAX_VIDEO_BYTES = 50 * 1024 * 1024

    def validate_media_files(self, files):
        """Only real images and short videos, and not too many of them."""
        if len(files) > self.MAX_MEDIA_FILES:
            raise serializers.ValidationError(f'Attach at most {self.MAX_MEDIA_FILES} files.')
        for upload in files:
            name = upload.name.lower()
            if name.endswith(self.IMAGE_TYPES):
                if upload.size > self.MAX_IMAGE_BYTES:
                    raise serializers.ValidationError(f'{upload.name}: images can be up to 10 MB.')
                # Open it: a renamed HTML or script file is not an image.
                from PIL import Image
                try:
                    Image.open(upload).verify()
                except Exception:
                    raise serializers.ValidationError(f'{upload.name} is not a valid image.')
                upload.seek(0)
            elif name.endswith(self.VIDEO_TYPES):
                if upload.size > self.MAX_VIDEO_BYTES:
                    raise serializers.ValidationError(f'{upload.name}: videos can be up to 50 MB.')
            else:
                raise serializers.ValidationError(
                    f'{upload.name}: only JPG, PNG, WEBP images or MP4, MOV, WEBM videos.')
        return files


    def validate(self, attrs):
        user = self.context['request'].user
        product = attrs.get('product')

        # One review per product per user
        if ProductReview.objects.filter(
            user=user,
            product=product
        ).exists():
            raise serializers.ValidationError(
                "You have already reviewed this product."
            )

        return attrs

    @transaction.atomic
    def create(self, validated_data):
        request = self.context['request']
        user = request.user

        media_files = validated_data.pop('media_files', [])

        review = ProductReview.objects.create(
            user=user,
            **validated_data
        )

        media_objects = []
        for file in media_files:
            ext = file.name.lower()
            media_type = (
                'video' if ext.endswith(('.mp4', '.mov', '.webm'))
                else 'image'
            )

            media_objects.append(
                ProductReviewMedia(
                    review=review,
                    media_type=media_type,
                    file=file,
                    alt_text=ext
                )
            )

        if media_objects:
            ProductReviewMedia.objects.bulk_create(media_objects)

        return review
    
    def update(self, instance, validated_data):
        media_files = validated_data.pop('media_files', [])

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if media_files:
            # Delete old media
            # instance.media.all().delete()

            media_objects = []
            for file in media_files:
                ext = file.name.lower()
                media_type = (
                    'video' if ext.endswith(('.mp4', '.mov', '.webm'))
                    else 'image'
                )

                media_objects.append(
                    ProductReviewMedia(
                        review=instance,
                        media_type=media_type,
                        file=file,
                        alt_text=ext
                    )
                )

            ProductReviewMedia.objects.bulk_create(media_objects)

        return instance

class ProductFeatureSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductFeature
        fields = ['feature']


class ProductSpecificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductSpecification
        fields = ['specification']

class ProductSerializer(serializers.ModelSerializer):
    images = ProductImageSerializer(many=True, read_only=True)
    reviews = ProductReviewSerializer(many=True, read_only=True)
    features = ProductFeatureSerializer(many=True, read_only=True)
    specifications = ProductSpecificationSerializer(read_only=True)
    average_rating = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'name', 'size', 'details',
            'description','max_price' ,'price', 'discount_precent' ,'available_quantity', 'max_quantity', 'images' ,'average_rating', 'reviews', 'features', 'specifications'
        ]
    
    def get_average_rating(self, obj):
        reviews = obj.reviews.all()
        if not reviews.exists():
            return None
        total_rating = sum(review.rating for review in reviews)
        return total_rating / reviews.count()


class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ['id', 'image', 'alt_text', 'is_feature']