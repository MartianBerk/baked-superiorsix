from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from baked.superiorsix.db.models import (
    BalanceChargeRecord,
    BalancePaymentRecord,
    PlayerBankRecord,
)


@dataclass(slots=True)
class BalanceCharge:
    id: int
    round_id: int
    slot: int
    auth_id: UUID
    amount_pence: int
    covered_pence: int

    @property
    def unpaid_pence(self) -> int:
        return max(self.amount_pence - self.covered_pence, 0)


class BalanceRepository(Protocol):
    async def list_charges(self, auth_id: UUID) -> list[BalanceCharge]: ...

    async def ensure_charge(
        self,
        *,
        round_id: int,
        slot: int,
        auth_id: UUID,
        amount_pence: int,
    ) -> tuple[BalanceCharge, bool]: ...

    async def save_charge(self, charge: BalanceCharge) -> None: ...

    async def bank_pence(self, auth_id: UUID) -> int: ...

    async def set_bank(self, *, auth_id: UUID, bank_pence: int) -> int: ...

    async def add_payment(self, *, auth_id: UUID, amount_pence: int) -> None: ...


class SqlAlchemyBalanceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_charges(self, auth_id: UUID) -> list[BalanceCharge]:
        result = await self._session.execute(
            select(BalanceChargeRecord)
            .where(BalanceChargeRecord.auth_id == auth_id)
            .order_by(BalanceChargeRecord.round_id, BalanceChargeRecord.slot)
        )
        return [_to_charge(record) for record in result.scalars().all()]

    async def ensure_charge(
        self,
        *,
        round_id: int,
        slot: int,
        auth_id: UUID,
        amount_pence: int,
    ) -> tuple[BalanceCharge, bool]:
        result = await self._session.execute(
            select(BalanceChargeRecord).where(
                BalanceChargeRecord.round_id == round_id,
                BalanceChargeRecord.slot == slot,
                BalanceChargeRecord.auth_id == auth_id,
            )
        )
        record = result.scalar_one_or_none()
        if record is not None:
            return _to_charge(record), False
        record = BalanceChargeRecord(
            round_id=round_id,
            slot=slot,
            auth_id=auth_id,
            amount_pence=max(amount_pence, 0),
            covered_pence=0,
            created_at=datetime.now(UTC),
        )
        self._session.add(record)
        await self._session.commit()
        await self._session.refresh(record)
        return _to_charge(record), True

    async def save_charge(self, charge: BalanceCharge) -> None:
        record = await self._session.get(BalanceChargeRecord, charge.id)
        if record is None:
            return
        record.covered_pence = charge.covered_pence
        await self._session.commit()

    async def bank_pence(self, auth_id: UUID) -> int:
        record = await self._session.get(PlayerBankRecord, auth_id)
        return int(record.bank_pence) if record is not None else 0

    async def set_bank(self, *, auth_id: UUID, bank_pence: int) -> int:
        amount = max(bank_pence, 0)
        record = await self._session.get(PlayerBankRecord, auth_id)
        now = datetime.now(UTC)
        if record is None:
            record = PlayerBankRecord(auth_id=auth_id, bank_pence=amount, updated_at=now)
            self._session.add(record)
        else:
            record.bank_pence = amount
            record.updated_at = now
        await self._session.commit()
        return amount

    async def add_payment(self, *, auth_id: UUID, amount_pence: int) -> None:
        self._session.add(
            BalancePaymentRecord(
                auth_id=auth_id,
                amount_pence=amount_pence,
                created_at=datetime.now(UTC),
            )
        )
        await self._session.commit()


def _to_charge(record: BalanceChargeRecord) -> BalanceCharge:
    return BalanceCharge(
        id=record.id,
        round_id=record.round_id,
        slot=record.slot,
        auth_id=record.auth_id,
        amount_pence=record.amount_pence,
        covered_pence=record.covered_pence,
    )
