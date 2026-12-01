"""Exercise the v2 MCP projection against the same audit and registration store as HTTP."""

from fastapi.testclient import TestClient

from decision_service.app import create_app
from decision_service.settings import Settings
from test_mcp import call, rpc
from test_v2_ledger import PROJECT_ID, auth, example


def service(tmp_path):
    def caller(scope, project, permissions):
        return {"caller_scope": scope, "project_ids": [project], "bank_ids": [],
                "v2_grants": {project: permissions}}

    return TestClient(create_app(Settings(
        db_path=tmp_path / "v2.sqlite",
        callers={"producer": caller("producer", PROJECT_ID, ["read", "register"]),
                 "dot": caller("dot", PROJECT_ID, ["read", "audit"]),
                 "review": caller("reviewer", PROJECT_ID, ["read", "review"]),
                 "reader": caller("reader", PROJECT_ID, ["read"]),
                 "audit-only": caller("audit-observer", PROJECT_ID, ["audit"]),
                 "legacy": caller("legacy", PROJECT_ID, []),
                 "foreign": caller("foreign", "other", ["read", "audit"])},
        v2_auditors={PROJECT_ID: "dot"},
    )), base_url="http://127.0.0.1:9000")


def seed_registration(client, **changes):
    body = example(**changes)
    return client.post(f"/v2/projects/{PROJECT_ID}/registrations", headers=auth("producer"), json=body).raise_for_status().json()[
        "registration"
    ]


def scoped_call(client, tool, args, token="dot"):
    response, failed = call(client, tool, {"project_id": PROJECT_ID, **args}, auth=auth(token))
    assert not failed, response
    return response


def sample_claim(registration_id, *, operation_id="open-1"):
    return {"operation_id": operation_id, "registration_id": registration_id, "seen_revision": 1,
            "claim": {"step": "rule", "statement": "Verify the retained evidence", "scope": "internal assembly",
                      "evidence_refs": []},
            "source": "sample", "reason": "Example scoped audit"}


def test_v2_tools_share_http_registrations_and_exclude_legacy_callers(tmp_path):
    with service(tmp_path) as client:
        first = seed_registration(client, registration_id="registered-a")
        seed_registration(client, registration_id="registered-b", origin=None,
                          subject_ref={"task_id": "other-card", "unit_id": "other-unit", "unit_id_source": "adapter"})
        legacy_tools = rpc(client, "tools/list", auth=auth("legacy")).json()["result"]["tools"]
        assert {tool["name"] for tool in legacy_tools} == {
            "evaluate_decision", "get_decision", "record_decision_feedback",
        }
        tools = {tool["name"]: tool for tool in rpc(client, "tools/list", auth=auth("dot")).json()["result"]["tools"]}
        assert {"list_v2_registrations", "get_v2_registration", "list_v2_audits", "get_v2_audit",
                "open_v2_audit", "advance_v2_audit", "record_v2_poll"} <= tools.keys()
        assert tools["list_v2_registrations"]["annotations"]["readOnlyHint"] is True
        assert tools["advance_v2_audit"]["annotations"]["idempotentHint"] is True
        audit_tools = rpc(client, "tools/list", auth=auth("audit-only")).json()["result"]["tools"]
        assert {"list_v2_audits", "get_v2_audit"} <= {tool["name"] for tool in audit_tools}
        assert scoped_call(client, "get_v2_registration", {"registration_id": first["registration_id"], "revision": 1},
                           "reader") == first
        page = scoped_call(client, "list_v2_registrations", {"limit": 1, "sample_kind": "natural"})
        second = scoped_call(client, "list_v2_registrations", {"limit": 1, "cursor": page["next_cursor"]})
        assert [item["registration_id"] for item in page["items"] + second["items"]] == [
            "registered-a", "registered-b",
        ]
        assert second["next_cursor"] is None
        for args, token, code in (({"registration_id": first["registration_id"]}, "legacy", "forbidden_scope"),
                                  ({"registration_id": first["registration_id"]}, "foreign", "forbidden_scope"),
                                  ({"registration_id": first["registration_id"], "revision": True}, "dot",
                                   "invalid_request")):
            body, failed = call(client, "get_v2_registration", {"project_id": PROJECT_ID, **args}, auth=auth(token))
            assert failed and body["error"]["code"] == code


def test_v2_audit_actions_use_the_same_revision_and_permissions_as_http(tmp_path):
    with service(tmp_path) as client:
        registration = seed_registration(client)
        arguments = {"body": sample_claim(registration["registration_id"])}
        opened = scoped_call(client, "open_v2_audit", arguments)
        assert scoped_call(client, "open_v2_audit", arguments) == opened
        audit_id = opened["audit_id"]
        page = scoped_call(client, "list_v2_audits", {"assigned_to_me": True, "pending_only": True})
        assert [audit_id] == [item["audit_id"] for item in page["items"]]
        body = {"operation_id": "claim-1", "expected_revision": opened["revision"], "action": "claim", "data": {}}
        args = {"audit_id": audit_id, "body": body}
        for token in ("review", "reader", "legacy", "foreign", "audit-only"):
            response, failed = call(client, "advance_v2_audit", {"project_id": PROJECT_ID, **args}, auth=auth(token))
            assert failed and response["error"]["code"] == "forbidden_scope"
        claimed = scoped_call(client, "advance_v2_audit", args)
        assert claimed["revision"] == opened["revision"] + 1
        assert scoped_call(client, "advance_v2_audit", args) == claimed
        assert scoped_call(client, "get_v2_audit", {"audit_id": audit_id}, "reader") == claimed
        assert client.get(f"/v2/projects/{PROJECT_ID}/audits/{audit_id}", headers=auth("review")).raise_for_status().json() == claimed
        response, failed = call(client, "advance_v2_audit", {"project_id": PROJECT_ID, **args,
                                "body": {**body, "action": "cancel_run"}}, auth=auth("dot"))
        assert failed and response["error"]["code"] == "invalid_request"
        assert scoped_call(client, "get_v2_audit", {"audit_id": audit_id})["revision"] == claimed["revision"]


def test_v2_poll_preserves_pending_and_last_complete_and_rejects_foreign_writes(tmp_path):
    with service(tmp_path) as client:
        body = {"run_id": "sweep-1", "started_at": "2026-12-01T09:00:00+08:00",
                "finished_at": "2026-12-01T09:00:02+08:00", "audit_list_complete": False,
                "registration_list_complete": True, "problem": "audit_scan_interrupted"}
        for token in ("reader", "foreign"):
            response, failed = call(client, "record_v2_poll", {"project_id": PROJECT_ID, "body": body}, auth=auth(token))
            assert failed and response["error"]["code"] == "forbidden_scope"
        progress = scoped_call(client, "record_v2_poll", {"body": body})
        assert scoped_call(client, "record_v2_poll", {"body": body}) == progress
        complete_body = {**body, "run_id": "sweep-2", "audit_list_complete": True, "problem": None,
                         "finished_at": "2026-12-01T09:01:03+08:00"}
        complete = scoped_call(client, "record_v2_poll", {"body": complete_body})
        assert client.get(f"/v2/projects/{PROJECT_ID}/polls", headers=auth("reader")).raise_for_status().json() == {
            "latest": complete, "last_complete": complete,
        }
