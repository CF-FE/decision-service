import json
from ipaddress import IPv4Address, IPv4Network
import os
import re
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, AnyHttpUrl, AwareDatetime, BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, StrictBool, StringConstraints, field_validator, model_validator

from .t5_policy import INSTANCE_PATTERN
from .workspace_directory import load_appointments, load_directory, project_uuid

Name = Annotated[str, StringConstraints(min_length=1, strip_whitespace=False, pattern=r"\S")]
ApprovalPermission = Literal["approval_open", "approval_attest", "approval_read"]
ApprovalGrants = Annotated[list[ApprovalPermission], Field(min_length=1)]
ApprovalRequestID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")]
ApprovalScope = Annotated[str, StringConstraints(min_length=1, max_length=8192, pattern=r"\S")]
V2Permission = Literal[
    "register", "read", "review", "audit", "curate",
    ApprovalPermission,
]
PRIVATE_OAUTH_PREFIX = "decision-private-"


class Caller(BaseModel):
    model_config = ConfigDict(extra="forbid")
    caller_scope: Name
    project_ids: list[Name]
    bank_ids: list[Name]
    v1_enabled: bool = True
    v2_grants: dict[Name, list[V2Permission]] = Field(default_factory=dict)
    _oauth_principal: str | None = PrivateAttr(default=None)
    _oauth_client_id: str | None = PrivateAttr(default=None)
    _program_authenticated: bool = PrivateAttr(default=False)

    @model_validator(mode="after")
    def validate_projects(self) -> Self:
        if set(self.v2_grants) - set(self.project_ids):
            raise ValueError("v2 grants require an existing project grant")
        return self


class HindsightOutcomeSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: Name
    caller_scope: Name
    webhook_secret: SecretStr = Field(min_length=32)
    producer_secret: SecretStr = Field(min_length=32)


class ConfidentialOAuthClient(BaseModel):
    model_config = ConfigDict(extra="forbid")

    github_principal: Annotated[str, StringConstraints(pattern=r"^github:[a-z0-9][a-z0-9-]*$")]
    caller_scope: Name
    redirect_uri: AnyHttpUrl
    client_secret_file: Path
    enabled: StrictBool = False
    t5_workspace_only: StrictBool = False
    project_id: Annotated[str, AfterValidator(project_uuid)] | None = None
    permissions: ApprovalGrants | None = None
    project_grants: dict[Annotated[str, AfterValidator(project_uuid)], ApprovalGrants] | None = None

    @model_validator(mode="after")
    def validate_credentials(self) -> Self:
        url = self.redirect_uri
        if (url.scheme != "https" or url.username or url.password or url.fragment is not None
                or "*" in str(url) or not self.client_secret_file.is_absolute()):
            raise ValueError("confidential OAuth requires an exact HTTPS callback and absolute credential file")
        return self

    @model_validator(mode="after")
    def validate_project_grants(self) -> Self:
        if self.t5_workspace_only:
            if self.project_id is not None or self.permissions is not None or self.project_grants:
                raise ValueError("workspace-only T5 witnesses cannot hold static project permissions")
            return self
        if self.project_grants is None:
            if self.project_id is None:
                raise ValueError("confidential OAuth requires project_id or project_grants")
        elif self.project_id is not None or self.permissions is not None:
            raise ValueError("project_grants cannot be combined with project_id or permissions")
        elif not self.project_grants:
            raise ValueError("project_grants must contain at least 1 item")
        return self

    @property
    def grants_by_project(self) -> dict[str, list[ApprovalPermission]]:
        if self.t5_workspace_only:
            return {}
        if self.project_grants is not None:
            return self.project_grants
        assert self.project_id is not None  # Guaranteed by validate_project_grants.
        return {self.project_id: self.permissions or ["approval_read"]}


class GitHubOAuthSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    public_base_url: AnyHttpUrl
    principals: dict[Name, Name] = Field(min_length=1)
    allowed_client_redirect_uris: list[Name] = Field(min_length=1)
    client_id: SecretStr
    client_secret: SecretStr
    signing_key: SecretStr
    confidential_clients: dict[Name, ConfidentialOAuthClient] = Field(default_factory=dict)

    @field_validator("confidential_clients")
    @classmethod
    def confidential_ids(cls, clients):
        if any(not re.fullmatch(PRIVATE_OAUTH_PREFIX + r"[A-Za-z0-9_-]{32,100}", key) for key in clients):
            raise ValueError("confidential OAuth requires a newly provisioned private client ID")
        return clients

    @field_validator("public_base_url")
    @classmethod
    def public_https(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        if (url.scheme != "https" or url.username or url.password or url.query is not None
                or url.fragment is not None or "//" in (url.path or "")):
            raise ValueError("OAuth requires a public HTTPS base URL")
        return url


class WorkspaceAuditSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    default_scope: Name
    oauth_principal: Name
    overrides: dict[str, Name] = Field(default_factory=dict)
    max_age_seconds: int = Field(default=1800, ge=60, le=86400)
    directory_path: Path | None = None

    _workspace_uuid = field_validator("workspace_id")(project_uuid)

    @field_validator("overrides")
    @classmethod
    def override_projects(cls, overrides):
        for project in overrides:
            project_uuid(project)
        return overrides


class WorkspaceRegistrationSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    source_user_id: str
    active_after: AwareDatetime
    existing_projects: frozenset[str]
    excluded_projects: frozenset[str] = frozenset()
    directory_path: Path
    max_age_seconds: int = Field(default=600, ge=60, le=1800)

    _source_ids = field_validator("workspace_id", "source_user_id")(project_uuid)

    @model_validator(mode="after")
    def validate_projects(self) -> Self:
        for value in self.existing_projects | self.excluded_projects:
            project_uuid(value)
        if self.existing_projects & self.excluded_projects:
            raise ValueError("registration project allow and exclude lists overlap")
        return self


class WorkspaceWebReviewSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    caller_scope: Name
    workspace_id: str
    source_user_id: str
    directory_path: Path
    max_age_seconds: int = Field(default=600, ge=60, le=1800)

    _source_ids = field_validator("workspace_id", "source_user_id")(project_uuid)


class DecisionOutcomeProjectReader(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    caller_scope: Name
    _project_uuid = field_validator("project_id")(project_uuid)


class DecisionOutcomePilotSettings(DecisionOutcomeProjectReader):
    scene_id: Name
    active_after: AwareDatetime
    sample_kind: Literal["natural", "exercise"] = "natural"


class DecisionOutcomeReportAttester(DecisionOutcomeProjectReader):
    secret: SecretStr = Field(min_length=32, repr=False)


class ManagedPollTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    audit_id: str
    opinion_id: str
    registration_revision: int = Field(ge=1, le=2**63 - 1)

    _source_ids = field_validator("audit_id", "opinion_id")(project_uuid)


class ManagedPollSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    write_mode: Literal["disabled", "pilot", "assigned"] = "disabled"
    project_id: str | None = None
    targets: list[ManagedPollTarget] = Field(default_factory=list, max_length=25)

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if self.write_mode == "pilot":
            if not self.project_id or not self.targets:
                raise ValueError("pilot managed poll requires one project and exact targets")
            project_uuid(self.project_id)
            if len({(item.audit_id, item.opinion_id) for item in self.targets}) != len(self.targets):
                raise ValueError("pilot managed poll targets must be unique")
        elif self.project_id is not None or self.targets:
            raise ValueError("only the pilot managed poll accepts fixed targets")
        return self


_PRIVATE_APPROVAL_NETWORKS = tuple(IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


class ApprovalPrivateHTTP(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_ip: IPv4Address
    expected_user_id: str

    _reader_uuid = field_validator("expected_user_id")(project_uuid)


class ApprovalPilotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: ApprovalRequestID
    issue_ref: Name
    scope: ApprovalScope
    opened_by: Name
    write_enabled: StrictBool = True


T5InstanceID = Annotated[str, StringConstraints(pattern=INSTANCE_PATTERN)]


class T5RelaySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance_id: T5InstanceID
    enabled: StrictBool = False


class T5WorkspaceRelaySettings(T5RelaySettings):
    excluded_projects: list[Annotated[str, AfterValidator(project_uuid)]] = Field(default_factory=list)


class ApprovalProjectSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    web_origin: AnyHttpUrl
    api_origin: AnyHttpUrl
    workspace_id: str
    workspace_slug: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")]
    token_file: Path
    approver_ids: list[Name] = Field(default_factory=list)
    write_enabled: StrictBool = False
    private_http: ApprovalPrivateHTTP | None = None
    pilot_request: ApprovalPilotRequest | None = None
    pilot_requests: Annotated[list[ApprovalPilotRequest], Field(min_length=1)] | None = None
    t5_relay: T5RelaySettings | None = None
    t5_project_class: Literal["formal", "validation", "test", "archived"] | None = None

    _workspace_uuid = field_validator("workspace_id")(project_uuid)

    @field_validator("web_origin", "api_origin")
    @classmethod
    def origin_only(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        if url.username or url.password or url.query is not None or url.fragment is not None or url.path != "/":
            raise ValueError("approval origins must contain only scheme, host, and optional port")
        return url

    @model_validator(mode="after")
    def validate_native_access(self) -> Self:
        remote_http = self.api_origin.scheme == "http" and self.api_origin.host not in {"127.0.0.1", "[::1]"}
        if remote_http:
            if self.private_http is None:
                raise ValueError("approval API origin requires HTTPS, loopback, or pinned private HTTP")
            try:
                destination = IPv4Address(self.api_origin.host)
            except ValueError:
                raise ValueError("approval private HTTP requires a literal destination IPv4") from None
            source = self.private_http.source_ip
            if source == destination or any(
                not any(address in network for network in _PRIVATE_APPROVAL_NETWORKS)
                for address in (source, destination)
            ):
                raise ValueError("approval private HTTP requires distinct RFC1918 source and destination IPs")
        elif self.private_http is not None:
            raise ValueError("approval private HTTP settings require a remote HTTP origin")
        if not self.token_file.is_absolute():
            raise ValueError("approval token_file must be absolute")
        return self

    @model_validator(mode="after")
    def validate_pilots(self) -> Self:
        if self.pilot_request is not None and self.pilot_requests is not None:
            raise ValueError("pilot_request and pilot_requests are mutually exclusive")
        pilots = self.configured_pilots
        if len({pilot.request_id for pilot in pilots}) != len(pilots):
            raise ValueError("approval pilot request IDs must be unique within a project")
        return self

    @property
    def configured_pilots(self) -> tuple[ApprovalPilotRequest, ...]:
        if self.pilot_request is not None:
            return (self.pilot_request,)
        return tuple(self.pilot_requests or ())


def load_credentials(data, prefix, fields):
    for field in fields:
        env_key = prefix + field.upper()
        if env_key in os.environ:
            data[field] = os.environ[env_key]
        elif credential_file := os.environ.get(env_key + "_FILE"):
            data[field] = Path(credential_file).read_text(encoding="utf-8").rstrip("\r\n")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    db_path: Path = Path("decision-service.sqlite3")
    callers: dict[Name, Caller] = Field(default_factory=dict, repr=False)
    v2_auditors: dict[Name, Name] = Field(default_factory=dict)
    workspace_audit: WorkspaceAuditSettings | None = None
    workspace_registration: WorkspaceRegistrationSettings | None = None
    decision_outcome_pilot: DecisionOutcomePilotSettings | None = None
    decision_outcome_pilots: tuple[DecisionOutcomePilotSettings, ...] = ()
    decision_outcome_project_reader: DecisionOutcomeProjectReader | None = None
    decision_outcome_report_attesters: tuple[DecisionOutcomeReportAttester, ...] = ()
    managed_poll: ManagedPollSettings = Field(default_factory=ManagedPollSettings)
    approval_projects: dict[str, ApprovalProjectSettings] = Field(default_factory=dict)
    t5_relay_workspaces: dict[Annotated[str, AfterValidator(project_uuid)], T5WorkspaceRelaySettings] = Field(
        default_factory=dict
    )
    t5_relay_policy_file: Path | None = None
    # Browser exchange credentials are separate from program and OAuth identities.
    v2_web_logins: dict[Name, Caller] = Field(default_factory=dict, repr=False)
    workspace_web_review: WorkspaceWebReviewSettings | None = None
    service_bank_ids: list[Name] = Field(default_factory=list)
    default_banks: dict[Name, list[Name]] = Field(default_factory=dict)
    mcp_allowed_hosts: list[Name] = Field(default_factory=list)
    mcp_allowed_origins: list[Name] = Field(default_factory=list)
    github_oauth: GitHubOAuthSettings | None = None
    openai_base_url: str = "https://api.openai.com"
    openai_api_key: SecretStr | None = None
    openai_model: Name = "gpt-6-luna"
    hindsight_base_url: str | None = None
    hindsight_api_key: SecretStr | None = None
    hindsight_api_mode: Literal["native", "gateway"] = "native"
    hindsight_outcomes: dict[Name, HindsightOutcomeSource] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=15, gt=0)
    evidence_max_chars: int = Field(default=6000, gt=0)
    max_parallel_banks: int = Field(default=4, gt=0)

    @model_validator(mode="after")
    def validate_v2_identities(self) -> Self:
        program_scopes = {c.caller_scope for c in self.callers.values()}
        if self.github_oauth:
            private_scopes = [client.caller_scope for client in self.github_oauth.confidential_clients.values()]
            other_scopes = program_scopes | set(self.github_oauth.principals.values()) | {
                caller.caller_scope for caller in self.v2_web_logins.values()
            }
            if (len(set(private_scopes)) != len(private_scopes) or other_scopes.intersection(private_scopes)
                    or self.github_oauth.client_id.get_secret_value().startswith(PRIVATE_OAUTH_PREFIX)):
                raise ValueError("confidential OAuth clients require distinct caller identities and client IDs")
            if any(client.grants_by_project.keys() - self.approval_projects.keys()
                   for client in self.github_oauth.confidential_clients.values()):
                raise ValueError("confidential approval clients require a configured approval project")
        for project_id, project in self.approval_projects.items():
            project_uuid(project_id)
            for opener in {pilot.opened_by for pilot in project.configured_pilots}:
                tokens = [token for token, caller in self.callers.items() if caller.caller_scope == opener]
                if (len(tokens) != 1 or not tokens[0].startswith("mds_") or len(tokens[0]) < 50
                        or (self.github_oauth and opener in self.github_oauth.principals.values())):
                    raise ValueError("approval pilot requires an existing dedicated program identity")
        if self.t5_relay_policy_file is not None:
            if not self.t5_relay_policy_file.is_absolute() or ".." in self.t5_relay_policy_file.parts:
                raise ValueError("T5 relay policy file must be an absolute path")
            if self.t5_relay_workspaces or any(
                    project.t5_relay is not None or project.t5_project_class is not None
                    for project in self.approval_projects.values()):
                raise ValueError("inline and file-backed T5 policy cannot be combined")
        approval_scopes = {caller.caller_scope for caller in self.callers.values()
                           if any(permission.startswith("approval_")
                                  for grants in caller.v2_grants.values() for permission in grants)}
        if any(sum(c.caller_scope == scope for c in self.callers.values()) != 1
               for scope in approval_scopes):
            raise ValueError("approval access requires independent caller identities")
        if self.github_oauth and any(list(self.github_oauth.principals.values()).count(scope) > 1
                                    for scope in approval_scopes):
            raise ValueError("approval access requires a distinct OAuth principal per caller")
        if self.callers.keys() & self.v2_web_logins.keys():
            raise ValueError("dedicated credentials required for web access")
        for token, caller in self.v2_web_logins.items():
            if (len(token) < 32 or caller.caller_scope in program_scopes or caller.bank_ids
                    or any(set(grants) - {"read", "review"} for grants in caller.v2_grants.values())):
                raise ValueError("web credentials require an independent project reviewer")
        if (web_review := self.workspace_web_review) and sum(
            caller.caller_scope == web_review.caller_scope for caller in self.v2_web_logins.values()
        ) != 1:
            raise ValueError("workspace web review requires exactly one existing browser login")
        outcome_windows = self.outcome_windows
        if len({(window.project_id, window.scene_id, window.sample_kind) for window in outcome_windows}) != len(outcome_windows):
            raise ValueError("decision outcome write windows must be unique per project, scene and sample kind")
        attesters = self.decision_outcome_report_attesters
        outcome_scopes = {window.caller_scope for window in outcome_windows}
        outcome_scopes.update(attester.caller_scope for attester in attesters)
        if reader := self.decision_outcome_project_reader:
            outcome_scopes.add(reader.caller_scope)
        oauth_scopes = set(self.github_oauth.principals.values()) if self.github_oauth else set()
        if outcome_scopes & oauth_scopes or any(
            sum(caller.caller_scope == scope for caller in self.callers.values()) != 1 for scope in outcome_scopes
        ):
            raise ValueError("decision outcome access requires independent program identities")
        attester_scopes = {(attester.project_id, attester.caller_scope) for attester in attesters}
        if len(attester_scopes) != len(attesters):
            raise ValueError("result attesters require unique project and owner scopes")
        attester_secrets = {attester.secret.get_secret_value() for attester in attesters}
        auth_credentials = set(self.callers) | set(self.v2_web_logins)
        if oauth := self.github_oauth:
            auth_credentials.update({oauth.client_secret.get_secret_value(), oauth.signing_key.get_secret_value()})
        if len(attester_secrets) != len(attesters) or attester_secrets & auth_credentials:
            raise ValueError("result attesters require dedicated credentials")
        for project, scope in self.v2_auditors.items():
            if not any(c.caller_scope == scope and "audit" in c.v2_grants.get(project, [])
                       for c in self.callers.values()):
                raise ValueError("auditor assignment requires a matching project audit grant")
        if policy := self.workspace_audit:
            if (self.github_oauth is None
                    or self.github_oauth.principals.get(policy.oauth_principal) != policy.default_scope):
                raise ValueError("workspace audit default requires the enrolled OAuth identity")
            override_scopes = set(policy.overrides.values())
            if (override_scopes - (program_scopes - {policy.default_scope})
                    or any(caller.v1_enabled for caller in self.callers.values()
                           if caller.caller_scope in override_scopes)
                    or policy.overrides.keys() & self.v2_auditors.keys()):
                raise ValueError("workspace overrides require independent v2-only identities and unambiguous projects")
        elif self.managed_poll.write_mode != "disabled":
            raise ValueError("managed poll writes require the enrolled workspace OAuth identity")
        return self

    def workspace_web_reviewer(self, caller):
        policy = self.workspace_web_review
        if policy is None or caller.caller_scope != policy.caller_scope:
            return caller
        projects = load_directory(policy.directory_path, policy.workspace_id, policy.max_age_seconds,
                                  source_user_id=policy.source_user_id) or {}
        return caller.model_copy(update={"project_ids": list(projects),
                                         "v2_grants": {key: ["read", "review"] for key in projects}})

    def audit_directory(self):
        policy = self.workspace_audit
        if policy is None:
            return None
        return load_directory(policy.directory_path or self.db_path.with_name("v2-workspace-directory.json"),
                              policy.workspace_id, policy.max_age_seconds)

    def workspace_audit_actor(self, caller):
        policy = self.workspace_audit
        return bool(policy and caller.caller_scope == policy.default_scope
                    and caller._oauth_principal == policy.oauth_principal)

    def workspace_override_actor(self, caller):
        return bool(self.workspace_audit and caller.caller_scope in self.workspace_audit.overrides.values())

    def audit_route(self, project_id, directory=None):
        if scope := self.v2_auditors.get(project_id):
            return {"caller_scope": scope, "source": "explicit"}
        if self.workspace_audit is not None and directory is not None and project_id in directory:
            if scope := self.workspace_audit.overrides.get(project_id):
                return {"caller_scope": scope, "source": "workspace_override"}
            return {"caller_scope": self.workspace_audit.default_scope, "source": "workspace_default"}
        return None

    def auditor(self, project_id):
        route = self.audit_route(project_id, self.audit_directory())
        return route["caller_scope"] if route else None

    def workspace_audit_granted(self, caller, project_id, *, directory=None):
        is_default = self.workspace_audit_actor(caller)
        if not is_default and not self.workspace_override_actor(caller):
            return False
        route = self.audit_route(project_id, self.audit_directory() if directory is None else directory)
        return bool(route and route["caller_scope"] == caller.caller_scope
                    and route["source"] == ("workspace_default" if is_default else "workspace_override"))

    def workspace_registration_state(self):
        policy = self.workspace_registration
        if policy is None:
            return {"status": "disabled", "projects": {}}
        snapshot = load_appointments(policy.directory_path, policy.workspace_id, policy.source_user_id,
                                     policy.max_age_seconds)
        if snapshot is None:
            return {"status": "directory_unavailable", "projects": {
                project: {"status": "pending_directory"} for project in sorted(policy.existing_projects)
            }}
        oauth_scopes = set(self.github_oauth.principals.values()) if self.github_oauth else set()
        scopes = {}
        for token, caller in self.callers.items():
            scopes.setdefault(caller.caller_scope, []).append(token)
        projects = {}
        for project_id, project in snapshot.items():
            scope = "multica-agent-" + project.lead_id if project.lead_type == "agent" and project.lead_id else None
            tokens = scopes.get(scope, [])
            if project_id in policy.excluded_projects:
                status = "excluded_existing"
            elif project.created_at is None:
                status = "pending_creation_time"
            elif (project_id not in policy.existing_projects
                  and project.created_at <= policy.active_after):
                status = "excluded_existing"
            elif scope is None:
                status = "pending_agent_appointment"
            elif len(tokens) != 1 or scope in oauth_scopes or not tokens[0].startswith("mds_") or len(tokens[0]) < 50:
                status = "pending_dedicated_identity"
            else:
                status = "granted"
            row = {"name": project.name, "status": status}
            if status == "granted":
                row["caller_scope"] = scope
            projects[project_id] = row
        for project_id in policy.existing_projects - projects.keys():
            projects[project_id] = {"status": "pending_not_visible"}
        return {"status": "complete", "projects": projects}

    def workspace_registration_projects(self, caller):
        if (self.workspace_registration is None or not caller._program_authenticated
                or caller._oauth_principal is not None or not caller.caller_scope.startswith("multica-agent-")):
            return {}
        return {project_id: row["name"] for project_id, row in self.workspace_registration_state()["projects"].items()
                if row.get("caller_scope") == caller.caller_scope}

    def workspace_registration_granted(self, caller, project_id):
        return project_id in self.workspace_registration_projects(caller)

    @property
    def outcome_windows(self):
        legacy = (self.decision_outcome_pilot,) if self.decision_outcome_pilot is not None else ()
        return legacy + self.decision_outcome_pilots

    def outcome_caller(self, bank_id, source):
        matches = [caller for caller in self.callers.values() if caller.v1_enabled and caller.caller_scope == source.caller_scope
                   and source.project_id in caller.project_ids and bank_id in caller.bank_ids]
        if not matches or any(set(c.bank_ids) != set(matches[0].bank_ids) for c in matches):
            raise ValueError("Outcome source requires an unambiguous existing caller and bank grant")
        return matches[0]

    @model_validator(mode="after")
    def validate_outcome_sources(self):
        if self.hindsight_outcomes and not self.hindsight_base_url:
            raise ValueError("Outcome sources require an exact-read Hindsight endpoint")
        if self.hindsight_outcomes and self.hindsight_api_mode == "gateway" and (
            not self.hindsight_api_key or not self.hindsight_api_key.get_secret_value().strip()
        ):
            raise ValueError("Outcome recovery through the gateway requires a read credential")
        hook_keys = {s.webhook_secret.get_secret_value() for s in self.hindsight_outcomes.values()}
        producer_keys = {s.producer_secret.get_secret_value() for s in self.hindsight_outcomes.values()}
        if hook_keys & producer_keys or len(producer_keys) != len(self.hindsight_outcomes):
            raise ValueError("Outcome producer keys must be distinct from webhook and other producer keys")
        for bank_id, source in self.hindsight_outcomes.items():
            if bank_id not in self.service_bank_ids or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", bank_id):
                raise ValueError("Outcome bank is not an eligible service bank")
            self.outcome_caller(bank_id, source)
        return self

    @classmethod
    def from_env(cls):
        path = os.environ.get("DECISION_SERVICE_CONFIG")
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
            if not isinstance(data, dict):
                raise ValueError
            load_credentials(data, "DECISION_SERVICE_", ("openai_api_key", "hindsight_api_key"))
            if isinstance(oauth := data.get("github_oauth"), dict):
                load_credentials(oauth, "DECISION_SERVICE_OAUTH_", ("client_id", "client_secret", "signing_key"))
            return cls.model_validate(data)
        except (OSError, ValueError):
            raise ValueError("Invalid Decision Service configuration") from None

    def provider_settings(self):
        names = {
            "openai_base_url", "openai_api_key", "openai_model",
            "hindsight_base_url", "hindsight_api_key", "hindsight_api_mode", "timeout_seconds",
            "evidence_max_chars", "max_parallel_banks",
        }
        values = self.model_dump(include=names)
        for key in ("openai_api_key", "hindsight_api_key"):
            if values[key] is not None:
                values[key] = values[key].get_secret_value()
        return values
