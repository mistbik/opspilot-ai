import asyncio
from time import monotonic
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent_report import build_report
from app.agent_tools import DatabaseToolExecutor, Scope, redact
from app.agentic import InvestigationRun
from app.llm import AgentSettings, ProviderError, provider_from_settings
from app.models import AgentRun, AgentToolCall


def start_run(engine, run_id, scope: Scope, settings: AgentSettings):
    with Session(engine) as session, session.begin():
        session.add(AgentRun(
            id=run_id, endpoint_id=scope.endpoint_id, delivery_id=scope.delivery_id,
            provider=settings.provider, model=redact(settings.model)[:160], status="running",
        ))


def finish_run(engine, run_id, report: dict, run: InvestigationRun | None, latency: int):
    with Session(engine) as session, session.begin():
        row = session.get_one(AgentRun, run_id)
        row.status = report["status"]
        row.error = report["error"] or (report["warnings"][0] if report["warnings"] else None)
        row.latency_ms = latency
        if run is not None:
            row.model_turns = run.turns
            row.input_tokens = run.input_tokens
            row.output_tokens = run.output_tokens
            session.add_all(
                AgentToolCall(run_id=run_id, ordinal=index, **entry)
                for index, entry in enumerate(run.trace, start=1)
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


async def audited_investigation(engine, settings: AgentSettings, scope: Scope, question: str) -> dict:
    run_id = uuid4()
    await asyncio.to_thread(start_run, engine, run_id, scope, settings)
    started = monotonic()
    run = None
    try:
        run = InvestigationRun(provider_from_settings(settings), DatabaseToolExecutor(engine), settings, scope)
        report = await run.run(question)
    except ProviderError as error:
        report = build_report(None, {}, {}, None, str(error))
    except asyncio.CancelledError:
        report = build_report(None, {}, {}, run.approval_id if run else None, "investigation_cancelled")
        await asyncio.shield(asyncio.to_thread(
            finish_run, engine, run_id, report, run, round((monotonic() - started) * 1000)
        ))
        raise
    except Exception:
        report = build_report(None, {}, {}, run.approval_id if run else None, "agent_execution_failed")
    latency = round((monotonic() - started) * 1000)
    await asyncio.to_thread(finish_run, engine, run_id, report, run, latency)
    return {
        **report, "run_id": run_id, "provider": settings.provider, "latency_ms": latency,
        "input_tokens": run.input_tokens if run else None, "output_tokens": run.output_tokens if run else None,
    }
