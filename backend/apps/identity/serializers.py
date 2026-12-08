from typing import Any

from django.contrib.auth.password_validation import get_password_validators, validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from apps.core.serializers import StrictSerializer
from apps.identity.models import OtpChannel, OtpPurpose, Role, User


class OtpRequestInput(StrictSerializer):
    channel = serializers.ChoiceField(choices=OtpChannel.choices)
    destination = serializers.CharField(max_length=254)
    purpose = serializers.ChoiceField(
        choices=OtpPurpose.choices,
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Omit (or pass `signup`) on the sign-up page — returns 409 USER_EXISTS if the account already exists. "
            "`login` for /otp/verify/, `password_reset` for /password/reset/. "
            "A code only works for its purpose."
        ),
    )

    def validate(self, attrs: dict) -> dict:
        if attrs["channel"] == OtpChannel.EMAIL:
            serializers.EmailField().run_validation(attrs["destination"])
        return attrs


class OtpRequestOutput(serializers.Serializer):
    challengeId = serializers.UUIDField()  # noqa: N815
    expiresIn = serializers.IntegerField()  # noqa: N815


class OtpVerifyInput(StrictSerializer):
    challengeId = serializers.UUIDField()  # noqa: N815
    code = serializers.RegexField(r"^\d{6}$")


class MeOutput(serializers.ModelSerializer):
    fullName = serializers.CharField(source="full_name")  # noqa: N815
    needsOnboarding = serializers.SerializerMethodField()  # noqa: N815
    profileId = serializers.SerializerMethodField()  # noqa: N815
    kycStatus = serializers.SerializerMethodField()  # noqa: N815
    hasPassword = serializers.SerializerMethodField()  # noqa: N815
    mustChangePassword = serializers.BooleanField(source="must_change_password", read_only=True)  # noqa: N815
    # The same picture (creator photo or brand logo) under every name the frontend reads.
    avatarUrl = serializers.SerializerMethodField(method_name="get_picture")  # noqa: N815
    avatar_url = serializers.SerializerMethodField(method_name="get_picture")
    avatar = serializers.SerializerMethodField(method_name="get_picture")
    image = serializers.SerializerMethodField(method_name="get_picture")

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "phone",
            "fullName",
            "role",
            "status",
            "needsOnboarding",
            "profileId",
            "kycStatus",
            "hasPassword",
            "mustChangePassword",
            "avatarUrl",
            "avatar_url",
            "avatar",
            "image",
        )

    def get_picture(self, obj: User) -> str | None:
        from apps.core.media import sign_media_url

        creator, brand = getattr(obj, "creator", None), getattr(obj, "brand", None)
        return sign_media_url((creator and creator.avatar_url) or (brand and brand.logo_url) or None)

    def get_hasPassword(self, obj: User) -> bool:  # noqa: N802
        """False for accounts created with a code or Google that never set a password."""
        return obj.has_usable_password()

    def get_kycStatus(self, obj: User) -> str:  # noqa: N802
        """not_started | in_progress | pending | verified | rejected"""
        from apps.kyc.services import status_of

        return status_of(obj)

    def get_needsOnboarding(self, obj: User) -> bool:  # noqa: N802
        return obj.role is None

    def get_profileId(self, obj: User) -> str | None:  # noqa: N802
        profile = getattr(obj, "brand", None) if obj.role == Role.BRAND else getattr(obj, "creator", None)
        return str(profile.id) if profile else None


class MeUpdateInput(StrictSerializer):
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True)
    fullName = serializers.CharField(max_length=120, required=False)  # noqa: N815

    def validate_phone(self, value: str | None) -> str:
        from apps.identity.services import normalize_phone

        return normalize_phone(value or "")

    def validate_fullName(self, value: str) -> str:  # noqa: N802
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Enter your full name.")
        return cleaned

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        user = self.context.get("user")
        if user is not None and not getattr(user, "phone", None) and "phone" not in attrs:
            raise serializers.ValidationError({"phone": ["Mobile number is required."]})
        return attrs


class SelfDeleteInput(StrictSerializer):
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, allow_null=True, default="")

    def validate_reason(self, value: str | None) -> str:
        return (value or "").strip()


class AuthTokensOutput(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()
    user = MeOutput()


# App users' password rules (8+ characters, per the API reference). The stricter AUTH_PASSWORD_VALIDATORS
# setting (12+) stays for Django admin accounts.
_APP_PASSWORD_VALIDATORS = get_password_validators(
    [
        {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
        {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
        {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
        {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
    ]
)


def check_new_password(attrs: dict[str, Any], user: User | None, *, required: bool) -> None:
    """Validate password + confirmPassword. Errors are keyed by field so the form can show them in place."""
    password = attrs.get("password")
    confirm = attrs.get("confirmPassword")
    if not password and not confirm and not required:
        return
    if not password:
        raise serializers.ValidationError({"password": ["Enter a password."]})
    if not confirm:
        raise serializers.ValidationError({"confirmPassword": ["Confirm your password."]})
    try:
        validate_password(password, user=user, password_validators=_APP_PASSWORD_VALIDATORS)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({"password": list(exc.messages)}) from None
    if password != confirm:
        raise serializers.ValidationError({"confirmPassword": ["Passwords don't match."]})


class SignupCompleteInput(StrictSerializer):
    role = serializers.ChoiceField(choices=[Role.BRAND, Role.CREATOR])
    fullName = serializers.CharField(max_length=120)  # noqa: N815
    brandName = serializers.CharField(max_length=120, required=False, allow_blank=True)  # noqa: N815
    displayName = serializers.CharField(max_length=80, required=False, allow_blank=True)  # noqa: N815
    # Accepted for older clients and ignored: a phone joins an account only by signing in with an SMS code for it
    # (attaching an unverified one would let anyone claim someone else's number).
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    phoneNumber = serializers.CharField(max_length=20, required=False, allow_blank=True)  # noqa: N815
    mobile = serializers.CharField(max_length=20, required=False, allow_blank=True)
    mobileNumber = serializers.CharField(max_length=20, required=False, allow_blank=True)  # noqa: N815
    password = serializers.CharField(max_length=128, required=False, write_only=True, trim_whitespace=False)
    confirmPassword = serializers.CharField(  # noqa: N815
        max_length=128, required=False, write_only=True, trim_whitespace=False
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        check_new_password(attrs, self.context.get("user"), required=False)
        return attrs


class RegisterInput(StrictSerializer):
    email = serializers.EmailField(max_length=254)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True, default=None)
    password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)
    confirmPassword = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)  # noqa: N815
    role = serializers.ChoiceField(choices=[Role.BRAND, Role.CREATOR])
    fullName = serializers.CharField(max_length=120)  # noqa: N815
    brandName = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")  # noqa: N815
    displayName = serializers.CharField(max_length=80, required=False, allow_blank=True, default="")  # noqa: N815

    def validate_email(self, value: str) -> str:
        return value.strip().lower()

    def validate_phone(self, value: str | None) -> str | None:
        cleaned = (value or "").strip()
        if not cleaned:
            return None
        from apps.core.exceptions import DomainError
        from apps.identity.services import normalize_phone

        try:
            return normalize_phone(cleaned)
        except DomainError as exc:
            raise serializers.ValidationError(exc.message) from None

    def validate_fullName(self, value: str) -> str:  # noqa: N802
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Enter your full name.")
        return cleaned

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        probe_user = User(
            email=attrs.get("email", ""),
            phone=attrs.get("phone"),
            full_name=attrs.get("fullName", ""),
        )
        check_new_password(attrs, probe_user, required=True)
        return attrs


class LoginInput(StrictSerializer):
    identifier = serializers.CharField(max_length=254, help_text="Email address or mobile number.")
    password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)


class PasswordResetInput(StrictSerializer):
    challengeId = serializers.UUIDField()  # noqa: N815
    code = serializers.RegexField(r"^\d{6}$")
    password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)
    confirmPassword = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)  # noqa: N815

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        from apps.identity.services import user_for_challenge

        check_new_password(attrs, user_for_challenge(attrs["challengeId"]), required=True)
        return attrs


class RefreshInput(StrictSerializer):
    refresh = serializers.CharField()


class GoogleSignInInput(StrictSerializer):
    idToken = serializers.CharField(max_length=4096)  # noqa: N815
    role = serializers.ChoiceField(
        choices=[Role.BRAND, Role.CREATOR],
        required=False,
        allow_null=True,
        help_text="Used only when the account has no role yet (first sign-in).",
    )


class PasswordChangeInput(StrictSerializer):
    currentPassword = serializers.CharField(  # noqa: N815
        max_length=128, required=False, write_only=True, trim_whitespace=False
    )
    password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)
    confirmPassword = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)  # noqa: N815

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        check_new_password(attrs, self.context.get("user"), required=True)
        return attrs


class AdminUserOutput(serializers.ModelSerializer):
    fullName = serializers.CharField(source="full_name")  # noqa: N815
    adminRole = serializers.CharField(source="admin_role")  # noqa: N815

    class Meta:
        model = User
        fields = ("id", "email", "phone", "fullName", "role", "adminRole", "status")


class AdminLoginInput(StrictSerializer):
    email = serializers.EmailField()
    password = serializers.CharField(max_length=128, trim_whitespace=False)


class AdminLoginOutput(serializers.Serializer):
    mfaRequired = serializers.BooleanField()  # noqa: N815
    mfaSetupRequired = serializers.BooleanField()  # noqa: N815  true: call /mfa/setup/ with mfaToken first
    mfaToken = serializers.CharField(allow_null=True)  # noqa: N815
    user = AdminUserOutput()


class AdminMfaVerifyInput(StrictSerializer):
    mfaToken = serializers.CharField(required=False, allow_blank=True)  # noqa: N815
    email = serializers.EmailField(required=False, allow_blank=True)
    password = serializers.CharField(max_length=128, required=False, allow_blank=True, trim_whitespace=False)
    code = serializers.RegexField(r"^\d{6}$")

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs.get("mfaToken") and not (attrs.get("email") and attrs.get("password")):
            raise serializers.ValidationError("Either mfaToken or (email and password) is required.")
        return attrs


class AdminAuthTokensOutput(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()
    user = AdminUserOutput()


class AdminLogoutInput(StrictSerializer):
    refresh = serializers.CharField(required=False, allow_blank=True)


class PasswordSetFromInviteInput(StrictSerializer):
    """POST /v1/auth/password/set/: the token from an admin's set-password invite."""

    token = serializers.CharField(max_length=1024)
    password = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)
    confirmPassword = serializers.CharField(max_length=128, write_only=True, trim_whitespace=False)  # noqa: N815

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        from apps.identity.admin_accounts import user_for_invite_token

        check_new_password(attrs, user_for_invite_token(attrs["token"]), required=True)
        return attrs
