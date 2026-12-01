import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Hypothesis = Literal[
    "unavailable", "authentication", "rate_limited", "timeout", "retry_exhausted",
    "mixed", "transient", "ambiguous", "insufficient", "healthy",
]
Missing = Literal["receiver_logs", "signing_configuration", "quota", "attempt_history", "recovery_status"]
MISSING = {
    "receiver_logs": "Receiver logs for the affected attempt",
    "signing_configuration": "Confirmation of the receiver's signing configuration",
    "quota": "Receiver quota and throttling window",
    "attempt_history": "A completed delivery attempt in this scope",
    "recovery_status": "Confirmation that the endpoint has recovered",
}
CAUSES = {
    "unavailable": ("Customer endpoint unavailable", "Confirm receiver recovery before retrying."),
    "authentication": ("Authentication/signing secret mismatch",
                       "Check signing configuration and the receiver's raw-body validation."),
    "rate_limited": ("Customer endpoint rate-limiting requests", "Check the quota and wait for it to clear."),
    "timeout": ("Receiver request timed out", "Check receiver latency and connectivity before retrying."),
    "retry_exhausted": ("Automatic retry budget exhausted", "Resolve the underlying failure before a manual retry."),
    "mixed": ("Multiple failure signals", "Compare the affected attempts with receiver logs before choosing a fix."),
    "transient": ("Transient delivery failure", "Check the receiver and connectivity before retrying."),
    "ambiguous": ("Unclassified receiver or configuration failure", "Look for more evidence in receiver logs."),
    "insufficient": ("Insufficient evidence", "Inspect a completed delivery attempt before diagnosing."),
    "healthy": ("Successful delivery observed", "Monitor the endpoint or narrow the question to a failing delivery."),
}


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypothesis: Hypothesis
    evidence_ids: list[str] = Field(max_length=8)
    citation_ids: list[str] = Field(max_length=4)
    uncertainty: Literal["low", "medium", "high"]
    missing_information: list[Missing] = Field(max_length=5)


def parse_decision(text: str) -> Decision:
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.IGNORECASE)
    return Decision.model_validate_json(text)


def observed_signals(evidence: list[dict]) -> set[str]:
    signals = set()
    for row in evidence:
        code = row.get("http_status", row.get("last_observed_status"))
        outcome = row.get("outcome", row.get("last_observed_outcome"))
        if code in {401, 429, 503}:
            signals.add({401: "authentication", 429: "rate_limited", 503: "unavailable"}[code])
        elif outcome == "timeout":
            signals.add("timeout")
        elif outcome in {"transport_error", "interrupted"} or (code and 500 <= code < 600):
            signals.add("transient")
        elif code and 200 <= code < 300:
            signals.add("healthy")
        elif outcome and outcome not in {"unknown", "in_progress", "delivered"}:
            signals.add("ambiguous")
    return signals


def build_report(
    decision: Decision | None, evidence: dict[str, dict], citations: dict[str, dict],
    approval_id: str | None, error: str | None,
) -> dict:
    selected_evidence = []
    selected_citations = []
    hypothesis = "insufficient"
    uncertainty = "high"
    missing = ["attempt_history"]
    warnings = []
    valid_references = False
    if decision:
        valid_references = (
            set(decision.evidence_ids) <= evidence.keys() and set(decision.citation_ids) <= citations.keys()
        )
        if not valid_references:
            warnings.append("unverified_references")
        selected_evidence = [evidence[key] for key in dict.fromkeys(decision.evidence_ids) if key in evidence]
        selected_citations = [citations[key] for key in dict.fromkeys(decision.citation_ids) if key in citations]
        supported = observed_signals(selected_evidence) | {"insufficient"}
        if len(supported - {"healthy", "insufficient"}) >= 2:
            supported.add("mixed")
        if any(row.get("delivery_status") == "dead_lettered" and row["attempt_number"] >= 5
               for row in selected_evidence):
            supported.add("retry_exhausted")
        if decision.hypothesis in supported:
            hypothesis = decision.hypothesis
            uncertainty = "high" if hypothesis == "insufficient" else decision.uncertainty
            if hypothesis in {"authentication", "ambiguous", "mixed"} and uncertainty == "low":
                uncertainty = "medium"
            missing = decision.missing_information or (["attempt_history"] if hypothesis == "insufficient" else [])
        else:
            warnings.append("unsupported_hypothesis")

    cause, action = CAUSES[hypothesis]
    observed_codes = sorted({
        code for row in selected_evidence
        if (code := row.get("http_status", row.get("last_observed_status"))) is not None
    })
    observations = f" Recorded HTTP statuses were {', '.join(map(str, observed_codes))}." if observed_codes else ""
    if approval_id:
        action += " An operator may review the pending retry approval."
    return {
        "summary": f"{cause}.{observations}", "root_cause_code": hypothesis,
        "suspected_root_cause": cause, "supporting_evidence": selected_evidence,
        "documentation_citations": selected_citations, "uncertainty": uncertainty,
        "missing_information": [MISSING[key] for key in dict.fromkeys(missing)],
        "recommended_action": action, "approval_id": approval_id,
        "status": "incomplete" if error or warnings else "completed", "error": error,
        "warnings": warnings, "references_verified": valid_references,
    }


def decision_json(hypothesis, evidence_ids, citation_ids, missing_information=(), uncertainty="medium") -> str:
    return json.dumps({
        "hypothesis": hypothesis, "evidence_ids": evidence_ids, "citation_ids": citation_ids,
        "uncertainty": uncertainty, "missing_information": list(missing_information),
    })
