"""Settlement of signed berth work orders against field actuals.

Every signed plan freezes, per line, the forecast used at signing, the planned
unloading workload derived from the readings visible then, and the error band
of the *same cohort's* backcheck at signing.  Settlement never re-estimates
with today's model: it compares actual occupancy, reduced only by evidenced
stoppage time the crew was not responsible for, with that frozen allowance.
Anything beyond the allowance is overtime.
"""
from collections import defaultdict
from datetime import datetime

from .basis import ACCRUED
from .contracts import SettlementError, StoppagePartition
from .timepartition import Interval, clip, half_hours, merge, subtract, total_seconds

SETTLED = 'settled'
ACCRUED_SCOPE = 'accrued'
PENDING_ACTUAL = 'pending_actual'
OUT_OF_SCOPE = 'out_of_scope'
ALREADY_SETTLED = 'already_settled'
SCOPES = (SETTLED, ACCRUED_SCOPE, PENDING_ACTUAL, OUT_OF_SCOPE, ALREADY_SETTLED)


def _round(value, digits=6):
    return None if value is None else round(value, digits)


def partition_stoppage(actual, stoppages, planned_half_hours=None):
    """Split reported stoppage time into crew-chargeable and excused halves.

    Only evidenced windows count at all, and only within the actual occupancy.
    Where a stoppage overlaps recorded unloading the two claims collide.  The
    overlap stays chargeable up to the slow-unloading excess (recorded
    unloading beyond the planned workload) and is excused beyond it: ordinary
    handling stays on the crew's account, a genuine stoppage delay is excused
    once, and neither is silently attributed to the other.
    """
    occupancy = Interval(actual.occupancy_start, actual.unberthed_at)
    reported = merge([Interval(item.stopped_from, item.stopped_to) for item in stoppages])
    evidenced = merge([Interval(item.stopped_from, item.stopped_to) for item in stoppages if item.evidenced])
    unevidenced = subtract(reported, evidenced)
    in_occupancy = merge(segment for segment in (clip(window, occupancy) for window in evidenced) if segment)
    outside_occupancy = subtract(evidenced, [occupancy])
    unloading_window = actual.unloading_interval
    overlap = []
    if unloading_window is not None and in_occupancy:
        unloader = Interval(*unloading_window)
        overlap = merge(segment for segment in (clip(window, unloader) for window in in_occupancy) if segment)
    stopped_half_hours = half_hours(total_seconds(in_occupancy))
    overlap_half_hours = half_hours(total_seconds(overlap))
    unloading_half_hours = actual.unloading_half_hours
    slow_excess = None
    if unloading_half_hours is not None and planned_half_hours is not None:
        slow_excess = max(0.0, unloading_half_hours - planned_half_hours)
    if slow_excess is None:
        overlap_chargeable = 0.0
        overlap_deducted = overlap_half_hours
    else:
        overlap_chargeable = min(overlap_half_hours, slow_excess)
        overlap_deducted = overlap_half_hours - overlap_chargeable
    deducted = stopped_half_hours - overlap_half_hours + overlap_deducted
    notes = []
    if unevidenced:
        notes.append({'reason': 'unevidenced_stoppage_discarded', 'half_hours': _round(half_hours(total_seconds(unevidenced)))})
    if outside_occupancy:
        notes.append({'reason': 'stoppage_outside_occupancy_discarded', 'half_hours': _round(half_hours(total_seconds(outside_occupancy)))})
    if overlap_chargeable:
        notes.append({'reason': 'overlap_with_slow_unloading_charged', 'half_hours': _round(overlap_chargeable)})
    if unloading_window is None and in_occupancy:
        notes.append({'reason': 'unloading_actual_missing', 'half_hours': _round(stopped_half_hours)})
    return StoppagePartition(
        reported_half_hours=half_hours(total_seconds(reported)),
        evidenced_half_hours=half_hours(total_seconds(evidenced)),
        in_occupancy_half_hours=stopped_half_hours,
        overlap_unloading_half_hours=overlap_half_hours,
        overlap_deducted_half_hours=overlap_deducted,
        overlap_chargeable_half_hours=overlap_chargeable,
        deducted_half_hours=deducted,
        notes=tuple(notes),
    )


def frozen_basis(row):
    """Read the basis frozen into the signed plan; never rebuild it now."""
    basis = row.get('settlement_basis')
    if not isinstance(basis, dict) or 'basis' not in basis:
        return None
    return dict(basis)


def _effective_basis(row, cohort_backcheck):
    """Frozen basis, plus a same-cohort backcheck that only arrived later.

    The forecast always stays the one frozen at signing.  Only a missing
    same-cohort error band may be supplied from ``cohort_backcheck`` once that
    cohort has a backcheck of its own; the line is accrued until then and is
    never priced against a different cohort or the pooled error.
    """
    basis = frozen_basis(row)
    if basis is None or basis.get('allowed_half_hours') is not None:
        return basis, None
    arrival = (cohort_backcheck or {}).get(row.get('cohort'))
    if not arrival or arrival.get('tolerance_half_hours') is None:
        return basis, None
    forecast = basis.get('forecast_half_hours')
    if forecast is None:
        return basis, None
    settled = dict(basis, basis='cohort', tolerance_half_hours=arrival['tolerance_half_hours'],
                   allowed_half_hours=round(forecast + arrival['tolerance_half_hours'], 6),
                   cohort_backcheck_count=arrival.get('count', basis.get('cohort_backcheck_count', 0)),
                   error_metric=arrival.get('error_metric', basis.get('error_metric')))
    return settled, 'cohort_backcheck_arrived'


def build_line(row, actual, stoppages, settled_before, cohort_backcheck=None):
    """Disposition for one signed plan line."""
    signed_status = row.get('status')
    basis, late_basis = _effective_basis(row, cohort_backcheck)
    allowed = basis.get('allowed_half_hours') if basis else None
    forecast = basis.get('forecast_half_hours') if basis else row.get('forecast')
    planned = basis.get('planned_unloading_half_hours') if basis else None
    partition = partition_stoppage(actual, stoppages, planned) if actual is not None else None
    occupied = _round(actual.occupied_half_hours) if actual is not None else None
    deducted = _round(partition.deducted_half_hours) if partition is not None else None
    chargeable = _round(occupied - deducted) if occupied is not None and deducted is not None else None
    overtime = _round(max(0.0, chargeable - allowed)) if chargeable is not None and allowed is not None else None
    identity = (row.get('key'), row.get('revision'))
    scope, reason = SETTLED, ('overtime' if (overtime or 0) > 0 else 'within_allowance')
    if signed_status != 'scheduled':
        scope, reason = OUT_OF_SCOPE, 'signed_not_scheduled'
    elif basis is None:
        scope, reason = ACCRUED_SCOPE, 'basis_not_frozen'
    elif basis.get('basis') == ACCRUED or allowed is None:
        scope, reason = ACCRUED_SCOPE, 'cohort_backcheck_missing'
    elif identity in settled_before:
        scope, reason = ALREADY_SETTLED, 'settled_by_earlier_statement'
    elif actual is None:
        scope, reason = PENDING_ACTUAL, 'actual_not_received'
    elif actual.unloading_interval is None and partition.in_occupancy_half_hours > 0:
        scope, reason = ACCRUED_SCOPE, 'unloading_actual_missing'
    if scope == SETTLED and (chargeable is None or allowed is None):
        raise SettlementError('settlement_line_incomplete')
    return {
        'key': row.get('key'), 'revision': row.get('revision'), 'cohort': row.get('cohort'),
        'signed_status': signed_status, 'scope': scope, 'reason': reason, 'basis': basis,
        'forecast_half_hours': _round(forecast),
        'tolerance_half_hours': _round(basis.get('tolerance_half_hours')) if basis else None,
        'planned_unloading_half_hours': _round(planned),
        'allowed_half_hours': _round(allowed),
        'occupied_half_hours': occupied,
        'occupied_hours': _round(occupied / 2) if occupied is not None else None,
        'unloading_half_hours': _round(actual.unloading_half_hours) if actual is not None else None,
        'stoppage': partition.serialize() if partition is not None else None,
        'deducted_half_hours': deducted,
        'deducted_hours': _round(deducted / 2) if deducted is not None else None,
        'chargeable_half_hours': chargeable,
        'chargeable_hours': _round(chargeable / 2) if chargeable is not None else None,
        'overtime_half_hours': overtime,
        'overtime_hours': _round(overtime / 2) if overtime is not None else None,
        'settled_before': identity in settled_before,
        'released_by_late_backcheck': bool(late_basis),
        'stoppage_count': len(stoppages),
    }


def _index_inputs(inputs, cutoff):
    actuals, stoppages = defaultdict(list), defaultdict(list)
    rejections = []
    for actual in inputs.work_actuals:
        if actual.port_received > cutoff:
            rejections.append({'key': actual.key, 'revision': actual.manifest_revision,
                               'reason': 'late_actual', 'received_at': actual.port_received.isoformat()})
        else:
            actuals[actual.identity].append(actual)
    for stoppage in inputs.stoppages:
        if stoppage.port_received > cutoff:
            rejections.append({'key': stoppage.key, 'revision': stoppage.manifest_revision,
                               'reason': 'late_stoppage', 'received_at': stoppage.port_received.isoformat()})
        else:
            stoppages[stoppage.identity].append(stoppage)
    return actuals, stoppages, rejections


def settle_release(signed_plan, inputs, cutoff, settled_before=(), release_version=None, kind='settlement', cohort_backcheck=None):
    """Build one immutable settlement statement for a signed release.

    ``cutoff`` bounds which field receipts this statement may read.  Receipts
    after it are carried forward to a supplementary statement instead of
    silently re-opening this one.
    """
    if not isinstance(cutoff, datetime) or cutoff.utcoffset() is None:
        raise SettlementError('cutoff_timezone_required')
    settled_before = set(settled_before)
    rows = tuple(signed_plan.get('rows', ()))
    if not rows:
        raise SettlementError('empty_signed_plan')
    actuals, stoppages, rejections = _index_inputs(inputs, cutoff)
    scheduled_identities = {(row.get('key'), row.get('revision')) for row in rows if row.get('status') == 'scheduled'}
    signed_identities = {(row.get('key'), row.get('revision')) for row in rows}
    lines = []
    for row in rows:
        identity = (row.get('key'), row.get('revision'))
        claims = actuals.get(identity, ())
        if len(claims) > 1:
            rejections.append({'key': identity[0], 'revision': identity[1], 'reason': 'duplicate_actual'})
            claims = ()
        lines.append(build_line(row, claims[0] if claims else None, stoppages.get(identity, ()), settled_before, cohort_backcheck))
        if identity not in scheduled_identities and (claims or stoppages.get(identity)):
            rejections.append({'key': identity[0], 'revision': identity[1], 'reason': 'not_scheduled_in_release'})
    for identity in sorted(set(actuals) - signed_identities):
        for claim in actuals[identity]:
            rejections.append({'key': claim.key, 'revision': claim.manifest_revision, 'reason': 'not_in_signed_release'})
    # A statement is worth recording when at least one line is dispositioned:
    # either settled or put on the accrued (挂账) account.  Pending and
    # out-of-scope lines alone are not a settlement.
    if not any(line['scope'] in (SETTLED, ACCRUED_SCOPE) for line in lines):
        statement_note = 'nothing_to_settle'
    else:
        statement_note = None
    return {
        'release_version': release_version, 'kind': kind, 'cutoff': cutoff.isoformat(),
        'lines': lines, 'rejections': sorted(rejections, key=lambda item: (item['key'], item['revision'], item['reason'])),
        'reconciliation': reconcile(lines),
        'inputs': {'actuals': len(inputs.work_actuals), 'stoppages': len(inputs.stoppages)},
        'settleable': statement_note is None,
    }


def reconcile(lines):
    """Reconcile occupancy, deducted time and chargeable time for a statement."""
    counts = {scope: 0 for scope in SCOPES}
    totals = {'occupied': 0.0, 'deducted': 0.0, 'chargeable': 0.0, 'allowed': 0.0, 'overtime': 0.0,
              'stoppage_reported': 0.0, 'stoppage_evidenced': 0.0, 'stoppage_in_occupancy': 0.0,
              'stoppage_overlap_unloading': 0.0, 'stoppage_overlap_deducted': 0.0,
              'stoppage_overlap_chargeable': 0.0}
    settled = 0
    for line in lines:
        counts[line['scope']] = counts.get(line['scope'], 0) + 1
        if line['scope'] != SETTLED:
            continue
        settled += 1
        occupied, deducted = line['occupied_half_hours'], line['deducted_half_hours']
        chargeable, allowed, overtime = line['chargeable_half_hours'], line['allowed_half_hours'], line['overtime_half_hours']
        if None in (occupied, deducted, chargeable, allowed, overtime):
            raise SettlementError('settlement_line_incomplete')
        if abs(occupied - deducted - chargeable) > 1e-6:
            raise SettlementError('occupancy_deduction_mismatch')
        if min(deducted, chargeable, overtime) < 0:
            raise SettlementError('negative_settlement_quantity')
        if abs(overtime - max(0.0, chargeable - allowed)) > 1e-6:
            raise SettlementError('overtime_formula_mismatch')
        stoppage = line['stoppage'] or {}
        for name, column in (('stoppage_reported', 'reported_half_hours'), ('stoppage_evidenced', 'evidenced_half_hours'),
                             ('stoppage_in_occupancy', 'in_occupancy_half_hours'),
                             ('stoppage_overlap_unloading', 'overlap_unloading_half_hours'),
                             ('stoppage_overlap_deducted', 'overlap_deducted_half_hours'),
                             ('stoppage_overlap_chargeable', 'overlap_chargeable_half_hours')):
            totals[name] += stoppage.get(column, 0.0) or 0.0
        totals['occupied'] += occupied
        totals['deducted'] += deducted
        totals['chargeable'] += chargeable
        totals['allowed'] += allowed
        totals['overtime'] += overtime
    result = {'settled_count': settled, 'counts': counts}
    for name, value in totals.items():
        result[f'{name}_half_hours'] = round(value, 6)
        result[f'{name}_hours'] = round(value / 2, 6)
    return result
