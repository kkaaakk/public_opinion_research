# 验证跨 Agent 模型准入在未结算账单上等待而非直接失败。
"""Sequential model-bill admission without holding a transaction while waiting."""

import pytest
from dbos import error as dbos_error

from open_deep_research import budget
from open_deep_research.configuration import Configuration
from open_deep_research.web.run_data import loads
from open_deep_research.workflow import dbos_config, execution


class _DB:
    def __init__(self):
        self.executions = []

    def scalar(self, *_args, **_kwargs):
        return None

    def execute(self, statement, parameters):
        self.executions.append((str(statement), dict(parameters)))


class _Transaction:
    def __init__(self, engine):
        self.engine = engine
        self.db = _DB()

    def __enter__(self):
        self.engine.entered += 1
        return self.db

    def __exit__(self, *_exc):
        self.engine.exited += 1
        self.engine.transactions.append(self.db)
        return False


class _Engine:
    def __init__(self):
        self.entered = 0
        self.exited = 0
        self.transactions = []

    def begin(self):
        return _Transaction(self)


def _scope(*, token_limit=True):
    return type(
        "Scope",
        (),
        {
            "run_id": "run",
            "stage_id": "stage",
            "generation": 0,
            "expires_at": None,
            "config": Configuration(
                budget_enabled=True,
                max_model_calls=30,
                max_input_tokens=1_000 if token_limit else None,
                max_output_tokens=1_000 if token_limit else None,
            ),
            "initial_usage": {},
            "reserve_report": 0,
        },
    )()


def _install(monkeypatch):
    engine = _Engine()
    monkeypatch.setattr(dbos_config, "domain_engine", lambda: engine)
    monkeypatch.setattr(execution, "require_live_execution", lambda *_args: None)
    monkeypatch.setattr(budget.time, "sleep", lambda _seconds: None)
    return engine


def test_blocked_model_call_waits_without_holding_a_transaction(monkeypatch):
    engine = _install(monkeypatch)
    bills = iter([({}, 1, False), ({}, 0, True)])
    monkeypatch.setattr(budget, "model_bill", lambda *_args, **_kwargs: next(bills))
    monkeypatch.setattr(
        budget, "require_physical_model_budget", lambda *_args, **_kwargs: None
    )
    sleeps = []

    def sleep(seconds):
        # The blocked transaction has already been closed before this sleep.
        assert engine.entered == engine.exited
        sleeps.append(seconds)

    monkeypatch.setattr(budget.time, "sleep", sleep)

    budget.start_model_attempt(
        _scope(), "workflow", "executor", "call-1", wait_seconds=5
    )

    assert len(engine.transactions) == 2
    assert engine.entered == engine.exited == 2
    assert sleeps == [budget.MODEL_BILL_POLL_SECONDS]
    inserts = [
        parameters
        for statement, parameters in engine.transactions[-1].executions
        if "INSERT INTO por_domain.model_attempts" in statement
    ]
    [insert] = inserts
    assert loads(insert.pop("reservation")) == {
        "generation": 0,
        "workflow": "workflow",
        "executor": "executor",
        "epoch": None,
    }
    assert insert == {"r": "run", "id": "call-1", "stage": "stage"}


def test_model_admission_times_out_on_an_unsettled_bill(monkeypatch):
    engine = _install(monkeypatch)
    monkeypatch.setattr(budget, "model_bill", lambda *_args, **_kwargs: ({}, 1, False))
    monkeypatch.setattr(
        budget, "require_physical_model_budget", lambda *_args, **_kwargs: None
    )

    with pytest.raises(budget.ModelBudgetExceeded, match="timed out"):
        budget.start_model_attempt(
            _scope(), "workflow", "executor", "call-1", wait_seconds=0
        )

    assert engine.entered == engine.exited == 1
    assert not any(
        "INSERT INTO por_domain.model_attempts" in statement
        for db in engine.transactions
        for statement, _ in db.executions
    )


def test_waiting_model_admission_observes_cancellation(monkeypatch):
    engine = _install(monkeypatch)
    calls = {"count": 0}

    def live(*_args):
        calls["count"] += 1
        if calls["count"] == 2:
            raise dbos_error.DBOSWorkflowCancelledError("cancelled")

    monkeypatch.setattr(execution, "require_live_execution", live)
    monkeypatch.setattr(budget, "model_bill", lambda *_args, **_kwargs: ({}, 1, False))

    with pytest.raises(dbos_error.DBOSWorkflowCancelledError):
        budget.start_model_attempt(
            _scope(), "workflow", "executor", "call-1", wait_seconds=5
        )

    assert calls["count"] == 2
    assert engine.entered == engine.exited == 2


def test_pending_bill_does_not_block_without_a_token_ceiling(monkeypatch):
    _install(monkeypatch)
    monkeypatch.setattr(
        budget,
        "model_bill",
        lambda *_args, **kw: ({}, kw["generation"] is not None, False),
    )

    budget.start_model_attempt(
        _scope(token_limit=False),
        "workflow",
        "executor",
        "call-1",
        wait_seconds=0,
    )


def test_finalized_bill_without_usage_does_not_block_later_calls(monkeypatch):
    engine = _install(monkeypatch)
    sleeps = []
    monkeypatch.setattr(budget.time, "sleep", sleeps.append)
    # One finalized attempt whose provider reported no usage can never be
    # priced; it stays counted as a call and must not fence the whole Run.
    monkeypatch.setattr(budget, "model_bill", lambda *_args, **_kwargs: ({}, 0, False))

    budget.start_model_attempt(
        _scope(), "workflow", "executor", "call-1", wait_seconds=300
    )

    assert sleeps == []
    assert engine.entered == engine.exited == 1
    assert any(
        parameters.get("id") == "call-1" and "reservation" in parameters
        for statement, parameters in engine.transactions[0].executions
        if "INSERT INTO por_domain.model_attempts" in statement
    )


def test_budget_rejection_still_propagates(monkeypatch):
    _install(monkeypatch)
    monkeypatch.setattr(budget, "model_bill", lambda *_args, **_kwargs: ({}, 0, True))

    def reject(*_args, **_kwargs):
        raise budget.ModelBudgetExceeded("Physical call receipts exhausted")

    monkeypatch.setattr(budget, "require_physical_model_budget", reject)

    with pytest.raises(budget.ModelBudgetExceeded, match="receipts exhausted"):
        budget.start_model_attempt(
            _scope(), "workflow", "executor", "call-1", wait_seconds=0
        )


def test_model_admission_caps_the_physical_output_and_keeps_delivery_headroom(monkeypatch):
    engine = _install(monkeypatch)
    scope = _scope()
    scope.reserve_report = budget.RESEARCH_RESERVE
    scope.config = Configuration(
        budget_enabled=True, max_model_calls=10, max_input_tokens=1024, max_output_tokens=240,
        context_capacity_tokens=100, research_model_max_tokens=40, final_report_model_max_tokens=60,
    )
    actual = {"model_calls": 1, "input_tokens": 500, "output_tokens": 20}
    monkeypatch.setattr(budget, "model_bill", lambda *_args, **_kwargs: (actual, 0, True))
    with pytest.raises(budget.DeliveryReserveReached):
        budget.start_model_attempt(
            scope, "workflow", "executor", "over-budget",
            {"input_tokens": 500, "output_tokens": 70}, estimated_input_tokens=125,
        )
    assert not engine.transactions[-1].executions
    identity, cap = budget.start_model_attempt(
        scope, "workflow", "executor", "admitted",
        {"input_tokens": 500, "output_tokens": 70}, estimated_input_tokens=124,
    )
    assert identity == "admitted" and cap == 40
    statements = engine.transactions[-1].executions
    assert len(statements) == 1 and loads(statements[0][1]["reservation"])["output_tokens"] == 40
