"""Wire models for evidence and the allowed v2 audit actions."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .models import MulticaOrigin as Thread
from .v2_ledger import RegistrationArchiveScope, RegistrationID
from .v2_outcome_projection import RegistrationOutcomeStatus


Ref = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Refs = Annotated[list[Text], Field(max_length=32)]
Evidence = Annotated[list[Text], Field(min_length=1, max_length=32)]
Revision = Annotated[int, Field(ge=1, le=2**63 - 1)]
Opinion = Literal["approve", "disapprove"]
Mode = Literal["archive", "remediate"]


class Payload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Claim(Payload):
    step: Ref
    statement: Text
    scope: Text
    evidence_refs: Refs


class AuditOpen(Payload):
    operation_id: Ref
    registration_id: RegistrationID
    seen_revision: Revision
    claim: Claim | None = None
    source: Literal["human", "sample"]
    opinion: Opinion | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]

    @model_validator(mode="after")
    def opinion_requirements(self):
        if self.source == "sample" and self.claim is None:
            raise ValueError("A sample audit requires a claim")
        if not self.reason and (self.source != "human" or self.opinion != "approve"):
            raise ValueError("This audit action requires a reason")
        return self


class ApprovalTarget(Payload):
    registration_id: RegistrationID
    revision: Revision


class ApprovalBatch(Payload):
    snapshot: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    items: Annotated[list[ApprovalTarget], Field(min_length=1)]
    selected: Annotated[list[ApprovalTarget], Field(min_length=1)] | None = None
    operation_id: Ref | None = None
    archive_scope: RegistrationArchiveScope | None = None
    outcome_status: RegistrationOutcomeStatus | None = None

    @model_validator(mode="after")
    def explicit_selection(self):
        if self.selected is None and "selected" in self.model_fields_set:
            raise ValueError("selected must contain at least one target when provided")
        return self


class AuditAdvance(Payload):
    operation_id: Ref
    expected_revision: Revision
    action: Literal[
        "claim", "evidence_required", "conclude", "handoff_prepare", "handoff_pending",
        "handoff_sent", "handoff_ack", "submit", "review", "priority_claim", "final_opinion",
        "final_reply", "final_resolve", "disposition", "retest", "archive", "case_revision", "reassign",
    ]
    data: dict


class Selection(Payload):
    opinion_id: Ref | None = None


class Finding(Payload):
    scope: Text
    reason: Text
    evidence_refs: Evidence


class EvidenceRequired(Selection):
    missing: Evidence
    owner: Text
    review_condition: Text
    evidence_refs: Refs


class Conclusion(Finding, Selection):
    status: Literal["upheld", "dismissed"]
    needs_improvement: bool
    observed_revision: Revision


class NativeActor(Payload):
    kind: Literal["agent", "member"]
    id: Ref


class Comment(Payload):
    thread: Thread
    comment_id: Ref
    parent_comment_id: Ref
    author: NativeActor
    source_ref: Text


class HandoffPrepare(Payload):
    handoff_id: Ref
    thread: Thread
    sender: NativeActor
    target: NativeActor
    action_id: Ref
    action_version: Text
    body: Annotated[str, StringConstraints(min_length=1, max_length=60000)]
    review_condition: Text
    supersedes_handoff_id: Ref | None = None


class HandoffPending(Payload):
    handoff_id: Ref
    owner: Text
    review_condition: Text
    reason: Text


class HandoffSent(Payload):
    handoff_id: Ref
    receipt: Comment
    action_id: Ref
    action_version: Text


class HandoffAck(HandoffSent):
    next_step: Text
    review_condition: Text


class Submission(Payload):
    submission_id: Ref
    handoff_id: Ref
    candidate_version: Text
    evidence_revision: Revision
    changes: Text
    evidence_refs: Evidence
    receipt: Comment


class Proposal(Finding):
    mode: Mode


class AuditReview(Finding):
    submission_id: Ref
    verdict: Literal["pass", "fail"]
    remaining: Refs = Field(default_factory=list)
    proposal: Proposal | None = None


class FinalOpinion(Finding):
    seen_disposition_revision: Revision
    opinion: Opinion


class FinalReply(Finding):
    opinion_id: Ref
    outcome: Literal["upheld", "corrected", "unresolved"]
    proposal: Proposal | None = None


class FinalResolve(Proposal):
    opinion_id: Ref
    seen_disposition_revision: Revision


class Disposition(Proposal):
    handoff_id: Ref
    receipt: Comment
    disposition_revision: Revision | None = None
    rule_commit: Ref | None = None
    clause_ids: list[Ref] = Field(default_factory=list, max_length=32)
    trigger_condition: Text | None = None
    expected_action: Text | None = None
    success_criterion: Text | None = None


class Retest(Finding):
    registration_id: RegistrationID
    seen_revision: Revision
    status: Literal["loaded", "triggered", "passed", "failed"]
    receipt: Comment | None = None


class Archive(Finding):
    receipt: Comment


class CaseRevision(Finding):
    bank_id: Ref
    document_id: Ref
    audit_revision: Revision
    case_revision: Revision
    operation_ref: Ref
    status: Literal["pending", "failed", "completed"]
    original_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")] | None = None


class Reassign(Finding):
    pass


ADVANCE_MODELS = {
    "claim": Selection,
    "evidence_required": EvidenceRequired,
    "conclude": Conclusion,
    "handoff_prepare": HandoffPrepare,
    "handoff_pending": HandoffPending,
    "handoff_sent": HandoffSent,
    "handoff_ack": HandoffAck,
    "submit": Submission,
    "review": AuditReview,
    "priority_claim": Payload,
    "final_opinion": FinalOpinion,
    "final_reply": FinalReply,
    "final_resolve": FinalResolve,
    "disposition": Disposition,
    "retest": Retest,
    "archive": Archive,
    "case_revision": CaseRevision,
    "reassign": Reassign,
}
