from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth.forms import AdminPasswordChangeForm
from django.core.exceptions import PermissionDenied
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django_otp.admin import OTPAdminSite

from apps.core.exceptions import DomainError
from apps.identity import services
from apps.identity.models import AuditLog, User

# Staff must pass TOTP 2FA to use the Django admin (create a device with `manage.py add_totp`).
if getattr(settings, "ADMIN_REQUIRE_2FA", True):
    admin.site.__class__ = OTPAdminSite
admin.site.site_header = "Collab Ops"


@admin.register(User)
class UserAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "email",
        "phone",
        "role",
        "admin_role",
        "status",
        "is_staff",
        "password_reset_link",
        "created_at",
    )
    list_filter = ("role", "admin_role", "status", "is_staff")
    search_fields = ("email", "phone", "full_name")
    readonly_fields = ("id", "password", "last_login", "created_at", "updated_at", "role", "is_superuser")
    exclude = ("user_permissions",)
    actions = ["delete_completely", "anonymise_accounts"]

    def get_urls(self):  # type: ignore[no-untyped-def]
        urls = super().get_urls()
        custom = [
            path(
                "<path:object_id>/password/",
                self.admin_site.admin_view(self.user_change_password),
                name="identity_user_password_change",
            ),
        ]
        return custom + urls

    @admin.display(description="Password")
    def password_reset_link(self, obj: User) -> str:
        url = reverse("admin:identity_user_password_change", args=[obj.pk])
        return format_html('<a href="{}">Reset password</a>', url)

    def user_change_password(self, request: HttpRequest, object_id: str) -> HttpResponse:
        if not self.has_change_permission(request):
            raise PermissionDenied
        user = self.get_object(request, object_id)
        if user is None:
            return HttpResponseRedirect(reverse("admin:identity_user_changelist"))
        form = AdminPasswordChangeForm(user, request.POST or None)
        if request.method == "POST" and form.is_valid():
            form.save()
            services.revoke_all_sessions(user)
            services.record_audit(
                admin=request.user,
                action="account.password_reset",
                target=user,
                detail={"mode": "ops_admin"},
            )
            messages.success(request, f"Password changed successfully for {user}.")
            return HttpResponseRedirect(reverse("admin:identity_user_change", args=[user.pk]))
        context = {
            **self.admin_site.each_context(request),
            "title": f"Reset password: {user}",
            "form": form,
            "user_obj": user,
            "opts": self.model._meta,
            "original": user,
        }
        return TemplateResponse(request, "admin/auth/user/change_password.html", context)

    def delete_model(self, request: HttpRequest, obj: User) -> None:
        self._erase(request, [obj])

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[User]) -> None:
        self._erase(request, list(queryset))

    @admin.action(description="Erase selected users (refused for users with orders or payments)")
    def delete_completely(self, request: HttpRequest, queryset: QuerySet[User]) -> None:
        self._erase(request, list(queryset))

    @admin.action(description="Anonymise selected users (safe for users with orders or payments)")
    def anonymise_accounts(self, request: HttpRequest, queryset: QuerySet[User]) -> None:
        done = 0
        for user in queryset:
            try:
                services.anonymise_user(user=user, admin=request.user, reason="Django admin anonymise")
                done += 1
            except DomainError as exc:
                self.message_user(request, f"{user}: {exc.message}", messages.ERROR)
        if done:
            self.message_user(request, f"Anonymised {done} user(s).", messages.SUCCESS)

    def _erase(self, request: HttpRequest, users: list[User]) -> None:
        erased = 0
        for user in users:
            try:
                services.delete_user_completely(user=user)
                erased += 1
            except DomainError as exc:
                self.message_user(request, f"{user}: {exc.message}", messages.ERROR)
        if erased:
            self.message_user(request, f"Erased {erased} user(s).", messages.SUCCESS)


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor", "action", "entity_type", "entity_id", "hash")
    list_filter = ("action", "entity_type")

    def has_add_permission(self, request: object) -> bool:
        return False

    def has_change_permission(self, request: object, obj: object = None) -> bool:
        return False

    def has_delete_permission(self, request: object, obj: object = None) -> bool:
        return False
