"""Exercise the real downstream OAuth handlers with a simulated GitHub exchange."""

import base64
import json
from unittest.mock import MagicMock, patch
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import re
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy.upstream import AsyncOAuth2Client
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from pydantic import ValidationError
import pytest

from decision_service.app import create_app
from decision_service.settings import Settings
from test_mcp import call, rpc
from test_v2_approvals import (
    BASE, OPEN, OTHER, OTHER_ISSUE, PROJECT, REPLY, WORKSPACE, WRITER, approval_settings, native_directory,
)

PUBLIC = "https://gateway.test/decision-service"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
PUBLIC_CALLBACK = "http://127.0.0.1:51301/callback"
CLIENT_ID = "decision-private-" + "g" * 48
CLIENT_SECRET = "z" * 64
VERIFIER = "p" * 64
CHALLENGE = base64.urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
NATIVE_MEMBER = "00000000-0000-4000-8000-000000000021"
OTHER_MEMBER = "00000000-0000-4000-8000-000000000022"
MISSING_MEMBER = "00000000-0000-4000-8000-000000000023"
UNGRANTED_PROJECT = "00000000-0000-4000-8000-000000000024"


def setup_oauth(tmp, native):
    key_file = tmp / "private-client-secret"
    key_file.write_text(CLIENT_SECRET)
    data = approval_settings(tmp, native).model_dump()
    data["mcp_allowed_hosts"] = ["gateway.test"]
    data["github_oauth"] = {
        "public_base_url": PUBLIC, "principals": {"github:fixture": "isolated-auditor"},
        "allowed_client_redirect_uris": [PUBLIC_CALLBACK],
        "client_id": "fixture-upstream-client", "client_secret": "fixture-upstream-secret", "signing_key": "s" * 48,
        "confidential_clients": {CLIENT_ID: {
            "github_principal": "github:fixture", "caller_scope": "private-g8-fixture", "project_id": PROJECT,
            "redirect_uri": CALLBACK, "client_secret_file": key_file, "enabled": True,
        }},
    }
    return data


def open_client(data):
    return TestClient(create_app(Settings.model_validate(data)), base_url="https://gateway.test",
                      follow_redirects=False)


def authorize(client, client_id, callback, **changes):
    return client.get("/authorize", params={
        "client_id": client_id, "redirect_uri": callback, "response_type": "code", "scope": "read:user",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": PUBLIC + "/mcp",
        "state": "client-state", **changes,
    })


def issue_code(client, client_id, callback, login="fixture"):
    authorized = authorize(client, client_id, callback)
    assert authorized.headers["location"].startswith(PUBLIC + "/consent?")
    txn = parse_qs(urlsplit(authorized.headers["location"]).query)["txn_id"][0]
    challenge = client.get("/consent", params={"txn_id": txn}).raise_for_status()
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', challenge.text).group(1)
    upstream = client.post("/consent", data={"txn_id": txn, "csrf_token": csrf, "action": "approve"})
    state = parse_qs(urlsplit(upstream.headers["location"]).query)["state"][0]
    callback_result = client.get("/auth/callback", params={"state": state, "code": login})
    location = callback_result.headers["location"]
    assert location.split("?")[0] == callback
    params = parse_qs(urlsplit(location).query)
    assert params["state"] == ["client-state"] and params["iss"] == [PUBLIC]
    return params["code"][0]


def exchange(client, code, **changes):
    return client.post("/token", data={
        "grant_type": "authorization_code", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
        "code": code, "redirect_uri": CALLBACK, "code_verifier": VERIFIER, **changes,
    })


def credentials(tokens):
    return {"Authorization": "Bearer " + tokens["access_token"]}


def test_confidential_oauth_token_is_bound_to_client_and_github_login(tmp_path, monkeypatch, caplog):
    async def fetch_token(_, *, url, **params):
        login = params["code"]
        return {"access_token": f"access-{login}", "refresh_token": f"refresh-{login}",
                "scope": "read:user", "token_type": "Bearer", "expires_in": 3600}

    async def refresh_token(_, *, url, refresh_token, **params):
        login = refresh_token.removeprefix("refresh-").removesuffix("-rotated")
        return {"access_token": f"access-{login}", "refresh_token": f"refresh-{login}-rotated",
                "scope": "read:user", "token_type": "Bearer", "expires_in": 3600}

    async def verify_token(_, token):
        # An upstream identifier alone must never prove confidential downstream authentication.
        return AccessToken(token=token, claims={"login": token.removeprefix("access-")}, scopes=["read:user"],
                           client_id=CLIENT_ID)

    monkeypatch.setattr(AsyncOAuth2Client, "fetch_token", fetch_token)
    monkeypatch.setattr(AsyncOAuth2Client, "refresh_token", refresh_token)
    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", verify_token)

    members = [
        {"user_id": NATIVE_MEMBER, "workspace_id": WORKSPACE, "name": "fixture-member",
         "role": "owner", "email": "hidden@example.test"},
        {"user_id": OTHER_MEMBER, "workspace_id": WORKSPACE, "name": "fixture-member", "role": "member"},
    ]
    with native_directory(members=members) as native:
        data = setup_oauth(tmp_path, native)
        with open_client(data) as client:
            discovery = client.get("/.well-known/oauth-authorization-server/decision-service").json()
            assert discovery["token_endpoint_auth_methods_supported"] == ["none", "client_secret_post"]
            assert discovery["authorization_response_iss_parameter_supported"] is True
            assert discovery["registration_endpoint"] == PUBLIC + "/register"
            wrong_callback = authorize(client, CLIENT_ID, CALLBACK + "/other")
            assert not wrong_callback.is_redirect
            for result in (authorize(client, CLIENT_ID, CALLBACK, resource=PUBLIC + "/other"),
                           authorize(client, CLIENT_ID, CALLBACK, resource=""),
                           authorize(client, CLIENT_ID, CALLBACK, code_challenge_method="plain")):
                assert "error" in result.headers.get("location", result.text)

            registration = client.post("/register", json={
                "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "redirect_uris": [PUBLIC_CALLBACK],
                "token_endpoint_auth_method": "client_secret_post", "scope": "read:user",
            }).raise_for_status().json()
            public_id = registration["client_id"]
            assert public_id != CLIENT_ID and registration["token_endpoint_auth_method"] == "none"
            assert "client_secret" not in registration

            code = issue_code(client, CLIENT_ID, CALLBACK)
            assert exchange(client, code, client_secret="").status_code == 401
            assert exchange(client, code, client_secret="incorrect").status_code == 401
            assert exchange(client, code, client_id=public_id, client_secret="").json()["error"] == "invalid_grant"
            assert exchange(client, code, code_verifier="q" * 64).json()["error"] == "invalid_grant"
            assert exchange(client, code, redirect_uri=CALLBACK + "/other").json()["error"] == "invalid_request"
            with ThreadPoolExecutor(max_workers=2) as executor:
                exchanges = list(executor.map(lambda _: exchange(client, code), range(2)))
            private = next(result.json() for result in exchanges if result.is_success)
            assert sorted(result.status_code for result in exchanges) == [200, 401]
            assert next(result.json() for result in exchanges if not result.is_success)["error"] == "invalid_grant"
            assert exchange(client, code).json()["error"] == "invalid_grant"
            auth = credentials(private)
            tools = rpc(client, "tools/list", auth=auth).json()["result"]["tools"]
            assert {t["name"] for t in tools} == {"get_approval_connection", "get_approval_request"}
            identity, failed = call(client, "get_approval_connection", {}, auth=auth)
            assert not failed and identity == {"caller_scope": "private-g8-fixture", "project_id": PROJECT,
                                               "connection_type": "confidential_oauth", "permissions": ["approval_read"]}
            assert call(client, "get_approval_connection", {"project_id": PROJECT}, auth=auth) == (identity, False)
            denied, failed = call(client, "get_approval_connection", {"project_id": OTHER}, auth=auth)
            assert failed and denied["error"]["code"] == "forbidden_scope"
            assert client.get(BASE + "/not-created", headers=auth).status_code == 404
            assert client.get(BASE.replace(PROJECT, OTHER) + "/not-created", headers=auth).status_code == 403
            other = exchange(client, issue_code(client, CLIENT_ID, CALLBACK, login="other-login")).raise_for_status().json()
            assert rpc(client, "tools/list", auth=credentials(other)).status_code == 403

            public = exchange(client, issue_code(client, public_id, PUBLIC_CALLBACK), client_id=public_id,
                              client_secret="", redirect_uri=PUBLIC_CALLBACK).raise_for_status().json()
            assert "get_approval_request" in {
                row["name"] for row in rpc(client, "tools/list", auth=credentials(public)).json()["result"]["tools"]
            }
            decision = dict(request_id="12345678-1234-4678-8678-123456789abc", revision=1, choice="return", reason=" 核源 ")
            name = "decide_delegation"
            assert call(client, name, decision, auth=auth)[1]
            with monkeypatch.context() as env:
                env.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
                (tmp_path/"guard-delegation.json").write_text(json.dumps(dict(
                    client_id=CLIENT_ID, caller_scope="private-g8-fixture", principal="github:fixture", project_id=PROJECT, key="d"*64)))
                assert name in {t["name"] for t in rpc(client, "tools/list", auth=auth).json()["result"]["tools"]}
                assert call(client, name, decision, auth=credentials(public))[1]
                response = MagicMock()
                response.status = 200
                expected = dict(request_id=decision["request_id"], revision=1, status="return")
                response.read.return_value = json.dumps(expected).encode()
                with patch("decision_service.delegation.HTTPSConnection") as https, patch("decision_service.delegation.ssl.SSLContext"):
                    conn = https.return_value
                    conn.getresponse.return_value.__enter__.return_value = response
                    for bad in (dict(actor="me"), dict(revision=True), dict(reason="  "), dict(reason="a\nb"),
                                dict(request_id="x"), dict(choice="yes"), dict(reason="a"*513)):
                        assert call(client, name, decision | bad, auth=auth)[1]
                    conn.request.assert_not_called()
                    assert call(client, name, decision, auth=auth) == (expected, False)
                    assert json.loads(conn.request.call_args.args[2]) == decision | dict(reason="核源")
                    status = dict(state="active",project_id=PROJECT,source=decision["request_id"],revision=1,
                                  action="delivery.signoff",execution=False,until_revoked=True,identity_expires_at="2027-03-19",pending=[],more=False)
                    response.read.return_value = json.dumps(status).encode()
                    live,err=call(client,"get_approval_connection",{"project_id":PROJECT},auth=auth)
                    assert not err and live["delegation"]==dict(status,server_tools=["decide_delegation","get_delegation_receipt"]) and live["permissions"]==identity["permissions"]
                    assert json.loads(conn.request.call_args.args[2])=={"project_id":PROJECT}
                    query = dict(project_id=PROJECT, request_id=decision["request_id"])
                    receipt = expected | dict(candidate="b"*64, issue_id=PROJECT, decided_at="2026-12-19")
                    response.read.return_value = json.dumps(receipt).encode()
                    assert call(client,"get_delegation_receipt",query,auth=auth)==(receipt,False)
                    assert call(client,"get_delegation_receipt",query | dict(project_id=OTHER),auth=auth)[1]
                    assert call(client,"get_delegation_receipt",query,auth=credentials(public))[1]
                    response.read.return_value = b'{"status":"approve"}'
                    assert call(client, name, decision, auth=auth)[1]
                    conn.request.side_effect = TimeoutError()
                    assert call(client, name, decision, auth=auth)[1]
                    live,err=call(client,"get_approval_connection",{"project_id":PROJECT},auth=auth)
                    assert not err and live["delegation"]=={"state":"unverified","execution":False}
            denied, failed = call(client, "get_approval_connection", {}, auth=credentials(public))
            assert failed and denied["error"]["code"] == "forbidden_scope"
            form = {"grant_type": "refresh_token", "refresh_token": private["refresh_token"], "client_id": CLIENT_ID}
            assert client.post("/token", data=form).status_code == 401
            assert client.post("/token", data={**form, "client_id": public_id}).json()["error"] == "invalid_grant"
            refresh = client.post("/token", data={**form, "client_secret": CLIENT_SECRET}).raise_for_status().json()
            assert refresh["refresh_token"] != private["refresh_token"]
            assert client.post("/token", data={**form, "client_secret": CLIENT_SECRET}).json()["error"] == "invalid_grant"
            assert call(client, "get_approval_connection", {}, auth=credentials(refresh))[0] == identity
            assert rpc(client, "tools/list", auth={"Authorization": "Bearer " + refresh["refresh_token"]}).status_code == 401
            assert CLIENT_SECRET not in caplog.text

        with open_client(data) as client:
            assert call(client, "get_approval_connection", {}, auth=credentials(refresh))[0] == identity
            assert rpc(client, "tools/list", auth=credentials(public)).is_success
        data["github_oauth"]["confidential_clients"][CLIENT_ID]["permissions"] = ["approval_read", "approval_attest"]
        data["approval_projects"][PROJECT]["approver_ids"] = [NATIVE_MEMBER, MISSING_MEMBER]
        data["approval_projects"][OTHER]["approver_ids"] = [OTHER_MEMBER]
        with open_client(data) as client:
            connection, failed = call(client, "get_approval_connection", {}, auth=credentials(refresh))
            assert not failed and connection["approver_directory"] == {
                "workspace_id": WORKSPACE, "source": "multica_workspace_members", "status": "complete",
                "members": [{"approver_id": NATIVE_MEMBER, "display_name": "fixture-member", "workspace_role": "owner"}],
            }
            schema = next(tool for tool in rpc(client, "tools/list", auth=credentials(refresh)).json()["result"]["tools"]
                          if tool["name"] == "record_approval_reply")
            assert "approver_id" in schema["inputSchema"]["required"]
            assert "Independently verify the responder" in schema["description"]
            shared, failed = call(client, "get_approval_connection", {}, auth=credentials(public))
            assert failed and shared["error"]["code"] == "forbidden_scope"
            assert client.post(BASE, headers=WRITER, json=OPEN).is_success
            reply_path = BASE + "/isolated-1/reply"
            members[0]["workspace_id"] = OTHER
            suspect, failed = call(client, "get_approval_connection", {}, auth=credentials(refresh))
            assert not failed and suspect["approver_directory"]["status"] == "unavailable"
            assert suspect["approver_directory"]["members"] == []
            bad_directory_reply = client.post(reply_path, headers=credentials(refresh),
                                              json={**REPLY, "approver_id": NATIVE_MEMBER})
            assert bad_directory_reply.status_code == 503
            members[0]["workspace_id"] = WORKSPACE
            reply_args = {"project_id": PROJECT, "request_id": "isolated-1", **REPLY}
            del reply_args["approver_id"]
            error, failed = call(client, "record_approval_reply", reply_args, auth=credentials(refresh))
            assert failed and error["error"]["fields"] == ["approver_id"]
            for member in (OTHER_MEMBER, MISSING_MEMBER, "fixture-member"):
                rejected = client.post(reply_path, headers=credentials(refresh), json={**REPLY, "approver_id": member})
                assert rejected.status_code == 403 and rejected.json()["error"]["field"] == "approver_id"
            cross_project, failed = call(client, "record_approval_reply", {
                **reply_args, "project_id": OTHER, "approver_id": OTHER_MEMBER,
            }, auth=credentials(refresh))
            assert failed and cross_project["error"]["code"] == "forbidden_scope"
            reply = {**REPLY, "approver_id": NATIVE_MEMBER}
            accepted = client.post(reply_path, headers=credentials(refresh), json=reply).raise_for_status().json()
            assert accepted["status"] == "approved" and accepted["approver_id"] == NATIVE_MEMBER
            members.pop(0)
            assert client.post(reply_path, headers=credentials(refresh), json=reply).json() == accepted
        data["approval_projects"][PROJECT]["approver_ids"] = []
        with open_client(data) as client:
            unbound, failed = call(client, "get_approval_connection", {}, auth=credentials(refresh))
            assert not failed and unbound == identity
            assert client.post(reply_path, headers=credentials(refresh), json=reply).status_code == 403

        spec = data["github_oauth"]["confidential_clients"][CLIENT_ID]
        del spec["project_id"], spec["permissions"]
        spec["project_grants"] = {PROJECT: ["approval_read"], OTHER: ["approval_read", "approval_attest"]}
        data["approval_projects"][UNGRANTED_PROJECT] = data["approval_projects"][OTHER].copy()
        with open_client(data) as client:
            auth = credentials(refresh)
            tools = rpc(client, "tools/list", auth=auth).json()["result"]["tools"]
            schema = next(tool["inputSchema"] for tool in tools if tool["name"] == "get_approval_connection")
            assert "project_id" in schema["properties"] and "project_id" not in schema.get("required", [])
            for supplied in ({}, {"project_id": "malformed"}):
                missing, failed = call(client, "get_approval_connection", supplied, auth=auth)
                assert failed and missing["error"]["code"] == "invalid_request"
                assert missing["error"]["fields"] == ["project_id"]
            denied, failed = call(client, "get_approval_connection", {"project_id": UNGRANTED_PROJECT}, auth=auth)
            assert failed and denied["error"]["code"] == "forbidden_scope"
            assert call(client, "get_approval_connection", {"project_id": PROJECT}, auth=auth) == (identity, False)
            other_connection, failed = call(client, "get_approval_connection", {"project_id": OTHER}, auth=auth)
            assert not failed and other_connection["project_id"] == OTHER
            assert other_connection["permissions"] == ["approval_attest", "approval_read"]
            assert other_connection["approver_directory"]["members"] == [
                {"approver_id": OTHER_MEMBER, "display_name": "fixture-member", "workspace_role": "member"},
            ]
            original, failed = call(client, "get_approval_request", {"project_id": PROJECT, "request_id": "isolated-1"},
                                    auth=auth)
            assert not failed and original == accepted
            missing, failed = call(client, "get_approval_request", {"project_id": OTHER, "request_id": "isolated-1"},
                                   auth=auth)
            assert failed and missing["error"]["code"] == "not_found"

            other_open = {**OPEN, "issue_ref": OTHER_ISSUE, "request_id": "isolated-other"}
            assert client.post(BASE.replace(PROJECT, OTHER), headers=WRITER, json=other_open).is_success
            denied, failed = call(client, "record_approval_reply", {"project_id": PROJECT, "request_id": "isolated-1",
                                                                    **reply}, auth=auth)
            assert failed and denied["error"]["code"] == "forbidden_scope"
            other_reply = {**reply, "approver_id": OTHER_MEMBER, "reply_ref": "dot:isolated:dm-7:message-24"}
            other_approved, failed = call(client, "record_approval_reply",
                                          {"project_id": OTHER, "request_id": "isolated-other", **other_reply}, auth=auth)
            assert not failed and other_approved["status"] == "approved" and other_approved["project_id"] == OTHER
            denied, failed = call(client, "get_approval_request",
                                  {"project_id": UNGRANTED_PROJECT, "request_id": "isolated-other"}, auth=auth)
            assert failed and denied["error"]["code"] == "forbidden_scope"

        spec["enabled"] = False
        with open_client(data) as client:
            assert client.get("/.well-known/oauth-authorization-server/decision-service").json()[
                "token_endpoint_auth_methods_supported"
            ] == ["none", "client_secret_post"]
            assert not authorize(client, CLIENT_ID, CALLBACK).is_redirect
            assert rpc(client, "tools/list", auth=credentials(refresh)).status_code == 401
            assert rpc(client, "tools/list", auth=credentials(public)).is_success
        data["github_oauth"]["confidential_clients"] = {}
        with open_client(data) as client:
            assert rpc(client, "tools/list", auth=credentials(refresh)).status_code == 401
            assert rpc(client, "tools/list", auth=credentials(public)).is_success
            assert client.post("/token", data={**form, "client_secret": CLIENT_SECRET}).status_code == 401


@pytest.mark.parametrize(("changes", "message"), [
    ({}, "requires project_id or project_grants"),
    ({"project_grants": {}}, "at least 1 item"),
    ({"project_grants": {PROJECT: []}}, "at least 1 item"),
    ({"project_grants": {"invalid": ["approval_read"]}}, "badly formed hexadecimal UUID string"),
    ({"project_grants": {PROJECT: ["register"]}}, "approval_attest"),
    ({"project_grants": {UNGRANTED_PROJECT: ["approval_read"]}}, "configured approval project"),
    ({"project_id": PROJECT, "project_grants": {OTHER: ["approval_read"]}}, "cannot be combined"),
    ({"permissions": ["approval_read"], "project_grants": {OTHER: ["approval_read"]}}, "cannot be combined"),
])
def test_confidential_oauth_project_grants_validate_before_startup(tmp_path, changes, message):
    data = setup_oauth(tmp_path, ("http://127.0.0.1:9000",))
    spec = data["github_oauth"]["confidential_clients"][CLIENT_ID]
    del spec["project_id"]
    spec.update(changes)
    with pytest.raises(ValidationError, match=message):
        Settings.model_validate(data)
