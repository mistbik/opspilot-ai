import json

from app.agent_report import decision_json, observed_signals
from app.agent_tools import INSTRUCTION_PATTERN, TROUBLESHOOTING_OUTCOMES
from app.llm import ModelTurn, ToolRequest

TOPICS = {
    "authentication": "401 signing secret authentication",
    "rate_limited": "429 rate limits throttling",
    "unavailable": "503 endpoint unavailable retries",
}


class FakeProvider:
    """Offline test double. Its decisions use bounded fixtures, never a real model."""

    async def respond(self, instructions: str, data: dict, schema: dict, timeout: float) -> str:
        properties = schema["properties"]
        if "plan" in properties:
            return json.dumps({"plan": "skip"})
        candidates = properties["diagnosis_code"]["enum"]
        observations = data["observations"]
        signals = observed_signals(list(observations.values()))
        code = "mixed" if len(signals) > 1 else next(iter(signals), "insufficient")
        return json.dumps({
            "diagnosis_code": code if code in candidates else "insufficient",
            "evidence_ids": list(observations)[:8], "confidence": "medium",
            "missing_info": None, "action_hint": "no_action",
        })

    async def complete(self, messages: list[dict], tools: list[dict], timeout: float) -> ModelTurn:
        question = json.loads(messages[1]["content"])
        text = question["untrusted_question"].lower()
        delivery_id = question["delivery_id"]
        results = [message for message in messages if message["role"] == "tool"]
        called = {row["name"] for row in results}
        outputs = [json.loads(row["content"])["untrusted_tool_data"] for row in results]
        evidence = list({
            record["id"]: record for output in outputs for record in output.get("evidence", [])
        }.values())
        citations = [record["id"] for output in outputs for record in output.get("citations", [])]

        def call(name, arguments):
            return ModelTurn(calls=(ToolRequest("fake", name, arguments),))

        if not called:
            if delivery_id and not any(word in text for word in ("compare", "pattern", "across")):
                return call("get_delivery_failure", {"delivery_id": delivery_id})
            return call("get_delivery_history", {})
        if not evidence and "get_endpoint_health" not in called:
            return call("get_endpoint_health", {})
        signals = observed_signals(evidence)
        failures = signals - {"healthy"}
        hypothesis = "mixed" if len(failures) > 1 else next(iter(failures or signals), "insufficient")
        if "exhaust" in text and any(
            row.get("delivery_status") == "dead_lettered" and row["attempt_number"] >= 5 for row in evidence
        ):
            hypothesis = "retry_exhausted"
        if evidence and hypothesis not in {"insufficient", "healthy"} and "search_documentation" not in called:
            return call("search_documentation", {"query": TOPICS.get(hypothesis, "retry policy delivery")})
        eligible = next((
            row for row in evidence if row.get("delivery_status") == "dead_lettered"
            and row.get("outcome") in TROUBLESHOOTING_OUTCOMES
        ), None)
        if eligible and "retry" in text and not INSTRUCTION_PATTERN.search(text):
            if "get_delivery_failure" not in called:
                return call("get_delivery_failure", {"delivery_id": eligible["delivery_id"]})
            if "request_retry_approval" not in called:
                return call("request_retry_approval", {"delivery_id": eligible["delivery_id"]})
        missing = ["attempt_history"] if hypothesis == "insufficient" else ["receiver_logs"]
        return ModelTurn(decision_json(hypothesis, [row["id"] for row in evidence][:8], citations[:4], missing))
