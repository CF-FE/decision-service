"""Project-scoped T5 relay authorization shared by Decision Service and local hosts."""

import json
import os
from datetime import datetime
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
from uuid import UUID


INSTANCE_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
PROJECT_CLASSES = {"formal", "validation", "test", "archived"}
WITNESS = "g8-private-approval"
REQUIRED_WITNESS_GRANTS = {"approval_read", "approval_attest"}
MAX_POLICY_BYTES = 256 * 1024
POLICY_OWNER_UID = 0


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("expected a canonical UUID")
    return value


def _object(value):
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def _unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate T5 policy field")
    return result


def _read_policy(value):
    if not isinstance(value, (str, Path)):
        raise ValueError("invalid T5 policy path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid T5 policy path")
    try:
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            directory = os.fstat(directory_fd)
            if directory.st_uid != POLICY_OWNER_UID or directory.st_mode & 0o022:
                raise ValueError("untrusted T5 policy directory")
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
        with os.fdopen(fd, "rb") as source:
            metadata = os.fstat(source.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != POLICY_OWNER_UID
                    or metadata.st_mode & 0o022 or metadata.st_size > MAX_POLICY_BYTES):
                raise ValueError("untrusted T5 policy file")
            payload = source.read(MAX_POLICY_BYTES + 1)
        if len(payload) > MAX_POLICY_BYTES:
            raise ValueError("T5 policy is too large")
        policy = _object(json.loads(payload, object_pairs_hook=_unique_object))
    except (OSError, ValueError, RecursionError):
        raise ValueError("T5 policy unavailable") from None
    if policy.keys() - {"projects", "workspaces", "workspace_relays"}:
        raise ValueError("unsupported T5 policy fields")
    return policy


def _relay_overlay(config):
    path = config.get("t5_relay_policy_file")
    if path is not None:
        if config.get("workspace_relays"):
            raise ValueError("inline workspace relays cannot replace the configured policy file")
        return _read_policy(path)
    return {}


def workspace_rules(config):
    """Read the authority's workspace declarations without resolving any native project."""
    overlay = _relay_overlay(config)
    return _object(overlay.get("workspace_relays", config.get("workspace_relays", {})))


def workspace_rule(config, workspace_id):
    """Return one validated declaration. No native or credential data is read."""
    rule = workspace_rules(config).get(_uuid(workspace_id))
    if rule is None:
        return None
    rule = _object(rule)
    fields = {"enabled", "relay_enabled", "report_enabled", "instance_id", "delegation_id",
              "eligible_after", "delegated_by", "witness_scope", "witness_user_id", "excluded_projects", "native"}
    native_fields = {"web_origin", "api_origin", "workspace_slug", "token_file", "expected_user_id",
                     "approver_ids", "private_http"}
    if rule.keys() - fields:
        raise ValueError("unsupported workspace relay fields")
    instance, enabled, excluded = _binding({
        field: rule[field] for field in ("instance_id", "enabled", "excluded_projects") if field in rule
    }, workspace=True)
    delegation_id = rule.get("delegation_id")
    witness = rule.get("witness_scope")
    if (not isinstance(delegation_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", delegation_id)
            or not isinstance(witness, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", witness)):
        raise ValueError("invalid relay delegation or witness identity")
    _uuid(rule.get("delegated_by"))
    _uuid(rule.get("witness_user_id"))
    value = rule.get("eligible_after")
    if not isinstance(value, str) or datetime.fromisoformat(value).utcoffset() is None:
        raise ValueError("workspace relay requires a timezone-aware eligibility boundary")
    native = _object(rule.get("native"))
    if native.keys() - native_fields or not (native_fields - {"private_http"}) <= native.keys():
        raise ValueError("workspace relay native policy is incomplete")
    _uuid(native["expected_user_id"])
    if not isinstance(native["approver_ids"], list) or not native["approver_ids"]:
        raise ValueError("workspace relay requires configured native approvers")
    for approver in native["approver_ids"]:
        _uuid(approver)
    relay = rule.get("relay_enabled", True)
    report = rule.get("report_enabled", True)
    if type(relay) is not bool or type(report) is not bool:
        raise ValueError("invalid workspace relay action flags")
    return {**rule, "instance_id": instance, "enabled": enabled, "relay_enabled": relay,
            "report_enabled": report, "excluded_projects": sorted(excluded)}


def project_blocks_workspace(config, workspace_id, project_id):
    """Preserve existing explicit project policy and exclusions above new inheritance."""
    project = _object(_object(config.get("approval_projects", {})).get(project_id, {}))
    if project and (project.get("workspace_id") != workspace_id or project.get("write_enabled", False) is not True):
        return True
    overlay = _relay_overlay(config)
    explicit = _object(_object(overlay.get("projects", {})).get(project_id, {})).get(
        "t5_relay", project.get("t5_relay")
    )
    default = _object(overlay.get("workspaces", config.get("t5_relay_workspaces", {}))).get(workspace_id)
    return explicit is not None or (default is not None and project_id in _binding(default, workspace=True)[2])


def _binding(value, *, workspace=False):
    binding = _object(value)
    keys = {"enabled", "instance_id", "excluded_projects"} if workspace else {"enabled", "instance_id"}
    instance = binding.get("instance_id")
    enabled = binding.get("enabled", False)
    if (binding.keys() - keys or not isinstance(instance, str) or not re.fullmatch(INSTANCE_PATTERN, instance)
            or type(enabled) is not bool):
        raise ValueError("invalid T5 policy binding")
    exclusions = binding.get("excluded_projects", [])
    if not isinstance(exclusions, list):
        raise ValueError("invalid T5 project exclusions")
    return instance, enabled, {_uuid(project) for project in exclusions}


def _has_witness(config, project_id):
    oauth = config.get("github_oauth")
    if oauth is None:
        return False
    clients = _object(_object(oauth).get("confidential_clients", {}))
    witnesses = [client for value in clients.values() if (client := _object(value)).get("caller_scope") == WITNESS]
    if len(witnesses) > 1:
        raise ValueError("ambiguous T5 witness")
    if not witnesses:
        return False
    client, = witnesses
    if type(client.get("enabled", False)) is not bool:
        raise ValueError("invalid T5 witness status")
    if not client.get("enabled"):
        return False
    by_project = client.get("project_grants")
    if by_project is not None:
        if client.get("project_id") is not None or client.get("permissions") is not None:
            raise ValueError("ambiguous T5 witness project grants")
        permissions = _object(by_project).get(project_id, [])
    elif client.get("project_id") == project_id:
        permissions = client.get("permissions") or []
    else:
        return False
    if not isinstance(permissions, list) or any(
            grant not in ("approval_read", "approval_attest", "approval_open") for grant in permissions):
        raise ValueError("invalid T5 witness project grants")
    return REQUIRED_WITNESS_GRANTS.issubset(permissions)


def effective(config: dict, project_id: str) -> dict | None:
    """Return the allowed relay projection, None for denial, or raise on unknown authority."""
    _uuid(project_id)
    policies = _object(_object(config).get("approval_projects", {}))
    project = _object(policies.get(project_id))
    if project.get("pilot_request") is not None or project.get("pilot_requests") is not None:
        return None
    write_enabled = project.get("write_enabled", False)
    if type(write_enabled) is not bool:
        raise ValueError("invalid approval write setting")
    if not write_enabled:
        return None
    workspace_id = _uuid(project.get("workspace_id"))
    workspaces = _object(config.get("t5_relay_workspaces", {}))
    project_relay = {key: project.get(key) for key in ("t5_relay", "t5_project_class")}
    policy_file = config.get("t5_relay_policy_file")
    if policy_file is not None:
        if workspaces or any(value is not None for value in project_relay.values()):
            raise ValueError("inline and file-backed T5 policy cannot be combined")
        overlay = _read_policy(policy_file)
        project_relay = _object(_object(overlay.get("projects", {})).get(project_id, {}))
        workspaces = _object(overlay.get("workspaces", {}))
        if project_relay.keys() - {"t5_relay", "t5_project_class"}:
            raise ValueError("unsupported T5 project policy fields")
    category = project_relay.get("t5_project_class")
    if category is not None:
        if not isinstance(category, str) or category not in PROJECT_CLASSES:
            raise ValueError("unknown T5 project class")
        if category != "formal":
            return None
    default = workspaces.get(workspace_id)
    binding = _binding(default, workspace=True) if default is not None else None
    if binding is not None and project_id in binding[2]:
        return None
    explicit = project_relay.get("t5_relay")
    if explicit is not None:
        instance_id, enabled, _ = _binding(explicit)
        if not enabled:
            return None
        if binding is not None and instance_id != binding[0]:
            raise ValueError("conflicting T5 workspace and project instances")
        source = "explicit"
    else:
        if binding is None or not binding[1]:
            return None
        if category is None:
            raise ValueError("T5 project class is unknown")
        instance_id, source = binding[0], "workspace"

    approvers = project.get("approver_ids", [])
    if not isinstance(approvers, list):
        raise ValueError("invalid T5 approver directory")
    if not approvers or not _has_witness(config, project_id):
        return None
    approvers = sorted({_uuid(approver) for approver in approvers})
    origin = project.get("web_origin")
    slug = project.get("workspace_slug")
    if not isinstance(origin, str) or not isinstance(slug, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", slug):
        raise ValueError("invalid T5 native origin")
    web = urlsplit(origin)
    _ = web.port
    if (web.scheme not in ("http", "https") or not web.hostname or web.username is not None or web.password is not None
            or web.path not in ("", "/") or "?" in origin or "#" in origin or any(c.isspace() for c in origin)):
        raise ValueError("invalid T5 native origin")
    return {
        "project_id": project_id, "workspace_id": workspace_id, "instance_id": instance_id,
        "issue_base_url": f"{origin.rstrip('/')}/{slug}/issues",
        "recipient": "cloud-dot", "approvers": approvers,
        "actions": {"business.approval-relay": {"endpoint": "accepted"}}, "source": source,
    }
