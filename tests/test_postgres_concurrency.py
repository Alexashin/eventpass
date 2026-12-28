"""Transactional invariants against migrated PostgreSQL, never a production DB."""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.models import AuditLog, Purchase, PurchaseStatus, Ticket, TicketSource, TicketStatus, User, UserRole
from app.services.purchases import PurchaseAlreadyProcessed, approve_purchase, reject_purchase
from app.services.tickets import create_ticket, use_ticket

pytestmark = pytest.mark.postgres
ROOT = Path(__file__).resolve().parents[1]
CONTENDERS = 8


def _test_url():
    value = os.getenv("EVENTPASS_TEST_POSTGRES_URL")
    if not value:
        if os.getenv("EVENTPASS_REQUIRE_POSTGRES") == "1":
            pytest.fail("EVENTPASS_TEST_POSTGRES_URL is required for this run")
        pytest.skip("Set EVENTPASS_TEST_POSTGRES_URL for the isolated PostgreSQL suite")
    try:
        url = make_url(value)
    except ArgumentError:
        pytest.fail("Invalid PostgreSQL test URL", pytrace=False)
    # Test-specific variable, explicit database name, local connection only. Never
    # fall back to app DATABASE_URL or accept a remote / production address.
    if url.drivername != "postgresql+psycopg2" or url.database != "eventpass_test":
        pytest.fail("Use postgresql+psycopg2 and dedicated database eventpass_test")
    if set(url.query) - {"host", "port"} or (url.host and "host" in url.query) or isinstance(url.query.get("port"), tuple):
        pytest.fail("Unsupported PostgreSQL test connection options")
    host = url.host or url.query.get("host")
    if not isinstance(host, str) or not (host in {"localhost", "127.0.0.1", "::1"} or host.startswith("/")):
        pytest.fail("PostgreSQL test connection must use loopback or a Unix socket")
    if "," in host:
        pytest.fail("Multiple PostgreSQL hosts are not allowed in tests")
    return url


@pytest.fixture
def pg_sessions():
    url = _test_url()
    schema = f"eventpass_test_{uuid4().hex}"  # generated locally, not user input
    admin = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 5})
    scoped = None
    created = False
    try:
        with admin.begin() as connection:
            assert connection.scalar(text("select current_database()")) == "eventpass_test"
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        created = True
        scoped = create_engine(
            url,
            pool_size=CONTENDERS,
            max_overflow=0,
            pool_timeout=10,
            connect_args={
                "connect_timeout": 5,
                "options": f"-csearch_path={schema} -cstatement_timeout=15000 -clock_timeout=10000",
            },
        )
        with scoped.connect() as connection:
            config = Config(str(ROOT / "alembic.ini"))
            config.set_main_option("script_location", str(ROOT / "alembic"))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            assert connection.scalar(text("select current_schema()")) == schema
            assert connection.scalar(text("select version_num from alembic_version")) == ScriptDirectory.from_config(config).get_current_head()
        yield sessionmaker(bind=scoped, autoflush=False, expire_on_commit=False)
    finally:
        if scoped is not None:
            scoped.dispose()
        if created:
            with admin.begin() as connection:
                connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


def _actors(db, n, role):
    users = [User(username=f"test-actor-{i}", password_hash="synthetic-not-for-login", role=role) for i in range(n)]
    db.add_all(users)
    db.commit()
    return [user.id for user in users]


def _purchase(db):
    purchase = Purchase(
        guest_name="Synthetic test guest",
        telegram_user_id="123",
        receipt_path="synthetic-receipt.jpg",
        receipt_sha256="0" * 64,
        status=PurchaseStatus.PENDING,
    )
    db.add(purchase)
    db.commit()
    return purchase.id


def _race(n, worker):
    barrier = Barrier(n, timeout=10)
    with ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(worker, i, barrier) for i in range(n)]
        results = [f.result(timeout=25) for f in futures]
    # All contenders really held separate PostgreSQL connections at the barrier.
    assert len({pid for pid, _ in results}) == n
    return [result for _, result in results]


def _audits(db, action, entity_id):
    return db.scalars(select(AuditLog).where(AuditLog.action == action, AuditLog.entity_id == str(entity_id))).all()


def test_simultaneous_redemption_has_one_winner(pg_sessions):
    with pg_sessions() as db:
        actors = _actors(db, CONTENDERS, UserRole.CONTROLLER)
        ticket_id = create_ticket(db, "Synthetic guest", TicketSource.MANUAL).id

    def worker(i, barrier):
        with pg_sessions() as db:
            actor = db.get(User, actors[i])
            ticket = db.get(Ticket, ticket_id)
            assert ticket.status == TicketStatus.ACTIVE
            pid = db.scalar(text("select pg_backend_pid()"))
            barrier.wait()
            return pid, actor.id if use_ticket(db, ticket, actor) else None

    winners = [actor for actor in _race(CONTENDERS, worker) if actor is not None]
    assert len(winners) == 1
    with pg_sessions() as db:
        ticket = db.get(Ticket, ticket_id)
        assert ticket.status == TicketStatus.USED
        assert ticket.used_at is not None
        assert ticket.used_by_user_id == winners[0]
        audit = _audits(db, "ticket.used", ticket_id)
        assert len(audit) == 1 and audit[0].actor_user_id == winners[0]


def test_simultaneous_approval_issues_exactly_one_ticket(pg_sessions):
    with pg_sessions() as db:
        actors = _actors(db, CONTENDERS, UserRole.ADMIN)
        purchase_id = _purchase(db)

    def worker(i, barrier):
        with pg_sessions() as db:
            actor = db.get(User, actors[i])
            pid = db.scalar(text("select pg_backend_pid()"))
            barrier.wait()
            try:
                _, ticket = approve_purchase(db, purchase_id, actor=actor)
                return pid, (actor.id, ticket.id)
            except PurchaseAlreadyProcessed:
                db.rollback()
                return pid, None

    winners = [result for result in _race(CONTENDERS, worker) if result is not None]
    assert len(winners) == 1
    actor_id, ticket_id = winners[0]
    with pg_sessions() as db:
        purchase = db.get(Purchase, purchase_id)
        assert purchase.status == PurchaseStatus.APPROVED and purchase.decided_at is not None
        tickets = db.scalars(select(Ticket).where(Ticket.purchase_id == purchase_id)).all()
        assert len(tickets) == 1 and tickets[0].id == ticket_id
        assert tickets[0].source == TicketSource.TELEGRAM
        approvals = _audits(db, "purchase.approved", purchase_id)
        creations = _audits(db, "ticket.created", ticket_id)
        assert len(approvals) == len(creations) == 1
        assert approvals[0].actor_user_id == creations[0].actor_user_id == actor_id


@pytest.mark.parametrize("second_action", ["approve", "reject"])
def test_competing_decisions_one_winner_even_with_cached_purchase(pg_sessions, second_action):
    with pg_sessions() as db:
        actors = _actors(db, 2, UserRole.ADMIN)
        purchase_id = _purchase(db)

    def worker(i, barrier):
        with pg_sessions() as db:
            actor = db.get(User, actors[i])
            # Both sessions saw pending before the race; keep the object loaded
            # to exercise SQLAlchemy identity-map freshness after SELECT FOR UPDATE.
            cached = db.get(Purchase, purchase_id)
            assert cached.status == PurchaseStatus.PENDING
            pid = db.scalar(text("select pg_backend_pid()"))
            barrier.wait()
            try:
                if i == 0 or second_action == "approve":
                    approve_purchase(db, purchase_id, actor=actor)
                    return pid, (PurchaseStatus.APPROVED, actor.id)
                reject_purchase(db, purchase_id, actor=actor)
                return pid, (PurchaseStatus.REJECTED, actor.id)
            except PurchaseAlreadyProcessed:
                db.rollback()
                return pid, None

    decisions = [result for result in _race(2, worker) if result is not None]
    assert len(decisions) == 1
    status, actor_id = decisions[0]
    with pg_sessions() as db:
        purchase = db.get(Purchase, purchase_id)
        assert purchase.status == status and purchase.decided_at is not None
        tickets = db.scalars(select(Ticket).where(Ticket.purchase_id == purchase_id)).all()
        approvals = _audits(db, "purchase.approved", purchase_id)
        rejections = _audits(db, "purchase.rejected", purchase_id)
        assert len(approvals) + len(rejections) == 1
        if status == PurchaseStatus.APPROVED:
            assert len(tickets) == len(approvals) == 1
            assert approvals[0].actor_user_id == actor_id
        else:
            assert not tickets and len(rejections) == 1
            assert rejections[0].actor_user_id == actor_id


def test_database_unique_purchase_constraint_is_last_line_of_defence(pg_sessions):
    with pg_sessions() as db:
        actor = db.get(User, _actors(db, 1, UserRole.ADMIN)[0])
        purchase_id = _purchase(db)
        _, created = approve_purchase(db, purchase_id, actor=actor)
        ticket_id = created.id
        # Bypass the service guard deliberately: the migrated DB schema still
        # enforces one ticket per purchase.
        with pytest.raises(IntegrityError):
            create_ticket(db, "Synthetic duplicate", TicketSource.TELEGRAM, purchase_id=purchase_id)
        db.rollback()
        tickets = db.scalars(select(Ticket).where(Ticket.purchase_id == purchase_id)).all()
        assert len(tickets) == 1 and tickets[0].id == ticket_id
        assert len(_audits(db, "ticket.created", ticket_id)) == 1
