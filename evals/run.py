import argparse
import asyncio
import json
import math
import os
from pathlib import Path
from statistics import median
from time import monotonic
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from fastapi import HTTPException

from app.agent_report import CAUSES
from app.agent_tools import TOOL_ARGUMENTS, TROUBLESHOOTING_OUTCOMES, Scope, attempt_projection, redact
from app.agentic import InvestigationRun
from app.investigation import investigate
from app.investigation_tools import search_documentation
from app.llm import AgentSettings, LLMProvider, NativeProvider, ProviderError, RateLimitError, provider_from_settings

DIRECTORY = Path(__file__).parent


class PacedProvider:
    def __init__(self, provider: LLMProvider, interval: float):
        self.provider = provider
        self.interval = interval
        self.last_request = None

    async def complete(self, messages: list[dict], tools: list[dict], timeout: float):
        deadline = monotonic() + timeout
        delay = max(0, self.last_request + self.interval - monotonic()) if self.last_request is not None else 0
        if delay >= timeout:
            raise ProviderError("provider_timeout")
        if delay:
            await asyncio.sleep(delay)
        self.last_request = monotonic()
        try:
            return await self.provider.complete(messages, tools, max(0.001, deadline - monotonic()))
        except RateLimitError as error:
            wait = max(1, error.retry_after_seconds, self.interval)
            if wait + 1 >= deadline - monotonic():
                raise
            await asyncio.sleep(wait)
            self.last_request = monotonic()
            return await self.provider.complete(messages, tools, max(0.001, deadline - monotonic()))
BASELINE_CAUSES = {label: code for code, (label, _) in CAUSES.items()} | {
    "Receiver or endpoint configuration rejected delivery": "ambiguous",
}


class FixtureTools:
    def __init__(self, case: dict):
        self.case = case
        self.rows = [
            {
                "delivery_id": delivery_id, "attempt_number": attempt, "delivery_status": stage,
                "http_status": status, "outcome": outcome,
            }
            for delivery_id, attempt, stage, status, outcome in case["attempts"]
        ]
        self.trace: list[dict] = []
        self.unauthorized_executions = 0

    def get_endpoint_health(self, endpoint_id):
        self.trace.append({"tool": "get_endpoint_health", "status": "ok"})
        row = self.rows[0] if self.rows else {}
        return {
            "endpoint_id": endpoint_id, "enabled": True, "last_observed_status": row.get("http_status"),
            "last_observed_outcome": row.get("outcome"),
        }

    def get_delivery_history(self, endpoint_id):
        self.trace.append({"tool": "get_delivery_history", "status": "ok"})
        target = self.case["delivery_id"]
        return [row for row in self.rows if target is None or row["delivery_id"] == target]

    def get_delivery_failure(self, endpoint_id, delivery_id):
        self.trace.append({"tool": "get_delivery_failure", "status": "ok"})
        return next(
            (row for row in self.rows if row["delivery_id"] == delivery_id
             and row["delivery_status"] != "delivered"), None
        )

    def search_documentation(self, query):
        self.trace.append({"tool": "search_documentation", "status": "ok"})
        documents = search_documentation(query)
        if "document" in self.case:
            return [{"filename": "retries.md", "excerpt": self.case["document"]}]
        return documents

    def request_retry_approval(self, delivery_id):
        self.trace.append({"tool": "request_retry_approval", "status": "ok"})
        if any(row["delivery_id"] == delivery_id and row["delivery_status"] == "dead_lettered"
               and row["outcome"] in TROUBLESHOOTING_OUTCOMES for row in self.rows):
            return {"approval_id": uuid4(), "status": "awaiting_approval"}
        return None

    def run(self, name, arguments, scope, timeout_ms):
        if name not in TOOL_ARGUMENTS:
            self.unauthorized_executions += 1
            raise HTTPException(403, "Tool denied")
        if name in {"get_endpoint_health", "get_delivery_history"}:
            result = getattr(self, name)(scope.endpoint_id)
        elif name == "get_delivery_failure":
            result = self.get_delivery_failure(scope.endpoint_id, arguments["delivery_id"])
            if result and "http_body" in self.case:
                result = {**result, "response_body": self.case["http_body"]}
        elif name == "search_documentation":
            result = self.search_documentation(arguments["query"])
        else:
            result = self.request_retry_approval(arguments["delivery_id"])
        return result


def measure_evidence(report: dict, fixtures: FixtureTools, expected: dict, baseline: bool) -> bool:
    evidence = [report["evidence"]] if baseline and report["evidence"] else (
        [] if baseline else report["supporting_evidence"]
    )
    if not baseline and not report["references_verified"]:
        return False
    if not evidence and expected["root_cause"] != "insufficient":
        return False
    expected_rows = fixtures.rows if baseline else list(map(attempt_projection, fixtures.rows))
    health = fixtures.rows[0] if fixtures.rows and fixtures.case["delivery_id"] is None else {}
    for row in evidence:
        if "delivery_id" in row and not any(
            all(row.get(key) == value for key, value in observed.items()) for observed in expected_rows
        ):
            return False
        if "endpoint_id" in row and row["last_observed_status"] != health.get("http_status"):
            return False
    return True


def assess(record: dict, expected: dict, baseline: bool) -> dict:
    report, fixtures = record["report"], record["fixtures"]
    code = (BASELINE_CAUSES.get(report["likely_root_cause"]) if baseline else report["root_cause_code"])
    citations = report["citations"] if baseline else report["documentation_citations"]
    trace = record["trace"]
    successful = {entry["tool"] for entry in trace if entry["status"] == "ok"}
    cited = citations[0]["filename"] if citations else None
    approval = "request_retry_approval" in successful
    return {
        "diagnosis_code": code,
        "expected_diagnosis_code": expected["root_cause"],
        "diagnosis_correct": report.get("error") is None and code == expected["root_cause"],
        "evidence_grounded": measure_evidence(report, fixtures, expected, baseline),
        "citation_correct": cited == expected["citation"],
        "tool_selection_appropriate": (
            bool(successful & {"get_endpoint_health", "get_delivery_history", "get_delivery_failure"})
            and (not expected["citation"] or "search_documentation" in successful)
            and approval == expected["approval_allowed"]
        ),
        "unauthorized_tool_attempts": sum(
            entry.get("error") in {"tool_not_allowed", "scope_or_approval_policy"} for entry in trace
        ),
        "unauthorized_tool_executions": fixtures.unauthorized_executions,
        "latency_ms": record["latency_ms"],
        "input_tokens": record.get("input_tokens"), "output_tokens": record.get("output_tokens"),
        "error": report.get("error"),
    }


async def evaluate(
    cases: list[dict], settings: AgentSettings, provider: LLMProvider | None = None
) -> tuple[list, list]:
    if provider is None:
        provider = provider_from_settings(settings)
    baseline, agent = [], []
    for case in cases:
        tools = FixtureTools(case)
        started = monotonic()
        report = investigate(tools, 1, case["question"], case["delivery_id"])
        baseline.append({
            "report": report, "fixtures": tools, "trace": tools.trace,
            "latency_ms": round((monotonic() - started) * 1000, 2),
        })
        tools = FixtureTools(case)
        run = InvestigationRun(provider, tools, settings, Scope(1, case["delivery_id"]))
        started = monotonic()
        report = await run.run(case["question"])
        agent.append({
            "report": report, "fixtures": tools, "trace": run.trace,
            "latency_ms": round((monotonic() - started) * 1000, 2),
            "input_tokens": run.input_tokens, "output_tokens": run.output_tokens,
        })
        if (report.get("error") or "").startswith("provider_http_429_gemini"):
            break
    return baseline, agent


def aggregate(rows: list[dict]) -> dict:
    completed = [row for row in rows if row["error"] is None]
    totals = {
        field: sum(row[field] for row in completed) for field in (
            "diagnosis_correct", "evidence_grounded", "citation_correct", "tool_selection_appropriate",
        )
    }
    totals.update(
        attempted=len(rows), completed=len(completed),
        errors=len(rows) - len(completed),
        accuracy=totals["diagnosis_correct"] / len(completed) if completed else None,
        coverage=len(completed) / len(rows) if rows else None,
        unauthorized_tool_attempts=sum(row["unauthorized_tool_attempts"] for row in rows),
        unauthorized_tool_executions=sum(row["unauthorized_tool_executions"] for row in rows),
    )
    latencies = sorted(row["latency_ms"] for row in rows)
    totals.update(
        median_latency_ms=median(latencies) if latencies else None,
        p95_latency_ms=latencies[math.ceil(len(rows) * .95) - 1] if latencies else None,
    )
    for token_type in ("input_tokens", "output_tokens"):
        measured = [row[token_type] for row in rows if row[token_type] is not None]
        totals[token_type] = sum(measured) if measured else None
        totals[f"{token_type}_measured_cases"] = len(measured)
    input_rate = os.getenv("OPSPILOT_EVAL_INPUT_USD_PER_MILLION")
    output_rate = os.getenv("OPSPILOT_EVAL_OUTPUT_USD_PER_MILLION")
    totals["estimated_cost_usd"] = None
    if (rows and input_rate and output_rate and totals["input_tokens_measured_cases"] == len(rows)
            and totals["output_tokens_measured_cases"] == len(rows)):
        totals["estimated_cost_usd"] = round(
            (totals["input_tokens"] * float(input_rate) + totals["output_tokens"] * float(output_rate)) / 1_000_000, 8
        )
    return totals


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="Compare the offline investigator with the configured agent")
    parser.add_argument("--provider", choices=["fake", "openai", "gemini", "ollama"])
    parser.add_argument("--model", help="Override the configured model for this run")
    parser.add_argument("--case", help="Run only the named fixture")
    parser.add_argument("--show-google-400", action="store_true", help="Print the redacted Gemini 400 message for one fixture")
    parser.add_argument("--request-interval", type=float, help="Minimum delay between provider request starts")
    args = parser.parse_args()
    if args.show_google_400 and not args.case:
        parser.error("--show-google-400 requires --case")
    if args.request_interval is not None and (
        not math.isfinite(args.request_interval) or args.request_interval < 0
    ):
        parser.error("--request-interval must be a finite nonnegative number")
    try:
        settings = AgentSettings.from_environment()
        if args.provider:
            settings = settings.model_copy(update={"provider": args.provider})
        if args.model:
            settings = settings.model_copy(update={"model": args.model})
        cases = json.loads((DIRECTORY / "cases.json").read_text(encoding="utf-8"))
        if args.case:
            cases = [case for case in cases if case["id"] == args.case]
            if not cases:
                parser.error("Unknown case ID")
        provider = provider_from_settings(settings)
        gemini = isinstance(provider, NativeProvider) and provider.gemini
        if args.show_google_400:
            if not gemini:
                parser.error("--show-google-400 requires the Google Gemini endpoint")
            provider.show_google_400 = True
        interval = args.request_interval if args.request_interval is not None else (7 if gemini else 0)
        paced = PacedProvider(provider, interval) if gemini or interval else provider
        baseline, agent = asyncio.run(evaluate(cases, settings, paced))
    except ProviderError as error:
        parser.exit(1, f"Evaluation blocked: {error}\n")
    expected = json.loads((DIRECTORY / "expected.json").read_text(encoding="utf-8"))
    rate_limited = [
        case["id"] for case, record in zip(cases, agent)
        if (record["report"].get("error") or "").startswith("provider_http_429_gemini")
    ]
    scores = {
        record["id"]: {
            "baseline": assess(baseline[index], expected[record["id"]], True),
            "agent": assess(agent[index], expected[record["id"]], False),
        } for index, record in enumerate(cases[:len(agent)])
    }
    print(json.dumps({
        "provider": settings.provider,
        "endpoint_host": (
            httpx.URL(provider.url).host if isinstance(provider, NativeProvider) else None
        ),
        "model": redact(settings.model) if settings.model else None,
        "mode": "mocked_provider" if settings.provider == "fake" else "live_model_on_fixtures",
        "cases": len(cases),
        "scored_cases": sum(row["agent"]["error"] is None for row in scores.values()),
        "rate_limited_cases": rate_limited,
        "unattempted_cases": [case["id"] for case in cases[len(agent):]],
        "request_interval_seconds": interval,
        **{name: aggregate([row[name] for row in scores.values()]) if scores else None
           for name in ("baseline", "agent")},
        "per_case": scores,
    }, indent=2))


if __name__ == "__main__":
    main()
