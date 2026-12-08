from typing import Any

from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed

# Reachable while an admin-set password still has to be replaced (everything else answers 403).
PASSWORD_CHANGE_ALLOWED_PATHS = frozenset(
    {"/v1/auth/password/change/", "/v1/auth/me/", "/v1/auth/logout/", "/v1/auth/logout-all/"}
)


class ActiveUserJWTAuthentication(JWTAuthentication):
    """Verifies our JWT, then loads the user from the DB on every request.

    Role and status always come from the DB (never from token claims), so suspending a user or
    changing a role takes effect immediately. simplejwt rejects users whose `is_active` is False.
    Tokens issued before the password last changed are rejected at once (`pwv` claim), so a reset
    locks out a stolen session immediately rather than when its access token expires.
    """

    def _load_user(self, validated_token: Any) -> Any:
        """The user plus profile, brand and KYC in one query (views read them on almost every request)."""
        from rest_framework_simplejwt.settings import api_settings

        from apps.core.exceptions import Forbidden
        from apps.identity.models import UserStatus

        try:
            user_id = validated_token[api_settings.USER_ID_CLAIM]
        except KeyError:
            raise AuthenticationFailed("Token contained no recognizable user identification.") from None
        user = (
            self.user_model.objects.select_related("creator", "brand", "kyc")
            .filter(**{api_settings.USER_ID_FIELD: user_id})
            .first()
        )
        if user is None:
            raise AuthenticationFailed("User not found or inactive.", code="user_not_found")
        if user.status == UserStatus.SUSPENDED:
            raise Forbidden("Account is suspended.", code="ACCOUNT_SUSPENDED")
        if user.status == UserStatus.DEACTIVATED:
            raise Forbidden("Account is deactivated.", code="ACCOUNT_DEACTIVATED")
        if not user.is_active:
            raise AuthenticationFailed("User not found or inactive.", code="user_not_found")
        return user

    def authenticate(self, request: Any) -> Any:
        result = super().authenticate(request)
        if result is not None and getattr(result[0], "must_change_password", False):
            if request.path not in PASSWORD_CHANGE_ALLOWED_PATHS:
                from apps.core.exceptions import Forbidden

                raise Forbidden(
                    "Set a new password before continuing.",
                    code="PASSWORD_CHANGE_REQUIRED",
                )
        return result

    def get_user(self, validated_token: Any) -> Any:
        from apps.identity.services import password_version

        user = self._load_user(validated_token)
        issued_for = validated_token.get("pwv")
        # Only accounts with a password have one to protect; this also keeps sessions issued before
        # this check existed (older fingerprint format) working for code-only accounts.
        if issued_for and user.has_usable_password() and issued_for != password_version(user):
            raise AuthenticationFailed("Your password was changed. Please sign in again.", code="password_changed")
        return user


try:  # register the bearer scheme with drf-spectacular so the OpenAPI schema documents auth
    from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme

    class ActiveUserJWTScheme(SimpleJWTScheme):
        target_class = "apps.identity.authentication.ActiveUserJWTAuthentication"
        name = "bearerAuth"
except ImportError:  # pragma: no cover
    pass
