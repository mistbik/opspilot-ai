import asyncio
from time import monotonic
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent_report import CAUSES, MISSING
from app.agent_tools import DatabaseToolExecutor, Scope, redact
from app.constrained_investigation import ConstrainedInvestigation
from app.llm import AgentSettings, ProviderError, provider_from_settings
from app.models import AgentRun, AgentToolCall


def start_run(engine, run_id, scope: Scope, settings: AgentSettings):
    with Session(engine) as session, session.begin():
        session.add(AgentRun(
            id=run_id, endpoint_id=scope.endpoint_id, delivery_id=scope.delivery_id,
            provider=settings.provider, model=redact(settings.model)[:160], status="running",
        ))


class AuditedExecutor(DatabaseToolExecutor):
    def __init__(self, engine):
        super().__init__(engine)
        self.trace = []

    def run(self, name, arguments, scope, timeout_ms):
        started = monotonic()
        status = "ok"
        try:
            return super().run(name, arguments, scope, timeout_ms)
        except Exception:
            status = "error"
            raise
        finally:
            self.trace.append({
                "tool": name, "arguments": {key: arguments[key] for key in ("delivery_id",) if key in arguments},
                "status": status, "error": None if status == "ok" else "tool_execution_failed",
                "latency_ms": round((monotonic() - started) * 1000),
            })


def finish_run(engine, run_id, report: dict, model_calls: int, trace: list, latency: int):
    with Session(engine) as session, session.begin():
        row = session.get_one(AgentRun, run_id)
        row.status = report["status"]
        row.error = report["error"] or (report["warnings"][0] if report["warnings"] else None)
        row.latency_ms = latency
        row.model_turns = model_calls
        session.add_all(
            AgentToolCall(run_id=run_id, ordinal=index, **entry)
            for index, entry in enumerate(trace, start=1)
        )


def run_details(engine, run_id) -> dict | None:
    with Session(engine) as session:
        row = session.get(AgentRun, run_id)
        if row is None:
            return None
        traces = session.scalars(
            select(AgentToolCall).where(AgentToolCall.run_id == run_id).order_by(AgentToolCall.ordinal)
        )
        return {
            "run_id": row.id, "provider": row.provider, "model": row.model, "status": row.status,
            "endpoint_id": row.endpoint_id, "delivery_id": row.delivery_id,
            "created_at": row.created_at, "error": row.error, "latency_ms": row.latency_ms,
            "model_turns": row.model_turns, "input_tokens": row.input_tokens, "output_tokens": row.output_tokens,
            "tool_calls": [
                {"tool": trace.tool, "arguments": trace.arguments, "status": trace.status,
                 "error": trace.error, "latency_ms": trace.latency_ms}
                for trace in traces
            ],
        }


def incomplete_report(error: str) -> dict:
    cause, action = CAUSES["insufficient"]
    return {
        "summary": cause, "root_cause_code": "insufficient", "suspected_root_cause": cause,
        "supporting_evidence": [], "documentation_citations": [], "uncertainty": "high",
        "missing_information": [MISSING["attempt_history"]], "recommended_action": action,
        "approval_id": None, "status": "incomplete", "error": error,
        "warnings": [], "references_verified": False,
    }


def constrained_report(result: dict) -> dict:
    decision = result["decision"]
    if decision is None:
        return incomplete_report(result["validation_error"] or "invalid_classification")
    code = decision["diagnosis_code"]
    cause, action = CAUSES[code]
    if result["approval_id"]:
        action += " An operator may review the pending retry approval."
    missing = decision["missing_info"] or ("attempt_history" if code == "insufficient" else None)
    confidence = decision["confidence"]
    uncertainty = "high" if code == "insufficient" else {"low": "high", "medium": "medium", "high": "low"}[confidence]
    return {
        "summary": cause, "root_cause_code": code, "suspected_root_cause": cause,
        "supporting_evidence": [result["evidence"][key] for key in dict.fromkeys(decision["evidence_ids"])],
        "documentation_citations": list(result["citations"].values()), "uncertainty": uncertainty,
        "missing_information": [MISSING[missing]] if missing else [], "recommended_action": action,
        "approval_id": result["approval_id"], "status": "completed", "error": None,
        "warnings": [], "references_verified": True,
    }


async def audited_investigation(engine, settings: AgentSettings, scope: Scope, question: str, *,
                                allow_approval_proposal: bool = False) -> dict:
    run_id = uuid4()
    await asyncio.to_thread(start_run, engine, run_id, scope, settings)
    started = monotonic()
    run = None
    executor = AuditedExecutor(engine)
    try:
        run = ConstrainedInvestigation(provider_from_settings(settings), executor, scope, settings.timeout_seconds,
                                       allow_approval_proposal=allow_approval_proposal)
        report = constrained_report(await run.run(question))
    except ProviderError as error:
        report = incomplete_report(str(error))
    except TimeoutError:
        report = incomplete_report("investigation_timeout")
    except asyncio.CancelledError:
        report = incomplete_report("investigation_cancelled")
        await asyncio.shield(asyncio.to_thread(
            finish_run, engine, run_id, report, run.model_calls if run else 0, executor.trace.copy(),
            round((monotonic() - started) * 1000)
        ))
        raise
    except Exception:
        report = incomplete_report("agent_execution_failed")
    latency = round((monotonic() - started) * 1000)
    await asyncio.to_thread(finish_run, engine, run_id, report, run.model_calls if run else 0,
                            executor.trace.copy(), latency)
    return {
        **report, "run_id": run_id, "provider": settings.provider, "latency_ms": latency,
        "input_tokens": None, "output_tokens": None,
    }
