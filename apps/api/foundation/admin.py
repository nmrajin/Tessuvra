from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import UserChangeForm, UserCreationForm
from django.core.exceptions import ValidationError
from django.shortcuts import redirect
from rest_framework.exceptions import APIException

from .access import PERMISSIONS, change_member, permissions_for, save_role
from .models import (
    AccountEvent,
    AuditEvent,
    Company,
    CompanyRole,
    ConfigurationRevision,
    Invitation,
    Membership,
    Tenant,
    TenantMembership,
    User,
    WorkReference,
)
from .services import create_draft, current_revision, publish_revision
from .tenancy import authorized_tenant, current_tenant_id


class SuperuserOnly:
    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self.has_module_permission(request)


class CreateUserForm(UserCreationForm):
    class Meta:
        model = User
        fields = ("email",)


class ChangeUserForm(UserChangeForm):
    class Meta:
        model = User
        fields = "__all__"


@admin.register(User)
class AccountAdmin(SuperuserOnly, UserAdmin):
    add_form = CreateUserForm
    form = ChangeUserForm
    ordering = ["email"]
    list_display = ["email", "first_name", "is_active", "is_staff"]
    search_fields = ["email", "first_name", "last_name"]
    fieldsets = [
        (None, {"fields": ["email", "password"]}),
        ("Profile", {"fields": ["first_name", "last_name"]}),
        ("Permissions", {"fields": ["is_active", "is_staff", "is_superuser"]}),
    ]
    add_fieldsets = [(None, {"fields": ["email", "password1", "password2"]})]
    filter_horizontal = ()

    def get_deleted_objects(self, objs, request):
        deleted, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        # Events are read-only in admin but still go away with their user.
        perms_needed.discard(AccountEvent._meta.verbose_name)
        return deleted, counts, perms_needed, protected


@admin.register(Company)
class CompanyAdmin(SuperuserOnly, admin.ModelAdmin):
    list_display = ["name", "slug", "currency", "timezone", "is_active"]

    def has_module_permission(self, request):
        return super().has_module_permission(request) and current_tenant_id() is not None

    def response_add(self, request, obj, post_url_continue=None):
        return tenant_redirect(super().response_add(request, obj, post_url_continue), request)

    def response_change(self, request, obj):
        return tenant_redirect(super().response_change(request, obj), request)


@admin.register(Tenant)
class TenantAdmin(SuperuserOnly, admin.ModelAdmin):
    list_display = ["name", "slug", "is_active"]


@admin.register(AccountEvent)
class AccountEventAdmin(admin.ModelAdmin):
    """Read-only platform view of personal security history."""

    list_display = ["occurred_at", "user", "kind", "ip_address"]
    list_filter = ["kind"]
    search_fields = ["user__email"]
    list_select_related = ["user"]
    readonly_fields = [field.name for field in AccountEvent._meta.fields]

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TenantMembership)
class TenantMembershipAdmin(SuperuserOnly, admin.ModelAdmin):
    list_display = ["tenant", "user", "role", "is_active"]
    list_filter = ["tenant", "role"]


def tenant_redirect(response, request):
    if (
        response.status_code in {302, 303}
        and current_tenant_id()
        and response.has_header("Location")
    ):
        parts = urlsplit(response["Location"])
        if not parts.netloc and parts.path.startswith("/admin/"):
            query = dict(parse_qsl(parts.query))
            query["tenant"] = str(current_tenant_id())
            response["Location"] = urlunsplit(parts._replace(query=urlencode(query)))
    return response


class CompanyScopedAdmin(admin.ModelAdmin):
    action_permission = "configuration.read"

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except (APIException, ValidationError) as error:
            if request.method != "POST":
                raise
            self.message_user(request, str(error), messages.ERROR)
            return redirect(request.get_full_path())

    def company_ids(self, request):
        try:
            authorized_tenant(request.user, current_tenant_id())
        except APIException:
            return Membership.objects.none().values_list("company_id", flat=True)
        members = Membership.objects.filter(
            user=request.user, is_active=True, company__is_active=True
        ).select_related("custom_role")
        allowed = [m.pk for m in members if self.action_permission in permissions_for(m)]
        return Membership.objects.filter(pk__in=allowed).values_list("company_id", flat=True)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return queryset.filter(company_id__in=self.company_ids(request))

    def has_module_permission(self, request):
        return self.company_ids(request).exists()

    def has_view_permission(self, request, obj=None):
        if obj is None:
            return self.has_module_permission(request)
        return self.company_ids(request).filter(company_id=obj.company_id).exists()

    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "company":
            kwargs["queryset"] = Company.objects.filter(pk__in=self.company_ids(request))
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def response_add(self, request, obj, post_url_continue=None):
        return tenant_redirect(super().response_add(request, obj, post_url_continue), request)


class RevisionForm(forms.ModelForm):
    base_version = forms.IntegerField(min_value=0, help_text="Latest published revision, or zero.")

    class Meta:
        model = ConfigurationRevision
        fields = ["company", "base_version", "payload"]

    def clean(self):
        values = super().clean()
        company = values.get("company")
        if company is not None and "base_version" in values:
            published = current_revision(company)
            if values["base_version"] != (published.version if published else 0):
                self.add_error(
                    "base_version", "Configuration changed. Use the latest published revision."
                )
        return values


@admin.register(ConfigurationRevision)
class RevisionAdmin(CompanyScopedAdmin):
    form = RevisionForm
    list_display = ["company", "version", "status", "created_by", "created_at", "published_at"]
    actions = ["publish_selected"]
    fields = ["company", "base_version", "payload"]

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except (APIException, ValidationError) as error:
            if request.method != "POST":
                raise
            # The parent transaction has rolled back. A competing publication or
            # revoked membership must leave a recoverable admin page, not a 500.
            self.message_user(request, str(error), messages.ERROR)
            return redirect(request.get_full_path())

    def has_add_permission(self, request):
        from .access import require_permission

        for company_id in self.company_ids(request):
            try:
                require_permission(request.user, company_id, "configuration.draft")
                return True
            except APIException:
                pass
        return False

    def get_readonly_fields(self, request, obj=None):
        return [*self.fields, "created_by"] if obj else []

    def save_model(self, request, obj, form, change):
        # Django's form cannot choose an unauthorized company; services check again.
        revision = create_draft(request.user, obj.company_id, obj.payload, obj.base_version)
        obj.__dict__.update(revision.__dict__)

    @admin.action(description="Publish selected draft revision", permissions=["view"])
    def publish_selected(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one draft to publish.", messages.ERROR)
            return
        revision = queryset.first()
        try:
            publish_revision(request.user, revision.company_id, revision.pk)
        except (APIException, ValidationError) as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            self.message_user(request, "Company configuration published.", messages.SUCCESS)


@admin.register(AuditEvent)
class AuditAdmin(CompanyScopedAdmin):
    action_permission = "audit.read"
    list_display = ["company", "actor", "action", "occurred_at"]
    readonly_fields = [field.name for field in AuditEvent._meta.fields]


@admin.register(WorkReference)
class WorkAdmin(CompanyScopedAdmin):
    action_permission = "work.read"
    list_display = ["code", "title", "company", "created_at"]
    readonly_fields = [field.name for field in WorkReference._meta.fields]


class CompanyRoleForm(forms.ModelForm):
    permissions = forms.MultipleChoiceField(
        choices=list(PERMISSIONS.items()), widget=forms.CheckboxSelectMultiple, required=False
    )

    class Meta:
        model = CompanyRole
        fields = ["company", "name", "permissions"]


@admin.register(CompanyRole)
class RoleAdmin(CompanyScopedAdmin):
    form = CompanyRoleForm
    action_permission = "access.manage"
    list_display = ["name", "company", "permissions"]
    fields = ["company", "name", "permissions"]

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_view_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return ["company"] if obj else []

    def save_model(self, request, obj, form, change):
        saved = save_role(
            request.user,
            obj.company_id,
            obj.name,
            obj.permissions,
            role_id=obj.pk if change else None,
        )
        obj.__dict__.update(saved.__dict__)

    def response_change(self, request, obj):
        return tenant_redirect(super().response_change(request, obj), request)


@admin.register(Membership)
class MembershipAdmin(CompanyScopedAdmin):
    action_permission = "access.manage"
    list_display = ["user", "company", "role", "custom_role", "is_active"]
    fields = ["user", "company", "role", "custom_role", "is_active"]
    readonly_fields = ["user", "company"]

    def has_change_permission(self, request, obj=None):
        return self.has_view_permission(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "custom_role":
            kwargs["queryset"] = CompanyRole.objects.filter(
                company_id__in=self.company_ids(request)
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        change_member(
            request.user, obj.company_id, obj.pk, obj.role, obj.custom_role_id, obj.is_active
        )

    def response_change(self, request, obj):
        return tenant_redirect(super().response_change(request, obj), request)


@admin.register(Invitation)
class InvitationAdmin(CompanyScopedAdmin):
    action_permission = "access.manage"
    list_display = ["email", "company", "role", "expires_at", "accepted_at", "revoked_at"]
    exclude = ["token_hash"]
    readonly_fields = [f.name for f in Invitation._meta.fields if f.name != "token_hash"]
