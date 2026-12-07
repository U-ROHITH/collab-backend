from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel

GSTIN_REGEX = r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"


class Brand(BaseModel):
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="brand")
    name = models.CharField(max_length=120)
    about = models.TextField(max_length=2000, blank=True, default="")
    location = models.CharField(max_length=120, blank=True, default="")
    website = models.URLField(max_length=300, blank=True)
    industry = models.CharField(max_length=80, blank=True)
    logo_url = models.URLField(max_length=500, blank=True)
    legal_name = models.CharField(max_length=200, blank=True)
    gstin = models.CharField(max_length=15, blank=True)
    state_code = models.CharField(max_length=2, blank=True)  # for CGST/SGST vs IGST
    billing_address = models.JSONField(default=dict, blank=True)
    contact_name = models.CharField(max_length=120, blank=True, default="")
    contact_role = models.CharField(max_length=80, blank=True, default="")
    phone = models.CharField(max_length=16, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    instagram = models.CharField(max_length=300, blank=True, default="")
    linkedin = models.CharField(max_length=300, blank=True, default="")
    social_links = models.JSONField(default=dict, blank=True)

    company_pan = models.CharField(max_length=10, blank=True)
    cin = models.CharField(max_length=21, blank=True)
    gstin_status = models.CharField(max_length=20, default="unverified", blank=True)
    reg_verified = models.BooleanField(default=False)
    signatory_name = models.CharField(max_length=120, blank=True)
    signatory_designation = models.CharField(max_length=80, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(gstin="") | Q(gstin__regex=GSTIN_REGEX), name="brand_gstin_format"),
        ]

    def __str__(self) -> str:
        return self.name


class BrandList(BaseModel):
    """A brand's saved/shortlist of creators."""

    brand = models.ForeignKey(Brand, on_delete=models.CASCADE, related_name="lists")
    name = models.CharField(max_length=80)

    class Meta:
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=["brand", "name"], name="uniq_list_name_per_brand")]


class BrandListItem(BaseModel):
    list = models.ForeignKey(BrandList, on_delete=models.CASCADE, related_name="items")
    creator = models.ForeignKey("creators.Creator", on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["list", "creator"], name="uniq_creator_per_list")]


class CartItem(BaseModel):
    brand = models.ForeignKey(Brand, on_delete=models.CASCADE, related_name="cart_items")
    package = models.ForeignKey("creators.CreatorPackage", on_delete=models.CASCADE, related_name="+")
    brief = models.TextField(max_length=2000, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["brand", "package"], name="uniq_package_in_cart")]


class BrandHiddenCreator(BaseModel):
    """Creators hidden by a brand from discovery/shortlisting."""

    brand = models.ForeignKey(Brand, on_delete=models.CASCADE, related_name="hidden_creators")
    creator = models.ForeignKey("creators.Creator", on_delete=models.CASCADE, related_name="+")

    class Meta:
        ordering = ("-created_at", "-id")
        constraints = [
            models.UniqueConstraint(fields=["brand", "creator"], name="uniq_hidden_creator_per_brand")
        ]
