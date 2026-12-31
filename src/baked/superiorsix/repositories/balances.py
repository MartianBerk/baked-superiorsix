from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from baked.superiorsix.db.models import RoundBalanceRecord


class BalanceRepository(Protocol):
    async def paid_map(self, round_id: int) -> dict[UUID, bool]: ...

    async def is_paid(self, *, round_id: int, auth_id: UUID) -> bool: ...

    async def set_paid(self, *, round_id: int, auth_id: UUID, paid: bool) -> bool: ...


class SqlAlchemyBalanceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def paid_map(self, round_id: int) -> dict[UUID, bool]:
        result = await self._session.execute(
            select(RoundBalanceRecord).where(RoundBalanceRecord.round_id == round_id)
        )
        return {record.auth_id: bool(record.paid) for record in result.scalars().all()}

    async def is_paid(self, *, round_id: int, auth_id: UUID) -> bool:
        record = await self._session.get(RoundBalanceRecord, (round_id, auth_id))
        return bool(record.paid) if record is not None else False

    async def set_paid(self, *, round_id: int, auth_id: UUID, paid: bool) -> bool:
        record = await self._session.get(RoundBalanceRecord, (round_id, auth_id))
        now = datetime.now(UTC)
        if record is None:
            record = RoundBalanceRecord(
                round_id=round_id,
                auth_id=auth_id,
                paid=paid,
                updated_at=now,
            )
            self._session.add(record)
        else:
            record.paid = paid
            record.updated_at = now
        await self._session.commit()
        return paid
