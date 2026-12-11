"""Restricted native Hindsight reader for the Decision Service private link."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import hmac
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
from typing import Annotated, Self
from urllib.parse import quote

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.middleware.gzip import GZipMiddleware
import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
import uvicorn

SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,511}")
REQUEST_LIMIT = 128 * 1024
EXACT_LIMIT = 2 * 1024 * 1024
RECALL_LIMIT = 16 * 1024 * 1024


class Recall(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: Annotated[str, StringConstraints(strip_whitespace=False, pattern=r"\S")]
    max_tokens: Annotated[int, Field(gt=0, le=4096)]


class ReaderSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bind_ip: IPv4Address
    port: Annotated[int, Field(strict=True, ge=1024, le=65535)]
    source_ip: IPv4Address
    token_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    allowed_banks: set[str]
    upstream_key_file: Path
    tls_cert_file: Path | None = None
    tls_key_file: Path | None = None

    @model_validator(mode="after")
    def private_boundary(self) -> Self:
        for address in (self.bind_ip, self.source_ip):
            if not (address.is_private and not address.is_loopback and not address.is_link_local
                    and not address.is_reserved and not address.is_unspecified):
                raise ValueError("Both addresses must identify specific private IPv4 peers")
        if self.bind_ip == self.source_ip:
            raise ValueError("The listener and caller must have distinct addresses")
        if (self.tls_cert_file is None) != (self.tls_key_file is None):
            raise ValueError("Provide both TLS files when enabling TLS")
        for path in (self.upstream_key_file, self.tls_cert_file, self.tls_key_file):
            if path is not None and not path.is_absolute():
                raise ValueError("Credential paths must be absolute")
        return self


def error(status, code):
    return JSONResponse({"error": code}, status_code=status)


def create_reader(*, client_ip, token_digest, allowed_banks, upstream_key, transport=None):
    if (not re.fullmatch("[0-9a-f]{64}", token_digest) or not upstream_key or not upstream_key.isascii()
            or any(char.isspace() for char in upstream_key) or not allowed_banks):
        raise ValueError("Reader requires an explicit token, upstream credential and bank grants")
    if any(not SEGMENT.fullmatch(bank) or bank.lower() == "default" for bank in allowed_banks):
        raise ValueError("Invalid bank grant")
    if hmac.compare_digest(sha256(upstream_key.encode()).hexdigest(), token_digest):
        raise ValueError("Reader and upstream credentials must differ")
    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8888", trust_env=False,
                                     follow_redirects=False, transport=transport,
                                     headers={"Authorization": "Bearer " + upstream_key}, timeout=42) as upstream:
            app.state.upstream = upstream
            app.state.slots = asyncio.Semaphore(2)
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # The private link is slow. Enforce the original size limits before compression.
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=4)

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        if request.client is None or request.client.host != client_ip:
            return error(403, "forbidden_source")
        auth = request.headers.getlist("authorization")
        if len(auth) != 1 or not auth[0].startswith("Bearer ") or not hmac.compare_digest(
            sha256(auth[0][7:].encode()).hexdigest(), token_digest
        ):
            return error(401, "invalid_credential")
        if request.url.query:
            return error(400, "unexpected_query_parameters")
        return await call_next(request)

    async def forward(method, bank, suffix, *, body=None, limit):
        if bank not in allowed_banks:
            return error(403, "forbidden_bank")
        slots = app.state.slots
        try:
            async with asyncio.timeout(.1):
                await slots.acquire()
        except TimeoutError:
            return JSONResponse({"error": "upstream_busy"}, status_code=503, headers={"Retry-After": "1"})
        try:
            async with (
                asyncio.timeout(42),
                app.state.upstream.stream(method, f"/v1/default/banks/{quote(bank, safe='')}/{suffix}",
                                          json=body) as reply,
            ):
                if 300 <= reply.status_code < 400:
                    return error(502, "upstream_redirect")
                if reply.is_error:
                    if reply.status_code in (401, 403, 404, 408, 429):
                        headers = {}
                        if retry := reply.headers.get("retry-after"):
                            headers["retry-after"] = retry
                        return JSONResponse({"error": "upstream_read_failed"}, status_code=reply.status_code, headers=headers)
                    return error(502, "upstream_read_failed")
                result = bytearray()
                async for chunk in reply.aiter_bytes():
                    if len(result) + len(chunk) > limit:
                        return error(502, "response_too_large")
                    result.extend(chunk)
                return Response(content=bytes(result), media_type="application/json",
                                status_code=reply.status_code)
        except (httpx.TimeoutException, TimeoutError):
            return error(504, "upstream_timeout")
        except httpx.HTTPError:
            return error(502, "upstream_unavailable")
        finally:
            slots.release()

    @app.post("/v1/default/banks/{bank}/memories/recall")
    async def recall(bank: str, request: Request):
        if bank not in allowed_banks:
            return error(403, "forbidden_bank")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return error(415, "expected_json")
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > REQUEST_LIMIT:
                return error(413, "request_too_large")
            raw.extend(part)
        try:
            body = Recall.model_validate_json(raw).model_dump()
        except (ValidationError, ValueError):
            return error(400, "invalid_recall")
        return await forward("POST", bank, "memories/recall", body=body, limit=RECALL_LIMIT)

    @app.get("/v1/default/banks/{bank}/documents/{document}")
    async def exact(bank: str, document: str):
        if not SEGMENT.fullmatch(document):
            return error(400, "invalid_document_id")
        return await forward("GET", bank, f"documents/{quote(document, safe='')}", limit=EXACT_LIMIT)

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    config_path = parser.parse_args().config
    try:
        config = ReaderSettings.model_validate_json(config_path.read_bytes())
        app = create_reader(client_ip=str(config.source_ip), token_digest=config.token_sha256,
                            allowed_banks=config.allowed_banks,
                            upstream_key=config.upstream_key_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        parser.exit(2, "The private Hindsight reader configuration is invalid.\n")
    uvicorn.run(app, host=str(config.bind_ip), port=config.port, access_log=False, proxy_headers=False,
                ssl_certfile=str(config.tls_cert_file) if config.tls_cert_file else None,
                ssl_keyfile=str(config.tls_key_file) if config.tls_key_file else None)


if __name__ == "__main__":
    main()
