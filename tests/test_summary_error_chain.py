"""Report inference distinguishes wrapped transport failures from Run control errors."""

import asyncio

import httpx
import pytest
from budget_support import budget_scope
from dbos import error as dbos_error
from sdk_model_support import install_sequence
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.budget import BudgetExceeded
from open_deep_research.configuration import Configuration
from open_deep_research.llm.errors import (
    ModelInvocationError,
    is_model_connection_error,
)
from open_deep_research.llm.generation import generate_text
from open_deep_research.workflow.execution import ExecutionControlError


def wrapped(cause):
    try:
        raise ModelInvocationError("wrapped") from cause
    except ModelInvocationError as error:
        return error


@pytest.mark.parametrize("cause", [
    SQLAlchemyError("pool unavailable"),
    ExecutionControlError("Lost execution ownership"),
    dbos_error.DBOSWorkflowCancelledError("workflow cancelled"),
    BudgetExceeded("model_calls"),
])
def test_wrapped_control_failures_propagate_without_transport_retry(monkeypatch, budget_db, cause):
    error = wrapped(cause)
    install_sequence(monkeypatch, error)
    with budget_scope(Configuration()), pytest.raises(ModelInvocationError) as caught:
        asyncio.run(generate_text("openai:fixture", "Write the report"))
    assert caught.value is error and caught.value.__cause__ is cause
    assert not is_model_connection_error(caught.value)
    receipt, = budget_db.receipts("model_attempts")
    assert receipt["status"] == "failed"
    assert budget_db.usage()["model_calls"] == 1
    assert not budget_db.usage()["usage_complete"]


def test_only_model_transport_exceptions_qualify_for_connection_retry():
    assert is_model_connection_error(wrapped(httpx.ConnectError("connection closed")))
    assert is_model_connection_error(wrapped(httpx.ReadTimeout("read timeout")))
    assert not is_model_connection_error(wrapped(ValueError("invalid request")))
