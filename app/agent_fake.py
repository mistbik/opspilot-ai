import json

from app.agent_report import observed_signals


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
