"""Admins get one 'sale' notification per logged sale. Local Postgres, rolled back."""
import uuid
from types import SimpleNamespace

import pytest

from app.models.notification import Notification
from app.notifications.service import notify_sale_admins


@pytest.fixture
def e():
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.core.database import engine
    from app.models.tenant import Tenant
    from app.models.user import User

    try:
        conn = engine.connect()
        conn.execute(text("select 1 from notifications limit 1"))
        conn.rollback()
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"local Postgres not available: {exc}")
    trans = conn.begin()
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    tenant = Tenant(name="sale-notify-test")
    db.add(tenant)
    db.flush()

    def user(role, status="active"):
        u = User(tenant_id=tenant.id, email=f"{uuid.uuid4().hex[:8]}@t.test", password_hash="x",
                 first_name="A", last_name="T", role=role, status=status)
        db.add(u)
        db.commit()
        return u

    try:
        yield db, str(tenant.id), user
    finally:
        db.close()
        trans.rollback()
        conn.close()


def _deal(app_id=None):
    return SimpleNamespace(id=uuid.uuid4(), application_id=app_id,
                           customer_name="Jane Doe", carrier="Oscar")


def test_admins_notified_not_agents_or_the_seller(e):
    db, tid, user = e
    boss, head, seller_admin = user("super_admin"), user("head"), user("super_admin")
    agent, gone = user("agent"), user("super_admin", status="inactive")
    got = set(notify_sale_admins(db, tid, _deal(), agent_name="Sam Seller",
                                 exclude_user_id=str(seller_admin.id)))
    assert got == {str(boss.id), str(head.id)}
    n = db.query(Notification).filter(Notification.user_id == boss.id).one()
    assert (n.type, n.title, n.body) == ("sale", "New sale: Sam Seller", "Jane Doe · Oscar")
    assert not db.query(Notification).filter(Notification.user_id.in_([agent.id, gone.id])).count()


def test_household_is_one_notification(e):
    db, tid, user = e
    boss = user("super_admin")
    app_id = uuid.uuid4()
    assert notify_sale_admins(db, tid, _deal(app_id), agent_name="Sam") == [str(boss.id)]
    assert notify_sale_admins(db, tid, _deal(app_id), agent_name="Sam") == []   # 2nd person
    assert db.query(Notification).filter(Notification.user_id == boss.id).count() == 1
