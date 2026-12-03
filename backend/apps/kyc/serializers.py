import re
from typing import Any

from rest_framework import serializers

from apps.core.serializers import StrictSerializer
from apps.kyc.models import IdType

_PAN = re.compile(r"^[A-Z]{5}\d{4}[A-Z]$")
_IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_UPI = re.compile(r"^[\w.\-_]{2,256}@[a-zA-Z]{2,64}$")


class PanInput(StrictSerializer):
    pan = serializers.CharField(max_length=10, help_text="10 characters, e.g. ABCDE1234F")
    nameOnPan = serializers.CharField(max_length=120)  # noqa: N815

    def validate_pan(self, value: str) -> str:
        value = value.strip().upper()
        if not _PAN.match(value):
            raise serializers.ValidationError("Enter a valid PAN (e.g. ABCDE1234F).")
        return value


class BrandPanInput(StrictSerializer):
    pan = serializers.CharField(max_length=10, help_text="Company PAN, e.g. AABCP1234D")

    validate_pan = PanInput.validate_pan


def _validate_ifsc_optional(value: str) -> str:
    value = value.strip().upper()
    if value and not _IFSC.match(value):
        raise serializers.ValidationError("Enter a valid IFSC (e.g. HDFC0001234).")
    return value


def _validate_upi_optional(value: str) -> str:
    value = value.strip()
    if value and not _UPI.match(value):
        raise serializers.ValidationError("Enter a valid UPI ID (e.g. name@okicici).")
    return value


def _validate_bank_or_upi(attrs: dict[str, Any], *, holder_field: str) -> dict[str, Any]:
    holder = (attrs.get(holder_field) or "").strip()
    account = (attrs.get("accountNumber") or "").strip()
    ifsc = (attrs.get("ifsc") or "").strip()
    upi = (attrs.get("upiId") or "").strip()
    method = attrs.get("payoutMethod")

    attrs[holder_field] = holder
    attrs["accountNumber"] = account
    attrs["ifsc"] = ifsc
    attrs["upiId"] = upi

    if method == "upi":
        if not upi:
            raise serializers.ValidationError({"upiId": ["Enter a valid UPI ID (e.g. name@okicici)."]})
    elif method == "bank_transfer" or not upi:
        errors: dict[str, list[str]] = {}
        if not holder:
            errors[holder_field] = ["This field is required."]
        if not account:
            errors["accountNumber"] = ["This field is required."]
        if not ifsc:
            errors["ifsc"] = ["This field is required."]
        if errors:
            raise serializers.ValidationError(errors)
    elif (account or ifsc) and not (account and ifsc):
        errors = {}
        if not account:
            errors["accountNumber"] = ["This field is required."]
        if not ifsc:
            errors["ifsc"] = ["This field is required."]
        raise serializers.ValidationError(errors)

    if not method:
        attrs["payoutMethod"] = "bank_transfer" if (account and ifsc) else "upi"
    return attrs


class BrandBankInput(StrictSerializer):
    payoutMethod = serializers.ChoiceField(choices=["upi", "bank_transfer"], required=False)  # noqa: N815
    accountNumber = serializers.RegexField(  # noqa: N815
        r"^\d{9,18}$", help_text="9-18 digits", required=False, allow_blank=True, default=""
    )
    ifsc = serializers.CharField(max_length=11, required=False, allow_blank=True, default="")
    accountName = serializers.CharField(  # noqa: N815
        max_length=120, help_text="Name on the bank account", required=False, allow_blank=True, default=""
    )
    upiId = serializers.CharField(max_length=320, required=False, allow_blank=True, default="")  # noqa: N815

    def validate_ifsc(self, value: str) -> str:
        return _validate_ifsc_optional(value)

    def validate_accountName(self, value: str) -> str:  # noqa: N802
        return value.strip()

    def validate_upiId(self, value: str) -> str:  # noqa: N802
        return _validate_upi_optional(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        return _validate_bank_or_upi(attrs, holder_field="accountName")


class BrandKycOutput(serializers.Serializer):
    status = serializers.ChoiceField(choices=["pending", "submitted", "verified", "rejected"])
    panVerified = serializers.BooleanField()  # noqa: N815
    bankVerified = serializers.BooleanField()  # noqa: N815
    rejectionReason = serializers.CharField(allow_blank=True)  # noqa: N815


class IdDocumentInput(StrictSerializer):
    idType = serializers.ChoiceField(choices=IdType.choices)  # noqa: N815
    uploadId = serializers.UUIDField(help_text="A READY upload of kind kyc_document")  # noqa: N815


class BankInput(StrictSerializer):
    payoutMethod = serializers.ChoiceField(choices=["upi", "bank_transfer"], required=False)  # noqa: N815
    accountHolderName = serializers.CharField(  # noqa: N815
        max_length=120, required=False, allow_blank=True, default=""
    )
    accountNumber = serializers.RegexField(  # noqa: N815
        r"^\d{9,18}$", help_text="9-18 digits", required=False, allow_blank=True, default=""
    )
    ifsc = serializers.CharField(max_length=11, required=False, allow_blank=True, default="")
    upiId = serializers.CharField(max_length=320, required=False, allow_blank=True, default="")  # noqa: N815

    def validate_ifsc(self, value: str) -> str:
        return _validate_ifsc_optional(value)

    def validate_upiId(self, value: str) -> str:  # noqa: N802
        return _validate_upi_optional(value)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        return _validate_bank_or_upi(attrs, holder_field="accountHolderName")


class _PanStep(serializers.Serializer):
    done = serializers.BooleanField()
    nameOnPan = serializers.CharField(allow_null=True)  # noqa: N815
    panLast4 = serializers.CharField(allow_null=True)  # noqa: N815


class _IdStep(serializers.Serializer):
    done = serializers.BooleanField()
    idType = serializers.CharField(allow_null=True)  # noqa: N815


class _BankStep(serializers.Serializer):
    done = serializers.BooleanField()
    payoutMethod = serializers.CharField(allow_null=True)  # noqa: N815
    accountHolderName = serializers.CharField(allow_null=True)  # noqa: N815
    accountLast4 = serializers.CharField(allow_null=True)  # noqa: N815
    ifsc = serializers.CharField(allow_null=True)
    upiId = serializers.CharField(allow_null=True)  # noqa: N815


class _Steps(serializers.Serializer):
    pan = _PanStep()
    id = _IdStep()
    bank = _BankStep()


class KycReviewOutput(serializers.Serializer):
    reason = serializers.CharField(allow_null=True)
    requestedItems = serializers.ListField(child=serializers.CharField(), default=list)  # noqa: N815
    message = serializers.CharField(allow_null=True)
    decidedAt = serializers.DateTimeField(allow_null=True)  # noqa: N815


class KycOutput(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=["not_started", "in_progress", "pending", "action_needed", "verified", "rejected"]
    )
    rejectionReason = serializers.CharField(allow_null=True)  # noqa: N815
    submittedAt = serializers.DateTimeField(allow_null=True)  # noqa: N815
    reviewEtaAt = serializers.DateTimeField(required=False, allow_null=True)  # noqa: N815
    steps = _Steps()
    review = KycReviewOutput(required=False, allow_null=True)
