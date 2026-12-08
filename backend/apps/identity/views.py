from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView

from apps.core.exceptions import DomainError
from apps.identity import services
from apps.identity.admin_auth_views import AdminLoginView, AdminLogoutView, AdminMfaVerifyView
from apps.identity.models import User, UserStatus

__all__ = ["AdminLoginView", "AdminLogoutView", "AdminMfaVerifyView"]
from apps.identity.serializers import (
    AuthTokensOutput,
    GoogleSignInInput,
    LoginInput,
    MeOutput,
    MeUpdateInput,
    OtpRequestInput,
    OtpRequestOutput,
    OtpVerifyInput,
    PasswordChangeInput,
    PasswordResetInput,
    PasswordSetFromInviteInput,
    RefreshInput,
    RegisterInput,
    SelfDeleteInput,
    SignupCompleteInput,
)


def _client_ip(request: Request) -> str | None:
    # DRF's throttle uses NUM_PROXIES to compute the real IP; reuse its logic.
    from rest_framework.throttling import BaseThrottle

    return BaseThrottle().get_ident(request) or None


class OtpRequestView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "otp_request"

    @extend_schema(request=OtpRequestInput, responses={202: OtpRequestOutput})
    def post(self, request: Request) -> Response:
        data = OtpRequestInput(data=request.data)
        data.is_valid(raise_exception=True)
        challenge = services.request_otp(**data.validated_data, ip=_client_ip(request))
        # Same response whether or not an account exists (no user enumeration).
        return Response(
            {"challengeId": challenge.id, "expiresIn": settings.OTP_TTL_SECONDS}, status=status.HTTP_202_ACCEPTED
        )


class OtpVerifyView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "otp_verify"

    @extend_schema(request=OtpVerifyInput, responses=AuthTokensOutput)
    def post(self, request: Request) -> Response:
        data = OtpVerifyInput(data=request.data)
        data.is_valid(raise_exception=True)
        result = services.verify_otp(challenge_id=data.validated_data["challengeId"], code=data.validated_data["code"])
        return Response(
            AuthTokensOutput({"access": result.access, "refresh": result.refresh, "user": result.user}).data
        )


class GoogleSignInView(APIView):
    """POST {idToken, role?} -> {access, refresh, user}, same shape as OTP verify."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "otp_verify"

    @extend_schema(request=GoogleSignInInput, responses=AuthTokensOutput)
    def post(self, request: Request) -> Response:
        data = GoogleSignInInput(data=request.data)
        data.is_valid(raise_exception=True)
        result = services.google_sign_in(id_token=data.validated_data["idToken"], role=data.validated_data.get("role"))
        return Response(
            AuthTokensOutput({"access": result.access, "refresh": result.refresh, "user": result.user}).data
        )


class RegisterView(APIView):
    """POST {email, phone?, password, confirmPassword, role, fullName, brandName | displayName}
    -> {access, refresh, user}."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "login"

    @extend_schema(request=RegisterInput, responses={201: AuthTokensOutput})
    def post(self, request: Request) -> Response:
        data = RegisterInput(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        result = services.register_with_password(
            email=v["email"],
            phone=v.get("phone"),
            password=v["password"],
            role=v["role"],
            full_name=v["fullName"],
            brand_name=v.get("brandName", ""),
            display_name=v.get("displayName", ""),
        )
        return Response(
            AuthTokensOutput({"access": result.access, "refresh": result.refresh, "user": result.user}).data,
            status=status.HTTP_201_CREATED,
        )


class LoginView(APIView):
    """POST {identifier, password} -> {access, refresh, user}. `identifier` is an email or mobile number."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "login"

    @extend_schema(request=LoginInput, responses=AuthTokensOutput)
    def post(self, request: Request) -> Response:
        data = LoginInput(data=request.data)
        data.is_valid(raise_exception=True)
        result = services.login_with_password(**data.validated_data, ip=_client_ip(request))
        return Response(
            AuthTokensOutput({"access": result.access, "refresh": result.refresh, "user": result.user}).data
        )


class PasswordChangeView(APIView):
    """POST {currentPassword?, password, confirmPassword} -> {access, refresh, user}.

    `currentPassword` may be left out within 10 minutes of signing in with a code or Google; otherwise
    403 REAUTH_REQUIRED. Signs out every other session; store the returned tokens.
    """

    permission_classes = [IsAuthenticated]
    throttle_scope = "login"

    @extend_schema(request=PasswordChangeInput, responses=AuthTokensOutput)
    def post(self, request: Request) -> Response:
        data = PasswordChangeInput(data=request.data, context={"user": request.user})
        data.is_valid(raise_exception=True)
        v = data.validated_data
        token = request.auth
        result = services.change_password(
            user=request.user,
            password=v["password"],
            current_password=v.get("currentPassword") or None,
            auth_method=token.get("amr") if token is not None else None,
            auth_time=token.get("auth_time") if token is not None else None,
        )
        return Response(
            AuthTokensOutput({"access": result.access, "refresh": result.refresh, "user": result.user}).data
        )


class PasswordResetView(APIView):
    """POST {challengeId, code, password, confirmPassword} -> {access, refresh, user}.

    Forgot password: get a code from /otp/request/ first. Signs out every other session.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "otp_verify"

    @extend_schema(request=PasswordResetInput, responses=AuthTokensOutput)
    def post(self, request: Request) -> Response:
        data = PasswordResetInput(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        result = services.reset_password(
            challenge_id=v["challengeId"], code=v["code"], password=v["password"], ip=_client_ip(request)
        )
        return Response(
            AuthTokensOutput({"access": result.access, "refresh": result.refresh, "user": result.user}).data
        )


class _ActiveUserTokenRefreshSerializer(TokenRefreshSerializer):
    """Reject deleted, deactivated, or suspended accounts cleanly instead of leaking User.DoesNotExist."""

    def validate(self, attrs: dict) -> dict:
        try:
            refresh = self.token_class(attrs["refresh"])
            user = User.objects.filter(pk=refresh.get("sub")).only("id", "status").first()
            if user is None or user.status in (UserStatus.DEACTIVATED, UserStatus.SUSPENDED):
                raise InvalidToken("This account is no longer active.")
            return super().validate(attrs)
        except User.DoesNotExist:
            raise InvalidToken("This account is no longer active.") from None


class TokenRefreshEnvelopeView(TokenRefreshView):
    """POST {refresh} -> {access, refresh}. Refresh tokens rotate; the old one is blacklisted."""

    serializer_class = _ActiveUserTokenRefreshSerializer
    authentication_classes: list = []
    throttle_scope = "otp_verify"


class LogoutView(APIView):
    @extend_schema(request=RefreshInput, responses={204: None})
    def post(self, request: Request) -> Response:
        data = RefreshInput(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            token = RefreshToken(data.validated_data["refresh"])
        except TokenError:
            raise DomainError("Invalid refresh token.", code="AUTH_INVALID") from None
        if str(token.get("sub")) != str(request.user.pk):
            raise DomainError("Invalid refresh token.", code="AUTH_INVALID")
        token.blacklist()
        return Response(status=status.HTTP_204_NO_CONTENT)


class LogoutAllView(APIView):
    @extend_schema(request=None, responses={204: None})
    def post(self, request: Request) -> Response:
        services.revoke_all_sessions(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=MeOutput)
    def get(self, request: Request) -> Response:
        return Response(MeOutput(request.user).data)

    @extend_schema(request=MeUpdateInput, responses=MeOutput)
    def patch(self, request: Request) -> Response:
        data = MeUpdateInput(data=request.data, context={"user": request.user})
        data.is_valid(raise_exception=True)
        v = data.validated_data
        user = services.update_me(user=request.user, full_name=v.get("fullName"), phone=v.get("phone"))
        return Response(MeOutput(user).data)

    @extend_schema(request=SelfDeleteInput, responses={204: None})
    def delete(self, request: Request) -> Response:
        data = SelfDeleteInput(data=request.data or {})
        data.is_valid(raise_exception=True)
        services.delete_self_account(user=request.user, reason=data.validated_data.get("reason", ""))
        return Response(status=status.HTTP_204_NO_CONTENT)


class SignupCompleteView(APIView):
    @extend_schema(request=SignupCompleteInput, responses=MeOutput)
    def post(self, request: Request) -> Response:
        data = SignupCompleteInput(data=request.data, context={"user": request.user})
        data.is_valid(raise_exception=True)
        v = data.validated_data
        user = services.complete_signup(
            user=request.user,
            role=v["role"],
            full_name=v["fullName"],
            brand_name=v.get("brandName", ""),
            display_name=v.get("displayName", ""),
            password=v.get("password") or None,
        )
        return Response(MeOutput(user).data, status=status.HTTP_201_CREATED)


class PasswordSetFromInviteView(APIView):
    """POST {token, password, confirmPassword} -> {access, refresh, user}.

    Completes an account an admin created with an invite. The link works once and expires.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "otp_verify"

    @extend_schema(request=PasswordSetFromInviteInput, responses=AuthTokensOutput)
    def post(self, request: Request) -> Response:
        from apps.identity.admin_accounts import set_password_from_invite

        data = PasswordSetFromInviteInput(data=request.data)
        data.is_valid(raise_exception=True)
        user = set_password_from_invite(token=data.validated_data["token"], password=data.validated_data["password"])
        result = services.issue_tokens(user, method="password")
        return Response(
            AuthTokensOutput({"access": result.access, "refresh": result.refresh, "user": result.user}).data
        )
