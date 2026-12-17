import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from uuid import UUID

from fastapi.testclient import TestClient
from fastmcp.server.auth.providers.github import GitHubProvider
import httpx
import pytest

from decision_service.app import create_app
from decision_service import dot_poll
from decision_service.dot_poll import PollError, PollState, scan_project
from decision_service.settings import Settings
from decision_service.workspace_directory import load_directory, refresh
from test_mcp import call, oauth_settings, rpc
from test_service import workflow
from test_v2_audit import MAINTAINER, SENDER, comment, open_data
from test_v2_ledger import PROJECT_ID, auth, example


WORKSPACE = str(UUID(int=1))
FOREIGN = str(UUID(int=2))
FUTURE = str(UUID(int=3))
EXPLICIT = str(UUID(int=4))
OTHER_WORKSPACE_PROJECT = str(UUID(int=5))
STATIC_SAME_ACTOR = str(UUID(int=6))
NATIVE_USER = str(UUID(int=7))
PERMISSIONS = {"list_v2_decision_outcomes", "get_v2_decision_outcome", "get_v2_guard_reference",
               "list_v2_registrations", "get_v2_registration", "list_v2_audits", "get_v2_audit",
               "open_v2_audit", "advance_v2_audit", "record_v2_poll", "list_v2_audit_projects"}


def directory(path, projects, *, workspace=WORKSPACE, age=0):
    path.write_text(json.dumps({
        "workspace_id": workspace,
        "source_user_id": NATIVE_USER,
        "fetched_at": int(datetime.now(timezone.utc).timestamp()) - age,
        "projects": [{"project_id": project, "name": name} for project, name in projects.items()],
    }))


def test_native_full_scan_is_atomic_and_uses_exact_workspace(tmp_path):
    output = tmp_path / "directory.json"
    rows = [{"id": str(UUID(int=i + 100)), "workspace_id": WORKSPACE, "title": f"项目 {i}"}
            for i in range(102)]
    offsets = []
    failure = None

    def native(request):
        assert request.method == "GET"
        assert request.headers["X-Workspace-ID"] == WORKSPACE
        assert request.headers["Authorization"] == "Bearer test-credential"
        if request.url.path == "/api/me":
            return httpx.Response(200, json={"id": FOREIGN if failure == "wrong_user" else NATIVE_USER})
        if request.url.path == f"/api/workspaces/{WORKSPACE}":
            return httpx.Response(200, json={"id": FOREIGN if failure == "wrong_workspace" else WORKSPACE})
        assert request.url.path == "/api/projects"
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        offsets.append(offset)
        items = [dict(row) for row in rows[offset:offset + limit]]
        if offset and failure == "unavailable":
            return httpx.Response(503)
        if offset and failure == "foreign":
            items[0]["workspace_id"] = FOREIGN
        if offset and failure == "duplicate":
            items[0]["id"] = rows[0]["id"]
        if offset and failure == "truncated":
            items.pop()
        if failure == "unstable" and len(offsets) % 4 == 3:
            items[0]["title"] = "目录扫描期间改名"
        return httpx.Response(200, json={
            "projects": items, "total": len(rows), "has_more": offset + limit < len(rows),
        })

    def sync():
        return refresh("https://native.test", WORKSPACE, NATIVE_USER, "test-credential", output,
                       transport=httpx.MockTransport(native))

    assert sync()["projects"] == 102
    assert offsets == [0, 100, 0, 100]
    last_success = output.read_bytes()
    for reason in ["wrong_user", "wrong_workspace", "unavailable", "foreign", "duplicate", "truncated", "unstable"]:
        failure = reason
        offsets.clear()
        with pytest.raises((httpx.HTTPStatusError, ValueError)):
            sync()
        assert output.read_bytes() == last_success
    failure = None
    removed = rows.pop(0)
    rows[-1]["title"] = rows[0]["title"]
    rows.append({"id": FUTURE, "workspace_id": WORKSPACE, "title": "新项目"})
    sync()
    projects = load_directory(output, WORKSPACE, 600)
    assert removed["id"] not in projects and projects[FUTURE] == "新项目"
    assert projects[rows[-2]["id"]] == projects[rows[0]["id"]]
    assert load_directory(output, FOREIGN, 600) is None


def test_authenticated_scope_rotation_preserves_audit_and_reuses_worker(tmp_path, monkeypatch):
    async def verify_token(_, token):
        if token in {"cloud-oauth", "local-oauth", "other-oauth"}:
            login = "other-fixture" if token == "other-oauth" else "fixture"
            return SimpleNamespace(claims={"login": login}, scopes=["read:user"])
        return None

    monkeypatch.setattr(GitHubProvider, "verify_token", verify_token)
    directory_path = tmp_path / "directory.json"
    base = oauth_settings(tmp_path)
    dot = {"caller_scope": "source", "project_ids": [STATIC_SAME_ACTOR], "bank_ids": ["a"],
           "v2_grants": {STATIC_SAME_ACTOR: ["audit"]}}
    configuration = base.model_dump()
    configuration["github_oauth"]["principals"]["github:other-fixture"] = "source"
    configuration["callers"] = {
        "same-scope-program": dot,
        "new-bot": {"caller_scope": "bot", "project_ids": [], "bank_ids": [], "v1_enabled": False},
        "producer": {"caller_scope": "producer", "project_ids": [PROJECT_ID], "bank_ids": [],
                     "v2_grants": {PROJECT_ID: ["register"]}},
        "old-auditor": {"caller_scope": "other", "project_ids": [EXPLICIT], "bank_ids": [],
                        "v2_grants": {EXPLICIT: ["audit"]}},
    }
    judge_credential = "independent-review-fixture-token-1"
    configuration["v2_web_logins"] = {
        judge_credential: {"caller_scope": "reviewer", "project_ids": [PROJECT_ID], "bank_ids": [],
                           "v2_grants": {PROJECT_ID: ["read", "review"]}},
    }
    configuration["v2_auditors"] = {EXPLICIT: "other", STATIC_SAME_ACTOR: "source"}
    root = f"/v2/projects/{PROJECT_ID}"
    kwargs = {"base_url": "https://gateway.test"}
    original = example()
    origin_header = {"Origin": kwargs["base_url"]}

    def request(client, tool, **params):
        token = params.pop("token", "cloud-oauth")
        body, failed = call(client, tool, params, auth=auth(token))
        return body["error"]["code"] if failed else body

    def claim(client, audit, *, token="cloud-oauth"):
        return request(client, "advance_v2_audit", project_id=PROJECT_ID, audit_id=audit["audit_id"],
                       body={"operation_id": "claim-from-app", "expected_revision": audit["revision"],
                             "action": "claim", "data": {}}, token=token)

    with TestClient(create_app(Settings.model_validate(configuration)), **kwargs) as client:
        client.post(root + "/registrations", headers=auth("producer"), json=original).raise_for_status()
        client.post("/v2/session", headers=origin_header,
                    json={"token": judge_credential}).raise_for_status()
        opinion = client.post(root + "/audits", headers=origin_header,
                              json=open_data(original)).raise_for_status().json()
        assert opinion["assigned_to"] is None

    configuration["workspace_audit"] = {
        "workspace_id": WORKSPACE, "default_scope": "source", "oauth_principal": "github:fixture",
        "directory_path": directory_path,
    }
    directory(directory_path, {PROJECT_ID: "同名", EXPLICIT: "旧专属"})
    with TestClient(create_app(Settings.model_validate(configuration)), **kwargs) as client:
        for token in ("cloud-oauth", "local-oauth"):
            tools = rpc(client, "tools/list", auth=auth(token)).json()["result"]["tools"]
            assert PERMISSIONS <= {tool["name"] for tool in tools}
            assignments = request(client, "list_v2_audit_projects", token=token)
            assert assignments["workspace_directory"] == {"workspace_id": WORKSPACE, "status": "complete"}
            assert assignments["projects"] == [
                {"project_id": STATIC_SAME_ACTOR, "caller_scope": "source", "source": "explicit"},
                {"project_id": PROJECT_ID, "caller_scope": "source",
                                "source": "workspace_default", "name": "同名"}]
        for token in ("other-oauth", "same-scope-program"):
            assert request(client, "list_v2_audit_projects", token=token) == {
                "caller_scope": "source",
                "projects": [{"project_id": STATIC_SAME_ACTOR, "caller_scope": "source", "source": "explicit"}],
            }
            assert request(client, "list_v2_registrations", project_id=PROJECT_ID, token=token) == "forbidden_scope"
        assert request(client, "list_v2_audit_projects", token="new-bot") == "forbidden_scope"
        assert request(client, "list_v2_registrations", project_id=PROJECT_ID, token="new-bot") == "forbidden_scope"
        for project in (FUTURE, OTHER_WORKSPACE_PROJECT, EXPLICIT, "*"):
            assert request(client, "list_v2_registrations", project_id=project) == "forbidden_scope"
        assert request(client, "evaluate_decision", **workflow(project_id=PROJECT_ID)) == "forbidden_scope"
        assert client.get(root + "/registrations", headers=auth("cloud-oauth")).status_code == 401
        assert client.post(root + "/cases/recall", headers=auth("same-scope-program"),
                           json={"query": "examples"}).status_code == 403
        assert request(client, "open_v2_audit", project_id=PROJECT_ID,
                       body=open_data(original)) == "forbidden_scope"
        queued = request(client, "list_v2_audits", project_id=PROJECT_ID, assigned_to_me=True,
                         pending_only=True)["items"]
        assert [queued[0]["audit_id"], queued[0]["assigned_to"]] == [opinion["audit_id"], None]
        claimed = claim(client, queued[0])
        assert claimed["assigned_to"] == "source" and claimed["claimed_at"] is not None
        assert claim(client, queued[0]) == claimed
        def advance(audit, action, data):
            return request(client, "advance_v2_audit", project_id=PROJECT_ID, audit_id=audit["audit_id"],
                           body={"operation_id": "original-" + action, "expected_revision": audit["revision"],
                                 "action": action, "data": data})

        claimed = advance(claimed, "conclude", {
            "scope": claimed["claim"]["scope"], "reason": "原意见确立", "evidence_refs": ["original-evidence"],
            "opinion_id": claimed["opinions"][0]["opinion_id"], "status": "upheld",
            "needs_improvement": True, "observed_revision": 1,
        })
        frozen = {"handoff_id": "original-handoff", "action_id": "review", "action_version": "r1"}
        claimed = advance(claimed, "handoff_prepare", {
            **frozen, "thread": original["origin"], "sender": SENDER, "target": MAINTAINER,
            "body": "保留原线程动作", "review_condition": "维护人签收原交接",
        })
        claimed = advance(claimed, "handoff_sent", {**frozen, "receipt": comment("original-delivery", author=SENDER)})

        directory(directory_path, {PROJECT_ID: "改名", FUTURE: "改名", EXPLICIT: "旧专属"})
        projects = request(client, "list_v2_audit_projects")["projects"]
        assert {row["project_id"]: row["name"] for row in projects if "name" in row} == {
            PROJECT_ID: "改名", FUTURE: "改名",
        }
        assert request(client, "list_v2_registrations", project_id=FUTURE)["items"] == []
        client.post("/v2/session", headers=origin_header, json={"token": judge_credential}).raise_for_status()
        assert client.get("/v2/projects").json()["projects"] == [
            {"project_id": PROJECT_ID, "permissions": ["read", "review"], "name": "改名"},
        ]

    configuration["workspace_audit"]["overrides"] = {PROJECT_ID: "bot"}
    invalid = {**configuration["callers"], "new-bot": {**configuration["callers"]["new-bot"], "v1_enabled": True}}
    with pytest.raises(ValueError, match="independent v2-only identities"):
        Settings.model_validate({**configuration, "callers": invalid})
    with TestClient(create_app(Settings.model_validate(configuration)), **kwargs) as client:
        assert request(client, "list_v2_registrations", project_id=PROJECT_ID) == "forbidden_scope"
        assert claim(client, queued[0]) == "forbidden_scope"
        routes = request(client, "list_v2_audit_projects", token="new-bot")["projects"]
        assert routes == [{"project_id": PROJECT_ID, "caller_scope": "bot",
                           "source": "workspace_override", "name": "改名"}]
        assert request(client, "list_v2_registrations", project_id=FUTURE, token="new-bot") == "forbidden_scope"
        tools = rpc(client, "tools/list", auth=auth("new-bot")).json()["result"]["tools"]
        assert {tool["name"] for tool in tools} == PERMISSIONS
        assert request(client, "evaluate_decision", **workflow(project_id=None), token="new-bot") == "forbidden_scope"
        assert client.post("/v1/decisions/evaluate", headers=auth("new-bot"),
                           json=workflow(project_id=None)).status_code == 403
        assert request(client, "list_v2_audits", project_id=PROJECT_ID, token="new-bot",
                       assigned_to_me=True, pending_only=True)["items"] == []
        client.post("/v2/session", headers=origin_header, json={"token": judge_credential}).raise_for_status()
        original_audit_path = f"{root}/audits/{opinion['audit_id']}"
        reassigned = client.post(original_audit_path, headers=origin_header, json={
            "operation_id": "reviewer-reassignment", "expected_revision": claimed["revision"],
            "action": "reassign", "data": {"scope": claimed["claim"]["scope"], "reason": "负责人变更",
                                             "evidence_refs": ["operator-confirmed"]},
        }).raise_for_status().json()
        assert reassigned["assigned_to"] == "bot" and reassigned["claimed_at"] is None
        assert reassigned["events"][:-1] == claimed["events"]
        assert reassigned["events"][-1]["data"]["previous_assignee"] == "source"
        assert reassigned["events"][-1]["data"]["assignee"] == "bot"
        assert reassigned["opinions"] == claimed["opinions"]
        assert reassigned["handoffs"] == claimed["handoffs"]

        async def connected(tool, args):
            result = request(client, tool, **args, token="new-bot")
            if isinstance(result, str):
                raise PollError(result)
            return result

        state = PollState(tmp_path / "worker.sqlite", "bot")
        scan = asyncio.run(scan_project(connected, None, state, PROJECT_ID, "first-run", 1))
        assert scan["new"] == [opinion["audit_id"]]
        again = asyncio.run(scan_project(connected, None, state, PROJECT_ID, "first-run", 1))
        assert again["already_finished"]
        stored = client.get(original_audit_path).raise_for_status().json()
        assert [event["action"] for event in stored["events"][:7]] == [
            "open", "claim", "conclude", "handoff_prepare", "handoff_sent", "reassign", "claim",
        ]
        assert stored["events"][6]["actor"] == "bot"
        assert len(stored["handoffs"]) == 1 and stored["active_handoff_id"] == frozen["handoff_id"]
        assert stored["handoffs"][0]["delivery"] == claimed["handoffs"][0]["delivery"]

        directory(directory_path, {FUTURE: "改名"})
        assert not request(client, "list_v2_audit_projects", token="new-bot")["projects"]
        assert request(client, "list_v2_audits", project_id=PROJECT_ID, token="new-bot") == "forbidden_scope"
        assert client.get(original_audit_path).json()["assigned_to"] == "bot"
        for snapshot in ({"workspace": FOREIGN}, {"age": 3600}):
            directory(directory_path, {FUTURE: "不可授权的项目"}, **snapshot)
            assert request(client, "list_v2_audit_projects") == {
                "caller_scope": "source",
                "workspace_directory": {"workspace_id": WORKSPACE, "status": "unavailable"},
                "projects": [{"project_id": STATIC_SAME_ACTOR, "caller_scope": "source", "source": "explicit"}],
            }
            assert request(client, "list_v2_registrations", project_id=STATIC_SAME_ACTOR)["items"] == []
            assert request(client, "list_v2_registrations", project_id=FUTURE) == "forbidden_scope"
            assert request(client, "list_v2_audit_projects", token="new-bot")["projects"] == []
        assert request(client, "list_v2_audits", project_id=EXPLICIT, token="old-auditor")["items"] == []


def test_dynamic_worker_discovers_and_rescans_newly_authorized_projects(tmp_path, monkeypatch):
    projects = [PROJECT_ID]
    scans = []
    directory_status = "complete"

    @asynccontextmanager
    async def connect(*_):
        async def call(tool, args):
            assert (tool, args) == ("list_v2_audit_projects", {})
            return {"caller_scope": "dot", "workspace_directory": {
                "workspace_id": WORKSPACE, "status": directory_status,
            }, "projects": [{"project_id": project, "caller_scope": "dot"} for project in projects]}

        yield call

    async def scan(_, __, ___, project, run, limit, *, native_sender):
        assert (run, limit, native_sender) == ("sweep", 1, {"kind": "member", "id": "test-member"})
        scans.append(project)
        return project

    monkeypatch.setenv("DECISION_DOT_TOKEN", "test-oauth")
    monkeypatch.setenv("MULTICA_DOT_TOKEN", "test-multica")
    monkeypatch.setattr(dot_poll, "mcp_connection", connect)
    monkeypatch.setattr(dot_poll, "scan_project", scan)
    args = SimpleNamespace(decision_url="https://decision.test", multica_url="https://multica.test",
                           multica_member_id="test-member", project_id=None, timeout=30, run_id="sweep", limit=1)
    state = PollState(tmp_path / "worker.sqlite", "dot")
    assert asyncio.run(dot_poll.run(args, state)) == {
        "projects": [PROJECT_ID], "workspace_directory": {"workspace_id": WORKSPACE, "status": "complete"},
    }
    projects[:] = [FUTURE]
    assert asyncio.run(dot_poll.run(args, state))["projects"] == [FUTURE]
    projects[:] = [STATIC_SAME_ACTOR]
    directory_status = "unavailable"
    assert asyncio.run(dot_poll.run(args, state)) == {
        "projects": [STATIC_SAME_ACTOR], "workspace_directory": {"workspace_id": WORKSPACE, "status": "unavailable"},
    }
    assert scans == [PROJECT_ID, FUTURE, STATIC_SAME_ACTOR]
