from collections import Counter
from dataclasses import dataclass
from time import monotonic
from typing import cast

from app.agent_report import Hypothesis, observed_signals
from app.agent_tools import OUTCOMES, TROUBLESHOOTING_OUTCOMES, Scope, ToolExecutor, attempt_projection
from app.relay import MAX_ATTEMPTS


@dataclass(frozen=True)
class Gathered:
    evidence: dict[str, dict]
    candidates: tuple[Hypothesis, ...]
    dominant_status: int | None
    recent_attempt_count: int
    exhausted_delivery_ids: tuple[int, ...]


def gather(executor: ToolExecutor, scope: Scope, deadline: float) -> Gathered:
    """Read only scoped, structured observations before any model calls."""
    def read(name: str):
        remaining_ms = int((deadline - monotonic()) * 1000)
        if remaining_ms <= 0:
            raise TimeoutError("investigation_timeout")
        value = executor.run(name, {}, scope, remaining_ms)
        if monotonic() >= deadline:
            raise TimeoutError("investigation_timeout")
        return value

    history = read("get_delivery_history")
    raw_health = read("get_endpoint_health")
    endpoint_wide = scope.delivery_id is None
    status = raw_health.get("last_observed_status")
    outcome = raw_health.get("last_observed_outcome")
    health = {
        "endpoint_id": scope.endpoint_id,
        "enabled": raw_health.get("enabled") is True,
        "last_observed_status": status if endpoint_wide and type(status) is int and 100 <= status <= 599 else None,
        "last_observed_outcome": outcome if endpoint_wide and outcome in OUTCOMES else None,
    }
    attempts = [
        attempt_projection(row) for row in history[:20]
        if endpoint_wide or row["delivery_id"] == scope.delivery_id
    ]
    completed = [row for row in attempts if row["outcome"] != "in_progress"]
    observations = completed or [health]
    signals = set()
    for row in observations:
        if row.get("http_status", row.get("last_observed_status")) == 408:
            signals.add("timeout")
        else:
            signals.update(observed_signals([row]))
    candidates = signals | {"insufficient"}
    if "unavailable" in signals:
        candidates.add("transient")
    if len(signals) > 1:
        candidates.update(("ambiguous", "mixed"))
    exhausted = tuple(sorted({
        row["delivery_id"] for row in completed
        if row["delivery_status"] == "dead_lettered"
        and row["outcome"] in TROUBLESHOOTING_OUTCOMES
        and row["attempt_number"] >= MAX_ATTEMPTS
    }))
    if exhausted:
        candidates.add("retry_exhausted")

    counts = Counter(row["http_status"] for row in completed if row["http_status"] is not None)
    leading = counts.most_common(2)
    dominant = leading[0][0] if leading and (
        len(leading) == 1 or leading[0][1] > leading[1][1]
    ) else None
    return Gathered(
        evidence={f"E{index}": row for index, row in enumerate([*completed, health], start=1)},
        candidates=tuple(cast(Hypothesis, code) for code in sorted(candidates)),
        dominant_status=dominant,
        recent_attempt_count=len(completed),
        exhausted_delivery_ids=exhausted,
    )
