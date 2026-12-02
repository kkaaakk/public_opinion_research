"""Default admission, migration rejection and CLI contracts without inference."""

import json
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from open_deep_research.configuration import Configuration
from open_deep_research.web import cli, runs, server


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"workflow_backend": "python", "business_agent_runtime": "openai_agents"},
        {"workflow_backend": "dbos"},
    ],
)
def test_selectors_stay_configuration_aliases_and_never_persisted_switches(values):
    data = Configuration(**values).model_dump()
    assert "workflow_backend" not in data
    assert "business_agent_runtime" not in data


@pytest.mark.parametrize(
    "values",
    [
        {"workflow_backend": "python"},
        {"workflow_backend": "dbos"},
        {"business_agent_runtime": "openai_agents"},
    ],
)
def test_create_request_rejects_retired_execution_selectors(values):
    """The create body carries business input only; selectors are not accepted."""
    with pytest.raises(ValidationError):
        runs.ResearchRequest(topic="brand", **values)


@pytest.mark.parametrize(
    "name,value",
    [
        ("workflow_backend", "langgraph"),
        ("workflow_backend", "unknown"),
        ("business_agent_runtime", "legacy"),
    ],
)
def test_retired_engine_rejected_in_configuration_and_environment(
    monkeypatch, name, value
):
    with pytest.raises(ValueError, match=name):
        Configuration(**{name: value})
    monkeypatch.setenv(name.upper(), value)
    with pytest.raises(ValueError, match=name):
        Configuration.from_runnable_config({"metadata": {"accepted_run": True}})


def test_default_admission_uses_durable_client(monkeypatch):
    received = []
    monkeypatch.setattr(server, "WEB_API_TOKEN", "phase5-test-token")

    class Store:
        def create(self, owner, key, data, config, state, **kw):
            received.append((owner, key, data, config, state))
            return {"run_id": "r", "status": "queued"}, True

    monkeypatch.setattr(runs, "_store", Store)
    with TestClient(server.app) as client:
        response = client.post(
            "/api/runs",
            json={"topic": "brand"},
            headers={
                "Authorization": "Bearer phase5-test-token",
                "Idempotency-Key": "same-request",
            },
        )
    assert response.status_code == 202
    assert response.headers["location"] == "/api/runs/r"
    assert len(received) == 1
    owner, key, data, config, state = received[0]
    assert (owner, key) == ("operator", "same-request")
    assert data["topic"] == "brand"
    assert state["messages"][0].content == "brand"
    assert "workflow_backend" not in config["configurable"]
    assert "business_agent_runtime" not in config["configurable"]


def test_default_admission_requires_operator_and_request_identity(monkeypatch):
    monkeypatch.setattr(server, "WEB_API_TOKEN", "phase5-test-token")
    monkeypatch.setattr(
        runs,
        "_store",
        lambda: (_ for _ in ()).throw(AssertionError("must reject before storage")),
    )
    with TestClient(server.app) as client:
        assert client.post("/api/runs", json={"topic": "brand"}).status_code == 401
        response = client.post(
            "/api/runs",
            json={"topic": "brand"},
            headers={"Authorization": "Bearer phase5-test-token"},
        )
        assert response.status_code == 400


def test_research_creation_has_one_http_entrypoint(monkeypatch):
    """The streaming create alias is gone; only POST /api/runs creates a Run."""
    monkeypatch.setattr(server, "WEB_API_TOKEN", "single-entry-token")
    monkeypatch.setattr(
        runs,
        "_store",
        lambda: (_ for _ in ()).throw(AssertionError("must not create a Run")),
    )
    paths = server.app.openapi()["paths"]
    assert "/api/research" not in paths
    assert "/api/runs" in paths
    with TestClient(server.app) as client:
        response = client.post(
            "/api/research",
            json={"topic": "brand"},
            headers={
                "Authorization": "Bearer single-entry-token",
                "Idempotency-Key": "single-entry",
            },
        )
    assert response.status_code == 404


def test_cli_sends_default_run_and_stable_key(monkeypatch, capsys):
    received = []
    original = httpx.Client

    def respond(request):
        received.append(request)
        return httpx.Response(202, json={"run_id": "same-run"})

    monkeypatch.setenv("PUBLIC_OPINION_API_TOKEN", "cli-test-token")
    monkeypatch.setattr(
        cli.httpx,
        "Client",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    for _ in range(2):
        assert cli.main(["create", "brand", "--key", "stable-key"]) == 0
    assert [r.url.path for r in received] == ["/api/runs", "/api/runs"]
    assert received[0].content == received[1].content
    assert received[0].headers["Idempotency-Key"] == "stable-key"
    assert "workflow_backend" not in json.loads(received[0].content)
    assert "cli-test-token" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "args,action,body",
    [
        (["approve", "run", "--plan-version", "v1", "--decision", "approve"],
         "approval", {"plan_version": "v1", "decision": "approve"}),
        (["clarify", "run", "--version", "c1", "--skip"],
         "clarification", {"version": "c1", "answers": {}, "skip": True}),
    ],
)
def test_http_cli_preserves_human_request_identity(monkeypatch, capsys, args, action, body):
    received = []
    original = httpx.Client

    def respond(request):
        received.append(request)
        return httpx.Response(200, json={"run_id": "run"})

    monkeypatch.setenv("PUBLIC_OPINION_API_TOKEN", "cli-test-token")
    monkeypatch.setattr(
        cli.httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    assert cli.main(args) == 0
    key = received[0].headers["Idempotency-Key"]
    assert UUID(key).version == 4
    assert cli.main(args + ["--key", key]) == 0
    for request in received:
        assert request.url.path == f"/api/runs/run/{action}"
        assert request.headers["Idempotency-Key"] == key
        assert json.loads(request.content) == body
    assert capsys.readouterr().err.count(f"Idempotency-Key: {key}") == 2


@pytest.mark.parametrize("terminal", [None, "completed"])
def test_stress_client_creates_a_run_then_reads_its_events(monkeypatch, terminal):
    from contextlib import contextmanager
    from types import SimpleNamespace

    import agent_stress

    created = []
    streamed = []
    frames = [
        {"type": "step_started", "step": "generate_final_report"},
        {"type": "report", "content": "fixture report"},
        {"type": "usage", "total_tokens": 12, "model_calls": 1},
    ]
    if terminal:
        frames.append({"type": "done", "status": terminal})

    class Created:
        status_code = 202

        @staticmethod
        def json():
            return {"run_id": "run-1"}

    @contextmanager
    def stream(*args, **kwargs):
        streamed.append((args, kwargs))
        yield SimpleNamespace(
            status_code=200,
            iter_lines=lambda: ["id: 1"] + ["data: " + json.dumps(e) for e in frames],
        )

    def post(url, **kwargs):
        created.append((url, kwargs))
        return Created()

    monkeypatch.setenv("PUBLIC_OPINION_API_TOKEN", "stress-test-token")
    monkeypatch.setattr(agent_stress.httpx, "post", post)
    monkeypatch.setattr(agent_stress.httpx, "stream", stream)
    result = agent_stress.AgentStressTester().run_one("public_opinion_risk", "fast")
    assert result.success is (terminal == "completed")
    assert result.nodes_visited == ["generate_final_report"]
    assert result.total_tokens == 12
    url, kwargs = created[0]
    assert url.endswith("/api/runs")
    assert "scenario" not in kwargs["json"]
    assert kwargs["headers"]["Authorization"] == "Bearer stress-test-token"
    assert len(kwargs["headers"]["Idempotency-Key"]) == 32
    (method, events_url), stream_kwargs = streamed[0]
    assert method == "GET" and events_url.endswith("/api/runs/run-1/events")
    assert stream_kwargs["headers"]["Authorization"] == "Bearer stress-test-token"


def test_mcp_oauth_exchange_does_not_depend_on_engine_store_or_share_tokens(
    monkeypatch,
):
    import asyncio

    from open_deep_research.mcp import tools

    calls = []

    async def exchange(token, url):
        calls.append((token, url))
        return {"access_token": "exchanged-" + token}

    monkeypatch.setattr(tools, "get_mcp_access_token", exchange)

    async def run():
        for owner in ("alice", "bob", "alice"):
            result = await tools.fetch_tokens(
                {
                    "metadata": {"owner": owner},
                    "configurable": {
                        "x-supabase-access-token": owner,
                        "mcp_config": {"url": "https://mcp.example.test"},
                    },
                }
            )
            assert result == {"access_token": "exchanged-" + owner}

    asyncio.run(run())
    assert calls == [
        (owner, "https://mcp.example.test") for owner in ("alice", "bob", "alice")
    ]


def test_authenticated_mcp_is_not_connected_when_exchange_fails(monkeypatch):
    import asyncio

    from open_deep_research.mcp import tools

    async def rejected(*args):
        return None

    monkeypatch.setattr(tools, "get_mcp_access_token", rejected)
    config = {
        "configurable": {
            "mcp_config": {
                "url": "https://mcp.example.test",
                "tools": ["lookup"],
                "auth_required": True,
            },
            "x-supabase-access-token": "denied-fixture-token",
        }
    }
    result = asyncio.run(
        tools._build_legacy_server(Configuration.from_runnable_config(config), config)
    )
    assert result is None


@pytest.mark.parametrize("field", ["workflow_backend", "business_agent_runtime"])
@pytest.mark.parametrize("value", [[], {}])
def test_selector_containers_return_validation_error_before_storage(
    monkeypatch, field, value
):
    monkeypatch.setattr(server, "WEB_API_TOKEN", "invalid-selector-test-token")
    monkeypatch.setattr(
        runs,
        "_store",
        lambda: (_ for _ in ()).throw(
            AssertionError("invalid selector reached storage")
        ),
    )
    with TestClient(server.app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/runs",
            json={"topic": "brand", field: value},
            headers={
                "Authorization": "Bearer invalid-selector-test-token",
                "Idempotency-Key": "invalid-selector",
            },
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid research request."


def test_retired_operator_environment_rejects_before_storage(monkeypatch):
    monkeypatch.setattr(server, "WEB_API_TOKEN", "migration-test-token")
    monkeypatch.setenv("BUSINESS_AGENT_RUNTIME", "legacy")
    monkeypatch.setattr(
        runs,
        "_store",
        lambda: (_ for _ in ()).throw(
            AssertionError("old settings must fail before storage")
        ),
    )
    with TestClient(server.app) as client:
        response = client.post(
            "/api/runs",
            json={"topic": "brand"},
            headers={
                "Authorization": "Bearer migration-test-token",
                "Idempotency-Key": "migration-test",
            },
        )
    assert response.status_code == 503
    assert (
        response.json()["detail"]
        == "Research configuration is unavailable; migrate retired runtime settings to DBOS/SDK."
    )
