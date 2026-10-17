import asyncio
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock, Mock, call

import pytest
import requests

from src.config import settings
from src.providers.base import FootballProvider
from src.providers.thesportsdb import SCOTTISH_PREMIERSHIP_TEAM_NAMES, TheSportsDBProvider
from src.teams.models import Team
from src.users import models as _user_models

pytestmark = pytest.mark.asyncio


def _response(status, data=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response.url = "https://www.thesportsdb.com/api/v1/json/123/searchteams.php?t=Motherwell"
    response._content = json.dumps(data or {}).encode()
    response.headers.update(headers or {})
    return response


@pytest.fixture
def api_mocks(monkeypatch):
    monkeypatch.setattr(settings, "thesportsdb_request_interval_seconds", 1.0)
    monkeypatch.setattr(settings, "thesportsdb_max_retries", 3)
    monkeypatch.setattr(settings, "thesportsdb_retry_delay_seconds", 10.0)
    get = Mock()
    sleep = AsyncMock()
    monkeypatch.setattr("src.providers.thesportsdb.requests.get", get)
    monkeypatch.setattr("src.providers.thesportsdb.asyncio.sleep", sleep)
    return get, sleep


async def test_requests_are_spaced_and_return_json(api_mocks):
    get, sleep = api_mocks
    get.return_value = _response(200, {"teams": [{"strTeam": "Motherwell"}]})
    provider = TheSportsDBProvider()

    first = await provider._get_json("searchteams.php", {"t": "Motherwell"})
    second = await provider._get_json("searchteams.php", {"t": "Celtic"})

    assert first == second == {"teams": [{"strTeam": "Motherwell"}]}
    assert get.call_count == 2
    assert sleep.await_args_list == [call(1.0), call(1.0)]


async def test_rate_limited_team_search_retries_and_returns_badge(api_mocks):
    get, sleep = api_mocks
    team = {"idTeam": "133640", "strTeam": "Motherwell", "strBadge": "https://example.com/badge.png"}
    get.side_effect = [_response(429), _response(200, {"teams": [team]})]

    result = await TheSportsDBProvider()._search_team("Motherwell", require_exact=True)

    assert result == team
    assert get.call_count == 2
    assert sleep.await_args_list == [call(1.0), call(10.0), call(1.0)]


@pytest.mark.parametrize("header,delay", [("37", 37.0), ("invalid", 10.0), ("-1", 10.0)])
async def test_retry_after_seconds_and_invalid_headers(api_mocks, header, delay):
    get, sleep = api_mocks
    get.side_effect = [_response(429, headers={"Retry-After": header}), _response(200)]

    await TheSportsDBProvider()._get_json("searchteams.php", {"t": "Motherwell"})

    assert sleep.await_args_list == [call(1.0), call(delay), call(1.0)]


async def test_retry_after_http_date(api_mocks):
    get, sleep = api_mocks
    retry_at = datetime.now(timezone.utc) + timedelta(minutes=2)
    get.side_effect = [
        _response(429, headers={"Retry-After": format_datetime(retry_at, usegmt=True)}),
        _response(200),
    ]

    await TheSportsDBProvider()._get_json("searchteams.php", {"t": "Motherwell"})

    assert sleep.await_count == 3
    assert 115 < sleep.await_args_list[1].args[0] <= 120


async def test_persistent_rate_limit_raises_after_bounded_retries(api_mocks):
    get, sleep = api_mocks
    get.return_value = _response(429)

    with pytest.raises(requests.HTTPError) as exc_info:
        await TheSportsDBProvider()._get_json("searchteams.php", {"t": "Motherwell"})

    assert exc_info.value.response.status_code == 429
    assert get.call_count == 4
    assert sleep.await_args_list == [call(1.0), call(10.0), call(1.0), call(20.0), call(1.0), call(40.0), call(1.0)]


@pytest.mark.parametrize("status", [403, 500])
async def test_other_http_errors_are_not_retried(api_mocks, status):
    get, sleep = api_mocks
    get.return_value = _response(status)

    with pytest.raises(requests.HTTPError):
        await TheSportsDBProvider()._get_json("searchteams.php", {"t": "Motherwell"})

    assert get.call_count == 1
    sleep.assert_awaited_once_with(1.0)


async def test_retries_can_be_disabled(api_mocks, monkeypatch):
    get, sleep = api_mocks
    monkeypatch.setattr(settings, "thesportsdb_max_retries", 0)
    get.return_value = _response(429)

    with pytest.raises(requests.HTTPError):
        await TheSportsDBProvider()._get_json("searchteams.php", {"t": "Motherwell"})

    assert get.call_count == 1
    sleep.assert_awaited_once_with(1.0)


@pytest.mark.parametrize("complete_roster", [True, False])
async def test_updates_reuse_complete_stored_roster(api_mocks, monkeypatch, complete_roster):
    get, _sleep = api_mocks
    provider = TheSportsDBProvider()
    names = SCOTTISH_PREMIERSHIP_TEAM_NAMES if complete_roster else SCOTTISH_PREMIERSHIP_TEAM_NAMES[:-1]
    teams = [
        Team(
            name=name,
            tournament_id=2,
            external_provider="thesportsdb",
            external_id=str(index + 1),
            image_url=f"https://example.com/{index}.png",
        )
        for index, name in enumerate(names)
    ]
    result = Mock()
    result.scalars.return_value.all.return_value = teams
    db = Mock()
    db.execute = AsyncMock(return_value=result)
    monkeypatch.setattr(provider, "_tournament_ids", AsyncMock(return_value=[2]))
    update = AsyncMock()
    monkeypatch.setattr(FootballProvider, "update_competition", update)

    await provider.update_competition(db, "4330")

    update.assert_awaited_once_with(db, "4330")
    if complete_roster:
        reused = await provider.fetch_teams("4330")
        assert {team.name for team in reused} == set(SCOTTISH_PREMIERSHIP_TEAM_NAMES)
        assert {team.external_id for team in reused} == {str(index + 1) for index in range(12)}
        assert all(team.image_url for team in reused)
        get.assert_not_called()
    else:
        assert "4330" not in provider._league_team_cache


async def test_other_competitions_keep_the_existing_update_flow(api_mocks, monkeypatch):
    provider = TheSportsDBProvider()
    db = Mock()
    update = AsyncMock()
    monkeypatch.setattr(FootballProvider, "update_competition", update)

    await provider.update_competition(db, "4714")

    db.execute.assert_not_called()
    update.assert_awaited_once_with(db, "4714")
    assert not provider._league_team_cache


async def test_concurrent_requests_on_provider_are_serialized(api_mocks, monkeypatch):
    get, _sleep = api_mocks
    get.return_value = _response(200)
    provider = TheSportsDBProvider()
    requests_started = []

    async def record_request(function, *args, **kwargs):
        assert not requests_started
        requests_started.append(True)
        try:
            await original_sleep(0)
            return function(*args, **kwargs)
        finally:
            requests_started.pop()

    original_sleep = asyncio.tasks.sleep
    monkeypatch.setattr("src.providers.thesportsdb.asyncio.to_thread", record_request)
    await asyncio.gather(
        provider._get_json("searchteams.php", {"t": "Motherwell"}),
        provider._get_json("searchteams.php", {"t": "Celtic"}),
    )

    assert get.call_count == 2
