"""Resolve semantic hits against the effective audit and the exact Hindsight original."""

from hashlib import sha256
import json
import re

from fastapi import Depends
import httpx
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .errors import APIError
from .hindsight_outcomes import ReadFailure
from .models import StrictModel
from .providers import retrieve_evidence
from .settings import Caller, Name


class CaseQuery(StrictModel):
    query: Name = Field(max_length=4000)
    bank_ids: list[Name] | None = Field(default=None, max_length=16)


def _can_consult(caller, project):
    return project in caller.project_ids and bool(set(caller.v2_grants.get(project, ())) & {"register","read","audit","curate"})


def _effective(audit, bank, document):
    completion = audit.get("completion") or {}
    if audit.get("status") != "completed":
        return None
    # A pending/failed correction makes the old version unsuitable for a new citation.
    for entry in reversed(audit.get("cases", [])):
        if (entry["bank_id"], entry["document_id"]) == (bank, document):
            if entry["status"] == "completed" and entry["audit_revision"] == completion.get("audit_revision"):
                return entry
            break
    return None


def verify_case_reference(conn, caller, ref):
    row = conn.execute("SELECT project_id, record FROM v2_audits WHERE id=?", (ref["audit_id"],)).fetchone()
    if row is None or not _can_consult(caller, row["project_id"]):
        raise APIError("not_found")
    effective = _effective(json.loads(row["record"]), ref["bank_id"], ref["document_id"])
    if effective is None or any(effective[k] != ref[k] for k in ("audit_revision","case_revision","original_sha256")):
        raise APIError("revision_conflict")


class V2Cases:
    def __init__(self, store, settings, exact_reader, retrieve=None):
        self.store, self.settings, self.read_document = store, settings, exact_reader
        self.retrieve = retrieve or retrieve_evidence

    def mount(self, app, authenticate):
        @app.post("/v2/projects/{project_id}/cases/recall")
        async def recall(project_id: str, body: CaseQuery, caller: Caller = Depends(authenticate)):
            if not _can_consult(caller, project_id):
                raise APIError("forbidden_scope")
            allowed = set(self.settings.service_bank_ids).intersection(caller.bank_ids)
            banks = self.settings.default_banks.get(project_id, []) if body.bank_ids is None else body.bank_ids
            if set(banks) - allowed:
                raise APIError("forbidden_scope")
            if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", bank) for bank in banks):
                raise APIError("invalid_request")
            hits = await run_in_threadpool(self.retrieve, {"question": body.query}, banks,
                                          self.settings.provider_settings())
            targets = dict.fromkeys((row["bank_id"], row["document_id"]) for row in hits["evidence"]
                       if row.get("bank_id") in allowed and isinstance(row.get("document_id"), str)
                       and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", row["document_id"]))
            records = {target: [] for target in targets}
            if targets:
                with self.store.transaction() as conn:
                    for project in caller.project_ids:
                        if _can_consult(caller, project):
                            for row in conn.execute("SELECT record FROM v2_audits WHERE project_id=?", (project,)):
                                audit = json.loads(row[0])
                                for case in audit["effective_cases"]:
                                    key = (case["bank_id"], case["document_id"])
                                    if key in records and _effective(audit, *key) == case:
                                        records[key].append((audit["audit_id"], case))

            matched = []
            skipped = []
            settings = self.settings
            if any(records.values()) and settings.hindsight_base_url:
                key = settings.hindsight_api_key
                headers = {"Authorization": "Bearer " + key.get_secret_value()} if key else {}
                async with httpx.AsyncClient(base_url=settings.hindsight_base_url, headers=headers,
                                             trust_env=False, follow_redirects=False) as client:
                    remaining_chars = settings.evidence_max_chars
                    for (bank, document), candidates in records.items():
                        if not candidates or remaining_chars <= 0:
                            continue
                        try:
                            original = await self.read_document(client, bank, document)
                        except ReadFailure as exc:
                            skipped.append({"document_id": document, "reason": exc.code})
                            continue
                        current_hash = sha256(original.encode()).hexdigest()
                        for audit_id, case in candidates:
                            ref = {k: case[k] for k in ("bank_id", "document_id", "audit_revision",
                                                        "case_revision", "original_sha256")}
                            ref["audit_id"] = audit_id
                            if current_hash != ref["original_sha256"]:
                                skipped.append({"document_id": document, "reason": "document_changed"})
                                continue
                            with self.store.transaction() as conn:
                                try:
                                    verify_case_reference(conn, caller, ref)
                                except APIError:
                                    skipped.append({"document_id": document, "reason": "audit_changed"})
                                    continue
                            excerpt = original[:remaining_chars]
                            matched.append({**ref, "scope": case["scope"], "evidence_refs": case["evidence_refs"],
                                            "text": excerpt})
                            remaining_chars -= len(excerpt)
                            if not remaining_chars:
                                break
            return {"items": matched, "banks": hits["banks"], "unverified": skipped}
