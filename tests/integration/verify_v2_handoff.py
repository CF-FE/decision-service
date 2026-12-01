"""Run the Dot CLI through both real MCP servers and a loopback Multica platform."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy.upstream import AsyncOAuth2Client
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from starlette.testclient import TestClient

from decision_service.app import create_app
from decision_service.settings import Settings


def establish_audit(client, project_id, thread, member_id, maintainer_id):
    from test_v2_ledger import example
    from test_v2_mcp import sample_claim

    def auth(token):
        return {"Authorization": "Bearer " + token}

    prefix = f"/v2/projects/{project_id}"
    registration = example(
        origin=thread,
        subject_ref={"task_id": thread["issue_id"], "unit_id": "cover-review", "unit_id_source": "adapter"},
    )
    registration_path = prefix + "/registrations"
    invalid = {**registration, "origin": {**thread, "parent_comment_id": "CLOU-200"}}
    assert client.post(registration_path, headers=auth("registrar"), json=invalid).status_code == 400
    detail = f"{registration_path}/{registration['registration_id']}"
    assert client.get(detail, headers=auth("reviewer")).status_code == 404
    client.post(registration_path, headers=auth("registrar"), json=registration).raise_for_status()
    observed = client.get(detail, headers=auth("reviewer")).raise_for_status().json()
    assert observed["origin"] == thread
    sample = sample_claim(registration["registration_id"])
    sample.update(source="human", opinion="disapprove")
    audit = client.post(prefix + "/audits", headers=auth("reviewer"), json=sample).raise_for_status().json()
    path = prefix + "/audits/" + audit["audit_id"]

    def advance(audit, action, data):
        return client.post(path, headers=auth("dot-token"), json={
            "operation_id": "prepare-" + action, "expected_revision": audit["revision"],
            "action": action, "data": data,
        }).raise_for_status().json()

    audit = advance(audit, "claim", {})
    audit = advance(audit, "conclude", {
        "opinion_id": audit["opinions"][0]["opinion_id"],
        "status": "upheld", "scope": audit["claim"]["scope"], "reason": "The evidence needs another check.",
        "evidence_refs": ["fixture:original"], "needs_improvement": True, "observed_revision": 1,
    })
    handoff = {
        "handoff_id": str(uuid4()), "thread": thread, "sender": {"kind": "member", "id": member_id},
        "target": {"kind": "agent", "id": maintainer_id}, "action_id": "verify-preview",
        "action_version": "cover-r1", "body": "Check the frozen cover-r1 evidence and acknowledge in the original thread.",
        "review_condition": "Read the same revision and state the next action.",
    }
    advance(audit, "handoff_prepare", handoff)
    return path, handoff, observed["origin"]


def run_worker(decision, multica, project_id, member_id, state_path, run_id, bearer):
    command = [
        sys.executable, "-B", "-m", "decision_service.dot_poll",
        "--decision-url", str(decision.base_url).rstrip("/") + "/mcp",
        "--multica-url", str(multica.base_url).rstrip("/") + "/mcp",
        "--caller-scope", "dot", "--multica-member-id", member_id, "--project-id", project_id,
        "--state", str(state_path), "--run-id", run_id, "--timeout", "5",
    ]
    completed = subprocess.run(command, timeout=30, text=True, capture_output=True,
                               env={**os.environ, "DECISION_DOT_TOKEN": "dot-token", "MULTICA_DOT_TOKEN": bearer})
    assert completed.returncode == 0, completed.stderr
    outcome = json.loads(completed.stdout)["projects"][0]
    assert outcome["poll"]["audit_list_complete"], outcome
    assert outcome["poll"]["registration_list_complete"], outcome
    assert not outcome["unconfirmed_poll_reports"], outcome
    return outcome


def verify(multica_root):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(multica_root / "mcp"))
    sys.path.insert(0, str(multica_root / "mcp/tests"))

    from multica_backend.auth import GitHubOAuth
    from multica_backend.gateway import Gateway, Instance, TOOL_CATALOG, Workspace
    from multica_backend.server import build_app
    from test_audit_thread import LOOKUP_PATH, ROOT, ROOT_PATH, row
    from test_gateway_http import exchange_details, oauth_environment, register, request, serve_loopback
    from test_native_operations import AGENT, AUTH, COMMENT, HISTORY_PATH, ISSUE, ISSUE_PATH, NOTE_PATH
    from test_native_operations import PROJECT, USER, WS, fixture, writes

    # OAuth grants and token verification run through the real local resource.
    # Only GitHub's external exchange/identity and Multica's HTTP origin are synthetic.
    async def github_exchange(_client, **parameters):
        assert parameters["code"] == "isolated-code"
        return {"access_token": "synthetic-upstream-token", "token_type": "Bearer", "scope": "read:user"}

    async def github_identity(_verifier, token):
        assert token == "synthetic-upstream-token"
        return AccessToken(token=token, client_id="42", subject="42", scopes=["read:user"])

    def role(scope, grants):
        return {"caller_scope": scope, "project_ids": [PROJECT], "bank_ids": [],
                "v2_grants": {PROJECT: grants}}

    thread = {"instance_id": "fixture", "workspace_id": WS, "project_id": PROJECT, "issue_id": ISSUE,
              "parent_comment_id": ROOT}
    native_comments = [row(ROOT, None)]
    original = {}
    keys = []

    def commit_then_close(body):
        assert body["parent_id"] == ROOT and body["type"] == "comment"
        assert f"mention://agent/{AGENT}" in body["content"]
        original.update(row(COMMENT, ROOT, content=body["content"]))
        native_comments.append(original)
        return None

    native = {("GET", HISTORY_PATH): [], ("GET", ROOT_PATH): native_comments,
              ("POST", NOTE_PATH): commit_then_close, ("GET", LOOKUP_PATH): lambda _: original}
    with TemporaryDirectory(prefix="decision-v2-handoff-") as scratch:
        root = Path(scratch)
        settings = Settings(
            db_path=root / "decision.sqlite3",
            callers={"registrar": role("registrar", ["register", "read"]),
                     "reviewer": role("reviewer", ["read", "review"]),
                     "dot-token": role("dot", ["read", "audit"])},
            v2_auditors={PROJECT: "dot"},
        )
        state = root / "dot.sqlite3"
        with (fixture(native, idempotency_keys=keys) as (adapter, calls, _),
              serve_loopback(create_app(settings)) as decision,
              patch.dict(os.environ, oauth_environment(root)),
              patch.object(AsyncOAuth2Client, "fetch_token", github_exchange),
              patch.object(GitHubTokenVerifier, "verify_token", github_identity)):
            # Reuse the maintained fixture's native HTTP origin. Gateway creates
            # its own production NativeHTTP and NativeOperations instances.
            http = adapter()._http
            origin = f"{http._scheme}://{http._host}:{http._port}"
            directory = {"fixture": Instance(
                origin, USER, AUTH, True, frozenset({"github:42"}),
                {WS: Workspace(AGENT, None, None, audit_thread_projects=frozenset({PROJECT}))},
                frozenset({"reply_issue_thread"}),
            )}
            gateway_state = root / "gateway"

            def multica_app():
                oauth = GitHubOAuth.from_env()
                return build_app(Gateway(directory, gateway_state), TOOL_CATALOG, oauth)

            def mc_read(client, name, args, bearer):
                return request(client, "tools/call", {"name": name, "arguments": args}, bearer=bearer).json()[
                    "result"
                ]["structuredContent"]

            gateway = multica_app()
            with TestClient(gateway, base_url="https://multica.example.invalid", follow_redirects=False) as local:
                client_id = register(local)
                bearer = local.post("/token", data=exchange_details(local, client_id)).raise_for_status().json()[
                    "access_token"
                ]

            path, handoff, frozen_origin = establish_audit(decision, PROJECT, thread, USER, AGENT)
            original_scope = {key: value for key, value in frozen_origin.items() if key != "parent_comment_id"}
            with serve_loopback(multica_app()) as multica:
                before = mc_read(multica, "read_issue_thread", {
                    **original_scope, "thread_id": frozen_origin["parent_comment_id"],
                }, bearer)
                assert before["complete"] and [row["id"] for row in before["comments"]] == [ROOT]
                assert mc_read(multica, "list_issue_runs", original_scope, bearer) == {"runs": []}
                first = run_worker(decision, multica, PROJECT, USER, state, "first", bearer)
                assert first["work"][0]["status"] == "delivery_pending", first
                assert len(writes(calls)) == 1 and original["parent_id"] == ROOT

            def append_ack(author_id, version):
                ack_id = str(uuid4())
                body = {"handoff_id": handoff["handoff_id"], "action": handoff["action_id"], "version": version,
                        "next_step": "Collect the same-version preview."}
                native_comments.append(row(ack_id, COMMENT, author_type="agent", author_id=author_id,
                                           content="audit-handoff-accepted " + json.dumps(body)))
                return ack_id

            append_ack(str(uuid4()), handoff["action_version"])
            append_ack(AGENT, "cover-r0")
            with serve_loopback(multica_app()) as multica:
                recovered = run_worker(decision, multica, PROJECT, USER, state, "recover", bearer)
                assert recovered["work"][0]["status"] == "ack_pending", recovered
                assert len(writes(calls)) == 1 and len(keys) == 2 and keys[0] == keys[1]
                ack_id = append_ack(AGENT, handoff["action_version"])
                accepted = run_worker(decision, multica, PROJECT, USER, state, "accepted", bearer)
                assert accepted["work"][0]["acknowledgement"]["comment_id"] == ack_id, accepted
                repeated = run_worker(decision, multica, PROJECT, USER, state, "repeat", bearer)
                assert repeated["work"][0]["acknowledgement"]["comment_id"] == ack_id
                assert mc_read(multica, "list_issue_runs", original_scope, bearer) == {"runs": []}
                assert mc_read(multica, "get_issue", original_scope, bearer)["status"] == "in_progress"

            audit = decision.get(path, headers={"Authorization": "Bearer dot-token"}).raise_for_status().json()
            assert audit["handoffs"][0]["delivery"]["comment_id"] == COMMENT
            assert audit["handoffs"][0]["acknowledgement"]["receipt"]["comment_id"] == ack_id
            assert [event["action"] for event in audit["events"]].count("handoff_sent") == 1
            assert [event["action"] for event in audit["events"]].count("handoff_ack") == 1
            assert [(method, path) for method, path, _, _ in writes(calls)] == [("POST", NOTE_PATH)]
            assert any(path == ISSUE_PATH for _, path, _, _ in calls)

    print("Passed: malformed origin never stored; frozen UUIDs resolved through the gateway; "
          "no Run, one native reply, same-key recovery, one verified maintainer acceptance, no business replay.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--multica-root", type=Path,
                        default=Path(__file__).resolve().parents[3] / "multica-4-dot")
    root = parser.parse_args().multica_root.resolve()
    if not (root / "mcp/tests/test_audit_thread.py").is_file():
        parser.error("Pass a Multica checkout containing the v2 thread contract and tests.")
    verify(root)


if __name__ == "__main__":
    main()
