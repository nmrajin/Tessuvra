from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from foundation.access import require_permission
from foundation.api import StrictInput, TenantAPIView

from .models import Item, Partner, Unit
from .services import save_master


class MasterInput(StrictInput, serializers.Serializer):
    code = serializers.RegexField(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", max_length=32)
    name = serializers.CharField(max_length=160)
    is_active = serializers.BooleanField(default=True)


class UnitCreate(MasterInput):
    decimal_places = serializers.IntegerField(min_value=0, max_value=6, default=0)


class UnitUpdate(UnitCreate):
    version = serializers.IntegerField(min_value=1)
    is_active = serializers.BooleanField()
    decimal_places = serializers.IntegerField(min_value=0, max_value=6)


class ItemCreate(MasterInput):
    kind = serializers.ChoiceField(choices=Item.Kind.choices, default="stock")
    base_unit_id = serializers.UUIDField()
    description = serializers.CharField(max_length=2000, allow_blank=True, default="")


class ItemUpdate(ItemCreate):
    version = serializers.IntegerField(min_value=1)
    is_active = serializers.BooleanField()
    kind = serializers.ChoiceField(choices=Item.Kind.choices)


class PartnerCreate(MasterInput):
    is_customer = serializers.BooleanField(default=False)
    is_supplier = serializers.BooleanField(default=True)
    email = serializers.EmailField(max_length=254, allow_blank=True, default="")
    phone = serializers.CharField(max_length=40, allow_blank=True, default="")
    address = serializers.CharField(max_length=1000, allow_blank=True, default="")


class PartnerUpdate(PartnerCreate):
    version = serializers.IntegerField(min_value=1)
    is_active = serializers.BooleanField()
    is_customer = serializers.BooleanField()
    is_supplier = serializers.BooleanField()


BASE_FIELDS = ["id", "code", "name", "is_active", "version", "created_at", "updated_at"]


class UnitRead(serializers.ModelSerializer):
    class Meta:
        model = Unit
        fields = [*BASE_FIELDS, "decimal_places"]
        read_only_fields = fields


class ItemRead(serializers.ModelSerializer):
    base_unit_id = serializers.UUIDField(read_only=True)
    base_unit_code = serializers.CharField(source="base_unit.code", read_only=True)
    base_unit_name = serializers.CharField(source="base_unit.name", read_only=True)

    class Meta:
        model = Item
        fields = [
            *BASE_FIELDS,
            "kind",
            "base_unit_id",
            "base_unit_code",
            "base_unit_name",
            "description",
        ]
        read_only_fields = fields


class PartnerRead(serializers.ModelSerializer):
    class Meta:
        model = Partner
        fields = [*BASE_FIELDS, "is_customer", "is_supplier", "email", "phone", "address"]
        read_only_fields = fields


class MasterQuery(StrictInput, serializers.Serializer):
    search = serializers.CharField(max_length=100, allow_blank=True, required=False)
    active = serializers.BooleanField(required=False)
    page = serializers.IntegerField(min_value=1, required=False)


class ItemQuery(MasterQuery):
    kind = serializers.ChoiceField(choices=Item.Kind.choices, required=False)


class PartnerQuery(MasterQuery):
    role = serializers.ChoiceField(choices=["customer", "supplier", "both"], required=False)


class ErrorEnvelope(serializers.Serializer):
    code = serializers.CharField()
    detail = serializers.CharField()
    fields = serializers.DictField()


def page_schema(name, serializer):
    return inline_serializer(
        name=name,
        fields={
            "count": serializers.IntegerField(),
            "next": serializers.URLField(allow_null=True),
            "previous": serializers.URLField(allow_null=True),
            "results": serializer(many=True),
        },
    )


ERRORS = {400: ErrorEnvelope, 403: ErrorEnvelope, 404: ErrorEnvelope, 409: ErrorEnvelope}


def master_rows(model, company_id, params):
    rows = model.objects.filter(company_id=company_id)
    if model is Item:
        rows = rows.select_related("base_unit")
    if "active" in params:
        rows = rows.filter(is_active=params["active"])
    if search := params.get("search"):
        rows = rows.filter(Q(code__icontains=search) | Q(name__icontains=search))
    if model is Item and "kind" in params:
        rows = rows.filter(kind=params["kind"])
    if model is Partner and "role" in params:
        if params["role"] in {"customer", "both"}:
            rows = rows.filter(is_customer=True)
        if params["role"] in {"supplier", "both"}:
            rows = rows.filter(is_supplier=True)
    return rows


class MasterList(TenantAPIView):
    model = None
    read_serializer = None
    create_serializer = None
    query_serializer = MasterQuery
    read_permission = "catalog.read"

    def get(self, request, company_id):
        require_permission(request.user, company_id, self.read_permission)
        query = self.query_serializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        params = query.validated_data
        rows = master_rows(self.model, company_id, params)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response(self.read_serializer(page, many=True).data)

    def post(self, request, company_id):
        # Authorize before reporting any input/related-object validation information.
        require_permission(request.user, company_id, self.write_permission)
        data = self.create_serializer(data=request.data)
        data.is_valid(raise_exception=True)
        record = save_master(self.model, request.user, company_id, data.validated_data)
        return Response(self.read_serializer(record).data, status=201)


class MasterDetail(TenantAPIView):
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, self.read_permission)
        record = get_object_or_404(self.model.objects, pk=record_id, company_id=company_id)
        return Response(self.read_serializer(record).data)

    def put(self, request, company_id, record_id):
        require_permission(request.user, company_id, self.write_permission)
        data = self.update_serializer(data=request.data)
        data.is_valid(raise_exception=True)
        values = dict(data.validated_data)
        version = values.pop("version")
        record = save_master(
            self.model,
            request.user,
            company_id,
            values,
            record_id=record_id,
            expected_version=version,
        )
        return Response(self.read_serializer(record).data)


class UnitList(MasterList):
    model, read_serializer, create_serializer = Unit, UnitRead, UnitCreate
    write_permission = "catalog.manage"

    @extend_schema(
        operation_id="units_list",
        parameters=[MasterQuery],
        responses={200: page_schema("UnitPage", UnitRead), **ERRORS},
    )
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    @extend_schema(
        operation_id="units_create", request=UnitCreate, responses={201: UnitRead, **ERRORS}
    )
    def post(self, *args, **kwargs):
        return super().post(*args, **kwargs)


class UnitDetail(MasterDetail, UnitList):
    update_serializer = UnitUpdate
    http_method_names = ["get", "put", "head", "options"]

    @extend_schema(operation_id="units_retrieve", responses={200: UnitRead, **ERRORS})
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    @extend_schema(
        operation_id="units_update", request=UnitUpdate, responses={200: UnitRead, **ERRORS}
    )
    def put(self, *args, **kwargs):
        return super().put(*args, **kwargs)


class ItemList(MasterList):
    model, read_serializer, create_serializer = Item, ItemRead, ItemCreate
    query_serializer = ItemQuery
    write_permission = "catalog.manage"

    @extend_schema(
        operation_id="items_list",
        parameters=[ItemQuery],
        responses={200: page_schema("ItemPage", ItemRead), **ERRORS},
    )
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    @extend_schema(
        operation_id="items_create", request=ItemCreate, responses={201: ItemRead, **ERRORS}
    )
    def post(self, *args, **kwargs):
        return super().post(*args, **kwargs)


class ItemDetail(MasterDetail, ItemList):
    update_serializer = ItemUpdate
    http_method_names = ["get", "put", "head", "options"]

    @extend_schema(operation_id="items_retrieve", responses={200: ItemRead, **ERRORS})
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    @extend_schema(
        operation_id="items_update", request=ItemUpdate, responses={200: ItemRead, **ERRORS}
    )
    def put(self, *args, **kwargs):
        return super().put(*args, **kwargs)


class PartnerList(MasterList):
    model, read_serializer, create_serializer = Partner, PartnerRead, PartnerCreate
    query_serializer = PartnerQuery
    read_permission, write_permission = "partners.read", "partners.manage"

    @extend_schema(
        operation_id="partners_list",
        parameters=[PartnerQuery],
        responses={200: page_schema("PartnerPage", PartnerRead), **ERRORS},
    )
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    @extend_schema(
        operation_id="partners_create",
        request=PartnerCreate,
        responses={201: PartnerRead, **ERRORS},
    )
    def post(self, *args, **kwargs):
        return super().post(*args, **kwargs)


class PartnerDetail(MasterDetail, PartnerList):
    update_serializer = PartnerUpdate
    http_method_names = ["get", "put", "head", "options"]

    @extend_schema(operation_id="partners_retrieve", responses={200: PartnerRead, **ERRORS})
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    @extend_schema(
        operation_id="partners_update",
        request=PartnerUpdate,
        responses={200: PartnerRead, **ERRORS},
    )
    def put(self, *args, **kwargs):
        return super().put(*args, **kwargs)
