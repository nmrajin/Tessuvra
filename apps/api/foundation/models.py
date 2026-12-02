import uuid

from django.contrib.auth.base_user import BaseUserManager
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Lower

from .configuration import default_configuration, validate_configuration, validate_timezone
from .tenancy import current_tenant_id


class UserManager(BaseUserManager):
    use_in_migrations = True

    def create_user(self, email, password=None, **extra):
        if not email:
            raise ValueError("Email is required.")
        user = self.model(email=self.normalize_email(email).lower(), **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra):
        extra.setdefault("is_staff", True)
        extra.setdefault("is_superuser", True)
        if not extra["is_staff"] or not extra["is_superuser"]:
            raise ValueError("A superuser must have staff and superuser flags.")
        return self.create_user(email, password, **extra)


class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    username = None
    email = models.EmailField(unique=True)
    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []
    objects = UserManager()

    class Meta:
        constraints = [models.UniqueConstraint(Lower("email"), name="user_email_case_insensitive")]

    def __str__(self):
        return self.email


class Tenant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class TenantMembership(models.Model):
    class Role(models.TextChoices):
        ADMIN = "admin", "Customer administrator"
        MEMBER = "member", "Member"

    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.MEMBER)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["tenant", "user"], name="tenant_member")]


class TenantQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if "tenant" in kwargs or "tenant_id" in kwargs:
            raise ValidationError("Customer ownership cannot be reassigned.")
        return super().update(**kwargs)


class TenantManager(models.Manager.from_queryset(TenantQuerySet)):
    def get_queryset(self):
        queryset = super().get_queryset()
        tenant_id = current_tenant_id()
        return queryset.filter(tenant_id=tenant_id) if tenant_id else queryset.none()

    def bulk_create(self, objs, **kwargs):
        objs = list(objs)
        for obj in objs:
            obj.ensure_tenant()
        return super().bulk_create(objs, **kwargs)


class TenantOwned(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT, editable=False)
    objects = TenantManager()
    # Migration/operator inspection only. PostgreSQL RLS still applies to this manager.
    all_objects = models.Manager()

    class Meta:
        abstract = True

    def ensure_tenant(self):
        tenant_id = current_tenant_id()
        if tenant_id is None:
            raise ValidationError("An authorized customer context is required.")
        if self.tenant_id is None:
            self.tenant_id = tenant_id
        if self.tenant_id != tenant_id:
            raise ValidationError("Customer ownership does not match the active context.")
        if hasattr(self, "company_id") and self.company_id:
            if not Company.objects.filter(pk=self.company_id).exists():
                raise ValidationError("Company not found in the active customer account.")
        if getattr(self, "custom_role_id", None):
            if not CompanyRole.objects.filter(
                pk=self.custom_role_id, company_id=self.company_id
            ).exists():
                raise ValidationError("Role does not belong to this company.")
            if self.role == "admin":
                raise ValidationError("Administrators use the built-in full-access role.")
        if not self._state.adding and not type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError("Record not found in the active customer account.")

    def clean(self):
        super().clean()
        self.ensure_tenant()

    def save(self, *args, **kwargs):
        self.ensure_tenant()
        return super().save(*args, **kwargs)


class Company(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    slug = models.SlugField()
    currency = models.CharField(max_length=3, default="BDT")
    timezone = models.CharField(max_length=64, default="Asia/Dhaka", validators=[validate_timezone])
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["tenant", "slug"], name="tenant_company_slug"),
            models.UniqueConstraint(fields=["id", "tenant"], name="company_tenant_identity"),
        ]

    def __str__(self):
        return self.name


class Membership(TenantOwned):
    class Role(models.TextChoices):
        ADMIN = "admin", "Company administrator"
        MEMBER = "member", "Member"

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    company = models.ForeignKey(Company, on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.MEMBER)
    is_active = models.BooleanField(default=True)
    custom_role = models.ForeignKey("CompanyRole", null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "company"], name="one_membership")]


class CompanyRole(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.CASCADE)
    name = models.CharField(max_length=80)
    permissions = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["company", "name"], name="company_role_name"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="role_scope_identity"),
        ]

    def __str__(self):
        return self.name


class Invitation(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    email = models.EmailField()
    role = models.CharField(max_length=10, choices=Membership.Role.choices, default="member")
    custom_role = models.ForeignKey(CompanyRole, null=True, blank=True, on_delete=models.PROTECT)
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class UserSecurity(models.Model):
    """Identity control plane; never exposed through model admin or generic serializers."""

    user = models.OneToOneField(User, primary_key=True, on_delete=models.CASCADE)
    secret = models.TextField(blank=True)
    pending_secret = models.TextField(blank=True)
    pending_expires_at = models.DateTimeField(null=True)
    confirmed_at = models.DateTimeField(null=True)
    last_counter = models.BigIntegerField(default=-1)
    recovery_hashes = models.JSONField(default=list)
    failures = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True)
    version = models.PositiveIntegerField(default=0)


class LoginBucket(models.Model):
    """Pseudonymous identity-level login limits, shared across application workers."""

    key = models.CharField(primary_key=True, max_length=64)
    failures = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)


class AccountEvent(models.Model):
    """Personal security history. Global per person: no tenant or company ownership."""

    class Kind(models.TextChoices):
        LOGIN_SUCCEEDED = "login_succeeded", "Signed in"
        LOGIN_FAILED = "login_failed", "Sign-in failed"
        MFA_FAILED = "mfa_failed", "Authenticator code failed"
        RECOVERY_CODE_USED = "recovery_code_used", "Recovery code used"
        LOGOUT = "logout", "Signed out"
        PASSWORD_CHANGED = "password_changed", "Password changed"
        PASSWORD_RESET_COMPLETED = "password_reset_completed", "Password reset completed"
        MFA_ENABLED = "mfa_enabled", "Authenticator enabled"
        MFA_DISABLED = "mfa_disabled", "Authenticator disabled"
        INVITATION_ACCEPTED = "invitation_accepted", "Invitation accepted"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="account_events")
    kind = models.CharField(max_length=30, choices=Kind.choices)
    occurred_at = models.DateTimeField(auto_now_add=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-occurred_at", "-id"]
        indexes = [
            models.Index(fields=["user", "-occurred_at"], name="account_event_user_time"),
            models.Index(fields=["occurred_at"], name="account_event_time"),
        ]

    def __str__(self):
        return f"{self.kind} · {self.user_id}"


class PasswordResetRequest(models.Model):
    """Short-lived encrypted identity email requests. No reset token is persisted."""

    deployment = models.CharField(max_length=36)
    encrypted_email = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    due_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=["deployment", "due_at"], name="reset_queue_due")]


class ConfigurationRevision(TenantOwned):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    base_version = models.PositiveIntegerField(default=0)
    payload = models.JSONField(default=default_configuration, validators=[validate_configuration])
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="configuration_drafts"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    published_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="configuration_publications",
    )
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(fields=["company", "version"], name="company_revision")
        ]

    def __str__(self):
        return f"{self.company} · revision {self.version} ({self.status})"


class WorkReference(TenantOwned):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    code = models.CharField(max_length=32)
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True, max_length=2000)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["company", "code"], name="company_work_code"),
            models.UniqueConstraint(fields=["id", "company", "tenant"], name="work_scope_identity"),
        ]

    def __str__(self):
        return f"{self.code} · {self.title}"


class AuditEvent(TenantOwned):
    company = models.ForeignKey(Company, on_delete=models.PROTECT)
    actor = models.ForeignKey(User, on_delete=models.PROTECT)
    action = models.CharField(max_length=60)
    object_id = models.CharField(max_length=64)
    metadata = models.JSONField(default=dict)
    occurred_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-occurred_at"]
