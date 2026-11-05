from django import forms
from django.contrib import admin

from foundation.admin import CompanyScopedAdmin, tenant_redirect

from .models import Item, Partner, Unit
from .services import COMMANDS, save_master


class MasterForm(forms.ModelForm):
    code = forms.CharField(max_length=32)
    expected_version = forms.IntegerField(min_value=1, required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance._state.adding:
            self.fields["expected_version"].required = True
            self.initial["expected_version"] = self.instance.version

    def clean_code(self):
        return self.cleaned_data["code"].strip().upper()


class MasterAdmin(CompanyScopedAdmin):
    form = MasterForm
    action_permission = "catalog.manage"
    list_display = ["code", "name", "company", "is_active", "version"]
    search_fields = ["code", "name"]
    list_filter = ["is_active"]
    immutable_fields = ["company", "code"]

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_view_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return self.immutable_fields if obj else []

    def save_model(self, request, obj, form, change):
        _, fields = COMMANDS[type(obj)]
        values = {field: getattr(obj, field) for field in fields}
        record = save_master(
            type(obj),
            request.user,
            obj.company_id,
            values,
            record_id=obj.pk if change else None,
            expected_version=form.cleaned_data.get("expected_version"),
        )
        obj.__dict__.update(record.__dict__)

    def response_change(self, request, obj):
        return tenant_redirect(super().response_change(request, obj), request)


@admin.register(Unit)
class UnitAdmin(MasterAdmin):
    fields = ["company", "code", "name", "decimal_places", "is_active", "expected_version"]
    immutable_fields = ["company", "code", "decimal_places"]


@admin.register(Item)
class ItemAdmin(MasterAdmin):
    fields = [
        "company",
        "code",
        "name",
        "kind",
        "base_unit",
        "description",
        "is_active",
        "expected_version",
    ]
    immutable_fields = ["company", "code", "kind", "base_unit"]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "base_unit":
            kwargs["queryset"] = Unit.objects.filter(
                company_id__in=self.company_ids(request), is_active=True
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Partner)
class PartnerAdmin(MasterAdmin):
    action_permission = "partners.manage"
    fields = [
        "company",
        "code",
        "name",
        "is_customer",
        "is_supplier",
        "email",
        "phone",
        "address",
        "is_active",
        "expected_version",
    ]
