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
    choice: Literal["approve", "reject", "return", "escalate"]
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


def credential(caller):
    root = os.environ.get("CREDENTIALS_DIRECTORY")
    if not root or not caller._oauth_client_id or not caller._oauth_principal:
        return None
    try:
        cfg = json.loads((Path(root) / "guard-delegation.json").read_bytes())
        if (set(cfg) == {"client_id", "principal", "caller_scope", "key"}
                and cfg["client_id"] == caller._oauth_client_id
                and cfg["principal"] == caller._oauth_principal
                and cfg["caller_scope"] == caller.caller_scope
                and re.fullmatch("[a-f0-9]{64}", cfg["key"])):
            return cfg["key"]
    except (OSError, ValueError, TypeError):
        return None


def forward(caller, request_id, revision, choice, reason):
    key = credential(caller)
    if not key:
        raise APIError("forbidden_scope")
    body = dict(request_id=request_id, revision=revision, choice=choice, reason=reason)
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
                raw = response.read(1025)
        finally:
            conn.close()
        expected = dict(request_id=request_id, revision=revision, status=choice)
        result = json.loads(raw)
        if len(raw) > 1024 or result != expected or type(result["revision"]) is not int:
            raise APIError("unavailable")
        return expected
    except (HTTPException, OSError, ValueError):
        raise APIError("unavailable") from None
