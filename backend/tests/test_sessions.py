from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from src.users.crud import create_session, delete_old_sessions, rotate_session
from src.users.models import Session


def test_session_default_timestamp_uses_utc():
    session = Session(id="default-session", user_id=1)

    assert session.created_at.tzinfo is not None
    assert session.created_at.utcoffset() == timedelta(0)
    assert session.last_refresh is None


@pytest.mark.asyncio
async def test_create_session_uses_utc(db_session):
    before = datetime.now(timezone.utc)

    session = await create_session(db_session, 1, "new-session")

    assert session.created_at.tzinfo is not None
    assert before <= session.created_at <= datetime.now(timezone.utc)
    assert session.revoked is False


@pytest.mark.asyncio
async def test_rotate_session_preserves_utc_timestamp(db_session):
    await create_session(db_session, 1, "old-session")

    new = await rotate_session(db_session, "old-session", 1, "rotated-session")

    assert new.created_at.tzinfo is not None
    assert new.created_at.utcoffset() == timedelta(0)
    assert new.revoked is False
    old = await db_session.get(Session, "old-session")
    assert old.revoked is True


@pytest.mark.asyncio
async def test_cleanup_removes_only_expired_sessions(db_session):
    now = datetime.now(timezone.utc)
    for session_id, days, revoked in [
        ("old-revoked", 31, True),
        ("old-active", 91, False),
        ("very-old-revoked", 91, True),
        ("recent-revoked", 1, True),
        ("active-within-lifetime", 31, False),
    ]:
        db_session.add(Session(
            id=session_id,
            user_id=1,
            created_at=now - timedelta(days=days),
            revoked=revoked,
        ))
    await db_session.commit()

    removed = await delete_old_sessions(db_session)

    assert removed == 3
    remaining = (await db_session.execute(select(Session.id))).scalars().all()
    assert set(remaining) == {"recent-revoked", "active-within-lifetime"}
