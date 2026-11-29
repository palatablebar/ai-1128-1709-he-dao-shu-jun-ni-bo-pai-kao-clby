"""Frozen settlement basis attached to every signed plan row.

Settlement must never re-estimate with a model fitted on later outcomes, and
must never borrow another cohort's error.  Each row therefore freezes, at
signing time: the chosen forecast, the planned unloading workload derived from
the readings visible then, and the absolute-error band of the *same cohort's*
backcheck.  A cohort with no comparable backcheck is accrued (挂账) until one
exists; it is not settled against the pooled error.
"""
from ..settings import MIN_GROUP

COHORT_BACKCHECK = 'cohort'
ACCRUED = 'accrued'


def planned_unloading_half_hours(barge_manifest):
    values = getattr(barge_manifest, 'values', None)
    if not values or len(values) < 3:
        return None
    silt_m3, _, unloading_rate = values
    if silt_m3 is None or unloading_rate is None or unloading_rate <= 0:
        return None
    return 2 * silt_m3 / unloading_rate


def signed_settlement_basis(barge_manifest, forecast_half_hours, tide_clearance_report):
    group = tide_clearance_report.groups.get(barge_manifest.hull_class)
    tolerance = None
    if tide_clearance_report.usable and group is not None and group.count >= MIN_GROUP:
        tolerance = group.dock_stay_estimate_error_width
    planned = planned_unloading_half_hours(barge_manifest)
    basis = {
        'forecast_half_hours': None if forecast_half_hours is None else round(forecast_half_hours, 6),
        'planned_unloading_half_hours': None if planned is None else round(planned, 6),
        'cohort_backcheck_count': group.count if group is not None else 0,
        'error_metric': tide_clearance_report.metric,
        'cohort': barge_manifest.hull_class,
    }
    if tolerance is None or forecast_half_hours is None:
        return {**basis, 'basis': ACCRUED, 'tolerance_half_hours': None, 'allowed_half_hours': None}
    return {**basis, 'basis': COHORT_BACKCHECK, 'tolerance_half_hours': round(tolerance, 6),
            'allowed_half_hours': round(forecast_half_hours + tolerance, 6)}
