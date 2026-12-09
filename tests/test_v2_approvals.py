from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from fastmcp.server.auth.providers.github import GitHubProvider
import httpx
import pytest

from decision_service.app import create_app
from decision_service.settings import GitHubOAuthSettings, Settings
from decision_service.workspace_directory import appointment_path
from test_mcp import call, rpc


PROJECT = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
COMMENT = "00000000-0000-4000-8000-000000000003"
WORKSPACE = "00000000-0000-4000-8000-000000000004"
ISSUE_ID = "00000000-0000-4000-8000-000000000005"
OTHER_ISSUE_ID = "00000000-0000-4000-8000-000000000006"
ISSUE = "https://multica.example.test/isolated/issues/FIX-1"
ISSUE_REF = ISSUE + f"#comment-{COMMENT}"
OTHER_ISSUE = "https://multica.example.test/isolated/issues/FIX-2"
APPROVER = "member-fixture"
BASE = f"/v2/projects/{PROJECT}/approvals"
OPEN = {"request_id": "isolated-1", "issue_ref": ISSUE_REF, "scope": "冻结 v2，保留原参数，补录一次"}
REPLY = {"decision": "approved", "approver_id": APPROVER, "reply_ref": "dot:isolated:dm-7:message-23"}
WRITER = {"Authorization": "Bearer fixture-g8"}
READER = {"Authorization": "Bearer fixture-lead"}
OUTSIDER = {"Authorization": "Bearer fixture-other"}
CURRENT_LEAD = "00000000-0000-4000-8000-000000000011"
NEXT_LEAD = "00000000-0000-4000-8000-000000000012"
NATIVE_READER = "00000000-0000-4000-8000-000000000013"
CURRENT_TOKEN, NEXT_TOKEN = "mds_" + "a" * 50, "mds_" + "b" * 50
CURRENT_AUTH = {"Authorization": f"Bearer {CURRENT_TOKEN}"}
NEXT_AUTH = {"Authorization": f"Bearer {NEXT_TOKEN}"}


@contextmanager
def native_directory(members=None):
    issues = {
        ISSUE_ID: {"id": ISSUE_ID, "workspace_id": WORKSPACE, "project_id": PROJECT, "identifier": "FIX-1"},
        OTHER_ISSUE_ID: {"id": OTHER_ISSUE_ID, "workspace_id": WORKSPACE, "project_id": OTHER, "identifier": "FIX-2"},
    }
    comments = {COMMENT: {"id": COMMENT, "issue_id": ISSUE_ID}}

    class NativeDirectory(BaseHTTPRequestHandler):
        def do_GET(self):
            target = urlsplit(self.path)
            query = parse_qs(target.query)
            pieces = target.path.removeprefix("/api/issues/").split("/")
            status, body = 404, {}
            if (self.headers.get("Authorization") != "Bearer native-fixture"
                    or self.headers.get("X-Workspace-ID") != WORKSPACE):
                status = 401
            elif target.path == f"/api/workspaces/{WORKSPACE}/members" and members is not None:
                status, body = 200, members
            elif pieces == ["search"]:
                status, body = 200, {"issues": [row for row in issues.values()
                                               if [row["identifier"]] == query.get("q")
                                               and [row["project_id"]] == query.get("project_id")]}
            elif len(pieces) == 1 and pieces[0] in issues:
                status, body = 200, issues[pieces[0]]
            elif len(pieces) == 2 and pieces[0] in issues and pieces[1] == "comments":
                anchors = [row for row in comments.values() if [row["id"]] == query.get("thread")
                           and row["issue_id"] == pieces[0]]
                if anchors:
                    status, body = 200, anchors
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), NativeDirectory) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", issues, comments
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def native():
    with native_directory() as directory:
        yield directory


def approval_settings(tmp_path, native, *, configured=True, enabled=True):
    def caller(scope, projects, permissions):
        return {"caller_scope": scope, "project_ids": projects, "bank_ids": [], "v1_enabled": False,
                "v2_grants": {project: permissions for project in projects}}

    token = tmp_path / "native-token"
    token.write_text("native-fixture")
    policy = {"write_enabled": enabled, "web_origin": "https://multica.example.test", "api_origin": native[0],
              "workspace_id": WORKSPACE, "workspace_slug": "isolated", "token_file": token, "approver_ids": [APPROVER]}
    return Settings(db_path=tmp_path / "decision-service.sqlite3", callers={
        "fixture-g8": caller("isolated-g8", [PROJECT, OTHER], ["approval_open", "approval_attest", "approval_read"]),
        "fixture-lead": caller("isolated-project-lead", [PROJECT], ["approval_read"]),
        "fixture-other": caller("isolated-other-project", [OTHER], ["approval_read"]),
        "fixture-audit": caller("isolated-auditor", [PROJECT], ["audit"]),
        "fixture-read": caller("isolated-reader", [PROJECT], ["read"]),
        "fixture-register": caller("isolated-registrar", [PROJECT], ["register"]),
    }, approval_projects={PROJECT: policy, OTHER: policy} if configured else {})


def inherited_settings(tmp_path, native, *, enabled=True):
    data = approval_settings(tmp_path, native, enabled=enabled).model_dump()
    directory = tmp_path / "directory.json"
    data["workspace_registration"] = {
        "workspace_id": WORKSPACE, "source_user_id": NATIVE_READER, "directory_path": directory,
        "active_after": datetime.now(timezone.utc) - timedelta(days=2),
        "existing_projects": [PROJECT], "excluded_projects": [OTHER],
    }
    data["callers"].update({
        token: {"caller_scope": f"multica-agent-{lead}", "project_ids": [], "bank_ids": [], "v1_enabled": False}
        for token, lead in ((CURRENT_TOKEN, CURRENT_LEAD), (NEXT_TOKEN, NEXT_LEAD))
    })
    return Settings.model_validate(data), directory


def write_appointment(directory, lead, *, age=0):
    now = datetime.now(timezone.utc)
    metadata = {"workspace_id": WORKSPACE, "source_user_id": NATIVE_READER,
                "fetched_at": int(now.timestamp()) - age}
    projects = [{"project_id": project_id, "name": name} for project_id, name in
                ((PROJECT, "试点项目"), (OTHER, "排除项目"))]
    directory.write_text(json.dumps({**metadata, "projects": projects}))
    rows = [{**project, "created_at": (now - timedelta(days=1)).isoformat(),
             "lead_type": "agent", "lead_id": lead} for project in projects]
    appointment_path(directory).write_text(json.dumps({**metadata, "projects": rows}))


def approval_client(settings):
    return TestClient(create_app(settings), base_url="http://127.0.0.1:8765")


def tool_info(client, auth):
    return {tool["name"]: set(tool["inputSchema"].get("required", []))
            for tool in rpc(client, "tools/list", auth=auth).json()["result"]["tools"]}


def test_approval_contract_and_replay_survive_restart(tmp_path, native):
    with approval_client(approval_settings(tmp_path, native)) as client:
        assert tool_info(client, WRITER) == {
            "open_approval_request": {"project_id", "request_id", "issue_ref", "scope"},
            "record_approval_reply": {"project_id", "request_id", "decision", "approver_id", "reply_ref"},
            "get_approval_request": {"project_id", "request_id"},
        }
        assert tool_info(client, READER) == {"get_approval_request": {"project_id", "request_id"}}
        pending, failed = call(client, "open_approval_request", {"project_id": PROJECT, **OPEN}, auth=WRITER)
        assert not failed
        assert {key: pending[key] for key in OPEN} == OPEN
        assert pending["project_id"] == PROJECT
        assert pending["status"] == "pending"
        assert "decision" not in pending
        assert client.post(BASE, headers=WRITER, json=OPEN).json() == pending
        assert client.get(BASE + "/isolated-1", headers=READER).json() == pending

        approved = client.post(BASE + "/isolated-1/reply", headers=WRITER, json=REPLY).raise_for_status().json()
        assert approved == {**pending, **REPLY, "status": "approved",
                            "attested_by": "isolated-g8", "attested_at": approved["attested_at"]}

    with approval_client(approval_settings(tmp_path, native)) as client:
        looked_up, failed = call(client, "get_approval_request",
                                 {"project_id": PROJECT, "request_id": "isolated-1"}, auth=READER)
        assert not failed and looked_up == approved
        replay, failed = call(client, "record_approval_reply",
                              {"project_id": PROJECT, "request_id": "isolated-1", **REPLY}, auth=WRITER)
        assert not failed and replay == approved
        assert client.post(BASE, headers=WRITER, json=OPEN).json() == pending

    with approval_client(approval_settings(tmp_path, native, enabled=False)) as client:
        assert tool_info(client, WRITER) == {"get_approval_request": {"project_id", "request_id"}}
        assert client.get(BASE + "/isolated-1", headers=READER).json() == approved
        assert client.post(BASE, headers=WRITER, json=OPEN).status_code == 403
        assert client.post(BASE + "/isolated-1/reply", headers=WRITER, json=REPLY).status_code == 403


def test_approval_rejects_untrusted_scope_and_conflicts(tmp_path, native):
    with approval_client(approval_settings(tmp_path, native)) as client:
        path = BASE + "/isolated-1"
        assert client.post(BASE, headers=WRITER, json={**OPEN, "issue_ref": OTHER_ISSUE}).status_code == 403
        assert client.post(BASE, headers=WRITER, json={**OPEN, "issue_ref": ISSUE + "#comment-other"}).status_code == 403
        assert client.post(BASE, headers=WRITER, json={
            **OPEN, "issue_ref": ISSUE + f"#comment-{OTHER_ISSUE_ID}",
        }).status_code == 403
        assert client.post(BASE, headers=WRITER, json={
            **OPEN, "issue_ref": ISSUE_REF.replace("/isolated/", "/other-workspace/"),
        }).status_code == 403
        assert client.post(BASE, headers=READER, json=OPEN).status_code == 403
        assert client.post(BASE, headers=WRITER, json=OPEN).raise_for_status().json()["status"] == "pending"
        assert client.post(BASE, headers=WRITER, json={**OPEN, "scope": "改为两次"}).status_code == 409
        assert client.post(f"/v2/projects/{OTHER}/approvals", headers=WRITER,
                           json={**OPEN, "issue_ref": OTHER_ISSUE}).status_code == 409
        assert client.get(path, headers=OUTSIDER).status_code == 403
        assert client.get(f"/v2/projects/{OTHER}/approvals/isolated-1", headers=OUTSIDER).status_code == 404
        assert client.get(path).status_code == 401
        assert client.post(path + "/reply", headers=READER, json=REPLY).status_code == 403
        assert client.post(path + "/reply", headers=WRITER,
                           json={**REPLY, "approver_id": "wrong-person"}).status_code == 403
        assert client.get(path, headers=READER).json()["status"] == "pending"

        declined = {**REPLY, "decision": "declined"}
        assert client.post(path + "/reply", headers=WRITER, json=declined).json()["status"] == "declined"
        assert client.post(path + "/reply", headers=WRITER, json=REPLY).status_code == 409
        assert client.post(BASE, headers=WRITER, json={**OPEN, "request_id": "isolated-2"}).is_success
        duplicate = client.post(BASE + "/isolated-2/reply", headers=WRITER, json=declined)
        assert duplicate.status_code == 409 and duplicate.json()["error"]["field"] == "reply_ref"
        assert client.get(BASE + "/isolated-2", headers=READER).json()["status"] == "pending"


def test_approval_pilot_freezes_one_request_without_a_project_registration_grant(tmp_path, native):
    data = approval_settings(tmp_path, native).model_dump()
    opener = f"multica-agent-{CURRENT_LEAD}"
    data["callers"][CURRENT_TOKEN] = {"caller_scope": opener, "project_ids": [], "bank_ids": [], "v1_enabled": False}
    data["approval_projects"][PROJECT]["pilot_request"] = {**OPEN, "opened_by": opener}
    with approval_client(Settings.model_validate(data)) as client:
        assert set(tool_info(client, CURRENT_AUTH)) == {"open_approval_request", "get_approval_request"}
        assert client.post(BASE, headers=WRITER, json=OPEN).status_code == 403
        assert client.post(BASE, headers=WRITER, json={**OPEN, "request_id": "isolated-2"}).status_code == 403
        assert client.post(BASE, headers=READER, json=OPEN).status_code == 403

        for field, value in (("request_id", "other"), ("issue_ref", ISSUE), ("scope", "未授权范围")):
            denied, failed = call(client, "open_approval_request", {"project_id": PROJECT, **OPEN, field: value},
                                  auth=CURRENT_AUTH)
            assert failed and denied["error"]["code"] == "forbidden_scope"
            assert denied["error"]["field"] == field
        result, failed = call(client, "open_approval_request", {"project_id": PROJECT, **OPEN}, auth=CURRENT_AUTH)
        assert not failed and result["status"] == "pending" and result["opened_by"] == opener
        assert client.post(BASE, headers=CURRENT_AUTH, json=OPEN).json() == result
        assert client.get(BASE + "/other", headers=CURRENT_AUTH).status_code == 403
        assert client.post(BASE + "/other/reply", headers=WRITER, json=REPLY).status_code == 403
        assert client.post(BASE + "/isolated-1/reply", headers=CURRENT_AUTH, json=REPLY).status_code == 403
        original = client.post(BASE + "/isolated-1/reply", headers=WRITER, json=REPLY).json()
        assert original["status"] == "approved"
        assert client.get(BASE + "/isolated-1", headers=CURRENT_AUTH).json() == original

        # The other project retains its ordinary approval policy.
        assert client.post(BASE.replace(PROJECT, OTHER), headers=WRITER,
                           json={**OPEN, "request_id": "other-request", "issue_ref": OTHER_ISSUE}).is_success

    next_opener = f"multica-agent-{NEXT_LEAD}"
    data["callers"][NEXT_TOKEN] = {"caller_scope": next_opener, "project_ids": [], "bank_ids": [], "v1_enabled": False}
    policy = data["approval_projects"][PROJECT]
    closed = {**policy.pop("pilot_request"), "write_enabled": False}
    next_request = {**OPEN, "request_id": "isolated-next", "scope": "原范围限定一次签收"}
    policy["pilot_requests"] = [closed, {**next_request, "opened_by": next_opener}]
    with approval_client(Settings.model_validate(data)) as client:
        assert tool_info(client, CURRENT_AUTH) == {"get_approval_request": {"project_id", "request_id"}}
        assert client.get(BASE + "/isolated-1", headers=CURRENT_AUTH).json() == original
        assert client.get(BASE + "/isolated-1", headers=WRITER).json() == original
        assert client.get(BASE + "/isolated-1", headers=NEXT_AUTH).status_code == 403
        assert client.get(BASE + "/isolated-next", headers=CURRENT_AUTH).status_code == 403
        assert client.post(BASE + "/isolated-1/reply", headers=WRITER, json=REPLY).status_code == 403
        assert client.post(BASE, headers=NEXT_AUTH, json=OPEN).status_code == 403

        result = client.post(BASE, headers=NEXT_AUTH, json=next_request).raise_for_status().json()
        assert result["status"] == "pending" and result["opened_by"] == next_opener
        assert client.get(BASE + "/isolated-next", headers=WRITER).json() == result
        assert client.post(BASE + "/isolated-next/reply", headers=WRITER,
                           json={**REPLY, "reply_ref": "dot:isolated:dm-7:message-next"}).json()["status"] == "approved"
        assert client.get(BASE + "/isolated-1", headers=WRITER).json() == original


def test_no_approval_write_without_trusted_project_configuration(tmp_path, native):
    with approval_client(approval_settings(tmp_path, native, configured=False)) as client:
        assert "open_approval_request" not in tool_info(client, WRITER)
        assert client.post(BASE, headers=WRITER, json=OPEN).status_code == 403
        assert client.post(BASE + "/isolated-1/reply", headers=WRITER, json=REPLY).status_code == 403
        denied, failed = call(client, "open_approval_request", {"project_id": PROJECT, **OPEN}, auth=WRITER)
        assert failed and denied["error"]["code"] == "forbidden_scope"


@pytest.mark.parametrize(("field", "value"), [("decision", "yes"), ("approver_id", ""), ("reply_ref", "   ")])
def test_http_and_mcp_name_invalid_approval_fields(tmp_path, native, field, value):
    with approval_client(approval_settings(tmp_path, native)) as client:
        input_data = {**REPLY, field: value}
        response = client.post(BASE + "/isolated-1/reply", headers=WRITER, json=input_data)
        assert response.status_code == 400 and response.json()["error"]["fields"] == [field]
        error, failed = call(client, "record_approval_reply", {
            "project_id": PROJECT, "request_id": "isolated-1", **input_data,
        }, auth=WRITER)
        assert failed and error == response.json()


def test_http_and_mcp_name_missing_approval_fields(tmp_path, native):
    with approval_client(approval_settings(tmp_path, native)) as client:
        response = client.post(BASE, headers=WRITER, json={"request_id": "isolated-1"})
        assert response.status_code == 400 and response.json()["error"]["fields"] == ["issue_ref", "scope"]
        error, failed = call(client, "open_approval_request", {"request_id": "isolated-1"}, auth=WRITER)
        assert failed and set(error["error"]["fields"]) == {"project_id", "issue_ref", "scope"}


def test_concurrent_replays_keep_one_attestation(tmp_path, native):
    with approval_client(approval_settings(tmp_path, native)) as client, ThreadPoolExecutor(max_workers=4) as pool:
        assert client.post(BASE, headers=WRITER, json=OPEN).is_success
        assert client.post(BASE, headers=WRITER, json={**OPEN, "request_id": "isolated-2"}).is_success

        def post(request_id):
            return client.post(f"{BASE}/{request_id}/reply", headers=WRITER, json=REPLY)

        results = list(pool.map(post, ["isolated-1", "isolated-2", "isolated-1", "isolated-2"]))
        assert results[0].status_code == results[2].status_code
        assert results[1].status_code == results[3].status_code
        assert sorted(result.status_code for result in results) == [200, 200, 409, 409]
        accepted = [result.json() for result in results if result.is_success]
        assert accepted[0] == accepted[1]


def test_first_reply_rechecks_the_frozen_native_issue_and_comment(tmp_path, native):
    with approval_client(approval_settings(tmp_path, native)) as client:
        assert client.post(BASE, headers=WRITER, json=OPEN).is_success
        native[1][ISSUE_ID]["project_id"] = OTHER
        path = BASE + "/isolated-1"
        assert client.post(path + "/reply", headers=WRITER, json=REPLY).status_code == 403
        native[1][ISSUE_ID]["project_id"] = PROJECT
        native[2][COMMENT]["deleted_at"] = "2026-12-03T00:00:00Z"
        assert client.post(path + "/reply", headers=WRITER, json=REPLY).status_code == 403
        assert client.get(path, headers=READER).json()["status"] == "pending"


def test_new_native_card_needs_no_configuration_change(tmp_path, native):
    with approval_client(approval_settings(tmp_path, native)) as client:
        issue_id = "00000000-0000-4000-8000-000000000007"
        new_request = {**OPEN, "issue_ref": f"https://multica.example.test/isolated/issues/{issue_id}"}
        assert client.post(BASE, headers=WRITER, json=new_request).status_code == 403
        native[1][issue_id] = {"id": issue_id, "workspace_id": WORKSPACE, "project_id": PROJECT, "identifier": "FIX-3"}
        assert client.post(BASE, headers=WRITER, json=new_request).raise_for_status().json()["status"] == "pending"


def test_enrolled_oauth_principal_can_attest_with_the_same_project_scope(tmp_path, native, monkeypatch):
    async def verify_token(_, token):
        return SimpleNamespace(claims={"login": token}, scopes=["read:user"])

    monkeypatch.setattr(GitHubProvider, "verify_token", verify_token)
    settings = approval_settings(tmp_path, native)
    settings.github_oauth = GitHubOAuthSettings(
        public_base_url="https://decision.example.test", principals={"github:g8-fixture": "isolated-g8"},
        allowed_client_redirect_uris=["http://127.0.0.1:*/callback"], client_id="fixture-client",
        client_secret="fixture-secret", signing_key="a" * 48,
    )
    enrolled = {"Authorization": "Bearer g8-fixture"}
    unknown = {"Authorization": "Bearer other-fixture"}
    with approval_client(settings) as client:
        assert client.post(BASE, headers=unknown, json=OPEN).status_code == 403
        pending, failed = call(client, "open_approval_request", {"project_id": PROJECT, **OPEN}, auth=enrolled)
        assert not failed and pending["opened_by"] == "isolated-g8"
        receipt = client.post(BASE + "/isolated-1/reply", headers=enrolled, json=REPLY).raise_for_status().json()
        assert receipt["attested_by"] == "isolated-g8"


def test_existing_project_reader_auditor_and_registrar_inherit_only_their_approval_actions(tmp_path, native):
    path = BASE + "/isolated-1"
    registrar = {"Authorization": "Bearer fixture-register"}
    with approval_client(approval_settings(tmp_path, native)) as client:
        assert {"open_approval_request", "get_approval_request"} <= tool_info(client, registrar).keys()
        assert "record_approval_reply" not in tool_info(client, registrar)
        pending = client.post(BASE, headers=registrar, json=OPEN).raise_for_status().json()
        assert pending["opened_by"] == "isolated-registrar"
        assert client.get(path, headers=registrar).json() == pending
        assert client.post(path + "/reply", headers=registrar, json=REPLY).status_code == 403
        for role in ("read", "audit"):
            reader = {"Authorization": f"Bearer fixture-{role}"}
            assert "get_approval_request" in tool_info(client, reader)
            assert "open_approval_request" not in tool_info(client, reader)
            receipt, failed = call(client, "get_approval_request", {
                "project_id": PROJECT, "request_id": "isolated-1",
            }, auth=reader)
            assert not failed and receipt == pending
            assert client.post(BASE, headers=reader, json=OPEN).status_code == 403
            assert client.get(f"/v2/projects/{OTHER}/approvals/isolated-1", headers=reader).status_code == 403

    with approval_client(approval_settings(tmp_path, native, configured=False)) as client:
        assert client.get(path, headers=registrar).status_code == 403
        assert "get_approval_request" not in tool_info(client, registrar)
        assert client.get(path, headers=READER).json() == pending


def test_derived_registrar_handoff_and_project_exclusion_follow_the_current_snapshot(tmp_path, native):
    settings, directory = inherited_settings(tmp_path, native)
    write_appointment(directory, CURRENT_LEAD)
    path = BASE + "/isolated-1"
    lookup = {"project_id": PROJECT, "request_id": OPEN["request_id"]}
    with approval_client(settings) as client:
        assert tool_info(client, NEXT_AUTH) == {}
        assert tool_info(client, CURRENT_AUTH).keys() == {"open_approval_request", "get_approval_request"}
        pending, failed = call(client, "open_approval_request", {"project_id": PROJECT, **OPEN}, auth=CURRENT_AUTH)
        assert not failed and pending["opened_by"] == f"multica-agent-{CURRENT_LEAD}"
        assert client.get(path, headers=CURRENT_AUTH).json() == pending
        assert client.post(f"/v2/projects/{OTHER}/approvals", headers=CURRENT_AUTH,
                           json={**OPEN, "request_id": "excluded", "issue_ref": OTHER_ISSUE}).status_code == 403
        assert client.get(f"/v2/projects/{OTHER}/approvals/isolated-1", headers=CURRENT_AUTH).status_code == 403
        denied, failed = call(client, "record_approval_reply", {**lookup, **REPLY}, auth=CURRENT_AUTH)
        assert failed and denied["error"]["code"] == "forbidden_scope"

        write_appointment(directory, NEXT_LEAD)
        assert tool_info(client, CURRENT_AUTH) == {}
        assert client.post(BASE, headers=CURRENT_AUTH, json=OPEN).status_code == 403
        assert client.get(path, headers=CURRENT_AUTH).status_code == 403
        assert tool_info(client, NEXT_AUTH).keys() == {"open_approval_request", "get_approval_request"}
        assert client.post(BASE, headers=NEXT_AUTH, json=OPEN).json() == pending
        assert client.post(path + "/reply", headers=NEXT_AUTH, json=REPLY).status_code == 403
        approved = client.post(path + "/reply", headers=WRITER, json=REPLY).raise_for_status().json()
        receipt, failed = call(client, "get_approval_request", lookup, auth=NEXT_AUTH)
        assert not failed and receipt == approved

    settings, directory = inherited_settings(tmp_path, native, enabled=False)
    with approval_client(settings) as client:
        assert tool_info(client, NEXT_AUTH).keys() == {"get_approval_request"}
        assert client.post(BASE, headers=NEXT_AUTH, json=OPEN).status_code == 403
        assert client.get(path, headers=NEXT_AUTH).json() == approved
        write_appointment(directory, NEXT_LEAD, age=601)
        assert tool_info(client, NEXT_AUTH) == {}
        assert client.get(path, headers=NEXT_AUTH).status_code == 403


def test_workspace_audit_assignment_inherits_read_only_on_its_project(tmp_path, native):
    settings, directory = inherited_settings(tmp_path, native)
    write_appointment(directory, CURRENT_LEAD)
    data = settings.model_dump()
    data["github_oauth"] = {
        "public_base_url": "https://decision.example.test", "principals": {"github:g8-fixture": "isolated-g8"},
        "allowed_client_redirect_uris": ["http://127.0.0.1:*/callback"], "client_id": "fixture-client",
        "client_secret": "fixture-secret", "signing_key": "a" * 48,
    }
    data["callers"]["fixture-audit"] = {
        "caller_scope": "isolated-auditor", "project_ids": [], "bank_ids": [], "v1_enabled": False,
    }
    data["workspace_audit"] = {
        "workspace_id": WORKSPACE, "default_scope": "isolated-g8", "oauth_principal": "github:g8-fixture",
        "directory_path": directory, "overrides": {PROJECT: "isolated-auditor"},
    }
    auditor = {"Authorization": "Bearer fixture-audit"}
    with approval_client(Settings.model_validate(data)) as client:
        assert client.post(BASE, headers=WRITER, json=OPEN).is_success
        assert tool_info(client, auditor).keys() & {
            "get_approval_request", "open_approval_request", "record_approval_reply",
        } == {"get_approval_request"}
        assert client.get(BASE + "/isolated-1", headers=auditor).is_success
        assert client.get(f"/v2/projects/{OTHER}/approvals/isolated-1", headers=auditor).status_code == 403
        assert client.post(BASE, headers=auditor, json=OPEN).status_code == 403
        directory.unlink()
        assert client.get(BASE + "/isolated-1", headers=auditor).status_code == 403
        assert "get_approval_request" not in tool_info(client, auditor)


@pytest.mark.parametrize(("origin", "source"), [
    ("http://10.88.1.2:8080", None),
    ("http://multica.example.test:8080", "10.88.1.1"),
    ("http://8.8.8.8:8080", "10.88.1.1"),
    ("http://10.88.1.2:8080", "8.8.8.8"),
    ("http://10.88.1.2:8080", "10.88.1.2"),
    ("https://multica.example.test", "10.88.1.1"),
])
def test_private_approval_origin_requires_explicit_distinct_private_addresses(tmp_path, native, origin, source):
    data = approval_settings(tmp_path, native).model_dump()
    policy = data["approval_projects"][PROJECT]
    policy["api_origin"] = origin
    if source:
        policy["private_http"] = {"source_ip": source, "expected_user_id": NATIVE_READER}
    with pytest.raises(ValueError):
        Settings.model_validate(data)


def test_approval_private_http_binds_source_and_verifies_reader_before_issue_access(tmp_path, native, monkeypatch):
    data = approval_settings(tmp_path, native).model_dump()
    data["approval_projects"][PROJECT].update({
        "api_origin": "http://10.88.1.2:8080",
        "private_http": {"source_ip": "10.88.1.1", "expected_user_id": NATIVE_READER},
    })
    paths = []
    reader = CURRENT_LEAD

    def native_response(request):
        assert request.url.host == "10.88.1.2"
        assert request.headers["X-Workspace-ID"] == WORKSPACE
        path = request.url.path
        paths.append(path)
        if path == "/api/me":
            return httpx.Response(200, json={"id": reader})
        assert path == f"/api/issues/{ISSUE_ID}"
        return httpx.Response(200, json=native[1][ISSUE_ID])

    def transport(*, local_address, trust_env):
        assert local_address == "10.88.1.1" and not trust_env
        return httpx.MockTransport(native_response)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    open_request = {**OPEN, "issue_ref": f"https://multica.example.test/isolated/issues/{ISSUE_ID}"}
    with approval_client(Settings.model_validate(data)) as client:
        assert client.post(BASE, headers=WRITER, json=open_request).status_code == 503
        assert paths == ["/api/me"]
        reader = NATIVE_READER
        assert client.post(BASE, headers=WRITER, json=open_request).is_success
        assert paths == ["/api/me", "/api/me", f"/api/issues/{ISSUE_ID}"]


def test_project_can_open_requests_before_a_verified_approver_is_configured(tmp_path, native):
    data = approval_settings(tmp_path, native).model_dump()
    data["approval_projects"][PROJECT]["approver_ids"] = []
    data["approval_projects"][OTHER]["write_enabled"] = False
    with approval_client(Settings.model_validate(data)) as client:
        assert tool_info(client, WRITER).keys() == {"open_approval_request", "get_approval_request"}
        assert client.post(BASE, headers=WRITER, json=OPEN).is_success
        assert client.post(BASE + "/isolated-1/reply", headers=WRITER, json=REPLY).status_code == 403
