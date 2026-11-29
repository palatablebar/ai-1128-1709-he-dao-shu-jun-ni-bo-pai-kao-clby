from dataclasses import dataclass
from datetime import datetime, timedelta


class SettlementInputError(ValueError):
    """A field record cannot enter the settlement workbook."""


class SettlementError(ValueError):
    """A settlement request is not allowed by the signed register."""


class StaleSettlement(SettlementError):
    """The supplied digest or expected register version is stale."""


@dataclass(frozen=True, slots=True)
class WorkActual:
    """Departure, occupancy and unloading facts for one work order."""

    key: str
    manifest_revision: int
    unberthed_at: datetime
    occupied_half_hours: int
    unloading_started_at: datetime | None
    unloading_finished_at: datetime | None
    port_received: datetime

    @property
    def identity(self) -> tuple[str, int]:
        return self.key, self.manifest_revision

    @property
    def occupied_hours(self) -> float:
        return self.occupied_half_hours / 2

    @property
    def occupancy_start(self) -> datetime:
        return self.unberthed_at - timedelta(hours=self.occupied_hours)

    @property
    def unloading_interval(self) -> tuple[datetime, datetime] | None:
        if self.unloading_started_at is None or self.unloading_finished_at is None:
            return None
        return self.unloading_started_at, self.unloading_finished_at

    @property
    def unloading_half_hours(self) -> float | None:
        if self.unloading_interval is None:
            return None
        start, finish = self.unloading_interval
        return (finish - start).total_seconds() / 1800


@dataclass(frozen=True, slots=True)
class StoppageInterval:
    """A reported stoppage window. Only evidenced windows inside occupancy deduct."""

    key: str
    manifest_revision: int
    stopped_from: datetime
    stopped_to: datetime
    evidence_ref: str
    port_received: datetime

    @property
    def identity(self) -> tuple[str, int]:
        return self.key, self.manifest_revision

    @property
    def interval(self) -> tuple[datetime, datetime]:
        return self.stopped_from, self.stopped_to

    @property
    def hours(self) -> float:
        return (self.stopped_to - self.stopped_from).total_seconds() / 3600

    @property
    def evidenced(self) -> bool:
        return bool(self.evidence_ref.strip())


@dataclass(frozen=True, slots=True)
class SettlementInputRejection:
    line: int
    key: str
    reason: str


@dataclass(frozen=True, slots=True)
class SettlementInputs:
    work_actuals: tuple[WorkActual, ...]
    stoppages: tuple[StoppageInterval, ...]
    rejections: tuple[SettlementInputRejection, ...]
    retries: int = 0

    def counts(self):
        return {'actuals': len(self.work_actuals), 'stoppages': len(self.stoppages),
                'rejected': len(self.rejections), 'retries': self.retries}

    def merge(self, kind, records, rejections=(), retries=0):
        """Fold freshly ingested records into the workbook.

        A work order has at most one actual and one stoppage per window.
        Repeating the exact record is a retry; a differing record for the same
        identity is quarantined and the earlier fact is kept, never silently
        replaced.  This keeps a settlement snapshot reproducible after edits.
        """
        if kind == 'actuals':
            ledger = {item.identity: item for item in self.work_actuals}
            conflicts, retried = [], retries
            for record in records:
                prior = ledger.get(record.identity)
                if prior is None:
                    ledger[record.identity] = record
                elif prior == record:
                    retried += 1
                else:
                    conflicts.append(SettlementInputRejection(0, record.key, 'conflicting_actual'))
            return SettlementInputs(tuple(sorted(ledger.values(), key=lambda item: item.identity)),
                                    self.stoppages, (*self.rejections, *rejections, *conflicts), self.retries + retried)
        if kind == 'stoppages':
            ledger = {(item.identity, item.stopped_from, item.stopped_to): item for item in self.stoppages}
            conflicts, retried = [], retries
            for record in records:
                window = (record.identity, record.stopped_from, record.stopped_to)
                prior = ledger.get(window)
                if prior is None:
                    ledger[window] = record
                elif prior == record:
                    retried += 1
                else:
                    conflicts.append(SettlementInputRejection(0, record.key, 'conflicting_stoppage'))
            return SettlementInputs(self.work_actuals,
                                    tuple(sorted(ledger.values(), key=lambda item: (item.identity, item.stopped_from))),
                                    (*self.rejections, *rejections, *conflicts), self.retries + retried)
        raise ValueError('invalid_settlement_input_kind')


@dataclass(frozen=True, slots=True)
class StoppagePartition:
    """How one work order's reported stoppage splits into chargeable time.

    All quantities are half-hours.  ``deducted`` is the only quantity removed
    from the crew's chargeable time.  ``overlap_chargeable`` is stoppage time
    shared with genuinely slow unloading that stays on the crew's account;
    ``overlap_deducted`` is the excused remainder of that overlap.  Every other
    column explains a discarded portion so the statement reconciles line by line.
    """

    reported_half_hours: float
    evidenced_half_hours: float
    in_occupancy_half_hours: float
    overlap_unloading_half_hours: float
    overlap_deducted_half_hours: float
    overlap_chargeable_half_hours: float
    deducted_half_hours: float
    notes: tuple[dict, ...] = ()

    def serialize(self):
        return {
            'reported_half_hours': round(self.reported_half_hours, 6),
            'evidenced_half_hours': round(self.evidenced_half_hours, 6),
            'in_occupancy_half_hours': round(self.in_occupancy_half_hours, 6),
            'overlap_unloading_half_hours': round(self.overlap_unloading_half_hours, 6),
            'overlap_deducted_half_hours': round(self.overlap_deducted_half_hours, 6),
            'overlap_chargeable_half_hours': round(self.overlap_chargeable_half_hours, 6),
            'deducted_half_hours': round(self.deducted_half_hours, 6),
            'notes': [dict(note) for note in self.notes],
        }
