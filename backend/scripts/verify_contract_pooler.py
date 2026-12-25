"""Read-only session helper retained for the disposable PostgreSQL regression."""

from time import monotonic, sleep
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from app.contract_analysis.schemas import ManagerInputsV1
from app.db.authorization import ManagerContext
from app.db.contract_execution import ExtractionAdvance, _owns_runner_lock, _runner_lock
from app.db.contract_records import ContractError, ExtractionSource
from app.integrations.document_storage import ObjectIdentity
from backend.scripts import database_bootstrap as bootstrap
from backend.scripts.document_upload_inspection import require

TARGET = "abcdefghijklmnopqrst"  # Synthetic target for historical verifier tests.
DEADLINE_SECONDS = 60
DISCONNECT_SECONDS = 5
INVENTORY = text("""
    SELECT (SELECT count(*) FROM clientlaunch.initiations),
           (SELECT count(*) FROM clientlaunch.contract_revisions),
           (SELECT count(*) FROM clientlaunch.audit_events)
""")


def _read_only(session: Session | Connection) -> None:
    require(session.scalar(text("SHOW transaction_read_only")) == "on", "Expected a read-only transaction.")


def verify_sessions(engine: Engine, parameters: dict[str, str | None]) -> None:
    opened = 0

    @event.listens_for(engine, "do_connect")
    def limit_connections(_dialect, _record, _args, _params):
        nonlocal opened
        require(opened < 2, "The diagnostic connection budget was exhausted.")
        opened += 1

    @event.listens_for(engine, "connect", insert=True)
    def configure_read_only(driver, _record):
        driver.read_only = True
        driver.autocommit = True
        try:
            driver.execute("SET default_transaction_read_only TO on")
            driver.execute("SET statement_timeout TO '5s'")
            driver.execute("SET lock_timeout TO '3s'")
            driver.execute("SET idle_in_transaction_session_timeout TO '8s'")
        finally:
            driver.autocommit = False

    def verified_pid(connection):
        with connection.begin():
            bootstrap.verify_session(connection.connection.driver_connection, parameters, bootstrap.RUNTIME)
            _read_only(connection)
            return connection.scalar(text("SELECT pg_catalog.pg_backend_pid()"))

    def owns_after_commit(connection, pid):
        require(not connection.in_transaction(), "A SQL transaction remained open.")
        with connection.begin():
            _read_only(connection)
            require(_owns_runner_lock(connection, pid), "The original backend did not retain the runner lock.")

    def empty_contract_tables(connection):
        with connection.begin():
            _read_only(connection)
            require(connection.execute(INVENTORY).one() == (0, 0, 0), "Contract tables must remain empty.")

    with engine.connect() as owner, engine.connect() as contender:
        owner_pid, contender_pid = verified_pid(owner), verified_pid(contender)
        require(owner_pid != contender_pid, "The runtime sessions did not use distinct PostgreSQL backends.")
        empty_contract_tables(contender)
        print("Two distinct runtime PostgreSQL sessions passed both TLS checks.", flush=True)

        with _runner_lock(owner, _read_only) as pid:
            require(pid == owner_pid, "Owner backend changed during acquisition.")
            owns_after_commit(owner, owner_pid)
            try:
                with _runner_lock(contender, _read_only):
                    require(False, "Competing acquisition succeeded on an active lock.")
            except ContractError as error:
                if error.code != "execution_busy":
                    raise
            require(not owner.in_transaction(), "Owner transaction remained open before simulated I/O.")
            sleep(0.2)
            with contender.begin():
                _read_only(contender)
                require(contender.execute(text("""
                    SELECT state, xact_start IS NULL
                    FROM pg_catalog.pg_stat_activity WHERE pid=:pid AND usename=current_user
                """), {"pid": owner_pid}).one_or_none() == ("idle", True),
                        "The owner was not idle outside a SQL transaction.")
            owns_after_commit(owner, owner_pid)
        print("The owner retained its lock across commit and stayed idle outside a transaction. Contention was denied.", flush=True)

        with _runner_lock(contender, _read_only) as pid:
            require(pid == contender_pid, "Contender backend changed after normal release.")
            owns_after_commit(contender, contender_pid)
        print("Normal release let the second session acquire the lock while the original connection was still open.", flush=True)

        with _runner_lock(owner, _read_only) as pid:
            require(pid == owner_pid, "Owner backend changed before disconnection.")
            # This handle exists only in memory. No real actor, document, claim or initiation is created.
            synthetic = UUID(int=1)
            manager = ManagerContext(synthetic, synthetic, synthetic, "Synthetic", "manager", "Synthetic")
            source = ExtractionSource(ObjectIdentity(synthetic, synthetic, synthetic), "0" * 64, 1, 1, ManagerInputsV1())
            stale = ExtractionAdvance(owner, pid, manager, synthetic, synthetic, source)
            # Drop only our connection before the context can send an explicit unlock.
            owner.invalidate()
            owner.close()

        deadline = monotonic() + DISCONNECT_SECONDS
        while True:
            try:
                with _runner_lock(contender, _read_only) as pid:
                    require(pid == contender_pid, "Contender backend changed after owner disconnection.")
                    owns_after_commit(contender, contender_pid)
                    try:
                        stale.fail("execution_failed")
                    except ContractError as error:
                        require(error.code == "execution_session_lost", "The stale handle failed for the wrong reason.")
                    else:
                        require(False, "The disconnected execution handle was still usable.")
                break
            except ContractError as error:
                if error.code != "execution_busy":
                    raise
                require(monotonic() < deadline, "The owner's advisory lock did not release after disconnection.")
                sleep(0.2)
        empty_contract_tables(contender)
    require(owner.closed and contender.closed and opened == 2, "The diagnostic session lifecycle was incomplete.")
    print("Owner disconnection released the lock, the second backend acquired it, and the stale handle was rejected.")
    print("Both connections closed. Contract table counts remained zero.")
