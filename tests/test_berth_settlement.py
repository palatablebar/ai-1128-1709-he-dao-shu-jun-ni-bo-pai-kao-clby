from datetime import datetime, timedelta, timezone

import pytest

from bargebill.berth_settlement.contracts import (SettlementError, StaleSettlement, StoppageInterval,
                                                   WorkActual)
from bargebill.berth_settlement.register import (preview_settlement, read_settlement,
                                                 reconciliation_by_release, sign_settlement)
from bargebill.berth_settlement.service import (ACCRUED_SCOPE, OUT_OF_SCOPE, PENDING_ACTUAL,
                                                SETTLED, partition_stoppage, reconcile, settle_release)
from bargebill.berth_settlement.timepartition import Interval, half_hours, subtract, total_seconds
from bargebill.berth_register.export import digest
from bargebill.berth_register.service import sign_tidal_berth_sheet
from bargebill.berth_register.storage import MooringRegister
from bargebill.berth_settlement.storage import SettlementRegister
from bargebill.settings import DEFAULT_BUDGET, SETTLEMENT_CUTOFF

UTC = timezone.utc


def at(text):
    value = datetime.fromisoformat(text)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def actual(key='1709-0607', revision=1, unberthed='2026-10-16T10:00:00+00:00', half_hours=20,
           started='2026-10-16T02:00:00+00:00', finished='2026-10-16T08:00:00+00:00',
           received='2026-10-16T12:00:00+00:00'):
    return WorkActual(key, revision, at(unberthed), half_hours,
                      None if started is None else at(started),
                      None if finished is None else at(finished), at(received))


def stoppage(key='1709-0607', revision=1, started='2026-10-16T02:00:00+00:00', finished='2026-10-16T08:00:00+00:00',
             ref='停航-1', received='2026-10-16T12:00:00+00:00'):
    return StoppageInterval(key, revision, at(started), at(finished), ref, at(received))


def plan_row(key, status, basis, revision=1, cohort='双舱驳', forecast=10.0):
    return {'key': key, 'revision': revision, 'cohort': cohort, 'status': status, 'forecast': forecast,
            'settlement_basis': basis}


def basis(allowed=12.0, forecast=10.0, planned=4.0, kind='cohort'):
    return {'basis': kind, 'forecast_half_hours': forecast, 'planned_unloading_half_hours': planned,
            'allowed_half_hours': allowed, 'tolerance_half_hours': None if allowed is None else allowed - forecast,
            'cohort_backcheck_count': 40, 'error_metric': 'MAE', 'cohort': '双舱驳'}


def plan(*rows):
    return {'budget': 17, 'rows': list(rows)}


def inputs(actuals=(), stoppages=()):
    from bargebill.berth_settlement.contracts import SettlementInputs
    return SettlementInputs(tuple(actuals), tuple(stoppages), ())


# --------------------------------------------------------------------------- interval algebra


def test_interval_union_never_double_counts_overlapping_reports():
    a = (Interval(at('2026-10-16T00:00:00+00:00'), at('2026-10-16T04:00:00+00:00')),
         Interval(at('2026-10-16T03:00:00+00:00'), at('2026-10-16T06:00:00+00:00')))
    assert total_seconds(a) == 6 * 3600
    assert half_hours(total_seconds(a)) == 12


def test_subtract_keeps_only_uncut_segments():
    whole = [Interval(at('2026-10-16T00:00:00+00:00'), at('2026-10-16T08:00:00+00:00'))]
    cut = [Interval(at('2026-10-16T02:00:00+00:00'), at('2026-10-16T04:00:00+00:00'))]
    leftover = subtract(whole, cut)
    assert [segment.seconds / 3600 for segment in leftover] == [2.0, 4.0]
    assert subtract(whole, [Interval(at('2026-10-17T00:00:00+00:00'), at('2026-10-17T01:00:00+00:00'))]) == whole


# --------------------------------------------------------------------------- stoppage adjudication


def test_evidenced_stoppage_inside_occupancy_is_deducted():
    part = partition_stoppage(actual(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T08:00:00+00:00',
                                     half_hours=20),
                              [stoppage(started='2026-10-16T08:00:00+00:00', finished='2026-10-16T10:00:00+00:00',
                                        ref='封航单')], planned_half_hours=4.0)
    assert part.deducted_half_hours == 4
    assert part.in_occupancy_half_hours == 4
    assert part.overlap_unloading_half_hours == 0


def test_unevidenced_stoppage_is_discarded():
    part = partition_stoppage(actual(), [stoppage(ref='   ')], planned_half_hours=4.0)
    assert part.reported_half_hours == 12
    assert part.evidenced_half_hours == 0
    assert part.deducted_half_hours == 0
    assert part.notes[0]['reason'] == 'unevidenced_stoppage_discarded'


def test_stoppage_outside_occupancy_is_not_deducted():
    # Occupancy is 02:00-10:00; a stoppage from 00:00-05:00 only counts for 02:00-05:00.
    part = partition_stoppage(actual(half_hours=16, started='2026-10-16T05:00:00+00:00',
                                     finished='2026-10-16T10:00:00+00:00'),
                              [stoppage(started='2026-10-16T00:00:00+00:00', finished='2026-10-16T05:00:00+00:00')],
                              planned_half_hours=10.0)
    assert part.reported_half_hours == 10
    assert part.in_occupancy_half_hours == 6
    assert part.deducted_half_hours == 6
    assert any(note['reason'] == 'stoppage_outside_occupancy_discarded' for note in part.notes)


def test_overlap_with_normal_unloading_is_charged_not_deducted():
    # 12 half-hours of unloading against a 4 half-hour plan: 8 are slow excess.
    # A stoppage covering the whole unloading may excuse only the excess, never
    # the ordinary handling the crew is answerable for.
    part = partition_stoppage(actual(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T08:00:00+00:00',
                                     half_hours=20),
                              [stoppage(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T08:00:00+00:00')],
                              planned_half_hours=4.0)
    assert part.overlap_unloading_half_hours == 12
    assert part.overlap_chargeable_half_hours == 8  # slow excess stays chargeable
    assert part.overlap_deducted_half_hours == 4
    assert part.deducted_half_hours == 4


def test_overlap_with_short_unloading_does_not_hide_slow_handling():
    # Stoppage 02-08, unloading 02-04 at exactly the planned pace (4 half-hours).
    # With no slow excess the whole overlap is genuine stoppage, so it is excused
    # rather than charged; the 04-08 tail is equally excused.
    part = partition_stoppage(actual(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T04:00:00+00:00',
                                     half_hours=20),
                              [stoppage(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T08:00:00+00:00')],
                              planned_half_hours=4.0)
    assert part.overlap_unloading_half_hours == 4
    assert part.overlap_chargeable_half_hours == 0
    assert part.overlap_deducted_half_hours == 4
    assert part.deducted_half_hours == 12


def test_missing_unloading_actual_accrues_instead_of_assuming():
    part = partition_stoppage(actual(started=None, finished=None), [stoppage()], planned_half_hours=4.0)
    assert any(note['reason'] == 'unloading_actual_missing' for note in part.notes)
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis())),
                               inputs([actual(started=None, finished=None)], [stoppage()]),
                               at('2026-10-16T20:00:00+00:00'))
    line = statement['lines'][0]
    assert line['scope'] == ACCRUED_SCOPE and line['reason'] == 'unloading_actual_missing'


# --------------------------------------------------------------------------- line disposition


def test_within_allowance_has_zero_overtime():
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis(allowed=20.0))),
                               inputs([actual(half_hours=20, started=None, finished=None)]),
                               at('2026-10-16T20:00:00+00:00'))
    line = statement['lines'][0]
    assert line['scope'] == SETTLED
    assert line['reason'] == 'within_allowance'
    assert line['overtime_half_hours'] == 0


def test_overtime_is_chargeable_beyond_frozen_allowance():
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis(allowed=12.0))),
                               inputs([actual(half_hours=30, started=None, finished=None)]),
                               at('2026-10-16T20:00:00+00:00'))
    line = statement['lines'][0]
    assert line['overtime_half_hours'] == 18
    assert line['scope'] == SETTLED and line['reason'] == 'overtime'


def test_accrued_line_without_same_cohort_backcheck():
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis(kind='accrued', allowed=None))),
                               inputs([actual(half_hours=30, started=None, finished=None)]),
                               at('2026-10-16T20:00:00+00:00'))
    line = statement['lines'][0]
    assert line['scope'] == ACCRUED_SCOPE and line['reason'] == 'cohort_backcheck_missing'
    assert line['overtime_half_hours'] is None


def test_accrued_line_released_by_late_same_cohort_backcheck():
    frozen = plan_row('1709-0607', 'scheduled', basis(kind='accrued', allowed=None, forecast=10.0))
    arrival = {'双舱驳': {'tolerance_half_hours': 2.0, 'count': 40, 'error_metric': 'MAE'}}
    statement = settle_release(plan(frozen), inputs([actual(half_hours=30, started=None, finished=None)]),
                               at('2026-10-16T20:00:00+00:00'), cohort_backcheck=arrival)
    line = statement['lines'][0]
    assert line['scope'] == SETTLED and line['released_by_late_backcheck'] is True
    assert line['allowed_half_hours'] == 12.0
    assert line['overtime_half_hours'] == 18
    # The frozen forecast is never replaced even when a band arrives later.
    assert line['forecast_half_hours'] == 10.0


def test_held_line_is_out_of_scope_even_with_an_actual():
    statement = settle_release(plan(plan_row('1709-0609', 'held', basis())),
                               inputs([actual(key='1709-0609')]), at('2026-10-16T20:00:00+00:00'))
    line = statement['lines'][0]
    assert line['scope'] == OUT_OF_SCOPE and line['reason'] == 'signed_not_scheduled'


def test_missing_actual_stays_pending_not_zero():
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis())), inputs(),
                               at('2026-10-16T20:00:00+00:00'))
    line = statement['lines'][0]
    assert line['scope'] == PENDING_ACTUAL and line['reason'] == 'actual_not_received'
    assert line['overtime_half_hours'] is None


def test_late_receipt_is_carried_forward_not_read():
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis())),
                               inputs([actual(received='2026-10-20T00:00:00+00:00')]),
                               at('2026-10-16T20:00:00+00:00'))
    assert statement['lines'][0]['scope'] == PENDING_ACTUAL
    assert any(row['reason'] == 'late_actual' for row in statement['rejections'])


def test_duplicate_actual_is_quarantined_not_averaged():
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis())),
                               inputs([actual(half_hours=20), actual(half_hours=24)]),
                               at('2026-10-16T20:00:00+00:00'))
    assert statement['lines'][0]['scope'] == PENDING_ACTUAL
    assert any(row['reason'] == 'duplicate_actual' for row in statement['rejections'])


def test_actual_for_unscheduled_order_is_rejected():
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis()), plan_row('1709-0609', 'held', basis())),
                               inputs([actual(key='1709-0609')]), at('2026-10-16T20:00:00+00:00'))
    assert any(row['reason'] == 'not_scheduled_in_release' for row in statement['rejections'])


# --------------------------------------------------------------------------- reconciliation


def test_reconciliation_balances_occupancy_deduction_and_chargeable():
    statement = settle_release(plan(plan_row('1709-0607', 'scheduled', basis(allowed=12.0))),
                               inputs([actual(half_hours=30, started='2026-10-16T02:00:00+00:00',
                                              finished='2026-10-16T04:00:00+00:00')],
                                      [stoppage(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T04:00:00+00:00')]),
                               at('2026-10-16T20:00:00+00:00'))
    totals = statement['reconciliation']
    assert totals['occupied_half_hours'] - totals['deducted_half_hours'] == totals['chargeable_half_hours']
    assert totals['chargeable_half_hours'] - totals['allowed_half_hours'] == totals['overtime_half_hours']


def test_reconcile_refuses_tampered_arithmetic():
    with pytest.raises(SettlementError, match='occupancy_deduction_mismatch'):
        reconcile([{'scope': SETTLED, 'occupied_half_hours': 10, 'deducted_half_hours': 2,
                    'chargeable_half_hours': 9, 'allowed_half_hours': 8, 'overtime_half_hours': 1, 'stoppage': None}])


def test_nothing_to_settle_when_only_unsettleable_lines_remain(signed):
    from bargebill.berth_settlement.contracts import SettlementInputs
    mooring_register, register, desk = signed
    only_held = plan(plan_row('1709-0609', 'held', basis()))
    statement = settle_release(only_held, inputs(), at('2026-10-16T20:00:00+00:00'))
    assert statement['settleable'] is False
    # A snapshot that only contains field facts for a held (out-of-scope) order
    # and predates every scheduled actual settles nothing; signing is refused.
    held_actual = actual(key='1709-0609', unberthed='2026-10-18T08:00:00+00:00', started=None, finished=None,
                         received='2026-10-18T10:00:00+00:00')
    sparse = SettlementInputs((held_actual,), (), ())
    with pytest.raises(SettlementError, match='nothing_to_settle'):
        preview_settlement(register, mooring_register, 1, sparse, at('2026-10-18T12:00:00+00:00'),
                           desk.cohort_backcheck())


def test_retrying_a_later_cutoff_without_new_facts_is_a_replay(signed):
    mooring_register, register, desk = signed
    first = preview_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF,
                               desk.cohort_backcheck())
    sign_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, first['document'], 0,
                    '结算员', desk.cohort_backcheck())
    again = preview_settlement(register, mooring_register, 1, desk.settlement_inputs,
                               SETTLEMENT_CUTOFF + timedelta(hours=1), desk.cohort_backcheck())
    assert again['replay'] is True and again['version'] == 1


# --------------------------------------------------------------------------- register


@pytest.fixture
def signed(tmp_path, tidal_berth_sheet_desk):
    mooring_register = MooringRegister(tmp_path / 'register.sqlite3')
    data = tidal_berth_sheet_desk.tidal_berth_sheet(DEFAULT_BUDGET)
    sign_tidal_berth_sheet(mooring_register, data, digest(data), 0, '当班签发人')
    return mooring_register, SettlementRegister(mooring_register), tidal_berth_sheet_desk


def test_signed_statement_is_immutable_and_supplementary_adds_only_new_orders(signed):
    mooring_register, register, desk = signed
    first = preview_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, desk.cohort_backcheck())
    entry = sign_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF,
                            first['document'], 0, '结算员', desk.cohort_backcheck())
    assert entry['version'] == 1 and entry['kind'] == 'settlement'
    frozen = read_settlement(register, 1)['document']
    late_cutoff = SETTLEMENT_CUTOFF + timedelta(days=4)
    second = preview_settlement(register, mooring_register, 1, desk.settlement_inputs, late_cutoff, desk.cohort_backcheck())
    assert second['kind'] == 'supplementary'
    settled_now = {line['key'] for line in second['lines'] if line['scope'] == SETTLED}
    assert settled_now and not (settled_now & {line['key'] for line in frozen['lines'] if line['scope'] == SETTLED})
    after = sign_settlement(register, mooring_register, 1, desk.settlement_inputs, late_cutoff,
                            second['document'], 1, '结算员', desk.cohort_backcheck())
    assert after['version'] == 2
    assert read_settlement(register, 1)['document'] == frozen  # original untouched


def test_retry_same_field_snapshot_returns_stored_version(signed):
    mooring_register, register, desk = signed
    first = preview_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, desk.cohort_backcheck())
    sign_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, first['document'], 0,
                    '结算员', desk.cohort_backcheck())
    replay = sign_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, first['document'], 1,
                             '结算员', desk.cohort_backcheck())
    assert replay['replay'] is True and replay['version'] == 1


def test_stale_digest_and_register_version_are_refused(signed):
    mooring_register, register, desk = signed
    first = preview_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, desk.cohort_backcheck())
    with pytest.raises(StaleSettlement, match='settlement_changed'):
        sign_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, '0' * 64, 0,
                        '结算员', desk.cohort_backcheck())
    sign_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, first['document'], 0,
                    '结算员', desk.cohort_backcheck())
    with pytest.raises(StaleSettlement):
        sign_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF + timedelta(days=4),
                        first['document'], 0, '结算员', desk.cohort_backcheck())


def test_unknown_release_cannot_be_settled(signed):
    mooring_register, register, desk = signed
    with pytest.raises(SettlementError, match='release_not_found'):
        preview_settlement(register, mooring_register, 99, desk.settlement_inputs, SETTLEMENT_CUTOFF)


def test_release_reconciliation_sums_each_statement(signed):
    mooring_register, register, desk = signed
    first = preview_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, desk.cohort_backcheck())
    sign_settlement(register, mooring_register, 1, desk.settlement_inputs, SETTLEMENT_CUTOFF, first['document'], 0,
                    '结算员', desk.cohort_backcheck())
    summary = reconciliation_by_release(register, 1)
    assert len(summary['statements']) == 1
    assert summary['totals']['overtime_half_hours'] == pytest.approx(first['reconciliation']['overtime_half_hours'])


def test_cutoff_must_carry_a_timezone(signed):
    mooring_register, register, desk = signed
    with pytest.raises(SettlementError, match='cutoff_timezone_required'):
        settle_release(desk.tidal_berth_sheet(DEFAULT_BUDGET), desk.settlement_inputs,
                       datetime(2026, 10, 17, 12, 0))


# --------------------------------------------------------------------------- boundary regressions


def test_trap_61_stoppage_overlap_does_not_swallow_slow_unloading():
    # TRAP-61: charging the whole overlap would hide real slow handling;
    # excusing none would hand the stoppage to the crew.
    part = partition_stoppage(actual(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T08:00:00+00:00',
                                     half_hours=20),
                              [stoppage(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T06:00:00+00:00')],
                              planned_half_hours=4.0)
    assert part.overlap_unloading_half_hours == 8
    assert part.overlap_chargeable_half_hours == 8  # unloading 12 - plan 4 = 8 slow excess
    assert part.overlap_deducted_half_hours == 0


def test_trap_62_unevidenced_and_out_of_occupancy_time_never_deducts():
    # TRAP-62: a stoppage without an evidence reference, or entirely outside the
    # recorded occupancy, must not relieve the crew.
    occupancy = actual(half_hours=10, started='2026-10-16T05:00:00+00:00', finished='2026-10-16T10:00:00+00:00')
    part = partition_stoppage(occupancy, [stoppage(ref='', started='2026-10-16T05:00:00+00:00',
                                                    finished='2026-10-16T10:00:00+00:00')], planned_half_hours=10.0)
    assert part.deducted_half_hours == 0
    outside = partition_stoppage(actual(half_hours=10, started='2026-10-16T05:00:00+00:00',
                                        finished='2026-10-16T10:00:00+00:00'),
                                 [stoppage(started='2026-10-16T11:00:00+00:00', finished='2026-10-16T13:00:00+00:00')],
                                 planned_half_hours=10.0)
    assert outside.deducted_half_hours == 0


def test_trap_63_line_without_pooled_fallback_is_accrued():
    # TRAP-63: an unknown/unsupported cohort must never inherit a pooled error band.
    unknown = plan_row('1709-0614', 'scheduled', {'basis': 'accrued', 'forecast_half_hours': 8.0,
                                                   'planned_unloading_half_hours': 4.0, 'allowed_half_hours': None,
                                                   'cohort_backcheck_count': 0}, cohort='新接入/待核区')
    statement = settle_release(plan(unknown), inputs([actual(key='1709-0614', half_hours=18, started=None, finished=None)]),
                               at('2026-10-16T20:00:00+00:00'),
                               cohort_backcheck={'新接入/待核区': {'tolerance_half_hours': None, 'count': 0}})
    assert statement['lines'][0]['scope'] == ACCRUED_SCOPE


def test_trap_64_late_actual_does_not_open_a_signed_statement():
    # TRAP-64: a receipt after the cutoff is carried forward; the signed
    # statement keeps the original line dispositions.
    earlier = settle_release(plan(plan_row('1709-0607', 'scheduled', basis())),
                             inputs([actual(received='2026-10-16T12:00:00+00:00')]),
                             at('2026-10-16T20:00:00+00:00'))
    later = settle_release(plan(plan_row('1709-0607', 'scheduled', basis())),
                           inputs([actual(received='2026-10-25T12:00:00+00:00')]),
                           at('2026-10-16T20:00:00+00:00'))
    assert earlier['lines'][0]['scope'] == SETTLED
    assert later['lines'][0]['scope'] == PENDING_ACTUAL
    assert [row['reason'] for row in later['rejections']] == ['late_actual']


def test_trap_65_overlapping_stoppage_reports_are_merged():
    # TRAP-65: two reports of the same stoppage must not deduct twice.
    overlapping = [stoppage(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T06:00:00+00:00', ref='甲'),
                   stoppage(started='2026-10-16T04:00:00+00:00', finished='2026-10-16T08:00:00+00:00', ref='乙')]
    part = partition_stoppage(actual(started='2026-10-16T02:00:00+00:00', finished='2026-10-16T08:00:00+00:00',
                                     half_hours=16), overlapping, planned_half_hours=12.0)
    assert part.reported_half_hours == 12   # union 02:00-08:00 is 6h
    assert part.deducted_half_hours == 12   # overlap with unloading all beyond plan -> excused
    assert part.overlap_unloading_half_hours == 12
