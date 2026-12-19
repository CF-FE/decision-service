"""Persist project-scoped approval requests and attested private replies."""

from contextlib import contextmanager
import json
import re
from datetime import datetime, timezone
from typing import Annotated, Literal

import httpx
from fastapi import Depends, Response
from pydantic import StringConstraints, field_validator

from .errors import APIError
from .models import NativeMulticaID, StrictModel
from .settings import ApprovalRequestID as RequestID, ApprovalScope as Scope, Caller, T5InstanceID
from .t5_policy import effective, project_blocks_workspace, workspace_rule, workspace_rules
from .t5_workspace import (
    REQUEST as WORKSPACE_REQUEST, configured_registrars, relay_scope, resolve_workspace, verify_parent,
    workspace_enrollment,
)

Reference = Annotated[str, StringConstraints(min_length=1, max_length=2048)]
Decision = Literal["approved", "declined"]
UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ISSUE_LINK = re.compile(
    rf"(?P<issue>{UUID_PATTERN}|[A-Za-z][A-Za-z0-9_-]{{0,63}}-[0-9]{{1,18}})"
    rf"(?:#comment-(?P<comment>{UUID_PATTERN}))?"
)
APPROVAL_PERMISSIONS = {"approval_open", "approval_attest", "approval_read"}
APPROVAL_FIELDS = {"project_id", "request_id", "issue_ref", "scope", "decision", "approver_id", "reply_ref",
                   "instance_id", "workspace_id"}
T5_OPEN_PERMISSIONS = {"approval_open", "approval_read"}


class OpenApproval(StrictModel):
    request_id: RequestID
    issue_ref: Reference
    scope: Scope

    @field_validator("issue_ref")
    @classmethod
    def valid_reference(cls, value):
        return reference(value)


class ApprovalReply(StrictModel):
    decision: Decision
    approver_id: Reference
    reply_ref: Reference

    @field_validator("approver_id", "reply_ref")
    @classmethod
    def valid_reference(cls, value):
        return reference(value)


class LookupInput(StrictModel):
    project_id: NativeMulticaID
    request_id: RequestID


class OpenInput(OpenApproval):
    project_id: NativeMulticaID


class ReplyInput(ApprovalReply, LookupInput):
    pass


class ApprovalConnectionInput(StrictModel):
    project_id: NativeMulticaID | None = None
    workspace_id: NativeMulticaID | None = None


class T5EnrollmentInput(StrictModel):
    project_id: NativeMulticaID
    workspace_id: NativeMulticaID
    instance_id: T5InstanceID


def reference(value):
    if value != value.strip() or not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("provide a nonempty reference without surrounding whitespace or control characters")
    return value


def invalid_fields(errors):
    fields = []
    for item in errors:
        location = item["loc"]
        field = location[-1] if location and location[-1] in APPROVAL_FIELDS else "body"
        if field not in fields:
            fields.append(field)
    return {"fields": fields}


def _native_get(client, path, *, field="issue_ref", **params):
    try:
        with client.stream("GET", path, params=params) as response:
            if response.status_code in (403, 404):
                raise APIError("forbidden_scope", field=field)
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > 2 * 1024 * 1024:
                    raise APIError("unavailable", field=field)
            return json.loads(data), "X-Comments-Truncated" in response.headers
    except (httpx.HTTPError, ValueError, RecursionError):
        raise APIError("unavailable", field=field) from None


@contextmanager
def _native_client(policy, timeout, *, field):
    try:
        token = policy.token_file.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[!-~]+", token):
            raise ValueError("invalid native credential")
    except (OSError, ValueError):
        raise APIError("unavailable", field=field) from None

    private_http = policy.private_http
    transport = httpx.HTTPTransport(local_address=str(private_http.source_ip),
                                    trust_env=False) if private_http else None
    with httpx.Client(base_url=str(policy.api_origin), trust_env=False, follow_redirects=False, transport=transport,
                      timeout=timeout, headers={"Authorization": f"Bearer {token}",
                                                "X-Workspace-ID": policy.workspace_id}) as client:
        if private_http is not None:
            identity, _ = _native_get(client, "/api/me", field=field)
            if not isinstance(identity, dict) or identity.get("id") != private_http.expected_user_id:
                raise APIError("unavailable", field=field)
        yield client


def _workspace_approval_members(client, policy):
    result, _ = _native_get(client, f"/api/workspaces/{policy.workspace_id}/members", field="approver_id")
    rows = result.get("members") if isinstance(result, dict) else result
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise APIError("unavailable", field="approver_id")
    authorized = set(policy.approver_ids)
    members = {}
    for row in rows:
        member_id = row.get("user_id")
        if not isinstance(member_id, str) or member_id not in authorized or not re.fullmatch(UUID_PATTERN, member_id):
            continue
        if row.get("workspace_id") != policy.workspace_id or member_id in members:
            raise APIError("unavailable", field="approver_id")
        member = {"approver_id": member_id}
        for native_field, output_field in (("name", "display_name"), ("role", "workspace_role")):
            label = row.get(native_field)
            if isinstance(label, str) and label.isprintable() and 0 < len(label.strip()) <= 200:
                member[output_field] = label.strip()
        members[member_id] = member
    return members


def _verify_issue(policy, project_id, issue_ref, timeout, *, expected_issue_id=None, expected_approver_id=None,
                  workspace_scope=None):
    prefix = f"{str(policy.web_origin).rstrip('/')}/{policy.workspace_slug}/issues/"
    match = ISSUE_LINK.fullmatch(issue_ref.removeprefix(prefix)) if issue_ref.startswith(prefix) else None
    if match is None:
        raise APIError("forbidden_scope", field="issue_ref")
    issue, comment = match.group("issue", "comment")
    if workspace_scope is not None and comment is None:
        raise APIError("forbidden_scope", field="issue_ref")
    with _native_client(policy, timeout, field="issue_ref") as client:
        issue_id = expected_issue_id
        if issue_id is None and re.fullmatch(UUID_PATTERN, issue):
            issue_id = issue
        if issue_id is None:
            result, _ = _native_get(client, "/api/issues/search", q=issue, project_id=project_id,
                                    include_closed="true", limit=50)
            rows = result.get("issues") if isinstance(result, dict) else None
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise APIError("unavailable", field="issue_ref")
            matches = [row.get("id") for row in rows if row.get("identifier") == issue
                       and row.get("workspace_id") == policy.workspace_id and row.get("project_id") == project_id]
            if len(matches) != 1 or not isinstance(matches[0], str) or not re.fullmatch(UUID_PATTERN, matches[0]):
                raise APIError("forbidden_scope", field="issue_ref")
            issue_id = matches[0]
        detail, _ = _native_get(client, f"/api/issues/{issue_id}")
        if (not isinstance(detail, dict) or detail.get("id") != issue_id
                or detail.get("workspace_id") != policy.workspace_id or detail.get("project_id") != project_id
                or (issue != issue_id and issue != detail.get("identifier"))):
            raise APIError("forbidden_scope", field="issue_ref")
        if comment is not None:
            rows, truncated = _native_get(client, f"/api/issues/{issue_id}/comments", thread=comment,
                                          summary="false" if workspace_scope is not None else "true")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise APIError("unavailable", field="issue_ref")
            matches = [row for row in rows if row.get("id") == comment and row.get("issue_id") == issue_id]
            if not matches and truncated:
                raise APIError("unavailable", field="issue_ref")
            if len(matches) != 1 or matches[0].get("deleted_at") is not None:
                raise APIError("forbidden_scope", field="issue_ref")
            if workspace_scope is not None:
                verify_parent(matches[0], *workspace_scope)
        if expected_approver_id is not None and expected_approver_id not in _workspace_approval_members(client, policy):
            raise APIError("forbidden_scope", field="approver_id")
        return issue_id


def _receipt(row, *, pending=False, workspace=None):
    result = {key: row[key] for key in ("project_id", "request_id", "issue_ref", "scope", "opened_at", "opened_by")}
    result["status"] = "pending"
    if not pending and row["decision"] is not None:
        result.update({key: row[key] for key in ("decision", "approver_id", "reply_ref", "attested_by", "attested_at")})
        result["status"] = row["decision"]
    if workspace is not None:
        result.update({key: workspace[key] for key in ("delegation_id", "eligible_after")})
    return result


class Approvals:
    def __init__(self, store, settings):
        self.store = store
        self.settings = settings
        self.policies = settings.approval_projects
        self.timeout = settings.timeout_seconds
        self.registrar_scopes = configured_registrars({
            "callers": {key: {"caller_scope": value.caller_scope} for key, value in settings.callers.items()},
            "github_oauth": {"principals": settings.github_oauth.principals if settings.github_oauth else {}},
        })
        with store.transaction(write=True) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS v2_approval_requests (
                request_id TEXT PRIMARY KEY NOT NULL,
                project_id TEXT NOT NULL,
                issue_ref TEXT NOT NULL,
                issue_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                opened_by TEXT NOT NULL,
                opened_at TEXT NOT NULL,
                decision TEXT CHECK (decision IN ('approved', 'declined')),
                approver_id TEXT,
                reply_ref TEXT UNIQUE,
                attested_by TEXT,
                attested_at TEXT
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS v2_t5_workspace_approvals (
                request_id TEXT PRIMARY KEY NOT NULL REFERENCES v2_approval_requests(request_id),
                project_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                delegation_id TEXT NOT NULL,
                eligibility_hash TEXT NOT NULL,
                eligible_after TEXT NOT NULL
            )""")

    def _workspace_config(self):
        return {
            **self.settings.model_dump(mode="json", include={
                "approval_projects": {"__all__": {"workspace_id", "write_enabled", "t5_relay"}},
                "t5_relay_workspaces": True, "t5_relay_policy_file": True, "timeout_seconds": True,
                "github_oauth": {"confidential_clients": {"__all__": {"caller_scope", "enabled"}}},
            }),
            "registrar_scopes": self.registrar_scopes,
        }

    def _is_program_registrar(self, caller):
        return (caller._program_authenticated and caller._oauth_principal is None
                and caller.caller_scope in self.registrar_scopes)

    def _workspace_grant(self, caller, workspace_id, project_id, *, permission):
        config = self._workspace_config()
        try:
            rule = workspace_rule(config, workspace_id)
            if rule is None or not rule["enabled"]:
                raise APIError("forbidden_scope")
            witness = caller._oauth_client_id is not None and caller.caller_scope == rule["witness_scope"]
            registrar = self._is_program_registrar(caller)
            if not (witness if permission == "attest" else registrar if permission == "open" else witness or registrar):
                raise APIError("forbidden_scope")
            if permission in ("open", "attest") and not rule["relay_enabled"]:
                raise APIError("forbidden_scope")
            grant = resolve_workspace(config, workspace_id, project_id)
        except ValueError:
            raise APIError("unavailable", reason_code="t5_policy_unknown") from None
        if grant is None or grant.rule != rule or (not witness and grant.registrar != caller.caller_scope):
            raise APIError("forbidden_scope")
        return grant

    def _bound_workspace(self, project_id, request_id):
        if not WORKSPACE_REQUEST.fullmatch(request_id):
            return None
        with self.store.transaction() as conn:
            return conn.execute("""SELECT * FROM v2_t5_workspace_approvals
                WHERE project_id=? AND request_id=?""", (project_id, request_id)).fetchone()

    def _workspace_open(self, caller, project_id, request_id, issue_ref, bound):
        if not WORKSPACE_REQUEST.fullmatch(request_id):
            return None
        if bound is not None:
            return self._bound_grant(caller, bound, permission="open")
        config = self._workspace_config()
        try:
            matches = []
            for workspace_id, candidate in workspace_rules(config).items():
                native = candidate.get("native", {})
                origin, slug = native.get("web_origin"), native.get("workspace_slug")
                if not isinstance(origin, str) or not isinstance(slug, str):
                    continue
                if (issue_ref.startswith(f"{origin.rstrip('/')}/{slug}/issues/")
                        and not project_blocks_workspace(config, workspace_id, project_id)):
                    matches.append(workspace_id)
            if len(matches) > 1:
                raise ValueError("ambiguous workspace relay origin")
            if matches:
                return self._workspace_grant(caller, matches[0], project_id, permission="open")
        except (AttributeError, ValueError):
            raise APIError("unavailable", reason_code="t5_policy_unknown") from None
        return None

    def _bound_grant(self, caller, bound, *, permission):
        grant = self._workspace_grant(caller, bound["workspace_id"], bound["project_id"], permission=permission)
        if grant.entry["delegation_id"] != bound["delegation_id"] or grant.fingerprint != bound["eligibility_hash"]:
            raise APIError("forbidden_scope", reason_code="t5_workspace_eligibility_changed")
        return grant

    def available_permissions(self, caller):
        by_project = self._permissions_by_project(caller, self.policies.keys() | caller.v2_grants.keys())
        available = set().union(*by_project.values())
        if (self.settings.t5_relay_policy_file is not None or self.settings.t5_relay_workspaces
                or any(project.t5_relay is not None for project in self.policies.values())):
            if any(T5_OPEN_PERMISSIONS.issubset(grants) for grants in by_project.values()):
                available.add("t5_enrollment")
        try:
            rules = workspace_rules(self._workspace_config())
        except ValueError:
            rules = {}
        for rule in rules.values():
            if (not isinstance(rule, dict) or rule.get("enabled") is not True
                    or not (rule.get("relay_enabled", True) or rule.get("report_enabled", True))):
                continue
            if self._is_program_registrar(caller):
                available.add("approval_read")
                if rule.get("relay_enabled", True) is True:
                    available.update({"t5_enrollment", "approval_open"})
            if caller._oauth_client_id is not None and caller.caller_scope == rule.get("witness_scope"):
                available.add("approval_read")
                if rule.get("relay_enabled", True) is True:
                    available.add("approval_attest")
        return available

    def t5_enrollment(self, caller, project_id, *, workspace_id, instance_id):
        policy = self.policies.get(project_id)
        if policy is not None and policy.workspace_id != workspace_id:
            raise APIError("forbidden_scope")
        legacy_allowed = policy is not None and T5_OPEN_PERMISSIONS.issubset(self._permissions(caller, {project_id}))
        if not legacy_allowed and not self._is_program_registrar(caller):
            raise APIError("forbidden_scope")
        config = self.settings.model_dump(mode="json", include={
            "approval_projects": {project_id: {"workspace_id", "web_origin", "workspace_slug", "approver_ids",
                                               "write_enabled", "pilot_request", "pilot_requests", "t5_relay",
                                               "t5_project_class"}},
            "github_oauth": {"confidential_clients": {"__all__": {
                "caller_scope", "enabled", "project_id", "permissions", "project_grants",
            }}},
            "t5_relay_workspaces": {workspace_id},
            "t5_relay_policy_file": True,
        })
        try:
            enrollment = effective(config, project_id) if legacy_allowed else None
        except ValueError:
            raise APIError("unavailable", reason_code="t5_policy_unknown") from None
        if enrollment is None:
            try:
                delegated = workspace_rule(self._workspace_config(), workspace_id)
            except ValueError:
                raise APIError("unavailable", reason_code="t5_policy_unknown") from None
            if delegated is None or delegated["instance_id"] != instance_id:
                raise APIError("forbidden_scope", reason_code="t5_not_enrolled")
            enrollment = self._workspace_grant(caller, workspace_id, project_id, permission="open").entry
        if enrollment["instance_id"] != instance_id:
            raise APIError("forbidden_scope")
        return enrollment

    def approval_connection(self, caller, *, project_id=None, workspace_id=None):
        if caller._oauth_client_id is None:
            raise APIError("forbidden_scope")
        if project_id is None:
            if workspace_id is not None or len(caller.project_ids) != 1:
                raise APIError("invalid_request", fields=["project_id"])
            project_id, = caller.project_ids
        policy = self.policies.get(project_id)
        dynamic = False
        if workspace_id is not None:
            try:
                config = self._workspace_config()
                rule = workspace_rule(config, workspace_id)
                dynamic = (rule is not None and rule["enabled"] and caller.caller_scope == rule["witness_scope"]
                           and not project_blocks_workspace(config, workspace_id, project_id))
            except ValueError:
                raise APIError("unavailable", reason_code="t5_policy_unknown") from None
        if dynamic:
            grant = self._workspace_grant(caller, workspace_id, project_id, permission="attest")
            policy, permissions = grant.policy, {"approval_read", "approval_attest"}
        else:
            if policy is None or project_id not in caller.project_ids or (workspace_id and policy.workspace_id != workspace_id):
                raise APIError("forbidden_scope")
            permissions = self._permissions(caller, {project_id})
        result = {"caller_scope": caller.caller_scope, "connection_type": "confidential_oauth",
                  "project_id": project_id, "permissions": sorted(permissions)}
        if "approval_attest" in permissions:
            directory = {"workspace_id": policy.workspace_id, "source": "multica_workspace_members"}
            try:
                with _native_client(policy, self.timeout, field="approver_id") as client:
                    directory.update(status="complete", members=list(_workspace_approval_members(client, policy).values()))
            except APIError:
                directory.update(status="unavailable", members=[])
            result["approver_directory"] = directory
        from .delegation import connection
        mandate = connection(caller, project_id)
        if mandate is not None:
            result["delegation"] = mandate
        return result

    def _permissions(self, caller, project_ids):
        return set().union(*self._permissions_by_project(caller, project_ids).values())

    def _permissions_by_project(self, caller, project_ids):
        configured_projects = self.policies.keys() & project_ids
        registrations = self.settings.workspace_registration_projects(caller) if configured_projects else {}
        audit_directory = {}
        if configured_projects and (self.settings.workspace_audit_actor(caller)
                                    or self.settings.workspace_override_actor(caller)):
            audit_directory = self.settings.audit_directory() or {}

        by_project = {}
        for project_id in project_ids:
            permissions = by_project[project_id] = set()
            grants = set(caller.v2_grants.get(project_id, ())) if project_id in caller.project_ids else set()
            policy = self.policies.get(project_id)
            pilots = policy.configured_pilots if policy is not None else ()
            if pilots:
                opener_pilots = [pilot for pilot in pilots if caller._program_authenticated
                                 and caller._oauth_principal is None and caller.caller_scope == pilot.opened_by]
                if opener_pilots or "approval_read" in grants:
                    permissions.add("approval_read")
                if policy.write_enabled:
                    if any(pilot.write_enabled for pilot in opener_pilots):
                        permissions.add("approval_open")
                    if (policy.approver_ids and "approval_attest" in grants
                            and any(pilot.write_enabled for pilot in pilots)):
                        permissions.add("approval_attest")
                continue
            if "approval_read" in grants:
                permissions.add("approval_read")
            if policy is None:
                continue
            can_register = "register" in grants or project_id in registrations
            if (can_register or grants & {"read", "audit"}
                    or self.settings.workspace_audit_granted(caller, project_id, directory=audit_directory)):
                permissions.add("approval_read")
            if policy.write_enabled:
                if "approval_open" in grants or can_register:
                    permissions.add("approval_open")
                if policy.approver_ids and "approval_attest" in grants:
                    permissions.add("approval_attest")
        return by_project

    def _write_policy(self, caller, project_id, permission):
        if permission not in self._permissions(caller, {project_id}):
            raise APIError("forbidden_scope")
        return self.policies[project_id]

    def _require_pilot_request(self, project_id, request_id, *, issue_ref=None, scope=None, opened_by=None,
                               write=False):
        policy = self.policies.get(project_id)
        pilots = policy.configured_pilots if policy is not None else ()
        if not pilots:
            return None
        pilot = next((item for item in pilots if item.request_id == request_id), None)
        if pilot is None:
            raise APIError("forbidden_scope", field="request_id")
        if issue_ref is not None and issue_ref != pilot.issue_ref:
            raise APIError("forbidden_scope", field="issue_ref")
        if scope is not None and scope != pilot.scope:
            raise APIError("forbidden_scope", field="scope")
        if opened_by is not None and opened_by != pilot.opened_by:
            raise APIError("forbidden_scope")
        if write and not pilot.write_enabled:
            raise APIError("forbidden_scope", field="request_id")
        return pilot

    def open(self, caller, project_id, *, request_id, issue_ref, scope):
        bound = self._bound_workspace(project_id, request_id)
        grant = self._workspace_open(caller, project_id, request_id, issue_ref, bound)
        workspace_scope = None
        if grant is None:
            policy = self._write_policy(caller, project_id, "approval_open")
            self._require_pilot_request(project_id, request_id, issue_ref=issue_ref, scope=scope,
                                        opened_by=caller.caller_scope, write=True)
        else:
            relay_scope(project_id, request_id, scope)
            policy = grant.policy
            workspace_scope = (scope, bound["eligible_after"] if bound else grant.entry["eligible_after"])

        def original(conn):
            row = conn.execute("SELECT * FROM v2_approval_requests WHERE request_id=?", (request_id,)).fetchone()
            if row is not None:
                if (row["project_id"], row["issue_ref"], row["scope"]) != (project_id, issue_ref, scope):
                    raise APIError("input_conflict", field="request_id")
                prior = conn.execute("""SELECT eligibility_hash FROM v2_t5_workspace_approvals
                    WHERE request_id=?""", (request_id,)).fetchone()
                if grant is not None:
                    if prior is None or prior["eligibility_hash"] != grant.fingerprint:
                        raise APIError("input_conflict", field="request_id")
                elif prior is not None:
                    raise APIError("forbidden_scope")
                else:
                    self._require_pilot_request(project_id, request_id, opened_by=row["opened_by"])
            return row

        with self.store.transaction() as conn:
            if (row := original(conn)) is not None:
                return _receipt(row, pending=True)
        issue_id = _verify_issue(policy, project_id, issue_ref, self.timeout, workspace_scope=workspace_scope)
        with self.store.transaction(write=True) as conn:
            if grant is not None:
                self._verify_current_workspace_rule(grant, project_id)
            inserted = conn.execute("""INSERT INTO v2_approval_requests
                (request_id, project_id, issue_ref, issue_id, scope, opened_by, opened_at)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(request_id) DO NOTHING""",
                (request_id, project_id, issue_ref, issue_id, scope, caller.caller_scope,
                 datetime.now(timezone.utc).isoformat())).rowcount
            if grant is not None and inserted:
                conn.execute("""INSERT INTO v2_t5_workspace_approvals
                    (request_id, project_id, workspace_id, delegation_id, eligibility_hash, eligible_after)
                    VALUES (?,?,?,?,?,?)""", (request_id, project_id, grant.entry["workspace_id"],
                    grant.entry["delegation_id"], grant.fingerprint, grant.entry["eligible_after"]))
            row = original(conn)
            if row["issue_id"] != issue_id:
                raise APIError("input_conflict", field="issue_ref")
            return _receipt(row, pending=True)

    def _verify_current_workspace_rule(self, grant, project_id):
        config = self._workspace_config()
        workspace_id = grant.entry["workspace_id"]
        try:
            rule = workspace_rule(config, workspace_id)
            blocked = project_blocks_workspace(config, workspace_id, project_id)
        except ValueError:
            raise APIError("unavailable", reason_code="t5_policy_unknown") from None
        if rule != grant.rule or blocked:
            raise APIError("forbidden_scope", reason_code="t5_workspace_eligibility_changed")

    def _find(self, conn, project_id, request_id, *, workspace=False):
        if not workspace:
            self._require_pilot_request(project_id, request_id)
            if WORKSPACE_REQUEST.fullmatch(request_id) and conn.execute(
                    "SELECT 1 FROM v2_t5_workspace_approvals WHERE request_id=?", (request_id,)).fetchone():
                raise APIError("forbidden_scope")
        row = conn.execute("SELECT * FROM v2_approval_requests WHERE request_id=? AND project_id=?",
                           (request_id, project_id)).fetchone()
        if row is None:
            raise APIError("not_found", field="request_id")
        if not workspace:
            self._require_pilot_request(project_id, request_id, issue_ref=row["issue_ref"], scope=row["scope"],
                                        opened_by=row["opened_by"])
        return row

    def get(self, caller, project_id, request_id):
        bound = self._bound_workspace(project_id, request_id)
        if bound is not None:
            self._bound_grant(caller, bound, permission="read")
            with self.store.transaction() as conn:
                return _receipt(self._find(conn, project_id, request_id, workspace=True), workspace=bound)
        if "approval_read" not in self._permissions(caller, {project_id}):
            raise APIError("forbidden_scope")
        pilot = self._require_pilot_request(project_id, request_id)
        if pilot is not None and pilot.opened_by != caller.caller_scope:
            if (project_id not in caller.project_ids
                    or "approval_read" not in caller.v2_grants.get(project_id, ())):
                raise APIError("forbidden_scope")
        with self.store.transaction() as conn:
            return _receipt(self._find(conn, project_id, request_id))

    def record_reply(self, caller, project_id, request_id, *, decision, approver_id, reply_ref):
        bound = self._bound_workspace(project_id, request_id)
        if bound is None:
            grant = None
            policy = self._write_policy(caller, project_id, "approval_attest")
            self._require_pilot_request(project_id, request_id, write=True)
        else:
            grant = self._bound_grant(caller, bound, permission="attest")
            policy = grant.policy
        if approver_id not in policy.approver_ids:
            raise APIError("forbidden_scope", field="approver_id")

        def original(conn):
            row = self._find(conn, project_id, request_id, workspace=bound is not None)
            if row["decision"] is not None:
                if (row["decision"], row["approver_id"], row["reply_ref"]) != (decision, approver_id, reply_ref):
                    raise APIError("input_conflict", field="request_id")
            elif conn.execute("SELECT 1 FROM v2_approval_requests WHERE reply_ref=?", (reply_ref,)).fetchone():
                raise APIError("input_conflict", field="reply_ref")
            return row

        with self.store.transaction() as conn:
            row = original(conn)
            if row["decision"] is not None:
                return _receipt(row, workspace=bound)
        _verify_issue(
            policy, project_id, row["issue_ref"], self.timeout, expected_issue_id=row["issue_id"],
            expected_approver_id=approver_id if caller._oauth_client_id is not None else None,
            workspace_scope=(row["scope"], bound["eligible_after"]) if bound is not None else None,
        )
        with self.store.transaction(write=True) as conn:
            if grant is not None:
                self._verify_current_workspace_rule(grant, project_id)
            row = original(conn)
            if row["decision"] is None:
                conn.execute("""UPDATE v2_approval_requests
                    SET decision=?, approver_id=?, reply_ref=?, attested_by=?, attested_at=?
                    WHERE request_id=? AND project_id=?""",
                    (decision, approver_id, reply_ref, caller.caller_scope, datetime.now(timezone.utc).isoformat(),
                     request_id, project_id))
                row = self._find(conn, project_id, request_id, workspace=bound is not None)
            return _receipt(row, workspace=bound)

    def mount(self, app, authenticate):
        base = "/v2/projects/{project_id}/approvals"

        @app.post(base, name="v2_approval_open")
        def open_approval(project_id: NativeMulticaID, body: OpenApproval, caller: Caller = Depends(authenticate)):
            return self.open(caller, project_id, **body.model_dump())

        @app.get(base + "/{request_id}", name="v2_approval_get")
        def get_approval(project_id: NativeMulticaID, request_id: RequestID, response: Response,
                         caller: Caller = Depends(authenticate)):
            response.headers["Cache-Control"] = "no-store"
            return self.get(caller, project_id, request_id)

        @app.post(base + "/{request_id}/reply", name="v2_approval_reply")
        def record_approval_reply(project_id: NativeMulticaID, request_id: RequestID, body: ApprovalReply,
                                  caller: Caller = Depends(authenticate)):
            return self.record_reply(caller, project_id, request_id, **body.model_dump())
