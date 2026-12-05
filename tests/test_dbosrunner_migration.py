"""Cutover refuses old journals through public DBOS catalog APIs."""

import pytest

from open_deep_research.web.run_data import RunConflict, read_request
from open_deep_research.workflow.dbos_config import domain_engine, native_client
from open_deep_research.workflow.domain_schema import (
    initialize_domain,
    migration_inventory,
    require_matching_journals,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "version,workflow,args",
    [
        ("por-manager-v4", "por.run", ("old",)),
        ("por-manager-v3", "por.run", ("old",)),
        ("por-manager-v3", "por.events", ("old",)),
        ("por-manager-v3", "por.finalize", ("old",)),
        ("por-sdk-models-v1", "por.research", ("old", {})),
        ("dbos-brief-spec-v1", "por.role", ("old", "old:role", "public_signal", {})),
        ("dbosrunner-unified-v1", "por.run", ("old",)),
        ("dbos-native-recovery-v1", "por.run", ("old",)),
        ("dbos-domain-v1", "por.events", ("old",)),
        ("dbosrunner-clarification-v1", "por.run", ("old",)),
        ("dbosrunner-brief-revision-v1", "por.plan", ("old", {}, 1)),
        ("dbosrunner-stage-settlement-v1", "por.run", ("old",)),
        ("dbosrunner-stage-settlement-v1", "por.plan", ("old", {}, 1)),
        ("dbosrunner-brief-idempotency-v1", "por.run", ("old",)),
        ("dbosrunner-brief-idempotency-v1", "por.plan", ("old", {}, 1)),
    ],
)
def test_old_pending_journal_is_inventoried_and_not_deleted(
    pg_database, version, workflow, args
):
    from test_python_workflow import config, initial

    from open_deep_research.web.durable import RunClient
    from open_deep_research.web.executor import launch

    assert migration_inventory() == []
    workflow_id = (
        "old-journal-test:brief-revision:1"
        if workflow == "por.plan"
        else "old-journal-test"
    )
    options = dict(
        workflow_name=workflow,
        workflow_id=workflow_id,
        queue_name="por-business",
        app_version=version,
    )
    revision = (
        {"revision_request": {"feedback": "Add scope.", "expires_at": 1}}
        if workflow == "por.plan"
        else {}
    )
    native_client().enqueue(options, *args, **revision)
    inventory = migration_inventory()
    assert inventory == [
        {
            "workflow_id": workflow_id,
            "name": workflow,
            "version": version,
            "status": "ENQUEUED",
        }
    ]
    with pytest.raises(RunConflict, match="original release"):
        require_matching_journals()
    with pytest.raises(RunConflict, match="original release"):
        launch("new-version-executor")
    with pytest.raises(RunConflict, match="original release"):
        RunClient().create("alice", "new-run", {"topic": "a"}, config(), initial())
    assert (
        native_client().list_workflows(workflow_ids=[workflow_id])[0].status
        == "ENQUEUED"
    )


def test_native_interactions_ignore_optional_legacy_tables(native_case):
    from sqlalchemy import text

    case = native_case
    with domain_engine().begin() as db:
        # Fresh installs have neither application receipt table.
        for name in ("approvals", "brief_revision_receipts"):
            assert (
                db.execute(
                    text("SELECT to_regclass(:name)"), {"name": f"por_domain.{name}"}
                ).scalar_one()
                is None
            )
        db.execute(
            text(
                "CREATE TABLE por_domain.approvals (run_id text PRIMARY KEY, version text, decision text)"
            )
        )
        db.execute(
            text(
                "CREATE TABLE por_domain.brief_revision_receipts (run_id text, key_hash text, fingerprint text, PRIMARY KEY(run_id,key_hash))"
            )
        )
        db.execute(
            text("INSERT INTO por_domain.approvals VALUES ('old','old-slot','expired')")
        )
        db.execute(
            text(
                "INSERT INTO por_domain.brief_revision_receipts VALUES ('old','old-key','old-fingerprint')"
            )
        )

    initialize_domain()
    run = case.create(approval=True)
    run_id = run["run_id"]
    plan = case.wait(run, lambda r: r["status"] == "awaiting_approval")["plan"]
    case.client.approve(
        run_id, "alice", plan["version"], "revise", feedback="Add scope.", key="native"
    )
    revised = case.wait(
        run,
        lambda r: r["status"] == "awaiting_approval"
        and r["plan"]["version"] != plan["version"],
    )["plan"]
    case.client.approve(run_id, "alice", revised["version"], "approve", key="approve")
    assert (
        case.wait(run, lambda r: r["events_complete"])["status"]
        == "completed"
    )
    with domain_engine().connect() as db:
        assert db.execute(text("SELECT * FROM por_domain.approvals")).all() == [
            ("old", "old-slot", "expired")
        ]
        assert db.execute(
            text("SELECT * FROM por_domain.brief_revision_receipts")
        ).all() == [("old", "old-key", "old-fingerprint")]


def seed_legacy(db):
    # Invoked only on a newly created, disposable PostgreSQL fixture database.
    for ddl in (
        "ALTER TABLE por_domain.requests ADD COLUMN occupied boolean NOT NULL DEFAULT false",
        "ALTER TABLE por_domain.requests ADD COLUMN released text",
        """CREATE TABLE por_domain.units(id text PRIMARY KEY,
               run_id text NOT NULL REFERENCES por_domain.requests(id),
               name text, artifact text, usage text, error text, settled boolean, permit text)""",
        """CREATE TABLE por_domain.operations(id text PRIMARY KEY,
               unit text NOT NULL REFERENCES por_domain.units(id), fingerprint text,
               status text, name text, usage text, admission_permit text)""",
    ):
        db.exec_driver_sql(ddl)


def test_cutover_requires_pre_migrated_runfacts_and_reads_retained_reports(
    pg_database,
):
    from sqlalchemy import text
    from test_python_workflow import config, initial

    from open_deep_research.web.durable import RunClient
    from open_deep_research.web.run_data import dumps

    client = RunClient()
    run = client.create("alice", "historical", {"topic": "a"}, config(), initial())[0]
    run_id = run["run_id"]
    for suffix in ("", ":events", ":lifecycle"):
        client.client.cancel_workflow(run_id + suffix, cancel_children=True)
    unit = run_id + ":compile_final_report"
    with domain_engine().begin() as db:
        request = read_request(run_id, db=db)["data"]
        request["version"] = "dbos-native-recovery-v1"
        request["initial_budget"] = initial()["runtime"]["budget"]
        seed_legacy(db)
        db.execute(
            text("UPDATE por_domain.requests SET value=:v WHERE id=:id"),
            {"id": run_id, "v": dumps(request)},
        )
        db.execute(
            text("""
            INSERT INTO por_domain.units(id,run_id,name,permit,settled,artifact,usage,error)
            VALUES (:unit,:run,'compile_final_report','old',false,:artifact,:usage,'{}')
            """),
            {
                "unit": unit,
                "run": run_id,
                "artifact": dumps(
                    {"patch": {"report": {"final": "historical report"}}}
                ),
                "usage": dumps({"model_calls": 1, "input_tokens": 19}),
            },
        )
        db.execute(
            text("""
            INSERT INTO por_domain.operations(id,unit,status,name,usage)
            VALUES ('legacy-call',:u,'returned','external-read',:usage)
            """),
            {"u": unit, "usage": dumps({"model_calls": 1, "input_tokens": 24})},
        )

    with pytest.raises(RunConflict, match="RunFacts schema"):
        initialize_domain()
    # Simulate the historical cutover performed by the matching old release.
    with domain_engine().begin() as db:
        assert db.scalar(text("SELECT count(*) FROM por_domain.operations")) == 1
        db.exec_driver_sql("CREATE SCHEMA por_archive_native_recovery")
        db.exec_driver_sql("ALTER TABLE por_domain.units SET SCHEMA por_archive_native_recovery")
        db.exec_driver_sql("ALTER TABLE por_domain.operations SET SCHEMA por_archive_native_recovery")
        db.exec_driver_sql("ALTER TABLE por_domain.requests DROP COLUMN occupied")
        db.exec_driver_sql("ALTER TABLE por_domain.requests RENAME COLUMN released TO reconciliation")
    initialize_domain()
    initialize_domain()
    snapshot = client.get(run_id, "alice")
    assert snapshot["completed_steps"] == ["compile_final_report"]
    assert snapshot["report"] == "historical report"
    assert (
        snapshot["usage"]["input_tokens"]
        == initial()["runtime"]["budget"]["input_tokens"] + 24
    )
    assert not snapshot["retry_safe"] and snapshot["settlement"] == "unresolved"
    with domain_engine().connect() as db:
        assert db.scalar(text("SELECT to_regclass('por_domain.units')")) is None
        assert (
            db.scalar(text("SELECT status FROM por_archive_native_recovery.operations"))
            == "returned"
        )
        assert db.scalar(text("SELECT to_regclass('por_domain.operations')")) is None
        assert db.scalar(text("SELECT count(*) FROM por_domain.model_attempts")) == 0
    replay, created = client.create(
        "alice", "historical", {"topic": "a"}, config(), initial()
    )
    assert not created and replay["run_id"] == run_id


@pytest.mark.parametrize("old_version", ["por-manager-v3", "por-manager-v4"])
def test_drained_manager_keeps_physical_usage_and_history(pg_database, old_version):
    from sqlalchemy import text
    from test_python_workflow import config, initial

    from open_deep_research.web.durable import RunClient
    from open_deep_research.web.run_data import dumps

    client = RunClient()
    run, _ = client.create("alice", "old-domain", {"topic": "a"}, config(), initial())
    run_id = run["run_id"]
    for suffix in ("", ":events", ":lifecycle"):
        client.client.cancel_workflow(run_id + suffix)
    with domain_engine().begin() as db:
        data = read_request(run_id, db=db)["data"] | {
            "version": old_version,
            "initial_budget": initial()["runtime"]["budget"],
        }
        db.execute(text("DELETE FROM por_domain.run_budget WHERE run_id=:run"), {"run": run_id})
        # A historical request and its authoritative native version must agree.
        updated = db.execute(
            text("UPDATE por_dbos.workflow_status SET application_version=:version WHERE workflow_uuid=:run"),
            {"run": run_id, "version": data["version"]},
        )
        assert updated.rowcount == 1
        db.execute(
            text("UPDATE por_domain.requests SET value=:value WHERE id=:run"),
            {"run": run_id, "value": dumps(data)},
        )
        db.execute(
            text(
                "INSERT INTO por_domain.model_attempts (run_id,id,stage_id,usage) "
                "VALUES (:run,'m','s',:usage)"
            ),
            {"run": run_id, "usage": dumps({"model_calls": 1, "input_tokens": 19})},
        )
        db.execute(
            text("INSERT INTO por_domain.tool_calls (run_id,id,name,status) VALUES (:run,'t','qcc','returned')"),
            {"run": run_id},
        )
        db.exec_driver_sql("ALTER TABLE por_domain.requests ADD COLUMN reconciliation text")
        db.exec_driver_sql("""CREATE TABLE por_domain.operations (
            run_id text, tool_call_id text,
            CONSTRAINT operations_tool_call_fkey FOREIGN KEY (run_id, tool_call_id)
              REFERENCES por_domain.tool_calls (run_id, id))""")
        db.execute(
            text("INSERT INTO por_domain.operations VALUES (:run, 't')"),
            {"run": run_id},
        )
    initialize_domain()
    result = client.get(run_id, "alice")
    assert result["workflow_version"] == old_version
    assert (
        result["usage"]["input_tokens"]
        == initial()["runtime"]["budget"]["input_tokens"] + 19
    )
    assert result["status"] == "cancelled" and result["settlement"] == "settled"
    assert set(result["enabled_roles"]) == {"public_signal", "internal_knowledge"}
    assert result["usage"]["tool_calls"] == initial()["runtime"]["budget"]["tool_calls"] + 1
    assert not result["retry_safe"]


def test_fresh_schema_contains_request_control_memory_and_call_ledgers(
    pg_database,
):
    from sqlalchemy import text

    with domain_engine().connect() as db:
        tables = set(
            db.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname='por_domain'")
            ).scalars()
        )
        assert tables == {
            "requests",
            "retries",
            "policy",
            "model_attempts",
            "tool_calls",
            "request_images",
            "agent_memory",
        }
        assert db.scalar(text(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema='por_domain' AND table_name='agent_memory' AND column_name='value'"
        )) == "jsonb"
        for table, forbidden in {
            "requests": {"occupied", "released", "reconciliation"},
            "model_attempts": {"artifact", "permit", "status"},
        }.items():
            names = set(
                db.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema='por_domain' AND table_name=:t"
                    ),
                    {"t": table},
                ).scalars()
            )
            assert not names & forbidden
