"""Buy-in balances: each week and each new parent round charges; payments can bank."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from baked.superiorsix.clients.user_profiles import RosterProfile, UserProfileGateway
from baked.superiorsix.domain.exceptions import BalanceError
from baked.superiorsix.domain.models import Round
from baked.superiorsix.repositories.balances import BalanceCharge, BalanceRepository
from baked.superiorsix.services.rounds import RoundService
from baked.superiorsix.services.subrounds import SubroundService

OWE_NOTICE_WINDOW = timedelta(hours=24)


def owe_notice_open(*, first_kickoff: datetime | None, now: datetime) -> bool:
    """True from 24 hours before the slate's first kickoff, including after kickoff."""
    if first_kickoff is None:
        return False
    kickoff = _as_utc(first_kickoff)
    clock = _as_utc(now)
    return clock >= kickoff - OWE_NOTICE_WINDOW


def rolled_over_debt(
    charges: list[BalanceCharge],
    *,
    round_id: int | None,
    current_slot: int | None,
) -> bool:
    """True when unpaid debt includes any week before the current subround."""
    for charge in charges:
        if charge.unpaid_pence <= 0:
            continue
        if round_id is None or charge.round_id != round_id:
            return True
        if current_slot is None or charge.slot != current_slot:
            return True
    return False


def player_owe_notice(
    *,
    owed_pence: int,
    rolled_over: bool,
    first_kickoff: datetime | None,
    now: datetime,
) -> bool:
    """Rolled-over debt always notices; current-week-only debt from 24h before kickoff onward."""
    if owed_pence <= 0:
        return False
    if rolled_over:
        return True
    return owe_notice_open(first_kickoff=first_kickoff, now=now)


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
    round_owed_pence: int
    bank_pence: int
    buy_in_pence: int


@dataclass(frozen=True, slots=True)
class RoundBalances:
    round_id: int | None
    buy_in_pence: int
    first_kickoff: datetime | None
    settled: bool
    balances: list[PlayerBalance]


@dataclass(frozen=True, slots=True)
class PlayerOwnBalance:
    round_id: int | None
    buy_in_pence: int
    owed_pence: int
    bank_pence: int
    paid: bool
    first_kickoff: datetime | None
    owe_notice: bool
    rolled_over: bool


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
        roster = await self._profiles.list_profiles(bearer_token, active=True)
        await self._ensure_charges([profile.auth_id for profile in roster])
        first_kickoff = await self._first_kickoff()
        buy_in = round_.buy_in_pence if round_ is not None else 0
        round_id = None if round_ is None else round_.id
        rows = [
            await self._row_for(profile, buy_in_pence=buy_in, round_id=round_id)
            for profile in roster
        ]
        rows.sort(key=lambda row: (_sort_name(row), str(row.auth_id)))
        return RoundBalances(
            round_id=round_id,
            buy_in_pence=buy_in,
            first_kickoff=first_kickoff,
            settled=all(row.round_owed_pence == 0 for row in rows),
            balances=rows,
        )

    async def require_round_settled(self, bearer_token: str) -> None:
        """Reject close / winner declaration while any rostered player still owes this round."""
        payload = await self.list_for_admin(bearer_token)
        if payload.round_id is None:
            return
        if not payload.settled:
            raise BalanceError("The round cannot close until balances are settled.")

    async def record_payment(
        self,
        bearer_token: str,
        *,
        auth_id: UUID,
        amount_pence: int,
    ) -> PlayerBalance:
        if amount_pence == 0:
            raise BalanceError("Payment amount must not be zero.")
        roster = await self._profiles.list_profiles(bearer_token, active=True)
        profile = next((item for item in roster if item.auth_id == auth_id), None)
        if profile is None:
            raise BalanceError("Player is not on the active roster.")
        await self._ensure_charges([auth_id])
        if amount_pence < 0:
            await self._deduct(auth_id, -amount_pence)
        else:
            await self._apply_payment(auth_id, amount_pence)
        round_ = await self._rounds.current_or_none()
        buy_in = round_.buy_in_pence if round_ is not None else 0
        round_id = None if round_ is None else round_.id
        return await self._row_for(profile, buy_in_pence=buy_in, round_id=round_id)

    async def for_player(
        self,
        *,
        auth_id: UUID,
        now: datetime | None = None,
    ) -> PlayerOwnBalance:
        clock = now or datetime.now(UTC)
        await self._ensure_charges([auth_id])
        round_ = await self._rounds.current_or_none()
        owed, bank = await self._totals(auth_id)
        first_kickoff = await self._first_kickoff()
        round_id = None if round_ is None else round_.id
        rolled_over = rolled_over_debt(
            await self._balances.list_charges(auth_id),
            round_id=round_id,
            current_slot=await self._current_week_slot(round_),
        )
        notice = player_owe_notice(
            owed_pence=owed,
            rolled_over=rolled_over,
            first_kickoff=first_kickoff,
            now=clock,
        )
        return PlayerOwnBalance(
            round_id=round_id,
            buy_in_pence=0 if round_ is None else round_.buy_in_pence,
            owed_pence=owed,
            bank_pence=bank,
            paid=owed == 0,
            first_kickoff=first_kickoff,
            owe_notice=notice,
            rolled_over=rolled_over,
        )

    async def _ensure_charges(self, auth_ids: list[UUID]) -> None:
        """Charge the open parent round and each of its weekly slates."""
        round_ = await self._rounds.current_or_none()
        if round_ is None or round_.id is None:
            for auth_id in auth_ids:
                await self._apply_bank_to_unpaid(auth_id)
            return
        slots = await self._slots_for_round(round_)
        for auth_id in auth_ids:
            for slot, amount_pence in slots:
                charge, created = await self._balances.ensure_charge(
                    round_id=round_.id,
                    slot=slot,
                    auth_id=auth_id,
                    amount_pence=amount_pence,
                )
                if created:
                    await self._cover_from_bank(charge)
            await self._apply_bank_to_unpaid(auth_id)

    async def _slots_for_round(self, round_: Round) -> list[tuple[int, int]]:
        """Slot 1 is the parent-round charge. Later weekly slates add slots."""
        assert round_.id is not None
        statuses = await self._subrounds.list_for_round(round_.id)
        buy_in = max(round_.buy_in_pence, 0)
        if not statuses:
            return [(1, buy_in)]
        sequences = sorted({status.subround.sequence for status in statuses})
        slots = [(1, buy_in)]
        for sequence in sequences:
            if sequence > 1:
                slots.append((sequence, buy_in))
        return slots

    async def _cover_from_bank(self, charge: BalanceCharge) -> None:
        if charge.unpaid_pence <= 0:
            return
        bank = await self._balances.bank_pence(charge.auth_id)
        if bank <= 0:
            return
        take = min(bank, charge.unpaid_pence)
        charge.covered_pence += take
        await self._balances.save_charge(charge)
        await self._balances.set_bank(auth_id=charge.auth_id, bank_pence=bank - take)

    async def _apply_bank_to_unpaid(self, auth_id: UUID) -> None:
        bank = await self._balances.bank_pence(auth_id)
        if bank <= 0:
            return
        for charge in await self._balances.list_charges(auth_id):
            if bank <= 0:
                break
            unpaid = charge.unpaid_pence
            if unpaid <= 0:
                continue
            take = min(bank, unpaid)
            charge.covered_pence += take
            bank -= take
            await self._balances.save_charge(charge)
        await self._balances.set_bank(auth_id=auth_id, bank_pence=bank)

    async def _deduct(self, auth_id: UUID, amount_pence: int) -> None:
        """Reverse credit: take from the bank, then uncover paid charges.

        The bank stays at or above zero. Any remainder after the bank is
        removed from covered charges, newest first, so the player can owe again.
        """
        remaining = amount_pence
        bank = await self._balances.bank_pence(auth_id)
        if bank > 0:
            take = min(bank, remaining)
            await self._balances.set_bank(auth_id=auth_id, bank_pence=bank - take)
            remaining -= take
        if remaining <= 0:
            return
        charges = await self._balances.list_charges(auth_id)
        for charge in reversed(charges):
            if remaining <= 0:
                break
            covered = max(charge.covered_pence, 0)
            if covered <= 0:
                continue
            take = min(covered, remaining)
            charge.covered_pence -= take
            remaining -= take
            await self._balances.save_charge(charge)
        applied = amount_pence - remaining
        if applied > 0:
            await self._balances.add_payment(auth_id=auth_id, amount_pence=-applied)

    async def _apply_payment(self, auth_id: UUID, amount_pence: int) -> None:
        remaining = amount_pence
        for charge in await self._balances.list_charges(auth_id):
            if remaining <= 0:
                break
            unpaid = charge.unpaid_pence
            if unpaid <= 0:
                continue
            take = min(remaining, unpaid)
            charge.covered_pence += take
            remaining -= take
            await self._balances.save_charge(charge)
        if remaining > 0:
            bank = await self._balances.bank_pence(auth_id)
            await self._balances.set_bank(auth_id=auth_id, bank_pence=bank + remaining)
        await self._balances.add_payment(auth_id=auth_id, amount_pence=amount_pence)

    async def _totals(self, auth_id: UUID) -> tuple[int, int]:
        owed = sum(charge.unpaid_pence for charge in await self._balances.list_charges(auth_id))
        bank = await self._balances.bank_pence(auth_id)
        return owed, bank

    async def _round_owed(self, auth_id: UUID, round_id: int | None) -> int:
        if round_id is None:
            return 0
        return sum(
            charge.unpaid_pence
            for charge in await self._balances.list_charges(auth_id)
            if charge.round_id == round_id
        )

    async def _row_for(
        self,
        profile: RosterProfile,
        *,
        buy_in_pence: int,
        round_id: int | None,
    ) -> PlayerBalance:
        owed, bank = await self._totals(profile.auth_id)
        return PlayerBalance(
            auth_id=profile.auth_id,
            first_name=profile.first_name,
            last_name=profile.last_name,
            nickname=profile.nickname,
            email=profile.email,
            paid=owed == 0,
            owed_pence=owed,
            round_owed_pence=await self._round_owed(profile.auth_id, round_id),
            bank_pence=bank,
            buy_in_pence=buy_in_pence,
        )

    async def _first_kickoff(self) -> datetime | None:
        latest = await self._subrounds.latest_for_current_round()
        if latest is None:
            return None
        return latest.min_kickoff

    async def _current_week_slot(self, round_: Round | None) -> int | None:
        """Slot 1 until the first slate exists; otherwise the latest slate sequence."""
        if round_ is None or round_.id is None:
            return None
        latest = await self._subrounds.latest_for_current_round()
        if latest is None:
            return 1
        return latest.subround.sequence


def _sort_name(row: PlayerBalance) -> str:
    nick = (row.nickname or "").strip()
    name = f"{row.first_name} {row.last_name}".strip()
    return (nick or name or row.email or "").lower()
