"""Install the current business schema after old workflows drain."""

from sqlalchemy import text

from open_deep_research.web.run_data import RunConflict, dumps
from open_deep_research.workflow.dbos_config import (
    ACTIVE,
    APP,
    VERSION,
    domain_engine,
    native_client,
    settings,
)


def admission_lock(db):
    db.execute(text("SELECT pg_advisory_xact_lock(7240431)"))


def _policy():
    cfg = settings()
    return dumps(
        {
            key: getattr(cfg, key)
            for key in (
                "max_active",
                "owner_active",
                "queue_capacity",
                "approval_seconds",
                "run_seconds",
            )
        }
    )


def verify_policy():
    with domain_engine().connect() as db:
        if _exists(db, "por_domain.units"):
            raise RunConflict(
                "Upgrade the RunFacts schema using the previous release first"
            )
        if _exists(db, "por_domain.operations") or not _exists(db, "por_domain.run_budget"):
            raise RunConflict("Stop the old release and run --initialize-only after drain")
        if (
            db.scalar(text("SELECT value FROM por_domain.policy WHERE id=1"))
            != _policy()
        ):
            raise RunConflict("Executors must use the initialized admission policy")


def _exists(db, name):
    return db.scalar(text("SELECT to_regclass(:name)"), {"name": name}) is not None


def _columns(db, table):
    return {
        row[0]
        for row in db.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='por_domain' AND table_name=:t"
            ),
            {"t": table},
        )
    }


def _constraints(db, table):
    return {
        row[0]
        for row in db.execute(
            text(
                "SELECT constraint_name FROM information_schema.table_constraints "
                "WHERE table_schema='por_domain' AND table_name=:t"
            ),
            {"t": table},
        )
    }


def _upgrade_call_ledger(db):
    """Add call-ledger columns and constraints to an existing schema.

    ``CREATE TABLE IF NOT EXISTS`` cannot add a column or a foreign key to a
    table it skips, so each addition is checked against the catalog first. The
    statements stay inside the installer's single transaction and are safe to
    replay.
    """
    columns = _columns(db, "tool_calls")
    if "name" not in columns:
        db.exec_driver_sql(
            "ALTER TABLE por_domain.tool_calls ADD COLUMN name text NOT NULL DEFAULT ''"
        )
    if "search" not in columns:
        db.exec_driver_sql(
            "ALTER TABLE por_domain.tool_calls "
            "ADD COLUMN search boolean NOT NULL DEFAULT false"
        )
        if "search_calls" in columns:
            # The retired smallint carried the same fact: 1 for a retrieval tool.
            db.exec_driver_sql(
                "UPDATE por_domain.tool_calls SET search = search_calls > 0"
            )
            db.exec_driver_sql(
                "ALTER TABLE por_domain.tool_calls DROP COLUMN search_calls"
            )
    if "status" not in columns:
        db.exec_driver_sql(
            "ALTER TABLE por_domain.tool_calls "
            "ADD COLUMN status text NOT NULL DEFAULT 'admitted'"
        )
    if "tool_calls_status_check" not in _constraints(db, "tool_calls"):
        db.exec_driver_sql(
            "ALTER TABLE por_domain.tool_calls ADD CONSTRAINT "
            "tool_calls_status_check CHECK "
            "(status IN ('admitted','returned','failed','cancelled'))"
        )


def migration_inventory():
    """List unfinished native journals that require their original release."""
    rows = []
    for offset in range(0, 2**31, 500):
        page = native_client().list_workflows(
            status=[*ACTIVE, "MAX_RECOVERY_ATTEMPTS_EXCEEDED"],
            application_name=APP,
            load_input=False,
            load_output=False,
            limit=500,
            offset=offset,
        )
        rows.extend(
            dict(
                workflow_id=w.workflow_id,
                name=w.name,
                version=w.app_version,
                status=w.status,
            )
            for w in page
            if w.name.startswith("por.") and w.app_version != VERSION
        )
        if len(page) < 500:
            break
    return rows


def require_matching_journals():
    if migration_inventory():
        raise RunConflict(
            "Incompatible unfinished DBOS journals: drain or cancel "
            "using the original release; run --migration-check"
        )


def initialize_domain():
    """Install or upgrade the schema in one operator-invoked transaction."""
    with domain_engine().begin() as db:
        admission_lock(db)
        db.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS por_domain")
        if _exists(db, "por_domain.units"):
            raise RunConflict("Upgrade the RunFacts schema using the previous release first")
        old_recovery = (
            _exists(db, "por_domain.operations")
            or "reconciliation" in _columns(db, "requests")
        )
        old_model_ledger = "reservation" in _columns(db, "model_attempts")
        if old_recovery or old_model_ledger or not _exists(db, "por_domain.run_budget"):
            require_matching_journals()
        if old_recovery:
            db.exec_driver_sql("DROP TABLE IF EXISTS por_domain.operations")
            db.exec_driver_sql(
                "ALTER TABLE por_domain.requests DROP COLUMN IF EXISTS reconciliation"
            )
        for ddl in (
            """CREATE TABLE IF NOT EXISTS por_domain.policy
               (id int PRIMARY KEY, value text NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS por_domain.requests
               (id text PRIMARY KEY, owner text NOT NULL, request_key text NOT NULL,
                session text NOT NULL, value text NOT NULL, cancel_requested boolean NOT NULL DEFAULT false,
                UNIQUE(owner, request_key))""",
            "CREATE INDEX IF NOT EXISTS por_request_session ON por_domain.requests(session)",
            """CREATE TABLE IF NOT EXISTS por_domain.run_budget
               (run_id text PRIMARY KEY REFERENCES por_domain.requests(id),
                model_calls bigint NOT NULL DEFAULT 0,
                tool_calls bigint NOT NULL DEFAULT 0,
                search_calls bigint NOT NULL DEFAULT 0,
                input_tokens bigint NOT NULL DEFAULT 0,
                output_tokens bigint NOT NULL DEFAULT 0,
                total_tokens bigint NOT NULL DEFAULT 0,
                cache_read_tokens bigint NOT NULL DEFAULT 0,
                cache_creation_tokens bigint NOT NULL DEFAULT 0,
                reasoning_tokens bigint NOT NULL DEFAULT 0,
                models_with_usage bigint NOT NULL DEFAULT 0,
                updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
            """CREATE TABLE IF NOT EXISTS por_domain.agent_memory
               (run_id text REFERENCES por_domain.requests(id) ON DELETE CASCADE,
                role text, ref text, value jsonb NOT NULL,
                updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (run_id, role, ref))""",
            """CREATE TABLE IF NOT EXISTS por_domain.request_images
               (run_id text REFERENCES por_domain.requests(id) ON DELETE CASCADE,
                position int NOT NULL CHECK (position >= 0), media_type text NOT NULL,
                content bytea NOT NULL, PRIMARY KEY(run_id, position))""",
            """CREATE TABLE IF NOT EXISTS por_domain.model_attempts
               (run_id text REFERENCES por_domain.requests(id), id text,
                stage_id text NOT NULL, usage text, status text, PRIMARY KEY(run_id, id),
                CONSTRAINT model_attempts_status_check
                    CHECK (status IN ('admitted','returned','failed','cancelled')))""",
            """CREATE TABLE IF NOT EXISTS por_domain.tool_calls
               (run_id text REFERENCES por_domain.requests(id), id text,
                name text NOT NULL, search boolean NOT NULL DEFAULT false,
                status text NOT NULL DEFAULT 'admitted',
                PRIMARY KEY(run_id, id),
                CONSTRAINT tool_calls_status_check
                    CHECK (status IN ('admitted','returned','failed','cancelled')))""",
            """CREATE TABLE IF NOT EXISTS por_domain.retries
               (run_id text REFERENCES por_domain.requests(id), key text,
                version bigint NOT NULL, generation bigint NOT NULL, outcome text,
                PRIMARY KEY(run_id, key))""",
            "CREATE UNIQUE INDEX IF NOT EXISTS por_retry_generation ON por_domain.retries(run_id,generation)",
        ):
            db.exec_driver_sql(ddl)
        _upgrade_call_ledger(db)
        db.exec_driver_sql(
            "ALTER TABLE por_domain.tool_calls ADD COLUMN IF NOT EXISTS internal boolean NOT NULL DEFAULT false"
        )
        if "status" not in _columns(db, "model_attempts"):
            db.exec_driver_sql("ALTER TABLE por_domain.model_attempts ADD COLUMN status text")
        if "model_attempts_status_check" not in _constraints(db, "model_attempts"):
            db.exec_driver_sql(
                "ALTER TABLE por_domain.model_attempts ADD CONSTRAINT model_attempts_status_check "
                "CHECK (status IN ('admitted','returned','failed','cancelled'))"
            )
        if old_model_ledger:
            db.exec_driver_sql("ALTER TABLE por_domain.model_attempts DROP COLUMN reservation")
        db.execute(
            text("INSERT INTO por_domain.policy VALUES (1,:v) ON CONFLICT DO NOTHING"),
            {"v": _policy()},
        )
        if (
            db.scalar(text("SELECT value FROM por_domain.policy WHERE id=1"))
            != _policy()
        ):
            raise RunConflict("Executors must use the initialized admission policy")
