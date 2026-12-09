"""Verify current native authority for workspace-scoped T5 relay approvals."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from .errors import APIError
from .settings import ApprovalProjectSettings
from .t5_policy import project_blocks_workspace, workspace_rule
from .workspace_directory import project_uuid


REQUEST = re.compile(r"t5-standard-[a-f0-9]{64}")
ACTOR = re.compile(r"multica-(?:agent|member)-[a-f0-9-]{36}")


def configured_registrars(config):
    """Project only the independently credentialed program identities to a local reader."""
    grouped = {}
    for token, caller in config.get("callers", {}).items():
        grouped.setdefault(caller["caller_scope"], []).append(token)
    shared = set((config.get("github_oauth") or {}).get("principals", {}).values())
    return sorted(scope for scope, tokens in grouped.items() if ACTOR.fullmatch(scope)
                  and scope not in shared and len(tokens) == 1 and tokens[0].startswith("mds_") and len(tokens[0]) >= 50)


def _wire(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def relay_scope(project_id, request_id, scope):
    """Prove this uses the exact standard action and stable mailbox identity."""
    try:
        data = json.loads(scope)
        version = data.get("version")
        if (data.keys() != {"action", "endpoint", "job_id", "request_id", "scope", "version"}
                or data["action"] != "business.approval-relay" or data["endpoint"] != "accepted"
                or data["request_id"] != request_id
                or data["job_id"] != "t5-" + sha256(_wire([project_id, request_id]).encode()).hexdigest()
                or not isinstance(version, str) or not version or len(version) > 128
                or not version.isprintable() or version.strip() != version or scope != _wire(data)):
            raise ValueError
        inner = data["scope"]
        labels = ("对象", "拟请示的业务动作", "边界")
        lines = inner.splitlines()
        if len(lines) != len(labels):
            raise ValueError
        for label, line in zip(labels, lines):
            prefix = label + " "
            if not line.startswith(prefix):
                raise ValueError
            field = json.loads(line[len(prefix):])
            if (not isinstance(field, str) or not field or field.strip() != field
                    or not all(char.isprintable() or char == "\n" for char in field)
                    or any(marker in field.lower() for marker in ("mention:", "slash:", "audit-handoff:"))
                    or line != prefix + _wire(field)):
                raise ValueError
    except (AttributeError, KeyError, RecursionError, TypeError, UnicodeError, ValueError):
        raise APIError("forbidden_scope", field="scope") from None


def verify_parent(parent, scope, eligible_after):
    body = parent.get("content")
    if not isinstance(body, str):
        raise APIError("unavailable", field="issue_ref")
    markers = [line for line in body.splitlines() if line.lstrip().startswith("{")
               and ("t5-standard-" in line or "business.approval-relay" in line)]
    if markers != [scope]:
        raise APIError("forbidden_scope", field="scope")
    try:
        recent = _time(parent.get("created_at")) > _time(eligible_after)
    except ValueError:
        raise APIError("unavailable", field="issue_ref") from None
    if not recent:
        raise APIError("forbidden_scope", reason_code="t5_parent_before_eligibility")


def _time(value):
    if not isinstance(value, str):
        raise ValueError("native time is missing")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None or parsed > datetime.now(timezone.utc):
        raise ValueError("native time is unverified")
    return parsed


def _rows(response, scope, scope_field):
    if isinstance(response, list):
        rows = response
    elif isinstance(response, dict):
        rows = response.get("members")
        if (not isinstance(rows, list) or response.get("total", len(rows)) != len(rows)
                or response.get("has_more") or response.get("next_cursor") is not None):
            raise ValueError("membership directory is incomplete")
    else:
        raise ValueError("invalid membership directory")
    by_user = {}
    for row in rows:
        if not isinstance(row, dict) or row.get(scope_field) != scope:
            raise ValueError("wrong membership directory")
        member = project_uuid(row.get("user_id"))
        if member in by_user:
            raise ValueError("duplicate native member")
        by_user[member] = row
    return by_user


@dataclass(frozen=True)
class WorkspaceGrant:
    entry: dict
    policy: ApprovalProjectSettings
    rule: dict
    registrar: str
    fingerprint: str


def resolve_workspace(config, workspace_id, project_id):
    from .v2_approvals import _native_client, _native_get

    project_uuid(project_id)
    rule = workspace_rule(config, workspace_id)
    if (rule is None or not rule["enabled"] or not (rule["relay_enabled"] or rule["report_enabled"])
            or project_id in rule["excluded_projects"] or project_blocks_workspace(config, workspace_id, project_id)):
        return None
    witness_scope = rule["witness_scope"]
    clients = (config.get("github_oauth") or {}).get("confidential_clients", {})
    witnesses = [value for value in clients.values() if value.get("caller_scope") == witness_scope]
    if len(witnesses) != 1 or witnesses[0].get("enabled") is not True:
        return None
    native = dict(rule["native"])
    reader = native.pop("expected_user_id")
    policy = ApprovalProjectSettings.model_validate({**native, "workspace_id": workspace_id, "write_enabled": True})
    if policy.private_http is not None and policy.private_http.expected_user_id != reader:
        raise ValueError("native identity references differ")
    timeout = config.get("timeout_seconds", 15)

    try:
        with _native_client(policy, timeout, field="project_id") as client:
            if policy.private_http is None:
                identity, _ = _native_get(client, "/api/me", field="workspace_id")
                if not isinstance(identity, dict) or identity.get("id") != reader:
                    raise ValueError("native workspace reader identity mismatch")
            project, _ = _native_get(client, f"/api/projects/{project_id}", field="project_id")
            if not isinstance(project, dict) or project.get("id") != project_id or project.get("workspace_id") != workspace_id:
                return None
            if "archived_at" not in project or project.get("status") not in {
                    "planned", "in_progress", "paused", "completed", "cancelled"}:
                raise ValueError("native project state is unverified")
            if project["archived_at"] is not None or project["status"] not in {"planned", "in_progress"}:
                return None
            visibility = project.get("visibility")
            if visibility not in ("private", "workspace"):
                raise ValueError("native visibility is unverified")
            lead_type = project.get("lead_type")
            if lead_type is None and project.get("lead_id") is None:
                return None
            if lead_type not in ("agent", "member"):
                raise ValueError("native lead is unverified")
            lead_id = project_uuid(project.get("lead_id"))
            registrar = f"multica-{lead_type}-{lead_id}"
            scopes = config.get("registrar_scopes")
            if scopes is None:
                scopes = configured_registrars(config)
            if not isinstance(scopes, (list, tuple)) or any(not isinstance(scope, str) for scope in scopes):
                raise ValueError("registered identity scopes are unverified")
            if registrar not in scopes:
                return None
            owner = lead_id
            if lead_type == "agent":
                agent, _ = _native_get(client, f"/api/agents/{lead_id}", field="project_id")
                if not isinstance(agent, dict) or (agent.get("id"), agent.get("workspace_id")) != (lead_id, workspace_id):
                    return None
                if "archived_at" in agent and agent["archived_at"] is not None:
                    return None
                if agent.get("owner_id") is None:
                    return None
                owner = project_uuid(agent["owner_id"])
            members, _ = _native_get(client, f"/api/workspaces/{workspace_id}/members", field="workspace_id")
            membership = _rows(members, workspace_id, "workspace_id")
            delegator = rule["delegated_by"]
            required = {owner, reader, delegator, rule["witness_user_id"], *policy.approver_ids}
            if not required.issubset(membership) or membership[delegator].get("role") not in ("owner", "admin"):
                return None
            workspace_times = {uid: _time(membership[uid].get("joined_at") or membership[uid].get("created_at"))
                               for uid in required}
            project_times = {}
            if visibility == "private":
                visible, _ = _native_get(client, f"/api/projects/{project_id}/members", field="project_id")
                private = _rows(visible, project_id, "project_id")
                required = {owner, reader, rule["witness_user_id"], *policy.approver_ids}
                if not required.issubset(private):
                    return None
                project_times = {uid: _time(private[uid].get("created_at")) for uid in required}
    except APIError as exc:
        if exc.code == "forbidden_scope":
            return None
        raise ValueError("native workspace authority unavailable") from None

    # The native response has no separate appointment/access revision. The
    # last project edit is a conservative boundary for a first registration.
    created = _time(project.get("created_at"))
    updated = _time(project.get("updated_at"))
    if updated < created:
        raise ValueError("native project timestamps disagree")
    declared = _time(rule["eligible_after"])
    eligible_after = max(declared, created, updated, *workspace_times.values(), *project_times.values()).isoformat()
    if workspace_rule(config, workspace_id) != rule or project_blocks_workspace(config, workspace_id, project_id):
        raise ValueError("workspace relay changed during native read")
    fingerprint = sha256(json.dumps([
        project_id, workspace_id, rule["instance_id"], rule["delegation_id"], declared.isoformat(), delegator,
        witness_scope, rule["witness_user_id"], sorted(policy.approver_ids), str(policy.web_origin),
        str(policy.api_origin), policy.workspace_slug, visibility, lead_type, lead_id, owner,
        sorted((uid, time.isoformat()) for uid, time in workspace_times.items()),
        sorted((uid, time.isoformat()) for uid, time in project_times.items()),
    ], separators=(",", ":")).encode()).hexdigest()
    entry = {
        "project_id": project_id, "workspace_id": workspace_id, "instance_id": rule["instance_id"],
        "issue_base_url": f"{str(policy.web_origin).rstrip('/')}/{policy.workspace_slug}/issues",
        "recipient": "cloud-dot", "approvers": sorted(policy.approver_ids),
        "actions": {"business.approval-relay": {"endpoint": "accepted"}}, "source": "workspace",
        "delegation_id": rule["delegation_id"], "eligible_after": eligible_after,
    }
    return WorkspaceGrant(entry, policy, rule, registrar, fingerprint)


def workspace_enrollment(config, workspace_id, project_id, *, request_id=None):
    """Decision Service UID reader. Read a frozen boundary only for the same native qualification."""
    grant = resolve_workspace(config, workspace_id, project_id)
    if grant is None:
        return None
    entry = grant.entry
    if request_id is not None:
        source = config.get("db_path")
        if not isinstance(source, (str, Path)):
            raise ValueError("approval database path is unavailable")
        path = Path(source)
        if not path.is_absolute():
            raise ValueError("approval database path is unverified")
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                bound = conn.execute("""SELECT eligibility_hash, eligible_after FROM v2_t5_workspace_approvals
                    WHERE request_id=? AND workspace_id=? AND project_id=? AND delegation_id=?""",
                    (request_id, workspace_id, project_id, entry["delegation_id"])).fetchone()
        except sqlite3.Error:
            raise ValueError("frozen workspace eligibility unavailable") from None
        if bound is None or bound[0] != grant.fingerprint:
            return None
        entry = {**entry, "eligible_after": _time(bound[1]).isoformat()}
    return entry, grant.policy.model_dump(mode="json")
