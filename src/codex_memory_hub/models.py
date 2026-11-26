from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal
import re
from urllib.parse import parse_qsl, urlparse

from pydantic import BaseModel, Field, field_validator, model_validator


MemoryKind = Literal["fact", "decision", "procedure", "preference", "lesson", "note", "evidence", "outcome"]
MemoryStatus = Literal["active", "unverified", "confirmed", "superseded", "archived"]
TaskStatus = Literal["backlog", "ready", "in_progress", "blocked", "done", "cancelled"]
WorkItemType = Literal["task", "epic", "milestone"]
ResourceKind = Literal["document", "repository", "url", "artifact", "reference"]
PrincipalRef = str


def _validate_timestamp(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
OrganizationRole = Literal["admin", "member", "auditor"]
TeamRole = Literal["manager", "member"]
ProjectRole = Literal["project_admin", "editor", "reviewer", "viewer", "auditor"]


class RegisterRequest(BaseModel):
    username: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,31}$")
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(min_length=1, max_length=100)
    organization_name: str = Field(min_length=1, max_length=120)
    project_name: str = Field(default="My project", min_length=1, max_length=120)
    email: str | None = Field(default=None, min_length=3, max_length=254)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        return value.lower()

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str | None) -> str | None:
        return normalize_email(value) if value else None


def normalize_email(value: str) -> str:
    normalized = value.strip().lower()
    if len(normalized) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", normalized):
        raise ValueError("email address is invalid")
    return normalized


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128)


class EmailCodeRequest(BaseModel):
    email: str | None = Field(default=None, min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return normalize_email(value)


class EmailCodeVerify(EmailCodeRequest):
    challenge_id: str = Field(min_length=20, max_length=100)
    code: str = Field(pattern=r"^\d{6}$")


class InviteCreate(BaseModel):
    role: OrganizationRole = "member"
    ttl_days: int = Field(default=7, ge=1, le=30)
    max_uses: int = Field(default=1, ge=1, le=100)


class InviteAccept(BaseModel):
    code: str = Field(min_length=20, max_length=300)


class ProjectInviteCreate(BaseModel):
    email: str | None = Field(default=None, min_length=3, max_length=254)
    project_role: ProjectRole = "editor"
    ttl_days: int = Field(default=7, ge=1, le=30)

    @field_validator("email")
    @classmethod
    def normalize_recipient_email(cls, value: str | None) -> str | None:
        return normalize_email(value) if value else None


class ProjectInviteSecret(BaseModel):
    secret: str = Field(min_length=32, max_length=300)


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class PasswordResetComplete(BaseModel):
    token: str = Field(min_length=20, max_length=300)
    new_password: str = Field(min_length=8, max_length=128)


class BootstrapRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    project_name: str = Field(default="My project", min_length=1, max_length=120)
    project_slug: str = Field(default="default", pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=lambda: ["memory:read", "memory:write", "tasks:read", "tasks:write", "feedback:write"], min_length=1)
    expires_at: str | None = None
    project: str | None = Field(default=None, max_length=100)
    subject_ref: str | None = Field(default=None, max_length=240)
    user_id: str | None = None

    @field_validator("expires_at")
    @classmethod
    def validate_expiry(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("expires_at must be an ISO 8601 timestamp") from exc
        if parsed.tzinfo is None:
            raise ValueError("expires_at must include a timezone")
        parsed = parsed.astimezone(timezone.utc)
        if parsed <= datetime.now(timezone.utc):
            raise ValueError("expires_at must be in the future")
        return parsed.isoformat().replace("+00:00", "Z")


class DevicePairingCreate(BaseModel):
    user_id: str | None = None
    project: str = Field(min_length=1, max_length=100, description="Authorized project ID (recommended), or an unambiguous legacy slug.")
    name: str = Field(min_length=1, max_length=100)
    harness: Literal["codex", "claude-code", "hermes"]
    subject_ref: str = Field(min_length=2, max_length=240, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]+$")
    scopes: list[str] = Field(default_factory=lambda: ["memory:read", "memory:write", "tasks:read", "tasks:write", "feedback:write"], min_length=1)
    ttl_minutes: int = Field(default=10, ge=2, le=30)
    auto_discover: bool = Field(default=False, description="Resolve an authorized repository match or automatically create an owner-only project; ask only for ambiguous matches.")


class DevicePairingExchange(BaseModel):
    code: str = Field(min_length=20, max_length=300)
    repository_name: str | None = Field(default=None, min_length=1, max_length=120)
    repository_remote: str | None = Field(default=None, max_length=500)
    selected_project: str | None = Field(default=None, max_length=100)
    create_project: bool = Field(default=False, description="Explicit creation when repository matches are ambiguous; unknown repositories are created automatically in discovery mode.")


class DeviceRefresh(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=300)


class AgentProfileCreate(BaseModel):
    agent_ref: str = Field(min_length=2, max_length=240, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]+$")
    name: str = Field(min_length=1, max_length=120)
    role: str = Field(default="", max_length=240)
    capabilities: list[str] = Field(default_factory=list, max_length=100)
    working_contract: str = Field(default="", max_length=10_000)

    @field_validator("capabilities")
    @classmethod
    def validate_capabilities(cls, values: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]{0,119}", value) for value in values):
            raise ValueError("capabilities must use lowercase stable identifiers")
        return list(dict.fromkeys(values))


class AgentProfileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    role: str | None = Field(default=None, max_length=240)
    capabilities: list[str] | None = Field(default=None, max_length=100)
    working_contract: str | None = Field(default=None, max_length=10_000)
    status: Literal["active", "paused", "archived"] | None = None
    expected_version: int = Field(ge=1)

    @field_validator("capabilities")
    @classmethod
    def validate_capabilities(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]{0,119}", value) for value in values):
            raise ValueError("capabilities must use lowercase stable identifiers")
        return list(dict.fromkeys(values))


class AgentProjectBindingCreate(BaseModel):
    project: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=lambda: ["memory:read", "tasks:read"])

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, values: list[str]) -> list[str]:
        if not values or any(value not in {"memory:read", "memory:write", "tasks:read", "tasks:write", "feedback:write"} for value in values):
            raise ValueError("binding scopes must be non-empty project client scopes")
        return list(dict.fromkeys(values))


class RepositoryBindingCreate(BaseModel):
    remote_locator: str | None = Field(default=None, max_length=500)
    root_alias: str | None = Field(default=None, max_length=240)

    @model_validator(mode="after")
    def require_locator(self):
        if not (self.remote_locator or self.root_alias):
            raise ValueError("remote_locator or root_alias is required")
        return self


class WorkspacePolicyCreate(BaseModel):
    policy_key: str = Field(min_length=2, max_length=120, pattern=r"^[a-z0-9][a-z0-9._:/-]+$")
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=10_000)
    priority: int = Field(default=100, ge=0, le=1000)


class AgentRelationshipCreate(BaseModel):
    from_agent_ref: str = Field(min_length=2, max_length=240)
    to_agent_ref: str = Field(min_length=2, max_length=240)
    relationship_type: Literal["collaborates", "delegates_to", "reviews", "depends_on"]
    working_agreement: str = Field(default="", max_length=4000)


class CrossProjectHandoffCreate(BaseModel):
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    target_project: str = Field(min_length=1, max_length=100)
    to_agent_ref: str = Field(min_length=2, max_length=240)
    subject: str = Field(min_length=1, max_length=240)
    context: str = Field(default="", max_length=10_000)
    expected_output: str = Field(default="", max_length=4000)
    due_at: str | None = None
    expires_at: str | None = None


class CrossProjectHandoffTransition(BaseModel):
    action: Literal["acknowledge", "complete", "decline", "cancel"]
    response: str = Field(default="", max_length=10_000)
    expected_version: int = Field(ge=1)
    target_task: str | None = Field(default=None, max_length=100)


class AgentMessageCreate(BaseModel):
    to_agent_ref: str = Field(min_length=2, max_length=240)
    kind: Literal["note", "update", "question", "reply"] = "note"
    subject: str = Field(default="", max_length=240)
    body: str = Field(min_length=1, max_length=4000)
    expires_at: str | None = None
    reply_to: str | None = Field(default=None, max_length=100)


class AgentMessageTransition(BaseModel):
    status: Literal["read", "archived"]


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    instructions: str = Field(default="", max_length=10_000)
    organization: str | None = Field(default=None, max_length=100)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    instructions: str | None = Field(default=None, max_length=10_000)
    status: Literal["active", "archived"] | None = None
    change_reason: str = Field(default="", max_length=1_000)


class ProjectMilestoneCreate(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(default="", max_length=5_000)


class RevisionRestore(BaseModel):
    revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=1_000)
    expected_version: int | None = Field(default=None, ge=1)


class MemoryCreate(BaseModel):
    context_tier: Literal['auto', 'cold'] = 'auto'
    protected: bool = False
    cool_after_days: int = Field(default=90, ge=0, le=3650)
    valid_until: str | None = None
    review_after: str | None = None

    @field_validator('valid_until', 'review_after')
    @classmethod
    def memory_timestamp(cls, value):
        return _validate_timestamp(value, 'memory deadline')

    kind: MemoryKind = "note"
    title: str = Field(min_length=1, max_length=240)
    body: str = Field(min_length=1, max_length=50_000)
    status: MemoryStatus = "active"
    confidence: float = Field(default=0.5, ge=0, le=1)
    source_ref: str | None = Field(default=None, max_length=2_000)
    tags: list[str] = Field(default_factory=list, max_length=30)
    subject_key: str | None = Field(default=None, min_length=3, max_length=160, pattern=r"^[a-z0-9][a-z0-9._/-]*$")


class MemoryUpdate(BaseModel):
    context_tier: Literal['auto', 'cold'] | None = None
    protected: bool | None = None
    cool_after_days: int | None = Field(default=None, ge=0, le=3650)
    title: str | None = Field(default=None, min_length=1, max_length=240)
    body: str | None = Field(default=None, min_length=1, max_length=50_000)
    status: MemoryStatus | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    source_ref: str | None = Field(default=None, max_length=2_000)
    tags: list[str] | None = Field(default=None, max_length=30)
    subject_key: str | None = Field(default=None, min_length=3, max_length=160, pattern=r"^[a-z0-9][a-z0-9._/-]*$")
    expected_version: int | None = Field(default=None, ge=1)


class MemorySupersede(MemoryCreate):
    kind: MemoryKind = "decision"
    status: Literal["active", "confirmed"] = "confirmed"
    confidence: float = Field(default=1.0, ge=0, le=1)
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=1_000)


class MemorySubjectSuggest(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    body: str = Field(default="", max_length=50_000)
    kind: MemoryKind = "note"
    tags: list[str] = Field(default_factory=list, max_length=30)


class ResourceCreate(BaseModel):
    kind: ResourceKind = "document"
    title: str = Field(min_length=1, max_length=240)
    locator: str = Field(min_length=1, max_length=2_000)
    l0_abstract: str = Field(min_length=1, max_length=1_000)
    l1_overview: str = Field(default="", max_length=10_000)
    fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    metadata: dict = Field(default_factory=dict)

    @field_validator("locator")
    @classmethod
    def safe_locator(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith(("repo:", "https://")):
            if value.startswith(("/", "~")) or ".." in value.replace("\\", "/").split("/"):
                raise ValueError("local locator must be a repository-relative path")
            value = f"repo:{value.removeprefix('./')}"
        if "\n" in value or "\r" in value or "@" in value.split("//", 1)[-1].split("/", 1)[0]:
            raise ValueError("locator must not contain credentials or control characters")
        if not (value.startswith("repo:") or value.startswith("https://")):
            raise ValueError("locator must use repo: or https://")
        if value.startswith("https://"):
            sensitive = {"token", "access_token", "api_key", "apikey", "key", "secret", "signature", "sig", "password"}
            if any(name.lower() in sensitive for name, _ in parse_qsl(urlparse(value).query, keep_blank_values=True)):
                raise ValueError("locator must not contain credential-bearing query parameters")
        return value


class ResourceUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    l0_abstract: str | None = Field(default=None, min_length=1, max_length=1_000)
    l1_overview: str | None = Field(default=None, max_length=10_000)
    status: Literal["active", "stale", "archived"] | None = None
    fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    metadata: dict | None = None
    expected_version: int | None = Field(default=None, ge=1)


class ResourceFreshnessObserve(BaseModel):
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_version: int = Field(ge=1)
    check_interval_hours: int | None = Field(default=None, ge=1, le=8760)


class DocumentNodeCreate(BaseModel):
    kind: Literal["folder", "page"]
    title: str = Field(min_length=1, max_length=240)
    parent_id: str | None = Field(default=None, max_length=100)
    content: str = Field(default="", max_length=12_000)
    summary: str = Field(default="", max_length=1_000)
    position: float = 1000
    work_item: str | None = Field(default=None, max_length=100)
    aliases: list[str] = Field(default_factory=list, max_length=30)
    properties: dict[str, str | int | float | bool | None] = Field(default_factory=dict)

    @field_validator("properties")
    @classmethod
    def documentation_properties(cls, value):
        from .documentation import validated_properties
        if len(value) > 30 or any(len(str(v)) > 2000 for v in value.values()):
            raise ValueError("document properties exceed bounds")
        return validated_properties(value)

    @model_validator(mode="after")
    def folder_has_no_content(self):
        if self.kind == "folder" and self.content.strip():
            raise ValueError("folders cannot contain Markdown content")
        return self


class DocumentNodeUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    parent_id: str | None = Field(default=None, max_length=100)
    content: str | None = Field(default=None, max_length=12_000)
    summary: str | None = Field(default=None, max_length=1_000)
    position: float | None = None
    work_item: str | None = Field(default=None, max_length=100)
    status: Literal["active", "archived"] | None = None
    aliases: list[str] | None = Field(default=None, max_length=30)
    properties: dict[str, str | int | float | bool | None] | None = None
    change_reason: str = Field(default="", max_length=1_000)
    expected_version: int = Field(ge=1)

    @field_validator("properties")
    @classmethod
    def documentation_properties(cls, value):
        return DocumentNodeCreate.documentation_properties(value) if value is not None else value


class MarkdownFile(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    content: str = Field(max_length=12_000)
    fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class MarkdownImportRequest(BaseModel):
    root: str = Field(default="docs", min_length=1, max_length=200)
    files: list[MarkdownFile] = Field(min_length=1, max_length=200)
    apply_paths: list[str] = Field(default_factory=list, max_length=200)


class TrashRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1_000)
    expected_version: int | None = Field(default=None, ge=1)


class RestoreRequest(BaseModel):
    expected_version: int | None = Field(default=None, ge=1)


class EdgeCreate(BaseModel):
    from_memory_id: str
    to_memory_id: str
    relation: Literal["supports", "contradicts", "supersedes", "depends_on", "resulted_in", "applies_to", "related_to"]


class DefectDetails(BaseModel):
    severity: Literal["low", "medium", "high", "critical"] = "medium"
    observed_behavior: str = Field(min_length=1, max_length=10_000)
    expected_behavior: str = Field(min_length=1, max_length=10_000)
    reproduction_steps: list[str] = Field(min_length=1, max_length=50)
    environment: str = Field(default="", max_length=2_000)
    affected_version: str = Field(default="", max_length=240)
    source_ref: str | None = Field(default=None, max_length=2_000)

    @field_validator("source_ref")
    @classmethod
    def validate_source_ref(cls, value: str | None) -> str | None:
        if value and ("\n" in value or "\r" in value or not value.startswith(("repo:", "git:", "https://"))):
            raise ValueError("defect source_ref must use repo:, git: or https://")
        return value


class ChecklistItem(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    done: bool = False


class CardProperty(BaseModel):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[^\r\n]+$")
    value: str | float | bool | None = Field(default=None)

    @field_validator("value")
    @classmethod
    def bound_text_value(cls, value):
        if isinstance(value, str) and len(value) > 2_000:
            raise ValueError("card property text is too long")
        return value


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(default="", max_length=30_000)
    status: TaskStatus = "backlog"
    priority: int = Field(default=2, ge=0, le=4)
    next_step: str = Field(default="", max_length=5_000)
    type: WorkItemType = "task"
    parent: str | None = None
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=100)
    labels: list[str] = Field(default_factory=list, max_length=20)
    checklist: list[ChecklistItem] = Field(default_factory=list, max_length=100)
    properties: list[CardProperty] = Field(default_factory=list, max_length=30)
    related_tasks: list[str] = Field(default_factory=list, max_length=50)
    duplicate_of: str | None = Field(default=None, max_length=100)
    resource_ids: list[str] = Field(default_factory=list, max_length=50)
    dependencies: list[str] = Field(default_factory=list, max_length=100)
    assignee_ref: PrincipalRef | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{1,239}$")
    watchers: list[PrincipalRef] = Field(default_factory=list, max_length=100)
    due_at: str | None = None
    work_kind: Literal["research", "specification", "implementation", "verification", "operations", "defect"] | None = None
    domains: list[Literal["product", "design", "security", "architecture", "infrastructure", "data", "backend", "frontend", "qa", "docs", "release", "other"]] = Field(default_factory=list, max_length=20)
    defect: DefectDetails | None = None

    @model_validator(mode="after")
    def validate_defect(self):
        if self.work_kind == "defect" and self.defect is None:
            raise ValueError("defect work items require structured defect details")
        if self.work_kind != "defect" and self.defect is not None:
            raise ValueError("defect details are only valid for defect work items")
        return self

    @field_validator("due_at")
    @classmethod
    def validate_due_at(cls, value: str | None) -> str | None:
        return _validate_timestamp(value, "due_at")

    @field_validator("watchers")
    @classmethod
    def validate_watchers(cls, values: list[str]) -> list[str]:
        pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{1,239}$")
        if any(not pattern.fullmatch(value) for value in values):
            raise ValueError("watchers must contain safe principal references")
        return list(dict.fromkeys(values))


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    description: str | None = Field(default=None, max_length=30_000)
    status: TaskStatus | None = None
    priority: int | None = Field(default=None, ge=0, le=4)
    position: float | None = None
    progress_summary: str | None = Field(default=None, max_length=10_000)
    next_step: str | None = Field(default=None, max_length=5_000)
    result_summary: str | None = Field(default=None, max_length=10_000)
    expected_version: int | None = Field(default=None, ge=1)
    type: WorkItemType | None = None
    parent: str | None = None
    acceptance_criteria: list[str] | None = Field(default=None, max_length=100)
    labels: list[str] | None = Field(default=None, max_length=20)
    checklist: list[ChecklistItem] | None = Field(default=None, max_length=100)
    properties: list[CardProperty] | None = Field(default=None, max_length=30)
    related_tasks: list[str] | None = Field(default=None, max_length=50)
    duplicate_of: str | None = Field(default=None, max_length=100)
    resource_ids: list[str] | None = Field(default=None, max_length=50)
    dependencies: list[str] | None = Field(default=None, max_length=100)
    assignee_ref: PrincipalRef | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{1,239}$")
    watchers: list[PrincipalRef] | None = Field(default=None, max_length=100)
    due_at: str | None = None
    work_kind: Literal["research", "specification", "implementation", "verification", "operations", "defect"] | None = None
    domains: list[Literal["product", "design", "security", "architecture", "infrastructure", "data", "backend", "frontend", "qa", "docs", "release", "other"]] | None = Field(default=None, max_length=20)
    defect: DefectDetails | None = None
    change_reason: str = Field(default="", max_length=1_000)

    @field_validator("due_at")
    @classmethod
    def validate_due_at(cls, value: str | None) -> str | None:
        return _validate_timestamp(value, "due_at")

    @field_validator("watchers")
    @classmethod
    def validate_watchers(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{1,239}$")
        if any(not pattern.fullmatch(value) for value in values):
            raise ValueError("watchers must contain safe principal references")
        return list(dict.fromkeys(values))


class ArtifactReference(BaseModel):
    resource_id: str | None = Field(default=None, min_length=1, max_length=100)
    role: str = Field(default="deliverable", min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_-]*$")
    title: str | None = Field(default=None, min_length=1, max_length=240)
    ref: str | None = Field(default=None, min_length=1, max_length=2_000)

    @model_validator(mode="before")
    @classmethod
    def accept_locator_alias(cls, value):
        if isinstance(value, dict) and value.get("locator") and not value.get("ref"):
            return {**value, "ref": value["locator"]}
        return value

    @model_validator(mode="after")
    def exactly_one_reference(self):
        if (self.resource_id is None) == (self.ref is None):
            raise ValueError("artifact requires exactly one resource_id or legacy ref")
        if self.ref is not None:
            if "\n" in self.ref or "\r" in self.ref or not self.ref.startswith(("repo:", "git:", "https://")):
                raise ValueError("legacy artifact ref must use repo:, git: or https://")
            if self.ref.startswith("https://"):
                sensitive = {"token", "access_token", "api_key", "apikey", "key", "secret", "signature", "sig", "password"}
                if any(name.lower() in sensitive for name, _ in parse_qsl(urlparse(self.ref).query, keep_blank_values=True)):
                    raise ValueError("artifact ref must not contain credential-bearing query parameters")
        return self


class DocumentationRevisionRef(BaseModel):
    node_id: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=1)


class DocumentationReview(BaseModel):
    status: Literal["updated", "none", "deferred"]
    reason: str = Field(min_length=1, max_length=1000)
    pages: list[DocumentationRevisionRef] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def consistent_result(self):
        if self.status == "updated" and not self.pages:
            raise ValueError("updated documentation requires page revisions")
        if self.status == "none" and self.pages:
            raise ValueError("no documentation impact cannot include changed pages")
        return self


class WorkItemCloseout(BaseModel):
    intent: str = Field(min_length=1, max_length=10_000)
    result: str = Field(min_length=1, max_length=20_000)
    went_well: list[str] = Field(default_factory=list, max_length=100)
    problems: list[str] = Field(default_factory=list, max_length=100)
    rejected_options: list[dict] = Field(default_factory=list, max_length=100)
    decisions: list[dict] = Field(default_factory=list, max_length=100)
    artifacts: list[ArtifactReference] = Field(default_factory=list, max_length=200)
    proposed_lessons: list[str] = Field(default_factory=list, max_length=10)
    next_actions: list[str] = Field(default_factory=list, max_length=100)
    expected_version: int | None = Field(default=None, ge=1)
    change_reason: str = Field(default="", max_length=1_000)
    documentation_review: DocumentationReview | None = None

    @model_validator(mode="after")
    def deferred_documentation_has_next_action(self):
        if self.documentation_review and self.documentation_review.status == "deferred" and not self.next_actions:
            raise ValueError("deferred documentation requires an explicit next action")
        return self


class LessonProposalReview(BaseModel):
    decision: Literal["accept", "reject"]
    title: str | None = Field(default=None, min_length=1, max_length=240)
    body: str | None = Field(default=None, min_length=1, max_length=50_000)
    review_note: str = Field(default="", max_length=10_000)



class ActivityCreate(BaseModel):
    object_type: Literal["project", "work_item", "run", "checkpoint", "decision", "resource"]
    object_ref: str
    event_type: Literal["comment", "progress", "decision", "approval", "artifact", "blocked", "unblocked"]
    body: str = Field(min_length=1, max_length=20_000)
    metadata: dict = Field(default_factory=dict)


class CoordinationRequestCreate(BaseModel):
    request_type: Literal["question", "action", "approval", "review"]
    to_principal: PrincipalRef = Field(min_length=2, max_length=240)
    on_behalf_of: PrincipalRef | None = Field(default=None, min_length=2, max_length=240)
    task: str | None = Field(default=None, min_length=1, max_length=240)
    subject: str = Field(min_length=1, max_length=240)
    context: str = Field(default="", max_length=10_000)
    expected_response: str = Field(default="", max_length=2_000)
    due_at: str | None = None
    expires_at: str | None = None
    domain: Literal["general", "product", "design", "security", "architecture", "infrastructure", "quality", "business", "legal", "other"] = "general"
    blocking: bool = True

    @field_validator("to_principal", "on_behalf_of")
    @classmethod
    def validate_principal(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{1,239}", value):
            raise ValueError("principal reference must use safe characters")
        return value

    @field_validator("due_at", "expires_at")
    @classmethod
    def validate_time(cls, value: str | None, info) -> str | None:
        return _validate_timestamp(value, info.field_name)


class CoordinationRequestTransition(BaseModel):
    action: Literal["acknowledge", "answer", "resolve", "cancel"]
    response: str = Field(default="", max_length=20_000)
    expected_version: int | None = Field(default=None, ge=1)
    decision: Literal["approved", "changes_requested", "rejected", "answered"] | None = None

    @model_validator(mode="after")
    def require_answer(self):
        if self.action == "answer" and not self.response.strip():
            raise ValueError("response is required when answering")
        if self.decision is not None and self.action != "answer":
            raise ValueError("decision is only valid when answering")
        return self


class PlanChange(BaseModel):
    change_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
    operation: Literal["create", "update"]
    task: str | None = Field(default=None, max_length=240)
    base_version: int | None = Field(default=None, ge=1)
    fields: dict = Field(default_factory=dict)
    rationale: str = Field(min_length=1, max_length=5_000)

    @model_validator(mode="after")
    def validate_target(self):
        if self.operation == "update" and (not self.task or self.base_version is None):
            raise ValueError("update changes require task and base_version")
        if self.operation == "create" and self.task is not None:
            raise ValueError("create changes cannot reference an existing task")
        allowed = {"title", "description", "status", "priority", "position", "next_step", "type", "parent", "acceptance_criteria", "dependencies", "assignee_ref", "watchers", "due_at", "work_kind", "domains", "defect", "labels", "checklist", "properties", "related_tasks", "duplicate_of", "resource_ids"}
        if not self.fields or set(self.fields) - allowed:
            raise ValueError("plan change contains empty or unsupported fields")
        if self.operation == "create":
            TaskCreate.model_validate(self.fields)
        else:
            TaskUpdate.model_validate(self.fields)
        return self


class PlanProposalCreate(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    goal: str = Field(min_length=1, max_length=10_000)
    horizon_start: str | None = None
    horizon_end: str | None = None
    assumptions: list[str] = Field(default_factory=list, max_length=100)
    changes: list[PlanChange] = Field(min_length=1, max_length=100)

    @field_validator("horizon_start", "horizon_end")
    @classmethod
    def validate_horizon(cls, value: str | None, info) -> str | None:
        return _validate_timestamp(value, info.field_name)


class PlanProposalDecision(BaseModel):
    action: Literal["apply", "reject"]
    selected_change_ids: list[str] | None = Field(default=None, max_length=100)
    note: str = Field(default="", max_length=10_000)
    expected_version: int | None = Field(default=None, ge=1)


class ProductFeedbackCreate(BaseModel):
    category: Literal["bug", "improvement", "idea", "documentation"]
    component: Literal["mcp", "api", "web", "storage", "auth", "deployment", "documentation", "other"] = "other"
    severity: Literal["low", "medium", "high", "critical"] = "medium"
    summary: str = Field(min_length=1, max_length=240)
    details: str = Field(min_length=1, max_length=5_000)
    reproduction_steps: list[str] = Field(default_factory=list, max_length=20)
    expected_behavior: str = Field(default="", max_length=2_000)
    client_version: str = Field(default="", max_length=120)
    source_ref: str | None = Field(default=None, max_length=2_000)

    @field_validator("source_ref")
    @classmethod
    def safe_feedback_source(cls, value: str | None) -> str | None:
        if value and ("\n" in value or "\r" in value or not value.startswith(("repo:", "git:", "https://"))):
            raise ValueError("feedback source_ref must use repo:, git: or https://")
        return value


class ProductFeedbackTriage(BaseModel):
    status: Literal["new", "acknowledged", "planned", "resolved", "declined"]
    operator_note: str = Field(default="", max_length=5_000)
    expected_version: int = Field(ge=1)


class OrganizationUserCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: OrganizationRole = "member"


class OrganizationCreate(BaseModel):
    slug: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    name: str = Field(min_length=1, max_length=120)


class TeamCreate(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    name: str = Field(min_length=1, max_length=120)


class TeamMemberCreate(BaseModel):
    user_id: str
    role: TeamRole = "member"


class ProjectGrantCreate(BaseModel):
    user_id: str | None = None
    team_id: str | None = None
    role: ProjectRole

    @model_validator(mode="after")
    def validate_subject(self):
        if (self.user_id is None) == (self.team_id is None):
            raise ValueError("exactly one of user_id or team_id is required")
        return self


class ContextRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2_000)
    memory_limit: int = Field(default=8, ge=1, le=30)
    task_limit: int = Field(default=8, ge=1, le=30)


class RunStart(BaseModel):
    model_config = {"extra": "forbid"}
    task: str | None = None
    harness: str = Field(min_length=1, max_length=100)
    metadata: dict = Field(default_factory=dict)
    lease_seconds: int = Field(default=7200, ge=300, le=86400)


class RunFinish(BaseModel):
    status: Literal["completed", "failed", "cancelled"] = "completed"


class RunRelease(BaseModel):
    task: str = Field(min_length=1, max_length=200)
    expected_heartbeat_at: str | None = Field(..., max_length=100)
    confirm_stopped: Literal[True]
    reason: str = Field(min_length=5, max_length=500)


class RunHeartbeat(BaseModel):
    lease_seconds: int = Field(default=7200, ge=300, le=86400)


class CheckpointCreate(BaseModel):
    run_id: str
    task: str | None = None
    sequence: int = Field(ge=1)
    trigger: Literal["manual", "context_threshold", "milestone", "handoff", "pre_compaction"] = "manual"
    context_usage: dict = Field(default_factory=dict)
    current_goal: str = Field(min_length=1, max_length=10_000)
    next_action: str = Field(min_length=1, max_length=5_000)
    constraints: list[str] = Field(default_factory=list, max_length=100)
    task_tree: list[dict] = Field(default_factory=list, max_length=200)
    current_work: str = Field(default="", max_length=20_000)
    touched_resources: list[dict | str] = Field(
        default_factory=list, max_length=200,
        description='Touched resource objects or path strings. Strings are stored as {"path": value}; objects retain their metadata. No files are read.',
        examples=[["src/app.py", {"path": "docs/usage.md", "change": "updated"}]],
    )
    discovered_relations: list[dict] = Field(default_factory=list, max_length=200)
    errors_and_fixes: list[dict] = Field(default_factory=list, max_length=200)
    runtime_state: dict = Field(default_factory=dict)
    architecture_decisions: list[dict] = Field(default_factory=list, max_length=100)
    notes: str = Field(default="", max_length=20_000)
    source_event_cursor: str | None = Field(default=None, max_length=240)

    @field_validator("touched_resources")
    @classmethod
    def normalize_touched_resources(cls, values: list[dict | str]) -> list[dict]:
        return [{"path": value} if isinstance(value, str) else value for value in values]


class ContextPacketRequest(BaseModel):
    query: str = Field(default="current work", min_length=1, max_length=2_000)
    focus_task: str | None = None
    run_id: str | None = None
    memory_limit: int = Field(default=8, ge=1, le=30)
    task_limit: int = Field(default=8, ge=1, le=30)
    activity_limit: int = Field(default=12, ge=1, le=50)
    resource_limit: int = Field(default=6, ge=1, le=30)
    max_chars: int = Field(default=12_000, ge=4_000, le=50_000)
