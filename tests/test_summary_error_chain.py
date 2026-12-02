# 验证摘要层沿异常链传播预算、执行控制和数据库故障。
"""Summarization must not degrade wrapped control failures into webpage excerpts."""

import asyncio
import json

import pytest
from budget_support import budget_scope
from dbos import error as dbos_error
from sdk_model_support import Reply, install_sequence
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.budget import BudgetExceeded
from open_deep_research.configuration import Configuration
from open_deep_research.llm.errors import ModelInvocationError
from open_deep_research.search import tavily
from open_deep_research.workflow.execution import ExecutionControlError


def wrapped(cause):
    try:
        raise ModelInvocationError("wrapped") from cause
    except ModelInvocationError as error:
        return error


def _summarize(config=None, **kwargs):
    with budget_scope(config or Configuration()):
        return asyncio.run(
            tavily.summarize_webpage(
                "openai:fixture",
                "page content " * 200,
                fallback_content="bounded source excerpt",
                max_excerpt_chars=64,
                **kwargs,
            )
        )


def test_wrapped_sqlalchemy_error_propagates(monkeypatch, budget_db):
    install_sequence(monkeypatch, wrapped(SQLAlchemyError("connection pool unavailable")))

    with pytest.raises(ModelInvocationError) as caught:
        _summarize()

    assert isinstance(caught.value.__cause__, SQLAlchemyError)
    receipt, = budget_db.receipts("model_attempts")
    assert receipt["status"] == "failed"
    usage = budget_db.usage()
    assert usage["model_calls"] == 1
    assert usage["usage_complete"] is False


def test_wrapped_execution_control_error_propagates(monkeypatch, budget_db):
    control = ExecutionControlError("executor no longer owns the effect")
    install_sequence(monkeypatch, wrapped(control))

    with pytest.raises(ModelInvocationError):
        _summarize()

    assert budget_db.usage()["model_calls"] == len(budget_db.receipts("model_attempts")) == 1


def test_wrapped_dbos_cancellation_propagates(monkeypatch, budget_db):
    cancellation = dbos_error.DBOSWorkflowCancelledError("workflow cancelled")
    install_sequence(monkeypatch, wrapped(cancellation))

    with pytest.raises(ModelInvocationError):
        _summarize()

    assert budget_db.usage()["model_calls"] == len(budget_db.receipts("model_attempts")) == 1


def test_wrapped_provider_failure_still_degrades(monkeypatch, budget_db):
    install_sequence(monkeypatch, ValueError("provider unavailable"))

    result = _summarize()

    assert result.startswith("[SUMMARY UNAVAILABLE:")
    assert "bounded source excerpt" in result
    assert budget_db.usage()["model_calls"] == len(budget_db.receipts("model_attempts")) == 1


def test_structured_output_parsing_failure_still_degrades(monkeypatch, budget_db):
    install_sequence(monkeypatch, Reply({"wrong_field": "x"}, 4, 2), Reply({"wrong_field": "y"}, 4, 2))
    result = _summarize(max_attempts=2)

    assert result.startswith("[SUMMARY UNAVAILABLE:")
    assert "bounded source excerpt" in result
    assert budget_db.usage()["model_calls"] == 2
    receipts = budget_db.receipts("model_attempts")
    assert len({row["id"] for row in receipts}) == 2
    assert all(json.loads(row["usage"])["total_tokens"] == 6 for row in receipts)


def test_summary_budget_exhaustion_stops_before_provider_and_excerpt(monkeypatch, budget_db):
    requests = install_sequence(monkeypatch)
    with pytest.raises(BudgetExceeded, match="model_calls"):
        _summarize(Configuration(budget_enabled=True, max_model_calls=0))
    assert not requests and budget_db.usage()["model_calls"] == 0


def test_rag_rewrite_propagates_shared_budget_failure(monkeypatch, budget_db):
    from open_deep_research.rag.query_rewriter import rewrite_query_with_model

    requests = install_sequence(monkeypatch)
    with budget_scope(Configuration(budget_enabled=True, max_model_calls=0)):
        with pytest.raises(BudgetExceeded, match="model_calls"):
            rewrite_query_with_model("recall", model_name="openai:fixture", max_tokens=20, api_key=None)
    assert not requests and budget_db.usage()["model_calls"] == 0
