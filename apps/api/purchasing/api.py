from decimal import Decimal

from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from foundation.access import permissions_for, require_permission
from foundation.api import StrictInput, TenantAPIView
from foundation.services import current_revision
from masters.api import ERRORS, page_schema

from .models import ApprovalDecision, ApprovalPolicy, Requisition, RequisitionLine
from .services import (
    cancel_requisition,
    decide_requisition,
    eligible_approvers,
    save_policy,
    save_requisition,
    submit_requisition,
)


class LineInput(StrictInput, serializers.Serializer):
    item_id = serializers.UUIDField()
    quantity = serializers.DecimalField(
        max_digits=18, decimal_places=6, min_value=Decimal("0.000001")
    )
    note = serializers.CharField(max_length=500, allow_blank=True, default="")


class DraftInput(StrictInput, serializers.Serializer):
    title = serializers.CharField(max_length=160)
    purpose = serializers.CharField(max_length=2000, allow_blank=True, default="")
    needed_by = serializers.DateField(allow_null=True, default=None)
    supplier_id = serializers.UUIDField(allow_null=True, default=None)
    work_reference_id = serializers.UUIDField(allow_null=True, default=None)
    lines = LineInput(many=True, min_length=1, max_length=50)


class CreateInput(DraftInput):
    client_token = serializers.UUIDField()


class UpdateInput(DraftInput):
    version = serializers.IntegerField(min_value=1)


class VersionInput(StrictInput, serializers.Serializer):
    version = serializers.IntegerField(min_value=1)


class DecisionInput(VersionInput):
    approved = serializers.BooleanField()
    note = serializers.CharField(max_length=1000, allow_blank=True, default="")


class CancelInput(VersionInput):
    note = serializers.CharField(max_length=1000)


class PolicyInput(StrictInput, serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    approver_ids = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=50)
    required_approvals = serializers.IntegerField(min_value=1, max_value=10)


class PolicySnapshot(serializers.Serializer):
    version = serializers.IntegerField(required=False)
    approver_ids = serializers.ListField(child=serializers.UUIDField(), required=False)
    required_approvals = serializers.IntegerField(required=False)


class PartnerSnapshot(serializers.Serializer):
    code = serializers.CharField(required=False)
    name = serializers.CharField(required=False)


class WorkSnapshot(serializers.Serializer):
    code = serializers.CharField(required=False)
    title = serializers.CharField(required=False)


class ItemSnapshot(serializers.Serializer):
    item_code = serializers.CharField(required=False)
    item_name = serializers.CharField(required=False)
    kind = serializers.CharField(required=False)
    unit_code = serializers.CharField(required=False)
    unit_name = serializers.CharField(required=False)
    decimal_places = serializers.IntegerField(required=False)


class PolicyRead(serializers.ModelSerializer):
    approver_ids = serializers.ListField(child=serializers.UUIDField(), read_only=True)

    class Meta:
        model = ApprovalPolicy
        fields = ["id", "version", "approver_ids", "required_approvals", "updated_at"]
        read_only_fields = fields


class EligibleRead(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.EmailField()


class PolicyEnvelope(serializers.Serializer):
    policy = PolicyRead(allow_null=True)
    eligible_approvers = EligibleRead(many=True)


class LineRead(serializers.ModelSerializer):
    snapshot = ItemSnapshot(read_only=True)
    item_id = serializers.UUIDField(read_only=True)
    unit_id = serializers.UUIDField(read_only=True)
    item_code = serializers.SerializerMethodField()
    item_name = serializers.SerializerMethodField()
    unit_code = serializers.SerializerMethodField()

    def get_item_code(self, obj) -> str:
        return obj.snapshot.get("item_code", obj.item.code)

    def get_item_name(self, obj) -> str:
        return obj.snapshot.get("item_name", obj.item.name)

    def get_unit_code(self, obj) -> str:
        return obj.snapshot.get("unit_code", obj.unit.code)

    class Meta:
        model = RequisitionLine
        fields = [
            "id",
            "position",
            "item_id",
            "unit_id",
            "item_code",
            "item_name",
            "unit_code",
            "quantity",
            "note",
            "snapshot",
        ]
        read_only_fields = fields


class DecisionRead(serializers.ModelSerializer):
    actor = serializers.EmailField(source="actor.email", read_only=True)

    class Meta:
        model = ApprovalDecision
        fields = ["id", "actor", "approved", "note", "created_at"]
        read_only_fields = fields


class RequisitionRead(serializers.ModelSerializer):
    purchase_order_id = serializers.UUIDField(
        source="purchase_order.id", read_only=True, allow_null=True
    )
    policy_snapshot = PolicySnapshot(read_only=True)
    supplier_snapshot = PartnerSnapshot(read_only=True)
    work_snapshot = WorkSnapshot(read_only=True)
    supplier_id = serializers.UUIDField(read_only=True, allow_null=True)
    work_reference_id = serializers.UUIDField(read_only=True, allow_null=True)
    created_by = serializers.EmailField(source="created_by.email", read_only=True)
    submitted_by = serializers.EmailField(
        source="submitted_by.email", read_only=True, allow_null=True
    )
    lines = LineRead(many=True, read_only=True)
    decisions = DecisionRead(many=True, read_only=True)
    can_edit = serializers.SerializerMethodField()
    can_submit = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()

    def manager(self, obj):
        return "purchasing.manage" in self.context["grants"] or (
            obj.created_by_id == self.context["actor"].pk
            and "purchasing.create" in self.context["grants"]
        )

    def get_can_edit(self, obj) -> bool:
        return self.manager(obj) and obj.status == "draft" and self.context["enabled"]

    def get_can_submit(self, obj) -> bool:
        return self.get_can_edit(obj)

    def get_can_cancel(self, obj) -> bool:
        return self.manager(obj) and obj.status in {"draft", "submitted"}

    def get_can_decide(self, obj) -> bool:
        actor = self.context["actor"]
        return (
            obj.status == "submitted"
            and "purchasing.approve" in self.context["grants"]
            and actor.pk not in {obj.created_by_id, obj.submitted_by_id}
            and str(actor.pk) in obj.policy_snapshot.get("approver_ids", [])
            and not any(decision.actor_id == actor.pk for decision in obj.decisions.all())
        )

    class Meta:
        model = Requisition
        fields = [
            "id",
            "number",
            "title",
            "purpose",
            "cancellation_reason",
            "needed_by",
            "supplier_id",
            "work_reference_id",
            "status",
            "version",
            "purchase_order_id",
            "policy_snapshot",
            "supplier_snapshot",
            "work_snapshot",
            "created_by",
            "submitted_by",
            "created_at",
            "updated_at",
            "submitted_at",
            "lines",
            "decisions",
            "can_edit",
            "can_submit",
            "can_cancel",
            "can_decide",
        ]
        read_only_fields = fields


def rows(company_id):
    return (
        Requisition.objects.filter(company_id=company_id)
        .select_related("created_by", "submitted_by", "purchase_order")
        .prefetch_related("lines__item", "lines__unit", "decisions__actor")
    )


def read(data, actor, company_id, *, many=False):
    member = require_permission(actor, company_id, "purchasing.read")
    revision = current_revision(member.company)
    return RequisitionRead(
        data,
        many=many,
        context={
            "actor": actor,
            "grants": permissions_for(member),
            "enabled": bool(revision and "purchasing" in revision.payload["modules"]),
        },
    ).data


class PolicyView(TenantAPIView):
    @extend_schema(
        operation_id="requisition_policy_retrieve", responses={200: PolicyEnvelope, **ERRORS}
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.configure")
        policy = ApprovalPolicy.objects.filter(company_id=company_id).first()
        return Response(
            {
                "policy": PolicyRead(policy).data if policy else None,
                "eligible_approvers": EligibleRead(eligible_approvers(company_id), many=True).data,
            }
        )

    @extend_schema(
        operation_id="requisition_policy_update",
        request=PolicyInput,
        responses={200: PolicyRead, **ERRORS},
    )
    def put(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.configure")
        data = PolicyInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = dict(data.validated_data)
        policy = save_policy(
            request.user,
            company_id,
            values["approver_ids"],
            values["required_approvals"],
            values["version"],
        )
        return Response(PolicyRead(policy).data)


class RequisitionSummary(serializers.ModelSerializer):
    created_by = serializers.EmailField(source="created_by.email", read_only=True)

    class Meta:
        model = Requisition
        fields = [
            "id",
            "number",
            "title",
            "status",
            "version",
            "created_by",
            "needed_by",
            "created_at",
        ]
        read_only_fields = fields


class RequisitionQuery(StrictInput, serializers.Serializer):
    orderable = serializers.BooleanField(required=False)
    search = serializers.CharField(max_length=100, required=False, allow_blank=True)
    status = serializers.ChoiceField(choices=Requisition.Status.choices, required=False)
    page = serializers.IntegerField(min_value=1, required=False)


class RequisitionList(TenantAPIView):
    @extend_schema(
        operation_id="requisitions_list",
        parameters=[RequisitionQuery],
        responses={200: page_schema("RequisitionPage", RequisitionSummary), **ERRORS},
    )
    def get(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.read")
        data = RequisitionQuery(data=request.query_params.dict())
        data.is_valid(raise_exception=True)
        records = Requisition.objects.filter(company_id=company_id).select_related("created_by")
        if search := data.validated_data.get("search"):
            records = records.filter(Q(title__icontains=search) | Q(number__icontains=search))
        if status := data.validated_data.get("status"):
            records = records.filter(status=status)
        if data.validated_data.get("orderable"):
            records = records.filter(status="approved", purchase_order__isnull=True)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(records, request)
        return paginator.get_paginated_response(RequisitionSummary(page, many=True).data)

    @extend_schema(
        operation_id="requisitions_create",
        request=CreateInput,
        responses={201: RequisitionRead, 200: RequisitionRead, **ERRORS},
    )
    def post(self, request, company_id):
        require_permission(request.user, company_id, "purchasing.create")
        require_permission(request.user, company_id, "purchasing.read")
        data = CreateInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = dict(data.validated_data)
        token = values.pop("client_token")
        record, created = save_requisition(request.user, company_id, values, client_token=token)
        return Response(
            read(rows(company_id).get(pk=record.pk), request.user, company_id),
            status=201 if created else 200,
        )


class RequisitionDetail(TenantAPIView):
    @extend_schema(operation_id="requisitions_retrieve", responses={200: RequisitionRead, **ERRORS})
    def get(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.read")
        return Response(
            read(get_object_or_404(rows(company_id), pk=record_id), request.user, company_id)
        )

    @extend_schema(
        operation_id="requisitions_update",
        request=UpdateInput,
        responses={200: RequisitionRead, **ERRORS},
    )
    def put(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.read")
        data = UpdateInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = dict(data.validated_data)
        version = values.pop("version")
        record, _ = save_requisition(
            request.user, company_id, values, record_id=record_id, expected_version=version
        )
        return Response(read(rows(company_id).get(pk=record.pk), request.user, company_id))


class SubmitView(TenantAPIView):
    @extend_schema(
        operation_id="requisitions_submit",
        request=VersionInput,
        responses={200: RequisitionRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.read")
        data = VersionInput(data=request.data)
        data.is_valid(raise_exception=True)
        record = submit_requisition(
            request.user, company_id, record_id, data.validated_data["version"]
        )
        return Response(read(rows(company_id).get(pk=record.pk), request.user, company_id))


class DecisionView(TenantAPIView):
    @extend_schema(
        operation_id="requisitions_decide",
        request=DecisionInput,
        responses={200: RequisitionRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.read")
        require_permission(request.user, company_id, "purchasing.approve")
        data = DecisionInput(data=request.data)
        data.is_valid(raise_exception=True)
        record = decide_requisition(
            request.user,
            company_id,
            record_id,
            expected_version=data.validated_data["version"],
            approved=data.validated_data["approved"],
            note=data.validated_data["note"],
        )
        return Response(read(rows(company_id).get(pk=record.pk), request.user, company_id))


class CancelView(TenantAPIView):
    @extend_schema(
        operation_id="requisitions_cancel",
        request=CancelInput,
        responses={200: RequisitionRead, **ERRORS},
    )
    def post(self, request, company_id, record_id):
        require_permission(request.user, company_id, "purchasing.read")
        data = CancelInput(data=request.data)
        data.is_valid(raise_exception=True)
        record = cancel_requisition(
            request.user,
            company_id,
            record_id,
            data.validated_data["version"],
            data.validated_data["note"],
        )
        return Response(read(rows(company_id).get(pk=record.pk), request.user, company_id))
