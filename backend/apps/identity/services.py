import hashlib
import hmac
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core import signing
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from apps.core.exceptions import Conflict, DomainError, Forbidden, NotFound, TooManyRequests
from apps.identity import google, providers
from apps.identity.models import AdminRole, AuditLog, OtpChallenge, OtpChannel, OtpPurpose, Role, User, UserStatus

logger = logging.getLogger(__name__)
_INDIAN_MOBILE = re.compile(r"^(?:\+?91)?([6-9]\d{9})$")


class OtpInvalid(DomainError):
    status_code = 400
    code = "OTP_INVALID"
    message = "The code is invalid or has expired."


class OtpDeliveryFailed(DomainError):
    status_code = 503
    code = "OTP_DELIVERY_FAILED"
    message = "We couldn't send the code right now. Please try again."


class AuthInvalid(DomainError):
    status_code = 401
    code = "AUTH_INVALID"
    # One message for every failure (wrong password, unknown account, no password yet) so it can't be used
    # to learn which numbers have accounts; the second sentence covers code-only accounts.
    message = "Incorrect email/phone or password. If you signed up with a code, sign in with a code and set a password."


def normalize_phone(raw: str) -> str:
    """Normalize an Indian 10-digit mobile number to E.164 (+91XXXXXXXXXX), raising INVALID_PHONE otherwise."""
    digits = re.sub(r"[\s\-()]", "", (raw or "").strip())
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    m = _INDIAN_MOBILE.match(digits)
    if not m:
        raise DomainError("Enter a valid 10-digit Indian mobile number.", code="INVALID_PHONE")
    return f"+91{m.group(1)}"


def normalize_destination(channel: str, raw: str) -> str:
    raw = raw.strip()
    if channel == OtpChannel.SMS:
        return normalize_phone(raw)
    return raw.lower()


def _hash_code(challenge_id: UUID, code: str) -> str:
    key = settings.SECRET_KEY.encode()
    return hmac.new(key, f"{challenge_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _test_code_for(dest: str) -> str | None:
    """Fixed code for configured test logins (QA / app-store review), else None."""
    code = settings.OTP_TEST_CODE
    if not (code and re.fullmatch(r"\d{6}", code)):
        return None
    whitelist = {d.strip().lower() for d in settings.OTP_TEST_ACCOUNTS}
    expanded = set(whitelist)
    for item in whitelist:
        if item.startswith("+91"):
            expanded.add(item[3:])
        elif len(item) == 10 and item.isdigit():
            expanded.add(f"+91{item}")
    dest_clean = dest.strip().lower()
    if dest_clean in expanded:
        return code
    return None


def request_otp(*, channel: str, destination: str, ip: str | None, purpose: str | None = None) -> OtpChallenge:
    dest = normalize_destination(channel, destination)
    now = timezone.now()

    # Signup mode: when purpose is omitted (None) or explicitly "signup", check for existing account.
    # The frontend omits purpose on the sign-up page and relies on 409 USER_EXISTS to avoid showing
    # the OTP input field for already-registered emails/phones.
    is_signup = purpose in (None, OtpPurpose.SIGNUP)
    if is_signup:
        _, existing = _find_user_for_login(dest)
        if existing is not None:
            raise Conflict("An account with this email already exists.", code="USER_EXISTS")

    # For the OTP challenge record, resolve the actual purpose (default to login for signup flow).
    otp_purpose = OtpPurpose.LOGIN if is_signup else purpose

    test_code = _test_code_for(dest)
    rate_limit_enabled = getattr(settings, "OTP_RATE_LIMIT_ENABLED", False)
    max_per_hour = getattr(settings, "OTP_MAX_PER_DESTINATION_PER_HOUR", 1000)
    recent = OtpChallenge.objects.filter(destination=dest, created_at__gte=now - timedelta(hours=1)).count()
    if rate_limit_enabled and test_code is None and recent >= max_per_hour:
        raise TooManyRequests("Too many codes requested. Try again in an hour.")

    code = test_code or f"{secrets.randbelow(1_000_000):06d}"
    with transaction.atomic():
        # Only the newest code is valid.
        OtpChallenge.objects.filter(destination=dest, consumed_at__isnull=True).update(consumed_at=now)
        challenge = OtpChallenge(
            channel=channel,
            destination=dest,
            expires_at=now + timedelta(seconds=settings.OTP_TTL_SECONDS),
            requester_ip=ip,
            purpose=otp_purpose,
        )
        challenge.code_hash = _hash_code(challenge.id, code)
        challenge.save()

    if test_code is not None:
        logger.warning("Test login code issued for a configured test account (challenge %s)", challenge.id)
        return challenge
    try:
        if channel == OtpChannel.SMS:
            providers.send_sms_otp(dest, code)
        else:
            providers.send_email_otp(dest, code)
    except providers.DeliveryError:
        raise OtpDeliveryFailed() from None
    return challenge


@dataclass(frozen=True)
class AuthResult:
    user: User
    access: str
    refresh: str


def verify_otp(*, challenge_id: UUID, code: str) -> AuthResult:
    challenge = _consume_challenge(challenge_id=challenge_id, code=code, purpose=OtpPurpose.LOGIN)
    user = _get_or_create_user(challenge.channel, challenge.destination)
    if not user.is_active:
        raise OtpInvalid()
    return issue_tokens(user, method="otp")


def _consume_challenge(*, challenge_id: UUID, code: str, purpose: str) -> OtpChallenge:
    """Check a code and mark it used. Raises OtpInvalid, also when the code was issued for another purpose
    (so a sign-in code someone was tricked into sharing can't reset the password)."""
    # Attempt counting must commit even when the code is wrong, so the check happens
    # in its own transaction and the error is raised after commit.
    with transaction.atomic():
        challenge = OtpChallenge.objects.select_for_update().filter(pk=challenge_id).first()
        if challenge is None or challenge.consumed_at or challenge.expires_at <= timezone.now():
            ok = False
        elif challenge.attempts >= settings.OTP_MAX_ATTEMPTS or challenge.purpose != purpose:
            ok = False
        else:
            challenge.attempts += 1
            ok = hmac.compare_digest(challenge.code_hash, _hash_code(challenge.id, code))
            if ok:
                challenge.consumed_at = timezone.now()
            challenge.save(update_fields=["attempts", "consumed_at", "updated_at"])
    if not ok:
        raise OtpInvalid()
    return challenge


class GoogleSignInFailed(DomainError):
    status_code = 401
    code = "GOOGLE_TOKEN_INVALID"
    message = "Google sign-in failed. Please try again."


def google_sign_in(*, id_token: str, role: str | None = None) -> AuthResult:
    """Sign in (or sign up) with a Google ID token.

    The account is matched on the Google-verified email. If it's a new user,
    their role remains None and needsOnboarding is True until they complete
    the onboarding flow via POST /v1/auth/signup/complete/.
    """
    try:
        claims = google.verify_id_token(id_token)
    except google.GoogleTokenError:
        raise GoogleSignInFailed() from None
    email = str(claims.get("email") or "").strip().lower()
    if not email or claims.get("email_verified") is not True:
        raise GoogleSignInFailed("Your Google account's email isn't verified.", code="GOOGLE_EMAIL_UNVERIFIED")

    user = _get_or_create_user(OtpChannel.EMAIL, email)
    if not user.is_active:
        raise GoogleSignInFailed()

    # Pre-fill full_name from Google claims if not already set, but DO NOT complete signup.
    # The role is only assigned when the user completes POST /v1/auth/signup/complete/.
    name = str(claims.get("name") or "").strip()[:120]
    if name and not user.full_name:
        user.full_name = name
        user.save(update_fields=["full_name", "updated_at"])

    return issue_tokens(user, method="google")


def _account_lookup(channel: str, destination: str) -> dict[str, str]:
    return {"phone": destination} if channel == OtpChannel.SMS else {"email": destination}


def _get_or_create_user(channel: str, destination: str) -> User:
    lookup = _account_lookup(channel, destination)
    user = User.objects.filter(**lookup).first()
    if user:
        return user
    try:
        with transaction.atomic():
            return User.objects.create_user(**lookup)
    except IntegrityError:
        # A concurrent first sign-in created the same user. Anything else (e.g. a NOT NULL column the model
        # doesn't know about) must surface as itself, not as a misleading "user does not exist".
        user = User.objects.filter(**lookup).first()
        if user is None:
            raise
        return user


# How a session was opened. Carried in every token (refresh keeps the original values), so endpoints can ask
# "did this person prove control of their email/phone just now?" without another round trip.
AUTH_METHODS = ("otp", "google", "password")


def password_version(user: User) -> str:
    """Short fingerprint of the stored hash; changes whenever the password does. Empty while the account has
    no password, so setting a first password (e.g. at signup) doesn't sign out the session doing it."""
    if not user.has_usable_password():
        return ""
    return hashlib.sha256(user.password.encode()).hexdigest()[:12]


def revoke_all_sessions(user: User) -> None:
    """Blacklist every live refresh token of this user in one insert (expired ones are useless already)."""
    live = OutstandingToken.objects.filter(user=user, expires_at__gt=timezone.now())
    BlacklistedToken.objects.bulk_create([BlacklistedToken(token=t) for t in live], ignore_conflicts=True)


def issue_tokens(user: User, *, method: str | None = None) -> AuthResult:
    refresh = RefreshToken.for_user(user)
    if method:
        refresh["amr"] = method
        refresh["auth_time"] = int(timezone.now().timestamp())
        refresh["pwv"] = password_version(user)
    return AuthResult(user=user, access=str(refresh.access_token), refresh=str(refresh))


# --- Password sign-in ------------------------------------------------------------------------------
# Wrong-password limits, on top of the per-IP request throttle:
# - per account + IP: 10 per 15 min. Someone guessing from one place only locks themselves out.
# - per account: 50 per 15 min across all IPs, so a distributed attack on one account still stops.
# Unknown identifiers are counted the same way, so a 429 doesn't reveal whether an account exists.
LOGIN_MAX_FAILURES = 10
LOGIN_MAX_FAILURES_PER_ACCOUNT = 50
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60


def _login_fail_key(normalized_identifier: str, ip: str | None = None) -> str:
    scope = f"{normalized_identifier}|{ip}" if ip else normalized_identifier
    return f"pwlogin:fail:{hashlib.sha256(scope.encode()).hexdigest()}"


def _bump(key: str) -> int:
    if cache.add(key, 1, LOGIN_FAILURE_WINDOW_SECONDS):
        return 1
    try:
        return cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.set(key, 1, LOGIN_FAILURE_WINDOW_SECONDS)
        return 1


def _find_user_for_login(identifier: str) -> tuple[str, User | None]:
    """Return (normalized identifier, user). Emails match case-insensitively; phones in any common format."""
    ident = identifier.strip()
    if "@" in ident:
        key = ident.lower()
        return key, User.objects.filter(email__iexact=key).first()
    digits = re.sub(r"[\s\-()]", "", ident)
    if len(digits) == 11 and digits.startswith("0"):  # trunk prefix: 098765 43210
        digits = digits[1:]
    m = _INDIAN_MOBILE.match(digits)
    if not m:
        return digits, None
    phone = f"+91{m.group(1)}"
    return phone, User.objects.filter(phone=phone).first()


def login_with_password(*, identifier: str, password: str, ip: str | None = None) -> AuthResult:
    key, user = _find_user_for_login(identifier)
    here_key, account_key = _login_fail_key(key, ip), _login_fail_key(key)
    # Count the attempt before checking, so parallel guesses can't all slip in under the limit.
    if _bump(here_key) > LOGIN_MAX_FAILURES or _bump(account_key) > LOGIN_MAX_FAILURES_PER_ACCOUNT:
        raise TooManyRequests("Too many sign-in attempts. Try again in 15 minutes, or sign in with a code.")

    if user is None or not user.has_usable_password():
        make_password(password)  # same hashing cost as a real check, so timing doesn't reveal the account
        raise AuthInvalid()
    if not (user.check_password(password) and user.status == UserStatus.ACTIVE):
        raise AuthInvalid()

    cache.delete_many([here_key, account_key])
    AuditLog.objects.create(
        actor=user, action="user.login_password", entity_type="user", entity_id=str(user.pk), metadata={}
    )
    return issue_tokens(user, method="password")


PASSWORD_CHANGE_FRESH_SECONDS = 10 * 60


class ReauthRequired(DomainError):
    status_code = 403
    code = "REAUTH_REQUIRED"
    message = "Enter your current password. Forgot it? Reset it with a code."


def reset_password(*, challenge_id: UUID, code: str, password: str, ip: str | None = None) -> AuthResult:
    """Forgot password: a fresh `password_reset` code proves control of the email/phone; set a new password."""
    challenge = _consume_challenge(challenge_id=challenge_id, code=code, purpose=OtpPurpose.PASSWORD_RESET)
    user = _get_or_create_user(challenge.channel, challenge.destination)
    if not user.is_active:
        raise OtpInvalid()
    _set_password_everywhere(user, password, action="user.password_reset")
    cache.delete_many([_login_fail_key(challenge.destination), _login_fail_key(challenge.destination, ip)])
    return issue_tokens(user, method="otp")


def user_for_challenge(challenge_id: UUID) -> User | None:
    """The account a code was sent to (unsaved stand-in if none yet), for checking a new password against it.
    Read-only: doesn't consume the code."""
    challenge = OtpChallenge.objects.filter(pk=challenge_id).only("channel", "destination").first()
    if challenge is None:
        return None
    lookup = _account_lookup(challenge.channel, challenge.destination)
    return User.objects.filter(**lookup).first() or User(**lookup)


def change_password(
    *,
    user: User,
    password: str,
    current_password: str | None,
    auth_method: str | None,
    auth_time: int | None,
) -> AuthResult:
    """Set a new password while signed in.

    With an existing password: the current one is required (forgot it? use a `password_reset` code with
    /password/reset/). Without one (code or Google accounts): allowed within a few minutes of signing in with
    a code or Google, so a stolen token or a phished sign-in code can't replace a password the owner set.
    """
    if current_password:
        attempts_key = f"pwchange:fail:{user.pk}"
        if _bump(attempts_key) > LOGIN_MAX_FAILURES:
            raise TooManyRequests("Too many attempts. Try again in 15 minutes, or sign in with a code.")
        if not user.check_password(current_password):
            raise ValidationError({"currentPassword": ["That's not your current password."]})
        cache.delete(attempts_key)
    else:
        fresh = auth_time is not None and timezone.now().timestamp() - auth_time <= PASSWORD_CHANGE_FRESH_SECONDS
        if not (not user.has_usable_password() and auth_method in ("otp", "google") and fresh):
            raise ReauthRequired()
    _set_password_everywhere(user, password, action="user.password_changed")
    return issue_tokens(user, method="password")


def _set_password_everywhere(user: User, password: str, *, action: str) -> None:
    """Set the password and revoke every refresh token. Access tokens already issued lapse within 15 minutes."""
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        locked.set_password(password)
        locked.must_change_password = False
        locked.save(update_fields=["password", "must_change_password", "updated_at"])
        revoke_all_sessions(locked)
        AuditLog.objects.create(actor=locked, action=action, entity_type="user", entity_id=str(locked.pk), metadata={})
    user.password = locked.password


def update_user_phone(*, user: User, raw_phone: str | None) -> User:
    """Validate, normalize, and update a user's mobile number, enforcing global uniqueness (cannot be cleared)."""
    norm_phone = normalize_phone(raw_phone or "")

    try:
        with transaction.atomic():
            locked = User.objects.select_for_update().get(pk=user.pk)
            if locked.phone == norm_phone:
                user.phone = norm_phone
                return user
            if User.objects.filter(phone=norm_phone).exclude(pk=locked.pk).exists():
                raise Conflict("An account with this mobile number already exists.", code="USER_EXISTS")
            locked.phone = norm_phone
            locked.save(update_fields=["phone", "updated_at"])
            from apps.brands.models import Brand
            from apps.creators.models import Creator

            Creator.objects.filter(user=locked).update(phone=norm_phone)
            Brand.objects.filter(owner=locked).update(phone=norm_phone)
            AuditLog.objects.create(
                actor=locked,
                action="user.phone_updated",
                entity_type="user",
                entity_id=str(locked.pk),
                metadata={"hasPhone": True},
            )
    except IntegrityError:
        raise Conflict("An account with this mobile number already exists.", code="USER_EXISTS") from None

    user.phone = norm_phone
    return user


def update_me(*, user: User, full_name: str | None = None, phone: str | None = None) -> User:
    """Update caller's own basic identity fields (`phone`, `fullName`) atomically."""
    with transaction.atomic():
        if phone is not None:
            update_user_phone(user=user, raw_phone=phone)
        if full_name is not None:
            locked = User.objects.select_for_update().get(pk=user.pk)
            locked.full_name = full_name
            locked.save(update_fields=["full_name", "updated_at"])
            user.full_name = full_name
    return user


def register_with_password(
    *,
    email: str,
    phone: str | None = None,
    password: str,
    role: str,
    full_name: str,
    brand_name: str = "",
    display_name: str = "",
) -> AuthResult:
    """Create a user and matching Brand/Creator profile atomically without Email OTP verification."""
    from apps.brands.services import create_brand_for_user
    from apps.creators.services import create_creator_for_user

    if role not in (Role.BRAND, Role.CREATOR):
        raise DomainError("Invalid role.", code="INVALID_ROLE")

    norm_email = email.strip().lower()
    cleaned_phone = (phone or "").strip()
    norm_phone = normalize_phone(cleaned_phone) if cleaned_phone else None
    if User.objects.filter(email__iexact=norm_email).exists():
        raise Conflict("An account with this email already exists.", code="USER_EXISTS")
    if norm_phone is not None and User.objects.filter(phone=norm_phone).exists():
        raise Conflict("An account with this mobile number already exists.", code="USER_EXISTS")

    try:
        with transaction.atomic():
            user = User.objects.create_user(
                email=norm_email,
                phone=norm_phone,
                password=password,
                full_name=full_name.strip(),
                role=role,
            )
            if role == Role.BRAND:
                create_brand_for_user(user=user, name=(brand_name or "").strip() or full_name.strip())
            else:
                create_creator_for_user(user=user, display_name=(display_name or "").strip() or full_name.strip())
            AuditLog.objects.create(
                actor=user,
                action="user.registered",
                entity_type="user",
                entity_id=str(user.pk),
                metadata={"role": role},
            )
    except IntegrityError:
        if User.objects.filter(email__iexact=norm_email).exists():
            raise Conflict("An account with this email already exists.", code="USER_EXISTS") from None
        if norm_phone is not None:
            raise Conflict("An account with this mobile number already exists.", code="USER_EXISTS") from None
        raise

    user = User.objects.select_related("brand", "creator", "kyc").get(pk=user.pk)
    return issue_tokens(user, method="password")


def complete_signup(
    *,
    user: User,
    role: str,
    full_name: str,
    brand_name: str = "",
    display_name: str = "",
    password: str | None = None,
) -> User:
    """Set role exactly once and create the matching profile. `admin` is never allowed here."""
    from apps.brands.services import create_brand_for_user
    from apps.creators.services import create_creator_for_user

    if role not in (Role.BRAND, Role.CREATOR):
        raise DomainError("Invalid role.", code="INVALID_ROLE")
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        if locked.role is not None:
            raise Conflict("Signup is already complete.", code="SIGNUP_ALREADY_COMPLETE")
        locked.role = role
        locked.full_name = full_name
        fields = ["role", "full_name", "updated_at"]
        if password:
            locked.set_password(password)
            fields.append("password")
        locked.save(update_fields=fields)
        if role == Role.BRAND:
            create_brand_for_user(user=locked, name=brand_name)  # never the owner's personal name
        else:
            create_creator_for_user(user=locked, display_name=display_name or full_name)
        AuditLog.objects.create(
            actor=locked,
            action="signup.completed",
            entity_type="user",
            entity_id=str(locked.pk),
            metadata={"role": role, "passwordSet": bool(password)},
        )
    return locked


def record_audit(
    admin: User | None = None,
    action: str = "",
    target: Any = None,
    detail: dict[str, Any] | None = None,
    *,
    actor: User | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Record an audit log entry inside transaction.atomic(), returning { id, hash }."""
    actor_user = admin or actor
    meta = dict(detail if detail is not None else (metadata or {}))

    if target is not None:
        if hasattr(target, "_meta"):
            e_type = target._meta.model_name
            e_id = str(target.pk)
        elif isinstance(target, tuple | list) and len(target) == 2:
            e_type, e_id = str(target[0]), str(target[1])
        elif isinstance(target, dict):
            e_type = str(target.get("type", "target"))
            e_id = str(target.get("id", ""))
        elif isinstance(target, str):
            if ":" in target:
                e_type, e_id = target.split(":", 1)
            else:
                e_type, e_id = "target", target
        else:
            e_type, e_id = type(target).__name__.lower(), str(target)
    else:
        e_type = entity_type or ""
        e_id = entity_id or ""

    with transaction.atomic():
        log = AuditLog.objects.create(
            actor=actor_user,
            action=action,
            entity_type=e_type,
            entity_id=e_id,
            metadata=meta,
        )

    return {"id": str(log.id), "hash": log.hash}


AUDIT_VERIFY_CHUNK = 5000


def verify_audit_chain() -> tuple[bool, int, str | None]:
    """Verify the append-only AuditLog SHA-256 chain.

    Streams plain tuples in keyset-paginated chunks (no model instances, memory bounded by one chunk): the
    transaction pooler rules out server-side cursors, and OFFSET paging would rescan the table on every page.
    """
    from apps.identity.models import audit_hash

    cols = ("id", "created_at", "actor_id", "action", "entity_type", "entity_id", "metadata", "hash", "prev_hash")
    base = AuditLog.objects.order_by("created_at", "id").values_list(*cols)
    prev_hash, seen, after = "", 0, None
    while True:
        qs = (
            base if after is None else base.filter(Q(created_at__gt=after[0]) | Q(created_at=after[0], id__gt=after[1]))
        )
        rows = list(qs[:AUDIT_VERIFY_CHUNK])
        for pk, created_at, actor_id, action, e_type, e_id, metadata, row_hash, row_prev in rows:
            if row_prev != prev_hash or row_hash != audit_hash(
                prev_hash, pk, created_at, actor_id, action, e_type, e_id, metadata
            ):
                return False, AuditLog.objects.count(), str(pk)
            prev_hash = row_hash
        seen += len(rows)
        if len(rows) < AUDIT_VERIFY_CHUNK:
            return True, seen, None
        after = (rows[-1][1], rows[-1][0])


MFA_CHALLENGE_TIMEOUT_SECONDS = 600  # 10 minutes


def create_admin_mfa_token(user: User) -> str:
    signer = signing.TimestampSigner(salt="admin-mfa")
    return signer.sign(str(user.id))


def verify_admin_mfa_token(token: str, max_age: int = MFA_CHALLENGE_TIMEOUT_SECONDS) -> User:
    signer = signing.TimestampSigner(salt="admin-mfa")
    try:
        user_id = signer.unsign(token, max_age=max_age)
    except (signing.BadSignature, signing.SignatureExpired):
        raise OtpInvalid("Invalid or expired MFA session.") from None
    user = User.objects.filter(pk=user_id, status=UserStatus.ACTIVE).first()
    if not user or user.role != Role.ADMIN or not user.is_staff:
        raise Forbidden("Administrative access required.", code="FORBIDDEN")
    return user


def issue_admin_tokens(user: User) -> AuthResult:
    refresh = RefreshToken.for_user(user)
    refresh["role"] = Role.ADMIN
    refresh["admin_role"] = user.admin_role or AdminRole.SUPER_ADMIN
    refresh["is_staff"] = True
    refresh["aal"] = "aal2"
    refresh["amr"] = ["totp"]
    refresh["auth_time"] = int(timezone.now().timestamp())
    refresh["pwv"] = password_version(user)
    return AuthResult(user=user, access=str(refresh.access_token), refresh=str(refresh))


def login_admin(*, email: str, password: str, ip: str | None = None) -> dict[str, Any]:
    norm_email = (email or "").strip().lower()
    if not norm_email:
        raise AuthInvalid()
    user = User.objects.filter(email__iexact=norm_email).first()

    if not user or not user.check_password(password):
        raise AuthInvalid()

    # Non-admins get 403 FORBIDDEN
    if user.role != Role.ADMIN or not user.is_staff:
        raise Forbidden("This portal is restricted to Linkloom administrators.", code="FORBIDDEN")

    if not user.is_active:
        raise Forbidden("Account is suspended or deactivated.", code="FORBIDDEN")

    from django_otp.plugins.otp_totp.models import TOTPDevice

    # No authenticator yet: the console sends the admin through /mfa/setup/ with this same mfaToken.
    # (A device must never be created here: its secret would be shown to nobody, locking the admin out.)
    setup_required = not TOTPDevice.objects.filter(user=user, confirmed=True).exists()

    mfa_token = create_admin_mfa_token(user)
    record_audit(admin=user, action="admin.login_mfa_prompted", target=user, detail={"email": user.email, "ip": ip})

    return {
        "mfaRequired": True,
        "mfaSetupRequired": setup_required,
        "mfaToken": mfa_token,
        "user": user,
    }


def verify_admin_mfa(
    *,
    code: str,
    mfa_token: str | None = None,
    email: str | None = None,
    password: str | None = None,
    ip: str | None = None,
) -> AuthResult:
    if mfa_token:
        user = verify_admin_mfa_token(mfa_token)
    elif email and password:
        norm_email = email.strip().lower()
        user = User.objects.filter(email__iexact=norm_email).first()
        if not user or not user.check_password(password):
            raise AuthInvalid()
        if user.role != Role.ADMIN or not user.is_staff:
            raise Forbidden("This portal is restricted to Linkloom administrators.", code="FORBIDDEN")
    else:
        raise DomainError("Either mfaToken or (email and password) is required.", code="VALIDATION_ERROR")

    if not user.is_active:
        raise Forbidden("Account is suspended or deactivated.", code="FORBIDDEN")

    from django_otp.plugins.otp_totp.models import TOTPDevice

    device = TOTPDevice.objects.filter(user=user, confirmed=True).first()
    if device is None:
        raise Conflict("Set up your authenticator app first.", code="MFA_SETUP_REQUIRED")
    if not device.verify_token(code):
        record_audit(admin=user, action="admin.mfa_failed", target=user, detail={"ip": ip})
        raise OtpInvalid("Invalid or expired 2FA code.")

    return complete_admin_login(user, ip=ip, method="totp")


def complete_admin_login(user: User, *, ip: str | None, method: str) -> AuthResult:
    """Issue aal2 tokens after the second factor passed, and stamp lastLoginAt for the team list."""
    User.objects.filter(pk=user.pk).update(last_login=timezone.now())
    tokens = issue_admin_tokens(user)
    record_audit(admin=user, action="admin.login", target=user, detail={"mfa_method": method, "ip": ip})
    return tokens


def grant_admin(*, email: str, password: str, admin_role: str = AdminRole.SUPER_ADMIN) -> User:
    """Used only by the `grant_admin` management command."""
    with transaction.atomic():
        user = User.objects.filter(email=email.lower()).first()
        if user is None:
            user = User.objects.create_superuser(email=email.lower(), password=password, admin_role=admin_role)
        else:
            user.role, user.is_staff, user.is_superuser = Role.ADMIN, True, True
            user.admin_role = admin_role
            user.set_password(password)
            user.save()
        record_audit(admin=None, action="admin.granted", target=user, detail={"role": admin_role})
    return user


def admin_set_password(
    *,
    admin: User | None,
    target_user: User,
    password: str,
    reason: str = "",
    note: str = "",
) -> dict[str, str]:
    """Directly reset a user's password as an administrator, revoking all active sessions."""
    from apps.notifications.services import notify

    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=target_user.pk)
        if locked.role == Role.ADMIN or locked.is_staff:
            raise Forbidden("Admin passwords can't be reset by another admin.", code="ADMIN_ACCOUNT_PROTECTED")
        locked.set_password(password)
        locked.save(update_fields=["password", "updated_at"])
        revoke_all_sessions(locked)

        detail: dict[str, Any] = {"mode": "direct"}
        if reason:
            detail["reason"] = reason
        if note:
            detail["note"] = note
        audit = record_audit(admin=admin, action="account.password_reset", target=locked, detail=detail)

    notify(
        user_id=target_user.id,
        type="password_reset_completed",
        title="Password Reset",
        body="An administrator has reset your account password.",
        data={},
    )
    return audit


def anonymise_user(
    *,
    user: User,
    admin: User | None = None,
    reason: str = "",
    note: str = "",
    write_audit: bool = True,
) -> tuple[User, dict[str, str]]:
    """Deactivate and scrub all PII from a user account while preserving financial/order history."""
    from apps.brands.models import Brand, BrandHiddenCreator, BrandList, CartItem
    from apps.campaigns.models import Bid, BidStatus, Campaign, ModerationStatus
    from apps.core.public_cache import invalidate
    from apps.creators.models import ApprovalStatus, Creator, CreatorPackage
    from apps.kyc.models import KycProfile
    from apps.notifications.models import Notification
    from apps.support.models import SupportTicket, TicketStatus, TicketTopic

    now = timezone.now()
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        old_email, old_phone = locked.email, locked.phone
        from apps.identity.admin_accounts import remember_deleted_identity

        remember_deleted_identity(locked)
        revoke_all_sessions(locked)

        if old_email:
            OtpChallenge.objects.filter(destination__iexact=old_email).delete()
        if old_phone:
            OtpChallenge.objects.filter(destination=old_phone).delete()

        KycProfile.objects.filter(user=locked).delete()
        Notification.objects.filter(user=locked).delete()
        SupportTicket.objects.filter(
            user=locked,
            topic=TicketTopic.ACCOUNT,
            status__in=[TicketStatus.OPEN, TicketStatus.WAITING_ON_USER],
        ).update(status=TicketStatus.CLOSED, closed_at=now, updated_at=now)

        creator = Creator.objects.filter(user=locked).first()
        if creator is not None:
            creator.display_name = f"Deleted Creator {str(creator.pk)[:8]}"
            creator.bio = ""
            creator.avatar_url = ""
            creator.location = ""
            creator.upi_id = ""
            creator.dob = None
            creator.gender = ""
            creator.phone = ""
            creator.portfolio = []
            creator.social_media_links = {}
            creator.platform_stats = {}
            creator.social_accounts = []
            creator.featured = False
            creator.featured_order = 0
            creator.approval_status = ApprovalStatus.REJECTED
            creator.save()
            CreatorPackage.objects.filter(creator=creator).update(active=False, updated_at=now)
            BrandHiddenCreator.objects.filter(creator=creator).delete()
            Bid.objects.filter(creator=creator, status=BidStatus.PENDING).update(
                status=BidStatus.WITHDRAWN, updated_at=now
            )

        brand = Brand.objects.filter(owner=locked).first()
        if brand is not None:
            brand.name = f"Deleted Brand {str(brand.pk)[:8]}"
            brand.website = ""
            brand.industry = ""
            brand.logo_url = ""
            brand.legal_name = ""
            brand.about = ""
            brand.location = ""
            brand.contact_name = ""
            brand.contact_role = ""
            brand.phone = ""
            brand.email = ""
            brand.instagram = ""
            brand.linkedin = ""
            brand.social_links = {}
            brand.gstin = ""
            brand.state_code = ""
            brand.billing_address = {}
            brand.company_pan = ""
            brand.cin = ""
            brand.gstin_status = "unverified"
            brand.reg_verified = False
            brand.signatory_name = ""
            brand.signatory_designation = ""
            brand.save()
            BrandHiddenCreator.objects.filter(brand=brand).delete()
            CartItem.objects.filter(brand=brand).delete()
            BrandList.objects.filter(brand=brand).delete()
            Campaign.objects.filter(brand=brand, moderation_status=ModerationStatus.LIVE).update(
                moderation_status=ModerationStatus.HIDDEN,
                moderation_reason="Account anonymised",
                updated_at=now,
            )

        locked.status = UserStatus.DEACTIVATED
        locked.email = f"deleted-{locked.pk}@anonymised.local"
        locked.phone = None
        locked.full_name = f"Deleted User {str(locked.pk)[:8]}"
        locked.set_unusable_password()
        locked.save(update_fields=["status", "email", "phone", "full_name", "password", "updated_at"])

        invalidate()

        detail: dict[str, Any] = {
            "role": locked.role,
            **({"reason": reason} if reason else {}),
            **({"note": note} if note else {}),
        }
        audit: dict[str, str] = {}
        if write_audit:
            audit = record_audit(admin=admin, action="account.anonymised", target=locked, detail=detail)
    return locked, audit


def delete_or_anonymise_user(
    *,
    user: User,
    admin: User | None = None,
    mode: str = "auto",
    reason: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Delete an account without financial records, or anonymise it when orders/payments exist or requested."""
    if user.is_superuser or (user.role == Role.ADMIN and (not admin or not admin.is_superuser)):
        raise Forbidden("Administrator accounts cannot be deleted or anonymised here.", code="ADMIN_ACCOUNT_PROTECTED")
    if admin is not None and user.pk == admin.pk:
        raise Conflict("You cannot delete your own account.", code="SELF_DELETE_FORBIDDEN")

    if mode == "anonymise":
        locked, audit = anonymise_user(user=user, admin=admin, reason=reason, note=note)
        return {"outcome": "anonymised", "deletedUserId": str(locked.pk), "user": locked, "audit": audit}

    uid = str(user.pk)
    try:
        delete_user_completely(user=user)
        audit = record_audit(
            admin=admin,
            action="account.deleted",
            entity_type="user",
            entity_id=uid,
            detail={**({"reason": reason} if reason else {}), **({"note": note} if note else {})},
        )
        return {"outcome": "deleted", "deletedUserId": uid, "user": None, "audit": audit}
    except Conflict as exc:
        if mode == "auto" and exc.code == "USER_HAS_FINANCIAL_RECORDS":
            locked, audit = anonymise_user(user=user, admin=admin, reason=reason, note=note)
            return {"outcome": "anonymised", "deletedUserId": uid, "user": locked, "audit": audit}
        raise


def delete_user_completely(*, user: User, write_audit: bool = True) -> None:
    """Erase an account and its personal data (Django admin action).

    Refused while the user has orders or payments: those are financial and tax (GST/TDS) records shared with the
    other party, and they must be kept. Suspend or anonymise such accounts instead. The audit log is kept too
    (its actor becomes empty), since it's append-only.
    """
    from apps.brands.models import Brand, BrandList, CartItem
    from apps.campaigns.models import Bid, Campaign
    from apps.core.public_cache import invalidate
    from apps.creators.models import Creator, CreatorPackage
    from apps.kyc.models import KycProfile
    from apps.messaging.models import Conversation
    from apps.moderation.models import AbuseReport
    from apps.money.models import CreatorWallet, PaymentReceipt, PaymentSession, WithdrawalRequest
    from apps.offers.models import Offer
    from apps.orders.models import Order
    from apps.pitches.models import Pitch
    from apps.support.models import SupportTicket

    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        creator = Creator.objects.filter(user=user).first()
        brand = Brand.objects.filter(owner=user).first()
        has_financial_records = (creator is not None and Order.objects.filter(creator=creator).exists()) or (
            brand is not None
            and (Order.objects.filter(brand=brand).exists() or PaymentReceipt.objects.filter(brand=brand).exists())
        )
        if has_financial_records:
            raise Conflict(
                "This account has orders or payments, which must be kept as financial records. "
                "Suspend or anonymise it instead.",
                code="USER_HAS_FINANCIAL_RECORDS",
            )

        # Conversations (and their messages) with this user's profile
        conversations = Q(pk__in=[])
        pitches = Q(pk__in=[])
        if creator is not None:
            conversations |= Q(creator=creator)
            pitches |= Q(creator=creator)
        if brand is not None:
            conversations |= Q(brand=brand)
            pitches |= Q(brand=brand)
        Conversation.objects.filter(conversations).delete()
        Pitch.objects.filter(pitches).delete()

        SupportTicket.objects.filter(assignee=user).update(assignee=None)
        SupportTicket.objects.filter(user=user).delete()
        AbuseReport.objects.filter(reporter=user).delete()

        if creator is not None:
            Bid.objects.filter(creator=creator).delete()
            Offer.objects.filter(creator=creator).delete()
            CreatorPackage.objects.filter(creator=creator).delete()
            wallets = CreatorWallet.objects.filter(creator=creator)
            WithdrawalRequest.objects.filter(wallet__in=wallets).delete()
            wallets.delete()
            creator.delete()

        if brand is not None:
            campaigns = Campaign.objects.filter(brand=brand)
            Bid.objects.filter(campaign__in=campaigns).delete()
            campaigns.delete()
            CartItem.objects.filter(brand=brand).delete()
            BrandList.objects.filter(brand=brand).delete()
            Offer.objects.filter(brand=brand).delete()
            PaymentSession.objects.filter(brand=brand).delete()
            brand.delete()

        KycProfile.objects.filter(user=user).delete()  # verification requests go with it

        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

        tokens = OutstandingToken.objects.filter(user=user)
        if tokens.exists():
            BlacklistedToken.objects.filter(token__in=tokens).delete()
            tokens.delete()
        if user.email:
            OtpChallenge.objects.filter(destination__iexact=user.email).delete()
        if user.phone:
            OtpChallenge.objects.filter(destination=user.phone).delete()
        if creator is not None or brand is not None:
            invalidate()
        if write_audit:
            AuditLog.objects.create(
                actor=None, action="user.erased", entity_type="user", entity_id=str(user.pk), metadata={}
            )
        from apps.identity.admin_accounts import remember_deleted_identity

        remember_deleted_identity(user)
        user.delete()  # notifications, uploads and the rest cascade


def _assert_no_open_obligations(user: User) -> tuple[Any | None, Any | None]:
    """Raise 409 OPEN_OBLIGATIONS_EXIST if the user has open orders or pending payouts."""
    from apps.brands.models import Brand
    from apps.creators.models import Creator
    from apps.money.models import WithdrawalRequest
    from apps.orders.models import Order, OrderStatus

    open_order_statuses = (
        OrderStatus.AWAITING_PAYMENT,
        OrderStatus.FUNDED,
        OrderStatus.DRAFT_SUBMITTED,
        OrderStatus.REVISION_REQUESTED,
        OrderStatus.APPROVED,
        OrderStatus.REFUND_PENDING,
        OrderStatus.DISPUTED,
    )
    pending_payout_statuses = ("pending", "processing")

    creator = Creator.objects.filter(user=user).only("id").first()
    brand = Brand.objects.filter(owner=user).only("id").first()

    if creator is not None:
        open_order = Order.objects.filter(creator=creator, status__in=open_order_statuses).only("id", "status").first()
        if open_order is not None:
            raise Conflict(
                f"Cannot delete user with open order {open_order.id} ({open_order.status}).",
                code="OPEN_OBLIGATIONS_EXIST",
            )
        pending_payout = (
            WithdrawalRequest.objects.filter(creator=creator, status__in=pending_payout_statuses)
            .only("id", "status")
            .first()
        )
        if pending_payout is not None:
            raise Conflict(
                f"Cannot delete user with pending payout {pending_payout.id} ({pending_payout.status}).",
                code="OPEN_OBLIGATIONS_EXIST",
            )

    if brand is not None:
        open_order = Order.objects.filter(brand=brand, status__in=open_order_statuses).only("id", "status").first()
        if open_order is not None:
            raise Conflict(
                f"Cannot delete user with open order {open_order.id} ({open_order.status}).",
                code="OPEN_OBLIGATIONS_EXIST",
            )

    return creator, brand


def delete_self_account(*, user: User, reason: str = "") -> str:
    """Delete or anonymise the authenticated user's own account and revoke all sessions."""
    uid = str(user.pk)
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        if locked.role == Role.ADMIN or locked.is_staff or locked.is_superuser:
            raise Forbidden("Administrator accounts cannot be self-deleted.", code="ADMIN_ACCOUNT_PROTECTED")

        creator, brand = _assert_no_open_obligations(locked)
        outcome = "deleted"
        try:
            delete_user_completely(user=locked, write_audit=False)
        except Conflict as exc:
            if exc.code != "USER_HAS_FINANCIAL_RECORDS":
                raise
            anonymise_user(
                user=locked,
                admin=None,
                reason=reason or "Self-service account deletion",
                write_audit=False,
            )
            outcome = "anonymised"

        metadata: dict[str, Any] = {
            "userId": uid,
            "outcome": outcome,
            "deletedAt": timezone.now().isoformat(),
        }
        if reason:
            metadata["reason"] = reason
        if creator is not None:
            metadata["creatorId"] = str(creator.pk)
        if brand is not None:
            metadata["brandId"] = str(brand.pk)

        AuditLog.objects.create(
            actor=None,
            action="account.self_deleted",
            entity_type="user",
            entity_id=uid,
            metadata=metadata,
        )
        return outcome


def super_admin_delete_user(
    *,
    raw_id: UUID,
    resolved_user_id: UUID,
    admin: User,
    reason: str,
    idempotency_key: str = "",
) -> None:
    """Super-admin user deletion with obligation guard, session revocation, and idempotent auditing."""

    def _already_deleted() -> bool:
        if AuditLog.objects.filter(
            entity_type="user",
            entity_id=str(resolved_user_id),
            action="account.deleted",
        ).exists():
            return True
        return (
            AuditLog.objects.filter(action="account.deleted")
            .filter(
                Q(entity_id=str(raw_id))
                | Q(metadata__targetId=str(raw_id))
                | Q(metadata__creatorId=str(raw_id))
                | Q(metadata__brandId=str(raw_id))
            )
            .exists()
        )

    with transaction.atomic():
        locked = User.objects.select_for_update().filter(pk=resolved_user_id).first()
        if locked is None:
            if _already_deleted():
                return
            raise NotFound("User not found.")

        if locked.status == UserStatus.DEACTIVATED and _already_deleted():
            return

        if locked.is_superuser or locked.role not in (Role.CREATOR, Role.BRAND):
            raise Forbidden("Only creator and brand accounts can be deleted here.", code="ADMIN_ACCOUNT_PROTECTED")
        if locked.pk == admin.pk:
            raise Conflict("You cannot delete your own account.", code="SELF_DELETE_FORBIDDEN")

        creator, brand = _assert_no_open_obligations(locked)

        try:
            delete_user_completely(user=locked, write_audit=False)
        except Conflict as exc:
            if exc.code != "USER_HAS_FINANCIAL_RECORDS":
                raise
            anonymise_user(user=locked, admin=admin, reason=reason, write_audit=False)

        detail: dict[str, Any] = {
            "userId": str(resolved_user_id),
            "reason": reason,
            "deletedAt": timezone.now().isoformat(),
        }
        if creator is not None:
            detail["creatorId"] = str(creator.pk)
        if brand is not None:
            detail["brandId"] = str(brand.pk)
        if str(raw_id) != str(resolved_user_id):
            detail["targetId"] = str(raw_id)
        if idempotency_key:
            detail["idempotencyKey"] = idempotency_key

        record_audit(
            admin=admin,
            action="account.deleted",
            entity_type="user",
            entity_id=str(resolved_user_id),
            detail=detail,
        )
