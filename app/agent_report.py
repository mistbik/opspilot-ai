from typing import Literal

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
