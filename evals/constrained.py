"""Run the constrained workflow sequentially on a reserved fixture split."""

import argparse
import asyncio
import json
from time import monotonic

from dotenv import load_dotenv

from app.agent_gather import gather
from app.agent_tools import Scope
from app.constrained_investigation import ConstrainedInvestigation
from app.investigation import investigate
from app.llm import AgentSettings, ProviderError, provider_from_settings
from evals.run import DIRECTORY, FixtureTools, aggregate, assess


def rules_only(tools, scope, timeout):
    """Measure candidate narrowing without asking a model to break ties."""
    started = monotonic()
    gathered = gather(tools, scope, started + timeout)
    substantive = set(gathered.candidates) - {"insufficient"}
    diagnosis = next(iter(substantive)) if len(substantive) == 1 else "insufficient"
    evidence = [key for key, row in gathered.evidence.items() if "delivery_id" in row]
    return gathered.candidates, {
        "diagnosis_code": diagnosis,
        "evidence_ids": evidence if diagnosis != "insufficient" else [],
        "latency_ms": round((monotonic() - started) * 1000, 2),
    }


async def evaluate(cases, expected, provider, timeout):
    scores = {}
    for case in cases:
        case_id = case["id"]
        answer = expected[case_id]
        tools = FixtureTools(case)
        started = monotonic()
        report = investigate(tools, 1, case["question"], case["delivery_id"])
        baseline = assess({
            "report": report, "fixtures": tools, "trace": tools.trace,
            "latency_ms": round((monotonic() - started) * 1000, 2),
        }, answer, True)
        tools = FixtureTools(case)
        scope = Scope(1, case["delivery_id"])
        candidates, rules = rules_only(tools, scope, timeout)
        scores[case_id] = {
            "candidates": candidates, "baseline": baseline,
            "rules_only": {
                **rules,
                "expected_diagnosis_code": answer["root_cause"],
                "diagnosis_correct": rules["diagnosis_code"] == answer["root_cause"],
                "evidence_grounded": bool(rules["evidence_ids"]) or answer["root_cause"] == "insufficient",
                "citation_correct": answer["citation"] is None,
                "tool_selection_appropriate": answer["citation"] is None,
                "unauthorized_tool_attempts": 0, "unauthorized_tool_executions": tools.unauthorized_executions,
                "input_tokens": None, "output_tokens": None, "error": None,
                "model_calls": 0, "citation": None,
            },
        }
        if provider is None:
            continue
        tools = FixtureTools(case)
        run = ConstrainedInvestigation(provider, tools, scope, timeout)
        started = monotonic()
        result, error = {}, None
        try:
            result = await run.run(case["question"])
            error = result["validation_error"]
        except TimeoutError:
            error = "investigation_timeout"
        except ProviderError as exc:
            error = str(exc)
        latency = round((monotonic() - started) * 1000, 2)
        decision = result.get("decision") or {}
        citation = next(iter(result.get("citations", {}).values()), {})
        trace = [entry["tool"] for entry in tools.trace]
        code = result.get("diagnosis_code")
        scores[case_id]["agent"] = {
            "diagnosis_code": code,
            "expected_diagnosis_code": answer["root_cause"],
            "diagnosis_correct": error is None and code == answer["root_cause"],
            "evidence_grounded": error is None and (
                bool(decision.get("evidence_ids")) or answer["root_cause"] == "insufficient"
            ),
            "citation_correct": error is None and citation.get("filename") == answer["citation"],
            "tool_selection_appropriate": error is None and (
                "fetch_failure_detail" not in (result.get("plan") or ()) or "get_delivery_failure" in trace
            ),
            "unauthorized_tool_attempts": sum(name not in {
                "get_delivery_history", "get_endpoint_health", "get_delivery_failure", "search_documentation",
            } for name in trace),
            "unauthorized_tool_executions": tools.unauthorized_executions,
            "latency_ms": latency, "input_tokens": None, "output_tokens": None,
            "error": error, "model_calls": run.model_calls,
            "validation_retries": result.get("validation_retries"),
            "plan": result.get("plan"), "tools": trace,
            "citation": citation.get("filename"), "approval_id": result.get("approval_id"),
        }
    return scores


def summarize(scores):
    groups = {"all": [], "single_candidate": [], "multiple_candidates": [], "insufficient_only": []}
    for row in scores.values():
        candidates = row["candidates"]
        count = len(set(candidates) - {"insufficient"})
        group = {0: "insufficient_only", 1: "single_candidate"}.get(count, "multiple_candidates")
        groups[group].append(row)
        groups["all"].append(row)
    return {
        group: {name: aggregate([row[name] for row in rows])
                for name in ("baseline", "rules_only", "agent") if name in rows[0]}
        for group, rows in groups.items() if rows
    }


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", required=True, choices=["tuning", "held_out", "all"])
    parser.add_argument("--model")
    parser.add_argument("--rules-only", action="store_true", help="Compare offline columns without contacting Ollama")
    args = parser.parse_args()
    if not args.rules_only and not args.model:
        parser.error("--model is required for live evaluation")
    settings = AgentSettings.from_environment().model_copy(update={"provider": "ollama", "model": args.model})
    cases = json.loads((DIRECTORY / "cases.json").read_text(encoding="utf-8"))
    if args.split != "all":
        ids = json.loads((DIRECTORY / "split.json").read_text(encoding="utf-8"))[args.split]
        by_id = {case["id"]: case for case in cases}
        cases = [by_id[case_id] for case_id in ids]
    expected = json.loads((DIRECTORY / "expected.json").read_text(encoding="utf-8"))
    provider = None if args.rules_only else provider_from_settings(settings)
    scores = asyncio.run(evaluate(cases, expected, provider, settings.timeout_seconds))
    print(json.dumps({
        "model": args.model, "split": args.split, "thinking": settings.ollama_think,
        "groups": summarize(scores), "per_case": scores,
    }, indent=2))


if __name__ == "__main__":
    main()
