import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests
from aiocache import cached
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.logging_config import get_logger
from src.providers.base import FootballProvider
from src.providers.models import ProviderCompetition, ProviderMatch, ProviderTeam
from src.teams import models as team_models
from src.tournaments import models as tournament_models

logger = get_logger(__name__)

SCOTTISH_PREMIERSHIP_TEAM_NAMES = [
    "Aberdeen",
    "Celtic",
    "Dundee",
    "Dundee United",
    "Falkirk",
    "Heart of Midlothian",
    "Hibernian",
    "Kilmarnock",
    "Motherwell",
    "Rangers",
    "St Johnstone",
    "St Mirren",
]
SCOTTISH_PREMIERSHIP_TEAM_NAME_SET = {
    team_name.casefold() for team_name in SCOTTISH_PREMIERSHIP_TEAM_NAMES
}


class TheSportsDBProvider(FootballProvider):
    provider_id = "thesportsdb"
    competition_format = tournament_models.CompetitionFormat.league

    def __init__(self) -> None:
        self._team_cache: dict[str, dict | None] = {}
        self._league_team_cache: dict[str, list[ProviderTeam]] = {}
        self._request_lock = asyncio.Lock()

    @cached(ttl=60 * 60)
    async def list_competitions(self) -> list[ProviderCompetition]:
        return [
            ProviderCompetition(
                id=str(settings.thesportsdb_league_id),
                name=f"Scottish Premiership / Scottish Premier League ({settings.thesportsdb_season})",
                area="Scotland",
                current_season_start=settings.thesportsdb_season.split("-")[0],
                current_season_end=settings.thesportsdb_season.split("-")[-1],
                provider=self.provider_id,
            )
        ]

    async def fetch_matches(self, competition_id: str) -> tuple[dict, list[ProviderMatch]]:
        data = await self._get_json(
            "eventsseason.php",
            {"id": competition_id, "s": settings.thesportsdb_season},
        )
        events = data.get("events") or []
        provider_teams: list[ProviderTeam] | None = None
        if str(competition_id) == "4330":
            provider_teams = await self.fetch_teams(competition_id)
            events = self._merge_events(
                events,
                await self._fetch_scottish_premiership_supplemental_events(competition_id, events, provider_teams),
            )
            events = self._merge_events(events, await self._fetch_near_term_event_details(events))
            data = {**data, "events": events}
        team_ids = {event.get("idHomeTeam") for event in events if event.get("idHomeTeam")}
        team_ids.update(event.get("idAwayTeam") for event in events if event.get("idAwayTeam"))
        teams = await self._fetch_teams(team_ids, self._provider_team_records(provider_teams or []))
        await self._fill_missing_teams_from_names(events, teams)
        return data, [self._normalize_match(event, teams) for event in events if event.get("idEvent")]

    async def fetch_teams(self, competition_id: str) -> list[ProviderTeam]:
        if competition_id in self._league_team_cache:
            return self._league_team_cache[competition_id]
        data = await self._get_json("lookup_all_teams.php", {"id": competition_id})
        teams = data.get("teams") or []
        if not teams:
            teams = await self._search_league_teams()
        if str(competition_id) == "4330":
            teams = await self._ensure_scottish_premiership_teams(teams)
        provider_teams = [
            self._normalize_team_record(team)
            for team in teams
            if team.get("idTeam") and team.get("strTeam")
        ]
        logger.info(
            "TheSportsDB league teams id=%s teams=%s teams_with_images=%s",
            competition_id,
            len(provider_teams),
            sum(1 for team in provider_teams if team.image_url),
        )
        self._league_team_cache[competition_id] = provider_teams
        return provider_teams

    def expected_team_names(self, competition_id: str) -> set[str] | None:
        if str(competition_id) == "4330":
            return SCOTTISH_PREMIERSHIP_TEAM_NAME_SET
        return None

    async def update_competition(self, db: AsyncSession, competition_id: str) -> None:
        if str(competition_id) == "4330":
            tournament_ids = await self._tournament_ids(db, competition_id)
            result = await db.execute(
                select(team_models.Team)
                .where(team_models.Team.tournament_id.in_(tournament_ids))
                .where(team_models.Team.external_provider == self.provider_id)
                .where(team_models.Team.external_id.is_not(None))
            )
            stored_teams: dict[str, ProviderTeam] = {}
            for team in result.scalars().all():
                name = team.name.casefold()
                if name not in SCOTTISH_PREMIERSHIP_TEAM_NAME_SET or not team.external_id:
                    continue
                if name not in stored_teams or (team.image_url and not stored_teams[name].image_url):
                    stored_teams[name] = ProviderTeam(
                        external_id=team.external_id,
                        name=team.name,
                        iso_code=team.iso_code,
                        image_url=team.image_url,
                    )
            if stored_teams.keys() == SCOTTISH_PREMIERSHIP_TEAM_NAME_SET:
                self._league_team_cache[competition_id] = list(stored_teams.values())
                logger.info("TheSportsDB reusing stored league teams league=%s teams=%s", competition_id, len(stored_teams))
        await super().update_competition(db, competition_id)

    async def _search_league_teams(self) -> list[dict]:
        league_names = ["Scottish Premiership", "Scottish Premier League"]
        for league_name in league_names:
            data = await self._get_json("search_all_teams.php", {"l": league_name})
            teams = data.get("teams") or []
            if teams:
                logger.info("TheSportsDB search_all_teams league=%r teams=%s", league_name, len(teams))
                return teams
        return []

    async def _ensure_scottish_premiership_teams(self, teams: list[dict]) -> list[dict]:
        teams_by_name = {
            (team.get("strTeam") or "").casefold(): team
            for team in teams
            if (team.get("strTeam") or "").casefold() in SCOTTISH_PREMIERSHIP_TEAM_NAME_SET
        }
        for team_name in SCOTTISH_PREMIERSHIP_TEAM_NAMES:
            if team_name.casefold() in teams_by_name:
                continue
            team = await self._search_team(team_name, require_exact=True)
            if team and team.get("strTeam"):
                teams_by_name[team["strTeam"].casefold()] = team
                logger.info(
                    "TheSportsDB added missing Scottish Premiership team name=%r matched=%r badge=%s logo=%s",
                    team_name,
                    team.get("strTeam"),
                    bool(team.get("strBadge")),
                    bool(team.get("strLogo")),
                )
        return list(teams_by_name.values())

    async def _fetch_scottish_premiership_supplemental_events(
        self,
        competition_id: str,
        season_events: list[dict],
        provider_teams: list[ProviderTeam],
    ) -> list[dict]:
        supplemental_events = []
        supplemental_events.extend(await self._fetch_scottish_premiership_league_events(competition_id))
        supplemental_events.extend(await self._fetch_scottish_premiership_team_events(competition_id, season_events, provider_teams))
        return self._merge_events([], supplemental_events)

    async def _fetch_scottish_premiership_league_events(self, competition_id: str) -> list[dict]:
        league_events: list[dict] = []
        for endpoint in ("eventsnextleague.php", "eventspastleague.php"):
            try:
                data = await self._get_json(endpoint, {"id": competition_id})
            except requests.HTTPError as exc:
                logger.warning(
                    "TheSportsDB supplemental league events skipped endpoint=%s league=%s error=%s",
                    endpoint,
                    competition_id,
                    exc,
                )
                continue
            for event in data.get("events") or []:
                if self._is_competition_event(event, competition_id):
                    league_events.append(event)
        logger.info(
            "TheSportsDB supplemental league events league=%s events=%s",
            competition_id,
            len(league_events),
        )
        return league_events

    async def _fetch_scottish_premiership_team_events(
        self,
        competition_id: str,
        _season_events: list[dict],
        provider_teams: list[ProviderTeam],
    ) -> list[dict]:
        team_events: list[dict] = []
        teams_to_check = [
            team for team in provider_teams
            if team.external_id
        ]
        for team in teams_to_check:
            if not team.external_id:
                continue
            try:
                data = await self._get_json("eventsnext.php", {"id": team.external_id})
            except requests.HTTPError as exc:
                logger.warning(
                    "TheSportsDB supplemental team events skipped team_id=%s name=%r error=%s",
                    team.external_id,
                    team.name,
                    exc,
                )
                continue
            for event in data.get("events") or []:
                if self._is_competition_event(event, competition_id):
                    team_events.append(event)
        logger.info(
            "TheSportsDB supplemental team events league=%s checked_teams=%s events=%s",
            competition_id,
            len(teams_to_check),
            len(team_events),
        )
        return team_events

    def _is_competition_event(self, event: dict, competition_id: str) -> bool:
        if str(event.get("idLeague")) != str(competition_id):
            return False
        season = event.get("strSeason")
        return season in (None, "", settings.thesportsdb_season)

    def _merge_events(self, primary_events: list[dict], supplemental_events: list[dict]) -> list[dict]:
        events_by_id: dict[str, dict] = {}
        for event in primary_events + supplemental_events:
            event_id = event.get("idEvent")
            if not event_id:
                continue
            if event_id not in events_by_id:
                events_by_id[event_id] = event
                continue
            events_by_id[event_id] = {
                **events_by_id[event_id],
                **{key: value for key, value in event.items() if value not in (None, "")},
            }
        return sorted(events_by_id.values(), key=lambda event: (
            event.get("strTimestamp") or "",
            event.get("dateEvent") or "",
            event.get("strTime") or "",
            event.get("idEvent") or "",
        ))

    async def _fetch_near_term_event_details(self, events: list[dict]) -> list[dict]:
        now = datetime.now(timezone.utc)
        window_start = now - timedelta(days=2)
        window_end = now + timedelta(days=14)
        candidates = []
        for event in events:
            event_id = event.get("idEvent")
            if not event_id or self._status(event) == "FINISHED":
                continue
            start_datetime = self._parse_datetime(event)
            if window_start <= start_datetime <= window_end:
                candidates.append((start_datetime, event_id))

        detailed_events: list[dict] = []
        for _start_datetime, event_id in sorted(candidates)[:12]:
            try:
                data = await self._get_json("lookupevent.php", {"id": event_id})
            except requests.HTTPError as exc:
                logger.warning("TheSportsDB lookupevent skipped id=%s error=%s", event_id, exc)
                continue
            event = (data.get("events") or [None])[0]
            if event:
                detailed_events.append(event)

        if detailed_events:
            logger.info("TheSportsDB near-term event details checked events=%s", len(detailed_events))
        return detailed_events

    def _provider_team_records(self, provider_teams: list[ProviderTeam]) -> dict[str, dict]:
        records = {}
        for team in provider_teams:
            if not team.external_id:
                continue
            records[team.external_id] = {
                "idTeam": team.external_id,
                "strTeam": team.name,
                "strTeamShort": team.iso_code,
                "strBadge": team.image_url,
            }
        return records

    async def _fetch_teams(self, team_ids: set[str], known_teams: dict[str, dict] | None = None) -> dict[str, dict]:
        teams: dict[str, dict] = dict(known_teams or {})
        for team_id in team_ids:
            if team_id in teams:
                continue
            if team_id in self._team_cache:
                team = self._team_cache[team_id]
                if team:
                    teams[team_id] = team
                continue
            try:
                data = await self._get_json("lookupteam.php", {"id": team_id})
            except requests.HTTPError as exc:
                logger.warning("TheSportsDB lookupteam skipped id=%s error=%s", team_id, exc)
                continue
            team = (data.get("teams") or [None])[0]
            self._team_cache[team_id] = team
            if team:
                teams[team_id] = team
            logger.info(
                "TheSportsDB lookupteam id=%s name=%r badge=%s logo=%s",
                team_id,
                team.get("strTeam") if team else None,
                bool(team and team.get("strBadge")),
                bool(team and team.get("strLogo")),
            )
        return teams

    async def _fill_missing_teams_from_names(self, events: list[dict], teams: dict[str, dict]) -> None:
        for event in events:
            for side in ("Home", "Away"):
                team_id = event.get(f"id{side}Team")
                team_name = event.get(f"str{side}Team")
                existing_team = teams.get(team_id) if team_id else None
                if not team_name or (existing_team and self._team_image(existing_team)):
                    continue
                try:
                    team = await self._search_team(team_name)
                except requests.HTTPError as exc:
                    logger.warning("TheSportsDB searchteams skipped name=%r error=%s", team_name, exc)
                    continue
                if not team:
                    logger.info("TheSportsDB searchteams name=%r found no team", team_name)
                    continue
                cache_key = str(team_id or team.get("idTeam") or team_name)
                teams[cache_key] = team
                if team_id:
                    teams[team_id] = team
                logger.info(
                    "TheSportsDB searchteams name=%r matched=%r badge=%s logo=%s",
                    team_name,
                    team.get("strTeam"),
                    bool(team.get("strBadge")),
                    bool(team.get("strLogo")),
                )

    async def _search_team(self, team_name: str, require_exact: bool = False) -> dict | None:
        cache_key = f"name:{team_name.lower()}:{require_exact}"
        if cache_key in self._team_cache:
            return self._team_cache[cache_key]
        data = await self._get_json("searchteams.php", {"t": team_name})
        teams = data.get("teams") or []
        exact_team = next(
            (
                team for team in teams
                if (team.get("strTeam") or "").casefold() == team_name.casefold()
            ),
            None,
        )
        team = exact_team or (None if require_exact else (teams[0] if teams else None))
        self._team_cache[cache_key] = team
        return team

    async def _get_json(self, endpoint: str, params: dict[str, str]) -> dict:
        url = f"https://www.thesportsdb.com/api/v1/json/{settings.thesportsdb_api_key}/{endpoint}"
        async with self._request_lock:
            for attempt in range(settings.thesportsdb_max_retries + 1):
                await asyncio.sleep(settings.thesportsdb_request_interval_seconds)
                response = await asyncio.to_thread(requests.get, url, params=params, timeout=30)
                if response.status_code == 429 and attempt < settings.thesportsdb_max_retries:
                    delay = settings.thesportsdb_retry_delay_seconds * (2 ** attempt)
                    retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            delay = max(delay, int(retry_after))
                        except ValueError:
                            try:
                                retry_at = parsedate_to_datetime(retry_after)
                                delay = max(delay, (retry_at - datetime.now(timezone.utc)).total_seconds())
                            except (ValueError, TypeError, OverflowError):
                                pass
                    logger.warning(
                        "TheSportsDB rate limited endpoint=%s; retry %s/%s in %.1fs",
                        endpoint,
                        attempt + 1,
                        settings.thesportsdb_max_retries,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                response.raise_for_status()
                return response.json()

    def _normalize_match(self, event: dict, teams: dict[str, dict]) -> ProviderMatch:
        home_team_id = event.get("idHomeTeam")
        away_team_id = event.get("idAwayTeam")
        return ProviderMatch(
            external_id=str(event["idEvent"]),
            start_datetime=self._parse_datetime(event),
            status=self._status(event),
            home_team=self._normalize_team(event, teams.get(home_team_id), "Home"),
            away_team=self._normalize_team(event, teams.get(away_team_id), "Away"),
            home_goals=self._int_or_none(event.get("intHomeScore")),
            away_goals=self._int_or_none(event.get("intAwayScore")),
            stage_name=None,
        )

    def _normalize_team(self, event: dict, team: dict | None, side: str) -> ProviderTeam | None:
        team_id = event.get(f"id{side}Team") or (team or {}).get("idTeam")
        team_name = (team or {}).get("strTeam") or event.get(f"str{side}Team")
        if not team_id and not team_name:
            return None
        return ProviderTeam(
            external_id=str(team_id or team_name),
            name=team_name or "TBD",
            iso_code=(team or {}).get("strTeamShort"),
            image_url=self._image_url(
                self._team_image(team or {})
            ),
        )

    def _normalize_team_record(self, team: dict) -> ProviderTeam:
        return ProviderTeam(
            external_id=str(team["idTeam"]),
            name=team["strTeam"],
            iso_code=team.get("strTeamShort"),
            image_url=self._image_url(self._team_image(team)),
        )

    def _team_image(self, team: dict) -> str | None:
        return (
            team.get("strBadge")
            or team.get("strTeamBadge")
            or team.get("strLogo")
            or team.get("strTeamLogo")
        )

    def _image_url(self, value: str | None) -> str | None:
        if not value:
            return None
        if value.startswith("//"):
            return f"https:{value}"
        if value.startswith("/"):
            return f"https://www.thesportsdb.com{value}"
        return value

    def _parse_datetime(self, event: dict) -> datetime:
        timestamp = event.get("strTimestamp")
        if timestamp:
            parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        date_value = event.get("dateEvent") or "1970-01-01"
        time_value = event.get("strTime") or "00:00:00"
        return datetime.fromisoformat(f"{date_value}T{time_value}").replace(tzinfo=timezone.utc)

    def _status(self, event: dict) -> str:
        status = (event.get("strStatus") or "").upper()
        if status in {"FT", "AET", "PEN"} or "FINISH" in status:
            return "FINISHED"
        if status in {"PST", "POST"} or "POSTPON" in status:
            return "POSTPONED"
        if status == "CANC" or "CANCEL" in status:
            return "CANCELLED"
        if status == "SUSP" or "SUSPEND" in status:
            return "SUSPENDED"
        if status in {"ABD", "INT"} or "ABANDON" in status or "INTERRUPT" in status:
            return "CANCELLED"
        if status in {"NS", "NOT STARTED", "SCHEDULED", "MATCH SCHEDULED", "TBD"}:
            return "TIMED"
        if "SCHEDULE" in status or "NOT START" in status:
            return "TIMED"
        if status:
            return status
        if event.get("intHomeScore") is not None and event.get("intAwayScore") is not None:
            return "FINISHED"
        return "TIMED"

    def _int_or_none(self, value):
        return None if value in (None, "") else int(value)
