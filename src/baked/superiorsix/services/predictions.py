from datetime import UTC, datetime, timedelta
from uuid import UUID

from baked.superiorsix.domain.exceptions import PredictionError, RoundNotFoundError
from baked.superiorsix.domain.models import Match, Prediction, PredictionChoice
from baked.superiorsix.repositories.predictions import PredictionRepository
from baked.superiorsix.services.matches import MatchService
from baked.superiorsix.services.rounds import RoundService

_CUTOFF = timedelta(minutes=10)
_USER_CHOICES = {PredictionChoice.HOME, PredictionChoice.AWAY, PredictionChoice.DRAW}
_CHOICE_ALIASES = {
    "h": PredictionChoice.HOME,
    "home": PredictionChoice.HOME,
    "a": PredictionChoice.AWAY,
    "away": PredictionChoice.AWAY,
    "d": PredictionChoice.DRAW,
    "draw": PredictionChoice.DRAW,
}


class PredictionService:
    def __init__(
        self,
        predictions: PredictionRepository,
        rounds: RoundService,
        matches: MatchService,
    ) -> None:
        self._predictions = predictions
        self._rounds = rounds
        self._matches = matches

    async def get_for_user(
        self,
        *,
        auth_id: UUID,
        match_id: int,
    ) -> Prediction | None:
        round_ = await self._rounds.current_or_none()
        if round_ is None or round_.id is None:
            return None
        return await self._predictions.get_active(
            round_id=round_.id,
            auth_id=auth_id,
            match_id=match_id,
        )

    async def list_active_for_matches(
        self,
        *,
        round_id: int,
        match_ids: list[int],
    ) -> list[Prediction]:
        return await self._predictions.list_active_for_matches(
            round_id=round_id,
            match_ids=match_ids,
        )

    async def submit(
        self,
        *,
        auth_id: UUID,
        match_id: int,
        prediction: str,
        now: datetime | None = None,
        enforce_cutoff: bool = True,
    ) -> Prediction:
        choice = _parse_user_choice(prediction)
        round_ = await self._require_current_round()
        match = await self._matches.get(match_id)

        if not match.use_match:
            raise PredictionError("Match is not selected for Super Six.")

        if enforce_cutoff:
            slate_kickoff = await self._earliest_kickoff_for_match(match)
            cutoff_at = (now or datetime.now(UTC)) + _CUTOFF
            if cutoff_at >= slate_kickoff:
                raise PredictionError("Past cutoff for prediction set.")

        assert round_.id is not None
        existing = await self._predictions.get_row(
            round_id=round_.id,
            auth_id=auth_id,
            match_id=match_id,
        )
        if existing is not None:
            existing.prediction = choice.value
            existing.dropped = False
            return await self._predictions.save(existing)

        return await self._predictions.add(
            Prediction(
                round_id=round_.id,
                auth_id=auth_id,
                match_id=match_id,
                prediction=choice.value,
            )
        )

    async def submit_for_admin(
        self,
        *,
        auth_id: UUID,
        match_id: int,
        prediction: str,
        now: datetime | None = None,
    ) -> Prediction:
        """Admin submit on behalf of a player.

        Legacy admin ``addprediction`` never enforced the player cutoff; keep that
        convenience so ops can correct picks after lock.
        """
        return await self.submit(
            auth_id=auth_id,
            match_id=match_id,
            prediction=prediction,
            now=now,
            enforce_cutoff=False,
        )

    async def drop(self, prediction_id: int) -> Prediction:
        prediction = await self._predictions.get(prediction_id)
        if prediction is None:
            raise PredictionError(f"Prediction {prediction_id} not found.")
        if prediction.dropped:
            return prediction
        prediction.dropped = True
        return await self._predictions.save(prediction)

    async def inherit_slate_swaps(
        self,
        *,
        before: list[Match],
        after: list[Match],
    ) -> int:
        """Copy active picks from removed slate matches onto replacements (SS-272).

        Classic one-for-one swap (drop A, add B) transfers every player's active
        prediction from A → B. Multi-change edits pair by ``game_number`` when
        both the removed and added fixtures share a slot.
        """
        before_ids = {match.id for match in before if match.id is not None}
        after_ids = {match.id for match in after if match.id is not None}
        removed_ids = before_ids - after_ids
        added_ids = after_ids - before_ids
        if not removed_ids or not added_ids:
            return 0

        before_by_id = {match.id: match for match in before if match.id is not None}
        after_by_gn = {
            match.game_number: match
            for match in after
            if match.id is not None and match.game_number is not None
        }

        pairs: list[tuple[int, int]] = []
        if len(removed_ids) == 1 and len(added_ids) == 1:
            pairs.append((next(iter(removed_ids)), next(iter(added_ids))))
        else:
            used_added: set[int] = set()
            for old_id in sorted(removed_ids):
                old = before_by_id.get(old_id)
                if old is None or old.game_number is None:
                    continue
                replacement = after_by_gn.get(old.game_number)
                if replacement is None or replacement.id is None:
                    continue
                if replacement.id in used_added or replacement.id not in added_ids:
                    continue
                pairs.append((old_id, replacement.id))
                used_added.add(replacement.id)

        transferred = 0
        for old_match_id, new_match_id in pairs:
            transferred += await self._transfer_match_predictions(
                from_match_id=old_match_id,
                to_match_id=new_match_id,
            )
        return transferred

    async def _transfer_match_predictions(
        self,
        *,
        from_match_id: int,
        to_match_id: int,
    ) -> int:
        """Move active predictions from one match onto another (soft-drop source)."""
        if from_match_id == to_match_id:
            return 0
        round_ = await self._rounds.current_or_none()
        if round_ is None or round_.id is None:
            return 0
        source = await self._predictions.list_active_for_matches(
            round_id=round_.id,
            match_ids=[from_match_id],
        )
        moved = 0
        for prediction in source:
            existing = await self._predictions.get_row(
                round_id=round_.id,
                auth_id=prediction.auth_id,
                match_id=to_match_id,
            )
            if existing is not None:
                existing.prediction = prediction.prediction
                existing.dropped = False
                await self._predictions.save(existing)
            else:
                await self._predictions.add(
                    Prediction(
                        round_id=round_.id,
                        auth_id=prediction.auth_id,
                        match_id=to_match_id,
                        prediction=prediction.prediction,
                    )
                )
            prediction.dropped = True
            await self._predictions.save(prediction)
            moved += 1
        return moved

    async def _earliest_kickoff_for_match(self, match: Match) -> datetime:
        """Earliest kickoff among selected fixtures in the match's subround.

        Falls back to the match's own kickoff when ``subround_id`` is unset
        (pre-migration rows).
        """
        if match.subround_id is None:
            return _as_utc(match.match_date)
        selected = await self._matches.selected_matches_for_subround(match.subround_id)
        if not selected:
            return _as_utc(match.match_date)
        return min(_as_utc(fixture.match_date) for fixture in selected)

    async def _require_current_round(self):
        try:
            return await self._rounds.current()
        except RoundNotFoundError as exc:
            raise PredictionError(str(exc)) from exc


def earliest_kickoff_for_subround(match: Match, selected: list[Match]) -> datetime:
    """Earliest kickoff among ``selected`` fixtures that share ``match.subround_id``.

    Pure helper for unit tests. Prefer ``PredictionService`` submit path in app code.
    """
    if match.subround_id is None:
        return _as_utc(match.match_date)
    slate = [
        fixture
        for fixture in selected
        if fixture.use_match
        and fixture.game_number is not None
        and fixture.subround_id == match.subround_id
    ]
    if not slate:
        return _as_utc(match.match_date)
    return min(_as_utc(fixture.match_date) for fixture in slate)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_user_choice(value: str) -> PredictionChoice:
    normalized = value.strip().lower()
    choice = _CHOICE_ALIASES.get(normalized)
    if choice is None or choice not in _USER_CHOICES:
        raise PredictionError("prediction must be one of: home, away, draw (or H/D/A).")
    return choice
