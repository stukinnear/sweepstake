from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from src.matches.models import Match
from sqlalchemy.ext.asyncio import async_sessionmaker
from src.predictions.models import PredictMatch
from src.providers.football_data_org import FootballDataOrgProvider
from src.providers.models import ProviderMatch
from src.providers.thesportsdb import TheSportsDBProvider

pytestmark = pytest.mark.asyncio


async def test_default_match_status_is_unprotected(client_user_1):
    tournament = (await client_user_1.post("/tournament", json={"name": "League"})).json()
    response = await client_user_1.post("/match", json={
        "tournament_id": tournament["id"],
        "start_datetime": "2026-12-13T12:00:00Z",
    })

    assert response.status_code == 201
    assert response.json()["status_override"] is None
    assert response.json()["provider_status"] is None
    assert response.json()["status"] == "TIMED"


@pytest.mark.parametrize("override", ["POSTPONED", "CANCELLED", "SUSPENDED"])
async def test_create_match_accepts_protected_status(client_user_1, override):
    tournament = (await client_user_1.post("/tournament", json={"name": "League"})).json()
    response = await client_user_1.post("/match", json={
        "tournament_id": tournament["id"],
        "start_datetime": "2026-12-13T12:00:00Z",
        "external_provider": "thesportsdb",
        "status_override": override,
    })

    assert response.status_code == 201
    assert response.json()["status"] == override
    assert response.json()["status_override"] == override
    assert response.json()["provider_status"] == "TIMED"
    read = await client_user_1.get(f"/match/{response.json()['id']}")
    assert read.json()["status_override"] == override


@pytest.mark.parametrize("override", ["TIMED", "FINISHED", "not-a-status"])
async def test_override_validation_on_create_and_update(client_user_1, override):
    tournament = (await client_user_1.post("/tournament", json={"name": "League"})).json()
    payload = {"tournament_id": tournament["id"], "start_datetime": "2026-12-13T12:00:00Z"}
    invalid = await client_user_1.post("/match", json={**payload, "status_override": override})
    assert invalid.status_code == 422
    created = await client_user_1.post("/match", json=payload)
    invalid = await client_user_1.patch(f"/match/{created.json()['id']}", json={"status_override": override})
    assert invalid.status_code == 422


async def test_non_admin_cannot_override_status(client_user_1, client_user_2):
    tournament = (await client_user_1.post("/tournament", json={"name": "League"})).json()
    created = await client_user_1.post("/match", json={
        "tournament_id": tournament["id"], "start_datetime": "2026-12-13T12:00:00Z",
    })
    response = await client_user_2.patch(f"/match/{created.json()['id']}", json={"status_override": "POSTPONED"})
    assert response.status_code == 403


async def test_existing_fixture_without_provider_status_can_be_protected(client_user_1, db_session):
    tournament = (await client_user_1.post("/tournament", json={"name": "League"})).json()
    created = await client_user_1.post("/match", json={
        "tournament_id": tournament["id"], "start_datetime": "2026-12-13T12:00:00Z",
        "external_provider": "thesportsdb",
    })
    match = await db_session.get(Match, created.json()["id"])
    match.provider_status = None
    await db_session.commit()

    protected = await client_user_1.patch(f"/match/{match.id}", json={"status_override": "POSTPONED"})
    assert protected.json()["status"] == "POSTPONED"
    assert protected.json()["provider_status"] == "TIMED"
    cleared = await client_user_1.patch(f"/match/{match.id}", json={"status_override": None})
    assert cleared.json()["status"] == "TIMED"


async def test_protected_fixture_does_not_trigger_reminders(client_user_1, db_session, monkeypatch):
    from src.scheduler import _send_upcoming_match_reminders

    tournament = (await client_user_1.post("/tournament", json={"name": "League"})).json()
    await client_user_1.post("/match", json={
        "tournament_id": tournament["id"],
        "start_datetime": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "external_provider": "thesportsdb", "status_override": "POSTPONED",
    })
    send = AsyncMock()
    monkeypatch.setattr("src.emails.upcoming_matches_email.send_upcoming_matches_email", send)
    monkeypatch.setattr("src.database.AsyncSessionLocal", async_sessionmaker(db_session.bind, expire_on_commit=False))

    await _send_upcoming_match_reminders()

    send.assert_not_awaited()


@pytest.mark.parametrize("provider_id,competition_id,provider_class", [
    ("thesportsdb", "4330", TheSportsDBProvider),
    ("football-data-org", "2000", FootballDataOrgProvider),
])
async def test_override_survives_import_and_can_be_cleared(
    client_user_1, db_session, monkeypatch, tmp_path, provider_id, competition_id, provider_class,
):
    tournament = (await client_user_1.post("/tournament", json={"name": "League"})).json()
    linked = await client_user_1.patch(f"/tournament/{tournament['id']}", json={
        "external_provider": provider_id, "external_id": competition_id,
    })
    assert linked.status_code == 200
    start = datetime.now(timezone.utc) + timedelta(days=2)
    created = await client_user_1.post("/match", json={
        "tournament_id": tournament["id"], "start_datetime": start.isoformat(),
        "external_provider": provider_id, "external_id": "2494515",
    })
    match_id = created.json()["id"]
    prediction = PredictMatch(match_id=match_id, user_id=1, home_score=2, away_score=1, points_earned=5)
    db_session.add(prediction)
    await db_session.commit()
    protected = await client_user_1.patch(f"/match/{match_id}", json={"status_override": "POSTPONED"})
    assert protected.status_code == 200
    assert protected.json()["status"] == "POSTPONED"
    assert protected.json()["provider_status"] == "TIMED"
    await db_session.refresh(prediction)
    assert prediction.points_earned is None

    provider = provider_class()
    monkeypatch.setattr("src.providers.base._DATA_DIR", tmp_path)
    monkeypatch.setattr(provider, "fetch_teams", AsyncMock(return_value=[]))
    for status in ("TIMED", "FINISHED"):
        incoming = ProviderMatch(
            external_id="2494515", start_datetime=start + timedelta(days=14),
            status=status, home_goals=2, away_goals=1,
        )
        monkeypatch.setattr(provider, "fetch_matches", AsyncMock(return_value=({"status": status}, [incoming])))
        await provider.update_competition(db_session, competition_id)
        updated = (await client_user_1.get(f"/match/{match_id}")).json()
        assert updated["status"] == "POSTPONED"
        assert updated["status_override"] == "POSTPONED"
        assert updated["provider_status"] == status
        assert datetime.fromisoformat(updated["start_datetime"]).replace(tzinfo=timezone.utc) == incoming.start_datetime
        assert updated["home_goals"] == 2
        await db_session.refresh(prediction)
        assert prediction.points_earned is None
        assert (prediction.home_score, prediction.away_score) == (2, 1)

    unrelated = await client_user_1.patch(f"/match/{match_id}", json={"tv_channel": "BBC"})
    assert unrelated.json()["status_override"] == "POSTPONED"
    cleared = await client_user_1.patch(f"/match/{match_id}", json={"status_override": None})
    assert cleared.status_code == 200
    assert cleared.json()["status_override"] is None
    assert cleared.json()["status"] == "FINISHED"
    await db_session.refresh(prediction)
    assert prediction.points_earned == tournament["match_score_points"]
    stored = await db_session.get(Match, match_id)
    assert stored.provider_status == "FINISHED"
