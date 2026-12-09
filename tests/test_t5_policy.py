"""Exercise T5 authority through the normal MCP route and host configuration."""

from copy import deepcopy
import json
import os

import pytest

from decision_service import t5_policy
from decision_service.settings import Settings
from test_confidential_oauth import CLIENT_ID, NATIVE_MEMBER, open_client, setup_oauth
from test_mcp import call, rpc
from test_v2_approvals import (
    CURRENT_AUTH, CURRENT_LEAD, NEXT_AUTH, NEXT_LEAD, OTHER, PROJECT, READER, WORKSPACE, WRITER,
    inherited_settings, native, write_appointment,
)


PROJECT_BINDING = {"instance_id": "fixture", "enabled": True}
REQUEST = {"project_id": PROJECT, "workspace_id": WORKSPACE, "instance_id": "fixture"}
EXPECTED = {
    **REQUEST, "recipient": "cloud-dot", "approvers": [NATIVE_MEMBER],
    "issue_base_url": "https://multica.example.test/isolated/issues",
    "actions": {"business.approval-relay": {"endpoint": "accepted"}}, "source": "explicit",
}


def relay_config(tmp_path, native):
    settings = setup_oauth(tmp_path, native)
    settings["mcp_allowed_hosts"] = ["gateway.test"]
    g8 = settings["github_oauth"]["confidential_clients"][CLIENT_ID]
    g8["caller_scope"] = "g8-private-approval"
    g8["permissions"] = ["approval_read", "approval_attest"]
    settings["approval_projects"][PROJECT]["approver_ids"] = [NATIVE_MEMBER]
    return settings


def test_worker_policy_checks_project_exclusions_classification_and_existing_witness(tmp_path, native):
    config = Settings.model_validate(relay_config(tmp_path, native)).model_dump(mode="json")
    project = config["approval_projects"][PROJECT]
    project["t5_relay"] = PROJECT_BINDING
    assert t5_policy.effective(config, PROJECT) == EXPECTED
    assert "standard" not in t5_policy.effective(config, PROJECT)
    assert t5_policy.effective(config, OTHER) is None
    with pytest.raises(ValueError):
        t5_policy.effective(config, WORKSPACE)

    config["t5_relay_workspaces"] = {
        WORKSPACE: {**PROJECT_BINDING, "excluded_projects": [PROJECT]},
    }
    assert t5_policy.effective(config, PROJECT) is None
    default = config["t5_relay_workspaces"][WORKSPACE]
    default["excluded_projects"] = []
    project["t5_relay"] = None
    with pytest.raises(ValueError, match="class is unknown"):
        t5_policy.effective(config, PROJECT)
    project["t5_project_class"] = "formal"
    assert t5_policy.effective(config, PROJECT) == {**EXPECTED, "source": "workspace"}
    default["enabled"] = False
    assert t5_policy.effective(config, PROJECT) is None
    default["enabled"] = True

    project["t5_relay"] = {**PROJECT_BINDING, "enabled": False}
    assert t5_policy.effective(config, PROJECT) is None
    project["t5_relay"] = PROJECT_BINDING
    for category in ("archived", "validation", "test"):
        project["t5_project_class"] = category
        assert t5_policy.effective(config, PROJECT) is None
    project["t5_project_class"] = "formal"
    project["pilot_request"] = {"request_id": "closed-original-pilot"}
    assert t5_policy.effective(config, PROJECT) is None
    project["pilot_request"] = None
    project["pilot_requests"] = [{"request_id": "another-original-pilot"}]
    assert t5_policy.effective(config, PROJECT) is None
    project["pilot_requests"] = None
    project["write_enabled"] = False
    assert t5_policy.effective(config, PROJECT) is None
    project["write_enabled"] = True

    g8 = config["github_oauth"]["confidential_clients"][CLIENT_ID]
    g8["enabled"] = False
    assert t5_policy.effective(config, PROJECT) is None
    g8["enabled"] = True
    g8["project_id"] = OTHER
    assert t5_policy.effective(config, PROJECT) is None
    g8["project_id"] = None
    g8["permissions"] = None
    g8["project_grants"] = {OTHER: ["approval_attest", "approval_read"], PROJECT: ["approval_read"]}
    assert t5_policy.effective(config, PROJECT) is None
    g8["project_grants"][PROJECT].append("approval_attest")
    assert t5_policy.effective(config, PROJECT) == EXPECTED


def test_real_mcp_authorizes_both_approval_permissions_on_the_requested_project(tmp_path, native):
    config = relay_config(tmp_path, native)
    config["approval_projects"][PROJECT]["t5_relay"] = PROJECT_BINDING
    config["callers"]["t5-split-permissions"] = {
        "caller_scope": "split", "project_ids": [PROJECT, OTHER], "bank_ids": [], "v1_enabled": False,
        "v2_grants": {PROJECT: ["approval_open"], OTHER: ["approval_read"]},
    }
    split = {"Authorization": "Bearer t5-split-permissions"}
    with open_client(config) as client:
        def catalog(auth):
            return {tool["name"]: tool for tool in rpc(client, "tools/list", auth=auth).json()["result"]["tools"]}

        tool = catalog(WRITER)["get_t5_enrollment"]
        assert tool["annotations"]["readOnlyHint"] is True
        assert set(tool["inputSchema"]["required"]) == set(REQUEST)
        assert "get_t5_enrollment" not in catalog(READER)
        assert "get_t5_enrollment" not in catalog(split)
        assert rpc(client, "tools/list", auth={}).status_code == 401
        assert call(client, "get_t5_enrollment", REQUEST, auth=WRITER) == (EXPECTED, False)

        for query, auth in (
            (REQUEST, READER), (REQUEST, split),
            ({**REQUEST, "workspace_id": OTHER}, WRITER),
            ({**REQUEST, "instance_id": "untrusted"}, WRITER),
            ({**REQUEST, "project_id": OTHER}, WRITER),
        ):
            response, failed = call(client, "get_t5_enrollment", query, auth=auth)
            assert failed and response["error"]["code"] == "forbidden_scope"
        invalid, failed = call(client, "get_t5_enrollment", {**REQUEST, "workspace_id": "invalid"}, auth=WRITER)
        assert failed and invalid["error"]["fields"] == ["workspace_id"]


def test_t5_lookup_follows_current_project_registrar_and_expires_with_the_directory(tmp_path, native):
    config = relay_config(tmp_path, native)
    inherited, directory = inherited_settings(tmp_path, native)
    config["workspace_registration"] = inherited.workspace_registration
    config["callers"] |= inherited.callers
    config["approval_projects"][PROJECT]["t5_relay"] = PROJECT_BINDING
    write_appointment(directory, CURRENT_LEAD)
    with open_client(config) as client:
        def read(auth):
            return call(client, "get_t5_enrollment", REQUEST, auth=auth)

        assert read(CURRENT_AUTH) == (EXPECTED, False)
        denied, failed = read(NEXT_AUTH)
        assert failed and denied["error"]["code"] == "forbidden_scope"
        write_appointment(directory, NEXT_LEAD)
        denied, failed = read(CURRENT_AUTH)
        assert failed and denied["error"]["code"] == "forbidden_scope"
        assert read(NEXT_AUTH) == (EXPECTED, False)
        write_appointment(directory, NEXT_LEAD, age=601)
        denied, failed = read(NEXT_AUTH)
        assert failed and denied["error"]["code"] == "forbidden_scope"


def test_mcp_reloads_policy_without_restart_and_never_uses_a_stale_allow(tmp_path, native, monkeypatch):
    monkeypatch.setattr(t5_policy, "POLICY_OWNER_UID", os.getuid())
    config = relay_config(tmp_path, native)
    policy_file = tmp_path / "t5-relay.json"
    config["t5_relay_policy_file"] = str(policy_file)
    conflicted = deepcopy(config)
    conflicted["approval_projects"][PROJECT]["t5_relay"] = PROJECT_BINDING
    with pytest.raises(ValueError, match="cannot be combined"):
        Settings.model_validate(conflicted)

    def replace_policy(value):
        temporary = tmp_path / "new-policy"
        temporary.write_text(json.dumps(value))
        temporary.chmod(0o640)
        temporary.replace(policy_file)

    with open_client(config) as client:
        def read():
            return call(client, "get_t5_enrollment", REQUEST, auth=WRITER)

        unavailable, failed = read()
        assert failed and unavailable["error"]["code"] == "unavailable"
        replace_policy({"projects": {PROJECT: {"t5_relay": PROJECT_BINDING}}})
        assert read() == (EXPECTED, False)
        replace_policy({"projects": {PROJECT: {"t5_relay": {**PROJECT_BINDING, "enabled": False}}}})
        denied, failed = read()
        assert failed and denied["error"]["code"] == "forbidden_scope"
        replace_policy({"workspaces": {WORKSPACE: PROJECT_BINDING},
                        "projects": {PROJECT: {"t5_project_class": "formal"}}})
        assert read() == ({**EXPECTED, "source": "workspace"}, False)
        replace_policy({"projects": {PROJECT: {"t5_relay": PROJECT_BINDING,
                                               "approval_attest": True}}})
        unavailable, failed = read()
        assert failed and unavailable["error"]["code"] == "unavailable"
        replace_policy({"projects": {PROJECT: {"t5_relay": PROJECT_BINDING}}})
        policy_file.chmod(0o660)
        unavailable, failed = read()
        assert failed and unavailable["error"]["code"] == "unavailable"
        replace_policy({"projects": {PROJECT: {"t5_relay": PROJECT_BINDING},
                                     OTHER: {"unknown": "invalid unrelated policy"}}})
        assert read() == (EXPECTED, False)
