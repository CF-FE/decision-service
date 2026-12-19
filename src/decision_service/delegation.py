"""Transport a specifically enrolled confidential principal. Guard owns every decision."""
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import re
import ssl
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, field_validator

from .errors import APIError
from .models import StrictModel


class Delegation(StrictModel):
    request_id: str
    revision: Annotated[int, Field(ge=1, le=2147483647)]
    choice: Literal["approve", "return", "escalate"]
    reason: str

    @field_validator("request_id")
    @classmethod
    def validate_id(cls, value):
        key = UUID(value)
        if not key.int or str(key) != value:
            raise ValueError("invalid request")
        return value

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value):
        if not 1 <= len(value.strip()) <= 512 or not value.isprintable():
            raise ValueError("invalid reason")
        return value.strip()


def credential(caller, project=None):
    root = os.environ.get("CREDENTIALS_DIRECTORY")
    if not root or not caller._oauth_client_id or not caller._oauth_principal:
        return None
    try:
        cfg = json.loads((Path(root) / "guard-delegation.json").read_bytes())
        if (set(cfg) == {"client_id", "principal", "caller_scope", "key", "project_id"}
                and (project is None or cfg["project_id"] == project)
                and cfg["project_id"] in caller.project_ids
                and "approval_read" in caller.v2_grants.get(cfg["project_id"], ())
                and cfg["client_id"] == caller._oauth_client_id
                and cfg["principal"] == caller._oauth_principal
                and cfg["caller_scope"] == caller.caller_scope
                and re.fullmatch("[a-f0-9]{64}", cfg["key"])):
            return cfg["key"]
    except (OSError, ValueError, TypeError):
        return None


def _request(caller, body):
    key = credential(caller, body.get("project_id"))
    if not key:
        raise APIError("forbidden_scope")
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations("/opt/multica-backend/guard.pem")
        conn = HTTPSConnection("10.207.56.3", 18443, context=ctx, timeout=10)
        try:
            conn.request("POST", "/v2/authorization/delegation", json.dumps(body),
                         {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
            with conn.getresponse() as response:
                if response.status in (401, 403):
                    raise APIError("forbidden_scope")
                if response.status == 409:
                    raise APIError("revision_conflict")
                if response.status != 200:
                    raise APIError("unavailable")
                raw = response.read(16385)
        finally:
            conn.close()
        if len(raw)>16384:
            raise APIError("unavailable")
        return json.loads(raw)
    except (HTTPException, OSError, ValueError):
        raise APIError("unavailable") from None

def forward(caller, request_id, revision, choice, reason):
    expected = dict(request_id=request_id, revision=revision, status=choice)
    result = _request(caller, dict(request_id=request_id, revision=revision, choice=choice, reason=reason))
    if result != expected or type(result["revision"]) is not int:
        raise APIError("unavailable")
    return result


class Receipt(StrictModel):
    project_id: str
    request_id: str


def receipt(caller, project_id, request_id):
    result = _request(caller, dict(project_id=project_id, request_id=request_id))
    if (not isinstance(result, dict) or result.get("request_id") != request_id or
            set(result) != {"request_id","revision","status","candidate","issue_id","decided_at"}):
        raise APIError("unavailable")
    return result


def connection(caller, project_id):
    if not credential(caller, project_id):
        return None
    try:
        result = _request(caller, dict(project_id=project_id))
        if (isinstance(result,dict) and result.get("state")=="active" and result.get("project_id")==project_id
            and result.get("action")=="delivery.signoff" and result.get("execution") is False
            and set(result)=={"state","project_id","source","revision","action","execution","until_revoked","identity_expires_at","pending","more"}
            and isinstance(result["pending"],list) and len(result["pending"])<=20
            and all(isinstance(item,dict) and set(item)=={"request_id","issue_id","candidate","review_id","reviewer","submitted","review_pass"}
                    for item in result["pending"])):
            return result
    except APIError:
        pass
    return {"state":"unverified","execution":False}
