from concurrent.futures import ThreadPoolExecutor
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
from fastmcp.server.auth.providers.github import GitHubProvider

from decision_service.app import create_app
from decision_service.settings import Settings

from test_mcp import call, oauth_settings, rpc
from test_v2_audit import open_data
from test_v2_ledger import PROJECT_ID, auth, example
from test_workspace_audit import FUTURE, WORKSPACE, directory


def _setup(tmp_path, monkeypatch, *, write_mode="assigned"):
    async def verify_token(_, token):
        if token in ("cloud-oauth", "local-oauth"):
            return SimpleNamespace(claims={"login": "fixture"}, scopes=["read:user"])
        return None

    monkeypatch.setattr(GitHubProvider, "verify_token", verify_token)
    catalog = tmp_path / "trusted-directory.json"
    directory(catalog, {PROJECT_ID: "Pilot", FUTURE: "Different project"})
    configuration = oauth_settings(tmp_path).model_dump()
    dot = {"caller_scope": "source", "project_ids": [], "bank_ids": []}
    configuration["callers"] = {
        "same-scope-program": dot,
        "producer": {"caller_scope": "producer", "project_ids": [PROJECT_ID], "bank_ids": [],
                     "v2_grants": {PROJECT_ID: ["register"]}},
        "reviewer": {"caller_scope": "reviewer", "project_ids": [PROJECT_ID], "bank_ids": [],
                     "v2_grants": {PROJECT_ID: ["review", "read"]}},
    }
    configuration["workspace_audit"] = {
        "workspace_id": WORKSPACE, "default_scope": "source", "oauth_principal": "github:fixture",
        "directory_path": catalog,
    }
    configuration["managed_poll"] = {"write_mode": write_mode}
    settings = Settings.model_validate(configuration)
    return settings, catalog


def _client(settings):
    return TestClient(create_app(settings), base_url="https://gateway.test")


def _poll(client, mode, *, token="cloud-oauth", error=None, **arguments):
    result, failed = call(client, "run_v2_poll", {"mode": mode, **arguments}, auth=auth(token))
    assert failed == (error is not None), result
    if error is not None:
        assert result["error"]["code"] == error, result
    return result


def _registration(client, payload):
    client.post(f"/v2/projects/{PROJECT_ID}/registrations", json=payload,
                headers=auth("producer")).raise_for_status()


def _opinion(client, registration, revision=1):
    payload = {**open_data(registration, opinion="approve"), "seen_revision": revision}
    audit = client.post(f"/v2/projects/{PROJECT_ID}/audits", json=payload,
                        headers=auth("reviewer")).raise_for_status().json()
    return {"audit_id": audit["audit_id"], "opinion_id": audit["opinions"][-1]["opinion_id"],
            "registration_revision": revision}


def test_managed_poll_auto_paginates_same_audit_and_preserves_historical_opinions(tmp_path, monkeypatch):
    settings, _ = _setup(tmp_path, monkeypatch)
    with _client(settings) as client:
        record = example()
        _registration(client, record)
        original = [_opinion(client, record) for _ in range(3)]
        _registration(client, {**record, "revision": 2})
        additional = _opinion(client, record, revision=2)
        page = _poll(client, "preview", view="projects", limit=1)
        page2 = _poll(client, "preview", view="projects", limit=1, cursor=page["next_cursor"])
        assert {page["items"][0]["project_id"], page2["items"][0]["project_id"]} == {PROJECT_ID, FUTURE}
        pending = _poll(client, "preview", view="audits", project_id=PROJECT_ID, limit=1)
        assert pending["items"][0]["audit_id"] == original[0]["audit_id"] and pending["next_cursor"]
        feedback = _poll(client, "preview", view="feedback", project_id=PROJECT_ID)
        assert feedback["view"] == "feedback"
        assert feedback["coverage"]["multica"]["original_evidence"] == "not_checked"

        first = _poll(client, "prepare", project_id=PROJECT_ID, limit=2, idempotency_key="work.1")
        assert first["targets"] == original[:2]
        second = _poll(client, "prepare", project_id=PROJECT_ID, limit=2, cursor=first["next_cursor"])
        assert second["targets"] == [original[2], additional] and second["next_cursor"] is None
        assert _poll(client, "status", poll_id=first["poll_id"])["status"] == "prepared"
        assert _poll(client, "prepare", project_id=PROJECT_ID, limit=2, idempotency_key="work.1") == first
        _poll(client, "prepare", project_id=PROJECT_ID, limit=1, idempotency_key="work.1", error="input_conflict")
        for ticket in (first, second):
            completed = _poll(client, "execute", poll_id=ticket["poll_id"])
            assert completed["counts"] == {"targeted": 2, "confirmed": 2, "newly_claimed": 2,
                                           "already_claimed": 0, "unconfirmed": 0}
            assert completed["coverage"]["decision_service"]["complete_poll_report"] is False
            assert _poll(client, "status", poll_id=ticket["poll_id"], token="local-oauth") == completed
            assert _poll(client, "execute", poll_id=ticket["poll_id"]) == completed
        again = _poll(client, "prepare", project_id=PROJECT_ID)
        assert again["targets"] == []

    with _client(settings) as client:
        assert _poll(client, "status", poll_id=first["poll_id"])["status"] == "complete"
        assert _poll(client, "execute", poll_id=again["poll_id"])["counts"]["targeted"] == 0
        with sqlite3.connect(settings.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM v2_poll_runs").fetchone() == (0,)


def test_managed_poll_scope_and_separate_tickets_contend_on_exact_original_opinion(tmp_path, monkeypatch):
    settings, catalog = _setup(tmp_path, monkeypatch)
    with _client(settings) as client:
        oauth_tools = rpc(client, "tools/list", auth=auth("cloud-oauth")).json()["result"]["tools"]
        program_tools = rpc(client, "tools/list", auth=auth("same-scope-program")).json()["result"]["tools"]
        assert "run_v2_poll" in {tool["name"] for tool in oauth_tools}
        assert "run_v2_poll" not in {tool["name"] for tool in program_tools}
        _poll(client, "preview", view="projects", token="same-scope-program", error="forbidden_scope")
        _poll(client, "preview", view="audits", project_id="outside", error="forbidden_scope")
        record = example()
        _registration(client, record)
        target = _opinion(client, record)
        work = _poll(client, "prepare", project_id=PROJECT_ID, targets=[target])
        rest = _poll(client, "prepare", project_id=PROJECT_ID, targets=[target])
        other = _opinion(client, record)
        _poll(client, "prepare", project_id=PROJECT_ID, targets=[{**target, "registration_revision": 2}],
              error="revision_conflict")
        _poll(client, "prepare", project_id=FUTURE, targets=[target], error="not_found")
        with ThreadPoolExecutor(max_workers=2) as executor:
            tickets = [work, rest]
            receipts = list(executor.map(lambda ticket: _poll(client, "execute", poll_id=ticket["poll_id"]), tickets))
        assert sorted(receipt["counts"]["newly_claimed"] for receipt in receipts) == [0, 1]
        assert receipts[0]["results"][0]["event"] == receipts[1]["results"][0]["event"]
        audit, failed = call(client, "get_v2_audit", {"project_id": PROJECT_ID, "audit_id": target["audit_id"]},
                             auth=auth("cloud-oauth"))
        assert not failed
        claims = [event for event in audit["events"] if event["action"] == "claim"]
        assert [event["data"]["opinion_id"] for event in claims] == [target["opinion_id"]]
        assert audit["opinions"][-1]["opinion_id"] == other["opinion_id"]
        assert audit["opinions"][-1]["claimed_at"] is None
        orphan = _poll(client, "prepare", project_id=PROJECT_ID, targets=[other])
        directory(catalog, {FUTURE: "Only authorized project"})
        _poll(client, "execute", poll_id=orphan["poll_id"], error="forbidden_scope")
        _poll(client, "status", poll_id=work["poll_id"], error="forbidden_scope")
        directory(catalog, {}, age=86400)
        assert _poll(client, "preview", view="projects")["workspace_directory"]["status"] == "unavailable"


def test_disconnect_after_atomic_execute_does_not_leave_partial_claims(tmp_path, monkeypatch):
    settings, _ = _setup(tmp_path, monkeypatch)
    with _client(settings) as client:
        record = example()
        _registration(client, record)
        targets = [_opinion(client, record) for _ in range(2)]
        ticket = _poll(client, "prepare", project_id=PROJECT_ID, targets=targets)
        with sqlite3.connect(settings.db_path) as conn:
            conn.execute("""CREATE TRIGGER prevent_managed_completion BEFORE UPDATE ON v2_managed_polls
                            BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
        _poll(client, "execute", poll_id=ticket["poll_id"], error="unavailable")
        assert _poll(client, "status", poll_id=ticket["poll_id"]) == ticket
        audit, failed = call(client, "get_v2_audit", {"project_id": PROJECT_ID, "audit_id": targets[0]["audit_id"]},
                             auth=auth("cloud-oauth"))
        assert not failed and all(opinion["claimed_at"] is None for opinion in audit["opinions"])
        with sqlite3.connect(settings.db_path) as conn:
            conn.execute("DROP TRIGGER prevent_managed_completion")
        assert _poll(client, "execute", poll_id=ticket["poll_id"])["counts"]["newly_claimed"] == 2


def test_default_deny_pilot_exact_scope_and_rollback_retains_status(tmp_path, monkeypatch):
    settings, _ = _setup(tmp_path, monkeypatch, write_mode="disabled")
    with _client(settings) as client:
        record = example()
        _registration(client, record)
        allowed, additional = [_opinion(client, record) for _ in range(2)]
        pilot_ticket = _poll(client, "prepare", project_id=PROJECT_ID, targets=[allowed])
        mixed_ticket = _poll(client, "prepare", project_id=PROJECT_ID, targets=[allowed, additional])
        _poll(client, "execute", poll_id=pilot_ticket["poll_id"], error="forbidden_scope")
        assert _poll(client, "status", poll_id=pilot_ticket["poll_id"]) == pilot_ticket
    config = settings.model_dump()
    config["managed_poll"] = {"write_mode": "pilot", "project_id": PROJECT_ID, "targets": [allowed]}
    with _client(Settings.model_validate(config)) as client:
        _poll(client, "execute", poll_id=mixed_ticket["poll_id"], error="forbidden_scope")
        assert _poll(client, "status", poll_id=mixed_ticket["poll_id"]) == mixed_ticket
        result = _poll(client, "execute", poll_id=pilot_ticket["poll_id"])
        assert result["counts"]["newly_claimed"] == 1
        pending = _poll(client, "prepare", project_id=PROJECT_ID)
        assert pending["targets"] == [additional]
        _poll(client, "execute", poll_id=pending["poll_id"], error="forbidden_scope")
    with _client(settings) as client:
        assert _poll(client, "status", poll_id=pilot_ticket["poll_id"]) == result
        _poll(client, "execute", poll_id=pilot_ticket["poll_id"], error="forbidden_scope")
