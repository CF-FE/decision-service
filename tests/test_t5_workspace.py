"""Native T5 workspace enrolment through the normal MCP and OAuth paths."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Thread
from urllib.parse import urlsplit

from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy.upstream import AsyncOAuth2Client
from fastmcp.server.auth.providers.github import GitHubTokenVerifier

from decision_service import t5_policy
from decision_service.storage import canonical
from decision_service.t5_workspace import workspace_enrollment
from test_confidential_oauth import CALLBACK, CLIENT_ID, credentials, exchange, issue_code, open_client, setup_oauth
from test_mcp import call
from test_v2_approvals import COMMENT, CURRENT_AUTH, CURRENT_LEAD, CURRENT_TOKEN, ISSUE_ID, OTHER, PROJECT, WORKSPACE


APPROVER = "00000000-0000-4000-8000-000000000031"
READER = "00000000-0000-4000-8000-000000000032"
AGENT_OWNER = "00000000-0000-4000-8000-000000000033"
G8 = "00000000-0000-4000-8000-000000000034"
ROLE = "multica-agent-" + CURRENT_LEAD
EPOCH = datetime(2020, 1, 1, tzinfo=timezone.utc)
REQUEST = "t5-standard-" + "a" * 64


def at(day):
    return (EPOCH + timedelta(days=day)).isoformat()


def envelope(project, request, action="business.approval-relay"):
    return canonical({
        "job_id": "t5-" + sha256(canonical([project, request]).encode()).hexdigest(),
        "request_id": request, "action": action, "version": "v1", "endpoint": "accepted",
        "scope": '对象 "样件"\n拟请示的业务动作 "核对原件"\n边界 "只签收一次"',
    })


@contextmanager
def native_workspace():
    projects = {
        p: {"id": p, "workspace_id": WORKSPACE, "archived_at": None, "status": "in_progress",
            "visibility": "workspace", "created_at": at(1), "updated_at": at(1),
            "lead_type": "agent", "lead_id": CURRENT_LEAD} for p in (PROJECT, OTHER)
    }
    issue = {"id": ISSUE_ID, "workspace_id": WORKSPACE, "project_id": PROJECT, "identifier": "FIX-1"}
    comment = {"id": COMMENT, "issue_id": ISSUE_ID, "created_at": at(3), "content": envelope(PROJECT, REQUEST)}
    members = [{"user_id": uid, "workspace_id": WORKSPACE, "created_at": at(0),
                "role": "owner" if uid == APPROVER else "member"} for uid in (APPROVER, READER, AGENT_OWNER, G8)]
    private_members = [{"project_id": PROJECT, "user_id": uid, "created_at": at(2)}
                       for uid in (APPROVER, READER, AGENT_OWNER, G8)]
    agent = {"id": CURRENT_LEAD, "workspace_id": WORKSPACE, "archived_at": None, "owner_id": AGENT_OWNER}

    class Native(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            responses = {
                "/api/me": {"id": READER},
                f"/api/projects/{PROJECT}": projects[PROJECT],
                f"/api/projects/{OTHER}": projects[OTHER],
                f"/api/projects/{PROJECT}/members": {"members": private_members, "total": len(private_members)},
                f"/api/agents/{CURRENT_LEAD}": agent,
                f"/api/issues/{ISSUE_ID}": issue,
                f"/api/issues/{ISSUE_ID}/comments": [comment],
                f"/api/workspaces/{WORKSPACE}/members": members,
            }
            trusted = (self.headers.get("Authorization") == "Bearer native-fixture"
                       and self.headers.get("X-Workspace-ID") == WORKSPACE)
            chosen = responses.get(path) if trusted else None
            payload = json.dumps(chosen).encode()
            self.send_response(200 if chosen is not None else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Native) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", projects, comment, members, private_members
        finally:
            server.shutdown()
            thread.join()


def relay_fixture(tmp_path, native, monkeypatch):
    monkeypatch.setattr(t5_policy, "POLICY_OWNER_UID", os.getuid())
    config = setup_oauth(tmp_path, native)
    token_file = config["approval_projects"][PROJECT]["token_file"]
    config["approval_projects"] = {}
    config["callers"][CURRENT_TOKEN] = {
        "caller_scope": ROLE, "project_ids": [], "bank_ids": [], "v1_enabled": False,
    }
    witness = config["github_oauth"]["confidential_clients"][CLIENT_ID]
    del witness["project_id"]
    witness["t5_workspace_only"] = True
    overlay = tmp_path / "relay.json"
    config["t5_relay_policy_file"] = str(overlay)
    rule = {"enabled": True, "instance_id": "fixture", "delegation_id": "approved-workspace-1",
            "eligible_after": at(0), "delegated_by": APPROVER, "witness_user_id": G8,
            "witness_scope": witness["caller_scope"], "native": {
                "web_origin": "https://multica.example.test", "api_origin": native[0], "workspace_slug": "isolated",
                "token_file": str(token_file), "expected_user_id": READER, "approver_ids": [APPROVER],
            }}

    def update():
        path = overlay.with_suffix(".next")
        path.write_text(json.dumps({"workspace_relays": {WORKSPACE: rule}}))
        path.replace(overlay)

    update()
    return config, rule, update


def test_real_oauth_and_original_registrar_persist_and_read_a_new_workspace_request(tmp_path, monkeypatch):
    async def exchange_fixture(_, **kwargs):
        return {"access_token": "upstream-fixture", "refresh_token": "upstream-refresh",
                "scope": "read:user", "token_type": "Bearer", "expires_in": 3600}

    async def verify_fixture(_, token):
        return AccessToken(token=token, claims={"login": "fixture"}, scopes=["read:user"], client_id="upstream-id")

    monkeypatch.setattr(AsyncOAuth2Client, "fetch_token", exchange_fixture)
    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", verify_fixture)
    with native_workspace() as native:
        config, rule, update = relay_fixture(tmp_path, native, monkeypatch)
        query = {"project_id": PROJECT, "workspace_id": WORKSPACE, "instance_id": "fixture"}
        read = {"project_id": PROJECT, "request_id": REQUEST}
        issue_ref = f"https://multica.example.test/isolated/issues/{ISSUE_ID}#comment-{COMMENT}"
        open_args = {**read, "issue_ref": issue_ref, "scope": envelope(PROJECT, REQUEST)}
        with open_client(config) as client:
            g8_auth = credentials(exchange(client, issue_code(client, CLIENT_ID, CALLBACK)).raise_for_status().json())
            for auth in (g8_auth, {"Authorization": "Bearer fixture-read"}):
                result, failed = call(client, "get_t5_enrollment", query, auth=auth)
                assert failed and result["error"]["code"] == "forbidden_scope"
            wrong, failed = call(client, "get_t5_enrollment", {**query, "instance_id": "other"}, auth=CURRENT_AUTH)
            assert failed and wrong["error"]["code"] == "forbidden_scope"
            entry, failed = call(client, "get_t5_enrollment", query, auth=CURRENT_AUTH)
            assert not failed and entry["eligible_after"] == at(1) and entry["delegation_id"] == rule["delegation_id"]
            assert call(client, "open_approval_request", open_args, auth=g8_auth)[1]
            assert call(client, "open_approval_request", {**open_args, "scope": envelope(PROJECT, REQUEST, "publish")},
                        auth=CURRENT_AUTH)[1]
            pending, failed = call(client, "open_approval_request", open_args, auth=CURRENT_AUTH)
            assert not failed and pending["status"] == "pending"
            connection, failed = call(client, "get_approval_connection",
                                      {"project_id": PROJECT, "workspace_id": WORKSPACE}, auth=g8_auth)
            assert not failed and connection["permissions"] == ["approval_attest", "approval_read"]
            native[1][PROJECT].update(title="Renamed validation project", updated_at=at(5))
            approved_input = {**read, "decision": "approved", "approver_id": APPROVER, "reply_ref": "fixture-reply"}
            assert call(client, "record_approval_reply", approved_input, auth=CURRENT_AUTH)[1]
            approved, failed = call(client, "record_approval_reply", approved_input, auth=g8_auth)
            assert not failed and approved["status"] == "approved"
            receipt, failed = call(client, "get_approval_request", read, auth=g8_auth)
            assert receipt == approved
            assert not failed and receipt["eligible_after"] == entry["eligible_after"]
            assert receipt["delegation_id"] == rule["delegation_id"]
            helper, policy = workspace_enrollment(config, WORKSPACE, PROJECT, request_id=REQUEST)
            assert helper == entry and policy["workspace_id"] == WORKSPACE
            rule["relay_enabled"] = False
            update()
            assert call(client, "get_t5_enrollment", query, auth=CURRENT_AUTH)[1]
            assert call(client, "get_approval_request", read, auth=g8_auth) == (receipt, False)
            assert call(client, "record_approval_reply", approved_input, auth=g8_auth)[1]


def test_private_project_requires_every_original_native_identity(tmp_path, monkeypatch):
    with native_workspace() as native:
        config, _, _ = relay_fixture(tmp_path, native, monkeypatch)
        project, members, private = native[1][PROJECT], native[3], native[4]
        project["visibility"] = "private"
        entry, _ = workspace_enrollment(config, WORKSPACE, PROJECT)
        assert entry["eligible_after"] == at(2)
        for uid in (AGENT_OWNER, G8, APPROVER):
            row = next(member for member in private if member["user_id"] == uid)
            private.remove(row)
            assert workspace_enrollment(config, WORKSPACE, PROJECT) is None
            private.append(row)
        members[0]["role"] = "member"
        assert workspace_enrollment(config, WORKSPACE, PROJECT) is None
