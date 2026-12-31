"""Current-round buy-in balances: roster owes until an admin marks paid."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from baked.superiorsix.clients.user_profiles import RosterProfile, UserProfileGateway
from baked.superiorsix.domain.exceptions import BalanceError
from baked.superiorsix.repositories.balances import BalanceRepository
from baked.superiorsix.services.rounds import RoundService
from baked.superiorsix.services.subrounds import SubroundService

OWE_NOTICE_WINDOW = timedelta(hours=24)


def owe_notice_open(*, first_kickoff: datetime | None, now: datetime) -> bool:
    """True in the 24 hours before the slate's first kickoff (stops at kickoff)."""
    if first_kickoff is None:
        return False
    kickoff = _as_utc(first_kickoff)
    clock = _as_utc(now)
    return kickoff - OWE_NOTICE_WINDOW <= clock < kickoff


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class PlayerBalance:
    auth_id: UUID
    first_name: str
    last_name: str
    nickname: str | None
    email: str | None
    paid: bool
    owed_pence: int
    buy_in_pence: int


@dataclass(frozen=True, slots=True)
class RoundBalances:
    round_id: int | None
    buy_in_pence: int
    first_kickoff: datetime | None
    balances: list[PlayerBalance]


@dataclass(frozen=True, slots=True)
class PlayerOwnBalance:
    round_id: int | None
    buy_in_pence: int
    owed_pence: int
    paid: bool
    first_kickoff: datetime | None
    owe_notice: bool


class BalanceService:
    def __init__(
        self,
        balances: BalanceRepository,
        rounds: RoundService,
        subrounds: SubroundService,
        profiles: UserProfileGateway,
    ) -> None:
        self._balances = balances
        self._rounds = rounds
        self._subrounds = subrounds
        self._profiles = profiles

    async def list_for_admin(self, bearer_token: str) -> RoundBalances:
        round_ = await self._rounds.current_or_none()
        if round_ is None or round_.id is None:
            return RoundBalances(
                round_id=None,
                buy_in_pence=0,
                first_kickoff=None,
                balances=[],
            )
        first_kickoff = await self._first_kickoff()
        paid = await self._balances.paid_map(round_.id)
        roster = await self._profiles.list_profiles(bearer_token, active=True)
        rows = [
            _row_for(profile, buy_in_pence=round_.buy_in_pence, paid=paid)
            for profile in roster
        ]
        rows.sort(key=lambda row: (_sort_name(row), str(row.auth_id)))
        return RoundBalances(
            round_id=round_.id,
            buy_in_pence=round_.buy_in_pence,
            first_kickoff=first_kickoff,
            balances=rows,
        )

    async def set_paid(
        self,
        bearer_token: str,
        *,
        auth_id: UUID,
        paid: bool,
    ) -> PlayerBalance:
        round_ = await self._rounds.current_or_none()
        if round_ is None or round_.id is None:
            raise BalanceError("No round in progress.")
        roster = await self._profiles.list_profiles(bearer_token, active=True)
        profile = next((item for item in roster if item.auth_id == auth_id), None)
        if profile is None:
            raise BalanceError("Player is not on the active roster.")
        await self._balances.set_paid(round_id=round_.id, auth_id=auth_id, paid=paid)
        paid_map = {auth_id: paid}
        return _row_for(profile, buy_in_pence=round_.buy_in_pence, paid=paid_map)

    async def for_player(
        self,
        *,
        auth_id: UUID,
        now: datetime | None = None,
    ) -> PlayerOwnBalance:
        clock = now or datetime.now(UTC)
        round_ = await self._rounds.current_or_none()
        if round_ is None or round_.id is None:
            return PlayerOwnBalance(
                round_id=None,
                buy_in_pence=0,
                owed_pence=0,
                paid=False,
                first_kickoff=None,
                owe_notice=False,
            )
        paid = await self._balances.is_paid(round_id=round_.id, auth_id=auth_id)
        owed = 0 if paid else max(round_.buy_in_pence, 0)
        first_kickoff = await self._first_kickoff()
        notice = owed > 0 and owe_notice_open(first_kickoff=first_kickoff, now=clock)
        return PlayerOwnBalance(
            round_id=round_.id,
            buy_in_pence=round_.buy_in_pence,
            owed_pence=owed,
            paid=paid,
            first_kickoff=first_kickoff,
            owe_notice=notice,
        )

    async def _first_kickoff(self) -> datetime | None:
        latest = await self._subrounds.latest_for_current_round()
        if latest is None:
            return None
        return latest.min_kickoff


def _row_for(
    profile: RosterProfile,
    *,
    buy_in_pence: int,
    paid: dict[UUID, bool],
) -> PlayerBalance:
    is_paid = bool(paid.get(profile.auth_id, False))
    return PlayerBalance(
        auth_id=profile.auth_id,
        first_name=profile.first_name,
        last_name=profile.last_name,
        nickname=profile.nickname,
        email=profile.email,
        paid=is_paid,
        owed_pence=0 if is_paid else max(buy_in_pence, 0),
        buy_in_pence=buy_in_pence,
    )


def _sort_name(row: PlayerBalance) -> str:
    nick = (row.nickname or "").strip()
    name = f"{row.first_name} {row.last_name}".strip()
    return (nick or name or row.email or "").lower()
