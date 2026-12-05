"""Configuration single-source, freeze, preflight and CLI contracts."""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import UUID

import pytest

from open_deep_research import cli
from open_deep_research.config_file import (
    DEFAULT_CONFIG_FILE,
    SENSITIVE_CONFIG_FIELDS,
    SMOKE_CONFIG_FILE,
    ConfigFileError,
    config_summary,
    effective_config,
    frozen_config,
    load_configuration,
    non_sensitive_config,
    request_payload,
    run_configuration,
)
from open_deep_research.configuration import Configuration, RetrievalMode
from open_deep_research.preflight import (
    ERROR,
    READY,
    PreflightReport,
    _check_observability,
    run_preflight,
)
from open_deep_research.runtime.sdk_runtime import SDK_RUNTIME_VERSION
from open_deep_research.web.durable import (
    matches_stored_request,
    request_fingerprint,
    validate_request,
)
from open_deep_research.web.run_data import digest
from open_deep_research.workflow.dbos_config import VERSION

ROOT = Path(__file__).resolve().parents[1]


def test_formal_and_smoke_configs_share_one_schema_and_all_fields():
    formal = load_configuration(DEFAULT_CONFIG_FILE)
    smoke = load_configuration(SMOKE_CONFIG_FILE)

    assert set(Configuration.model_fields) <= set(formal.model_dump())
    assert smoke.business_scenario == formal.business_scenario
    assert smoke.report_structure == formal.report_structure
    assert smoke.final_report_model_max_tokens == formal.final_report_model_max_tokens
    assert not {
        "report_mode",
        "planner_model",
        "planner_model_max_tokens",
        "section_writer_model",
        "section_writer_model_max_tokens",
    } & Configuration.model_fields.keys()
    assert formal.enabled_plugins == smoke.enabled_plugins == []
    assert formal.search_api.value == smoke.search_api.value == "tavily"
    assert smoke.enabled_business_agents == [
        "public_signal",
    ]
    assert smoke.rag_enabled is False
    assert smoke.retrieval_mode.value == "web_only"
    assert smoke.manager_max_turns == 10
    assert smoke.memory == formal.memory
    assert smoke.memory.compression_enabled
    assert smoke.memory.tool_result_max_chars == 2400
    assert smoke.memory.tool_result_preview_chars == 480
    assert smoke.memory.compact_threshold == 0.80
    assert smoke.memory.recent_model_turns == 3
    assert frozen_config(smoke)["configurable"]["memory"] == smoke.memory.model_dump()
    assert smoke.specialist_max_turns == 10
    assert "allow_plan_feedback" not in smoke.model_fields
    assert smoke.allow_clarification is False
    assert smoke.research_model == formal.research_model
    assert smoke.final_report_model == formal.final_report_model


def test_unknown_fields_and_bad_yaml_are_rejected(tmp_path):
    unknown = tmp_path / "unknown.yaml"
    unknown.write_text("research_model: openai:gpt-4.1\nnot_a_field: true\n", "utf-8")
    with pytest.raises(ConfigFileError, match="not_a_field"):
        load_configuration(unknown)

    malformed = tmp_path / "malformed.yaml"
    malformed.write_text("research_model: [unterminated\n", "utf-8")
    with pytest.raises(ConfigFileError, match="not valid YAML"):
        load_configuration(malformed)

    missing = tmp_path / "missing.yaml"
    with pytest.raises(ConfigFileError, match="not found"):
        load_configuration(missing)


def test_environment_does_not_override_business_configuration(monkeypatch):
    monkeypatch.setenv("RESEARCH_MODEL", "openai:gpt-4.1")
    monkeypatch.setenv("RAG_ENABLED", "false")
    monkeypatch.setenv("FINAL_REPORT_MODEL", "openai:gpt-4.1")
    monkeypatch.setenv("ENABLED_PLUGINS", "[]")
    configuration = Configuration.from_runnable_config(
        {"configurable": {"research_model": "deepseek:deepseek-flash"}}
    )
    assert configuration.research_model == "deepseek:deepseek-flash"
    assert configuration.rag_enabled is False
    assert configuration.final_report_model == "deepseek:deepseek-flash"
    assert configuration.enabled_plugins == []


def test_frozen_snapshot_excludes_credentials_and_is_environment_stable(
    monkeypatch,
):
    configuration = load_configuration()
    snapshot = frozen_config(configuration)
    for field in SENSITIVE_CONFIG_FIELDS:
        assert field not in snapshot["configurable"]

    monkeypatch.setenv("RESEARCH_MODEL", "openai:gpt-4.1")
    monkeypatch.setenv("RAG_ENABLED", "false")
    effective = effective_config(snapshot)
    raw = Configuration.from_runnable_config(snapshot).model_dump(mode="json")
    assert effective == raw
    request = {
        "data": {
            "version": VERSION,
            "sdk": "0.24.0",
            "runtime": SDK_RUNTIME_VERSION,
            "configuration": digest(effective),
            "config": snapshot,
        }
    }
    validate_request(request)


def test_model_routing_has_distinct_tasks():
    configuration = load_configuration()
    summary = config_summary(configuration)
    assert summary["research_model"] == "deepseek:deepseek-flash"
    assert "compression_model" not in summary
    assert summary["require_approval"] is True
    assert summary["final_report_model"] == "deepseek:deepseek-flash"
    assert summary["rolling_compaction_model"].startswith("volcengine:")
    assert summary["rag_vision_model"].startswith("volcengine:")


def test_request_payload_records_effective_settings():
    configuration = load_configuration()
    payload = request_payload("brand", configuration)
    assert payload["model"] == configuration.research_model
    assert payload["rag_enabled"] is True
    assert payload["require_approval"] is True
    assert payload["allow_clarification"] is True


def test_tracing_intent_comes_from_each_yaml_configuration(monkeypatch):
    monkeypatch.setenv("POR_TRACING_ENABLED", "false")
    formal = load_configuration(DEFAULT_CONFIG_FILE)
    assert formal.tracing_enabled is True
    assert config_summary(formal)["tracing_scope"] == "process"

    monkeypatch.setenv("POR_TRACING_ENABLED", "true")
    smoke = load_configuration(SMOKE_CONFIG_FILE)
    assert smoke.tracing_enabled is False


def test_preflight_tracing_follows_yaml_not_environment(monkeypatch):
    monkeypatch.setenv("POR_TRACING_ENABLED", "true")
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    smoke = load_configuration(SMOKE_CONFIG_FILE)
    report = PreflightReport(config_path=SMOKE_CONFIG_FILE, configuration=smoke)
    _check_observability(report, smoke)
    assert any("explicitly disabled" in check.detail for check in report.checks)

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("POR_TRACING_ENABLED", "false")
    formal = load_configuration(DEFAULT_CONFIG_FILE)
    report = PreflightReport(config_path=DEFAULT_CONFIG_FILE, configuration=formal)
    _check_observability(report, formal)
    assert any("process startup" in check.detail for check in report.checks)


def test_executor_tracing_policy_reads_yaml_and_fails_closed(monkeypatch):
    from open_deep_research.web import executor

    monkeypatch.setenv("POR_TRACING_ENABLED", "false")
    assert executor._configured_tracing() is True

    import open_deep_research.config_file as config_file

    def unavailable(*_args, **_kwargs):
        raise ConfigFileError("unavailable")

    monkeypatch.setattr(config_file, "load_configuration", unavailable)
    monkeypatch.setenv("POR_TRACING_ENABLED", "true")
    assert executor._configured_tracing() is False


def _effective_digest(configuration: Configuration) -> str:
    return digest(effective_config(frozen_config(configuration)))


def _fingerprint_digest(configuration: Configuration) -> str:
    return digest(non_sensitive_config(effective_config(frozen_config(configuration))))


def test_request_fingerprint_changes_with_effective_configuration():
    base = load_configuration(DEFAULT_CONFIG_FILE)
    changed = base.model_copy(
        update={"manager_max_turns": base.manager_max_turns + 1}
    )
    request = request_payload("brand risk", base)
    base_digest = _fingerprint_digest(base)
    changed_digest = _fingerprint_digest(changed)

    assert request_fingerprint(request, base_digest) == request_fingerprint(
        request, base_digest
    )
    assert request_fingerprint(request, base_digest) != request_fingerprint(
        request, changed_digest
    )


def test_stored_request_replay_requires_same_request_and_configuration():
    base = load_configuration(DEFAULT_CONFIG_FILE)
    changed = base.model_copy(
        update={"manager_max_turns": base.manager_max_turns + 1}
    )
    request = request_payload("brand risk", base)
    fingerprint_configuration = _fingerprint_digest(base)
    stored = {
        "fingerprint": request_fingerprint(request, fingerprint_configuration),
        "configuration": _effective_digest(base),
    }

    assert matches_stored_request(
        stored,
        request=request,
        fingerprint_configuration=fingerprint_configuration,
        configuration=_effective_digest(base),
    )
    assert not matches_stored_request(
        stored,
        request=request,
        fingerprint_configuration=_fingerprint_digest(changed),
        configuration=_effective_digest(changed),
    )
    assert not matches_stored_request(
        stored,
        request={**request, "topic": "another topic"},
        fingerprint_configuration=fingerprint_configuration,
        configuration=_effective_digest(base),
    )


def test_legacy_admission_replays_only_while_configuration_is_unchanged():
    base = load_configuration(DEFAULT_CONFIG_FILE)
    changed = base.model_copy(
        update={"manager_max_turns": base.manager_max_turns + 1}
    )
    request = request_payload("brand risk", base)
    configuration = _effective_digest(base)
    source = str(DEFAULT_CONFIG_FILE)
    legacy = {
        "fingerprint": digest(
            {
                "request": request,
                "session_id": None,
                "configuration_source": source,
            }
        ),
        "configuration": configuration,
    }

    assert matches_stored_request(
        legacy,
        request=request,
        fingerprint_configuration=_fingerprint_digest(base),
        configuration=configuration,
        config_source=source,
    )
    assert not matches_stored_request(
        legacy,
        request=request,
        fingerprint_configuration=_fingerprint_digest(changed),
        configuration=_effective_digest(changed),
        config_source=source,
    )


def test_fingerprint_input_excludes_credentials():
    base = load_configuration(DEFAULT_CONFIG_FILE)
    snapshot = frozen_config(base)
    with_secrets = {
        "configurable": {
            **snapshot["configurable"],
            "dbhub_dsn": "postgresql://user:secret@host/db",
            "feishu_app_secret": "secret",
            "rag_milvus_token": "secret-token",
        }
    }
    effective = non_sensitive_config(effective_config(with_secrets))
    for field in SENSITIVE_CONFIG_FIELDS:
        assert field not in effective
    assert effective == non_sensitive_config(effective_config(snapshot))
    assert request_fingerprint(
        request_payload("brand", base), digest(effective)
    ) == request_fingerprint(
        request_payload("brand", base), _fingerprint_digest(base)
    )


def test_run_rag_switch_derives_a_consistent_run_configuration():
    """Only the RAG-dependent fields move; the shared configuration is untouched."""
    base = load_configuration(DEFAULT_CONFIG_FILE)
    without_knowledge = [
        role
        for role in base.enabled_business_agents
        if role != "internal_knowledge"
    ]
    web_only = base.model_copy(
        update={
            "rag_enabled": False,
            "retrieval_mode": RetrievalMode.WEB_ONLY,
            "enabled_business_agents": without_knowledge,
        }
    )

    off = run_configuration(base, rag_enabled=False)
    assert (off.rag_enabled, off.retrieval_mode) == (False, RetrievalMode.WEB_ONLY)
    assert off.research_model == base.research_model
    assert off.allow_clarification == base.allow_clarification
    assert off.manager_max_turns == base.manager_max_turns
    assert (base.rag_enabled, base.retrieval_mode) == (True, RetrievalMode.HYBRID)
    # RAG-only roles cannot run without the knowledge base; other roles stay.
    assert "internal_knowledge" in base.enabled_business_agents
    assert "internal_knowledge" not in off.enabled_business_agents
    assert set(off.enabled_business_agents) == set(base.enabled_business_agents) - {
        "internal_knowledge"
    }

    promoted = run_configuration(web_only, rag_enabled=True)
    assert (promoted.rag_enabled, promoted.retrieval_mode) == (True, RetrievalMode.HYBRID)
    # Enabling RAG never adds a role the operator did not enable.
    assert promoted.enabled_business_agents == web_only.enabled_business_agents

    rag_only = base.model_copy(update={"retrieval_mode": RetrievalMode.RAG_ONLY})
    assert run_configuration(rag_only, rag_enabled=True) is rag_only
    assert run_configuration(web_only, rag_enabled=False) is web_only
    for configuration in (off, promoted, rag_only):
        assert not (
            configuration.rag_enabled
            and configuration.retrieval_mode == RetrievalMode.WEB_ONLY
        )
        assert not (
            not configuration.rag_enabled
            and configuration.retrieval_mode != RetrievalMode.WEB_ONLY
        )


def test_rag_switch_reaches_the_snapshot_and_the_idempotency_fingerprint():
    """Two RAG states are two different admissions, never one replay."""
    base = load_configuration(DEFAULT_CONFIG_FILE)
    on = run_configuration(base, rag_enabled=True)
    off = run_configuration(base, rag_enabled=False)
    request_on = request_payload("brand risk", on)
    request_off = request_payload("brand risk", off)
    assert request_on["rag_enabled"] is True
    assert request_off["rag_enabled"] is False
    assert frozen_config(on)["configurable"]["retrieval_mode"] == "hybrid"
    assert frozen_config(off)["configurable"]["retrieval_mode"] == "web_only"
    assert frozen_config(off)["configurable"]["rag_enabled"] is False

    fingerprint_off = _fingerprint_digest(off)
    fingerprint_on = _fingerprint_digest(on)
    stored = {
        "fingerprint": request_fingerprint(request_off, fingerprint_off),
        "configuration": _effective_digest(off),
    }
    assert matches_stored_request(
        stored,
        request=request_off,
        fingerprint_configuration=fingerprint_off,
        configuration=_effective_digest(off),
    )
    assert not matches_stored_request(
        stored,
        request=request_on,
        fingerprint_configuration=fingerprint_on,
        configuration=_effective_digest(on),
    )


def test_rag_pipeline_config_has_no_parallel_defaults():
    from open_deep_research.rag.service import build_rag_pipeline_config

    configuration = load_configuration()
    pipeline = build_rag_pipeline_config(configuration)
    assert pipeline.knowledge_base_paths == configuration.rag_knowledge_base_paths
    assert pipeline.chunk_size == configuration.rag_chunk_size
    assert pipeline.top_k == configuration.rag_top_k
    assert pipeline.embedding_provider == configuration.rag_embedding_provider
    assert pipeline.embedding_model == configuration.rag_embedding_model
    assert pipeline.vectorstore_provider == configuration.rag_vectorstore_provider
    assert pipeline.vectorstore_path == configuration.rag_vectorstore_path
    assert pipeline.milvus_uri == configuration.rag_milvus_uri
    assert pipeline.reranker_provider == configuration.rag_reranker_provider
    assert pipeline.keyword_backend == configuration.rag_keyword_backend


def _temp_config(
    tmp_path: Path, *, base: Path = DEFAULT_CONFIG_FILE, **overrides
) -> Path:
    lines = [f"extends: {base.as_posix()}"]
    for key, value in overrides.items():
        lines.append(f"{key}: {json.dumps(value)}")
    path = tmp_path / "config.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_preflight_reports_missing_credentials(tmp_path, monkeypatch):
    for name in (
        "TAVILY_API_KEY",
        "APIFY_TOKEN",
        "DEEPSEEK_API_KEY",
        "ARK_API_KEY",
        "RUN_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    path = _temp_config(tmp_path)
    report = run_preflight(path, check_database=False)
    assert report.level == ERROR
    messages = "\n".join(check.detail for check in report.errors)
    assert "TAVILY_API_KEY" in messages
    assert "DEEPSEEK_API_KEY" in messages
    assert "APIFY_TOKEN" not in messages


@pytest.mark.parametrize("roles", [[], ["public_signal", "internal_knowledge"]])
def test_preflight_allows_research_without_configured_evidence_sources(tmp_path, monkeypatch, roles):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    monkeypatch.setenv("ARK_API_KEY", "fixture")
    path = _temp_config(
        tmp_path,
        rag_enabled=False,
        retrieval_mode="web_only",
        search_api="none",
        enabled_plugins=[],
        enabled_business_agents=roles,
    )
    report = run_preflight(path, check_database=False)
    assert not report.errors


def test_preflight_accepts_smoke_configuration_without_external_plugins(monkeypatch):
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    monkeypatch.delenv("QCC_API_KEY", raising=False)
    monkeypatch.setenv("TAVILY_API_KEY", "fixture")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    monkeypatch.setenv("ARK_API_KEY", "fixture")
    report = run_preflight(SMOKE_CONFIG_FILE, check_database=False)
    assert report.level in {READY, "WARNING"}
    assert not report.errors


@pytest.mark.parametrize(
    ("enabled_plugins", "credentials"),
    [
        pytest.param(["social-research"], ["APIFY_TOKEN"], id="social-only"),
        pytest.param(["enterprise-research"], ["QCC_API_KEY"], id="enterprise-only"),
        pytest.param(
            ["social-research", "enterprise-research"],
            ["APIFY_TOKEN", "QCC_API_KEY"],
            id="both",
        ),
    ],
)
def test_explicit_plugins_require_credentials_and_can_supply_public_research(
    tmp_path, monkeypatch, enabled_plugins, credentials
):
    for key in credentials:
        monkeypatch.setenv(key, " \t")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    monkeypatch.setenv("ARK_API_KEY", "fixture")
    path = _temp_config(
        tmp_path,
        base=SMOKE_CONFIG_FILE,
        enabled_plugins=enabled_plugins,
        plugins_dir=str(ROOT / "plugins"),
        search_api="none",
    )
    missing = run_preflight(path, check_database=False)
    assert any(
        check.name == "plugins" and any(key in check.detail for key in credentials)
        for check in missing.errors
    )

    secret = "test-only-plugin-preflight-key"
    for key in credentials:
        monkeypatch.setenv(key, secret)
    ready = run_preflight(path, check_database=False)
    assert not ready.errors
    assert any(
        check.name == "plugins" and check.level == READY for check in ready.checks
    )
    assert secret not in json.dumps(ready.summary())
    assert secret not in json.dumps(frozen_config(ready.configuration))
    assert secret not in " ".join(check.detail for check in ready.checks)


@pytest.mark.parametrize(
    ("search_api", "required_message"),
    [
        ("tavily", "TAVILY_API_KEY is required"),
        ("openai", "requires search_api=tavily"),
    ],
)
def test_preflight_validates_builtin_search_when_selected_with_plugin(
    tmp_path, monkeypatch, search_api, required_message
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    monkeypatch.setenv("ARK_API_KEY", "fixture")
    monkeypatch.setenv("APIFY_TOKEN", "fixture")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    path = _temp_config(
        tmp_path,
        base=SMOKE_CONFIG_FILE,
        enabled_plugins=["social-research"],
        plugins_dir=str(ROOT / "plugins"),
        search_api=search_api,
    )
    report = run_preflight(path, check_database=False)
    [error] = report.errors
    assert error.name == "retrieval" and required_message in error.detail


class FakeClient:
    def __init__(self):
        self.created = []
        self.retried = []
        self.approved = []
        self.clarified = []
        self.run = {
            "run_id": "run-1",
            "status": "awaiting_approval",
            "native_status": "PENDING",
            "settlement": "settled",
            "phase": "awaiting_approval",
            "current_step": "",
            "completed_steps": [],
            "report": "",
            "plan": {"version": "v1", "revision": 1, "locked": False},
            "clarification": None,
            "error": {},
            "state_version": 7,
            "retry_safe": True,
            "events_complete": True,
            "configuration_source": "config.yaml",
        }

    def create(self, owner, key, request, config, state, **kwargs):
        self.created.append((owner, key, request, config, state, kwargs))
        return dict(self.run, status="queued", plan=None), True

    def get(self, run_id, owner):
        return dict(self.run)

    def approve(self, run_id, owner, version, decision, brief_md=None, **kwargs):
        self.approved.append((version, decision, brief_md, kwargs))
        return dict(self.run, status="running")

    def clarify(self, run_id, owner, version, answers, skip=False, *, key):
        self.clarified.append((version, answers, skip, key))
        return dict(self.run, status="running")

    def retry(self, run_id, owner, key, state_version):
        self.retried.append((key, state_version))
        return dict(self.run, status="running")


@pytest.fixture
def ready_preflight(monkeypatch):
    def report_for(path, **_kwargs):
        configuration = load_configuration(path)
        report = PreflightReport(config_path=Path(path), configuration=configuration)
        report.add(READY, "test", str(path))
        return report

    monkeypatch.setattr(cli, "run_preflight", report_for)
    return load_configuration()


def test_cli_run_uses_formal_config_and_no_business_overrides(
    monkeypatch, ready_preflight, capsys
):
    client = FakeClient()
    monkeypatch.setattr(cli, "_client", lambda: client)
    assert cli.main(["run", "brand risk", "--key", "fixed-key"]) == 0
    owner, key, request, config, state, kwargs = client.created[0]
    assert (owner, key) == ("operator", "fixed-key")
    assert request["model"] == ready_preflight.research_model
    assert config["configurable"]["rag_enabled"] is True
    assert kwargs["config_source"].endswith("config.yaml")
    assert state["messages"][0].content == "brand risk"
    output = capsys.readouterr().out
    assert "Run: run-1" in output


def test_cli_smoke_reads_smoke_config(monkeypatch, ready_preflight):
    seen = []
    original = cli.run_preflight

    def capture(path, **kwargs):
        seen.append(Path(path))
        return original(path, **kwargs)

    monkeypatch.setattr(cli, "run_preflight", capture)
    client = FakeClient()
    monkeypatch.setattr(cli, "_client", lambda: client)
    assert cli.main(["smoke", "brand risk"]) == 0
    assert seen and seen[0].name == "config.smoke.yaml"
    assert client.created[0][3]["configurable"]["rag_enabled"] is False
    frozen = client.created[0][3]["configurable"]
    assert frozen["max_model_calls"] == 48 and frozen["max_search_calls"] == 1
    assert frozen["memory"] == load_configuration(SMOKE_CONFIG_FILE).memory.model_dump()


def test_cli_run_and_smoke_do_not_modify_global_configuration(
    monkeypatch, ready_preflight
):
    client = FakeClient()
    monkeypatch.setattr(cli, "_client", lambda: client)
    names = ("RESEARCH_MODEL", "RAG_ENABLED", "TRACING_ENABLED", "POR_TRACING_ENABLED")
    before = {name: os.environ.get(name) for name in names}
    defaults = Configuration().model_dump(mode="json")
    formal = DEFAULT_CONFIG_FILE.read_bytes()
    smoke = SMOKE_CONFIG_FILE.read_bytes()

    assert cli.main(["run", "brand risk"]) == 0
    assert cli.main(["smoke", "brand risk"]) == 0

    assert {name: os.environ.get(name) for name in names} == before
    assert Configuration().model_dump(mode="json") == defaults
    assert DEFAULT_CONFIG_FILE.read_bytes() == formal
    assert SMOKE_CONFIG_FILE.read_bytes() == smoke


def test_cli_approve_clarify_report_and_retry(monkeypatch, tmp_path, capsys):
    client = FakeClient()
    monkeypatch.setattr(cli, "_client", lambda: client)
    assert cli.main(["approve", "run-1"]) == 0
    assert client.approved[-1][:2] == ("v1", "approve")
    approved_key = client.approved[-1][3]["key"]
    assert UUID(approved_key).version == 4
    assert f"Idempotency-Key: {approved_key}\nInteraction version: v1" in capsys.readouterr().out

    client.run = dict(
        client.run,
        status="awaiting_clarification",
        clarification={
            "version": "c1",
            "questions": [{"id": "brand", "text": "Which brand?", "kind": "text"}],
        },
    )
    assert (
        cli.main(["clarify", "run-1", "--answers", '{"brand": "Brand A"}']) == 0
    )
    version, answers, skip, clarified_key = client.clarified[-1]
    assert (version, answers, skip) == ("c1", {"brand": "Brand A"}, False)
    assert UUID(clarified_key).version == 4 and clarified_key != approved_key
    assert f"Idempotency-Key: {clarified_key}\nInteraction version: c1" in capsys.readouterr().out

    client.run = dict(
        client.run,
        status="completed",
        report="# Report\n\nbody",
    )
    output = tmp_path / "report.md"
    assert cli.main(["report", "run-1", "--output", str(output)]) == 0
    assert output.read_text(encoding="utf-8") == "# Report\n\nbody"

    assert cli.main(["retry", "run-1", "--key", "retry-key"]) == 0
    assert client.retried[-1] == ("retry-key", 7)
    capsys.readouterr()


def test_cli_lost_edit_ack_preserves_request_key_and_version(monkeypatch, tmp_path, capsys):
    from sqlalchemy.exc import OperationalError

    client = FakeClient()
    send = client.approve

    def lose_ack(*args, **kwargs):
        send(*args, **kwargs)
        raise OperationalError("send", None, RuntimeError("Lost acknowledgement"))

    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(client, "approve", lose_ack)
    file = tmp_path / "brief.md"
    file.write_text("# Edited\n\n## Scope\n\nVerify the issue.", encoding="utf-8")
    command = ["approve", "run-1", "--decision", "edit", "--brief-file", str(file)]
    assert cli.main(command) == 1
    key = client.approved[0][3]["key"]
    assert f"Idempotency-Key: {key}\nInteraction version: v1" in capsys.readouterr().out

    monkeypatch.setattr(client, "approve", send)
    client.run["plan"] = dict(client.run["plan"], version="v2", revision=2)
    assert cli.main(command + ["--key", key]) == 2
    assert len(client.approved) == 1
    assert "--version is required" in capsys.readouterr().err
    assert cli.main(command + ["--key", key, "--version", "v1"]) == 0
    assert client.approved[0] == client.approved[1]
    output = capsys.readouterr().out
    assert "edit submitted" in output and "saved as revision" not in output


def test_cli_clarification_resend_uses_original_challenge(monkeypatch, capsys):
    client = FakeClient()
    client.run = dict(client.run, status="awaiting_clarification", clarification={"version": "c1"})
    monkeypatch.setattr(cli, "_client", lambda: client)
    command = ["clarify", "run-1", "--skip", "--key", "skip-key"]
    assert cli.main(command) == 2
    assert not client.clarified
    assert cli.main(command + ["--version", "c1"]) == 0
    assert cli.main(command + ["--version", "c1"]) == 0
    assert client.clarified == [("c1", {}, True, "skip-key")] * 2
    client.run["clarification"]["version"] = "c2"
    assert cli.main(command + ["--version", "c1"]) == 1
    assert "Interaction version changed" in capsys.readouterr().err
    assert len(client.clarified) == 2


def test_cli_rejects_configuration_overrides():
    with pytest.raises(SystemExit):
        cli.main(["run", "brand", "--model", "openai:gpt-4.1"])


def test_preflight_summary_has_no_secret_values():
    configuration = load_configuration()
    report = PreflightReport(config_path=DEFAULT_CONFIG_FILE, configuration=configuration)
    report.add(READY, "test", "ok")
    summary = report.summary()
    text = json.dumps(summary)
    for name in ("DEEPSEEK_API_KEY", "ARK_API_KEY", "TAVILY_API_KEY", "APIFY_TOKEN"):
        assert name not in text


def test_required_rag_failure_is_exposed_to_the_workflow(monkeypatch):
    import asyncio

    from open_deep_research.tools import rag_tool

    def unavailable(_configuration):
        raise RuntimeError("index unavailable")

    monkeypatch.setattr(rag_tool, "build_rag_pipeline_config", unavailable)
    configuration = Configuration(
        rag_enabled=True,
        retrieval_mode="hybrid",
        rag_knowledge_base_paths=["data/knowledge/public_opinion"],
    )
    with pytest.raises(rag_tool.RAGRetrievalError):
        asyncio.run(
            rag_tool._rag_search(
                "brand",
                {"configurable": configuration.model_dump(mode="json")},
            )
        )


def test_cli_inspect_counts_only_succeeded_tools_as_success():
    events = [
        {
            "type": "sdk_event",
            "event": "tool_result",
            "name": "web_search",
            "status": "succeeded",
        },
        {
            "type": "sdk_event",
            "event": "tool_result",
            "name": "web_search",
            "status": "failed",
            "stage": "public_signal_agent",
            "error_type": "ValueError",
        },
        {
            "type": "sdk_event",
            "event": "tool_result",
            "name": "rag_search",
            "status": "cancelled",
        },
        {
            "type": "sdk_event",
            "event": "tool_result",
            "name": "rag_search",
            "status": "unobserved",
        },
        {"type": "sdk_event", "event": "model_completed"},
        {"type": "run_status", "status": "running"},
    ]

    model_calls, calls, failures, failed_events = cli._observation_counts(events)

    assert model_calls == 1
    assert calls == {"web_search": 2, "rag_search": 2}
    assert failures == {"web_search": 1, "rag_search": 2}
    assert failed_events == [
        {
            "event": "tool_result",
            "stage": "public_signal_agent",
            "error_type": "ValueError",
        }
    ]
