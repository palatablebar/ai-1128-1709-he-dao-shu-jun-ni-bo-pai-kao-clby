from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from .barge_manifests.service import load_barge_manifest_packet
from .tide_clearance.contracts import ManifestCorrectionWindow
from .tide_clearance.service import trace_manifest_correction, reconstruct_barge_manifest_history
from .dock_signals.service import describe_dock_stay_estimate_inputs, explain_indicators
from .mooring_poisson.service import fit, estimate_barge_manifest
from .tide_replay.service import replay_tidal_berth_sheet, review_dock_stay_estimate
from .dock_sked.contracts import TidalBerthSheetCapacity
from .dock_sked.service import prepare_tidal_berth_sheet, propose_tidal_berth_sheet_line
from .dredge_balance.service import compare, districts, tidal_berth_sheet_physical_readout, balance_tidal_berth_sheet
from .berth_register.export import digest
from .berth_settlement.basis import signed_settlement_basis
from .berth_settlement.csvio import load_settlement_inputs
from .settings import AREA_LIMIT, CHANNELS, CHANNEL_LIMITS, DEFAULT_BUDGET, MIN_GROUP, SETTLEMENT_CUTOFF, SIGNALS, TARGET_NAME
from .settings import EVALUATION_END, FREEZE, VALIDATION_START, EMBARGO_HOURS, MODEL_LABEL, CAPACITY_LABEL

ROOT = Path(__file__).resolve().parents[2]


class TidalBerthSheetDesk:
    def __init__(self, records=ROOT / 'sample_data', manifest_correction_window=None):
        self.manifest_correction_window = manifest_correction_window or ManifestCorrectionWindow(VALIDATION_START, EVALUATION_END, FREEZE, EMBARGO_HOURS)
        self.barge_manifest_intake, berthing_receipts, self.berthing_receipt_rejections = load_barge_manifest_packet(records)
        self.settlement_inputs = load_settlement_inputs(records)
        self.barge_manifest_population = reconstruct_barge_manifest_history(self.barge_manifest_intake.records, berthing_receipts, self.manifest_correction_window)
        self.dock_stay_estimate_model = fit(self.barge_manifest_population.dock_stay_estimate_training)
        self.tide_clearance_report = replay_tidal_berth_sheet(self.dock_stay_estimate_model, self.barge_manifest_population.tide_clearance_holdout)
        self.active_barge_manifests = {row.key: row for row in self.barge_manifest_population.active_barge_manifests}
        self.dock_stay_estimates = {key: estimate_barge_manifest(self.dock_stay_estimate_model, barge_manifest, attribution=True) for key, barge_manifest in self.active_barge_manifests.items()}
        self.forecasts = {key: review_dock_stay_estimate(self.active_barge_manifests[key], dock_stay_estimate, self.tide_clearance_report)
                          for key, dock_stay_estimate in self.dock_stay_estimates.items()}
        self.replay = lru_cache(maxsize=16)(self._replay)

    def _replay(self, budget):
        return compare(self.dock_stay_estimate_model, self.tide_clearance_report, self.barge_manifest_population.tide_clearance_holdout, self.tidal_berth_sheet_capacity(budget)).json()

    def tidal_berth_sheet_capacity(self, budget):
        if not isinstance(budget, int) or not 0 <= budget <= 150:
            raise ValueError('budget_out_of_range')
        return TidalBerthSheetCapacity(budget, CHANNEL_LIMITS, AREA_LIMIT)

    def tidal_berth_sheet(self, budget=DEFAULT_BUDGET):
        tidal_berth_sheet_capacity = self.tidal_berth_sheet_capacity(budget)
        choices = [propose_tidal_berth_sheet_line(row, self.forecasts[key], self.manifest_correction_window.manifest_correction_frozen_at) for key, row in self.active_barge_manifests.items()]
        tidal_berth_sheet = prepare_tidal_berth_sheet(choices, tidal_berth_sheet_capacity)
        audit = balance_tidal_berth_sheet(tidal_berth_sheet, tidal_berth_sheet_capacity)
        rows = []
        for item in tidal_berth_sheet.rows:
            key = item.propose_tidal_berth_sheet_line.key
            forecast = self.forecasts[key]
            rows.append({**item.barge_manifest_reference(), **forecast.serialize(),
                         'revision': self.active_barge_manifests[key].manifest_revision, 'impact': self.active_barge_manifests[key].dredge_rank,
                         'settlement_basis': signed_settlement_basis(self.active_barge_manifests[key], forecast.chosen, self.tide_clearance_report),
                         'operational_evidence': tidal_berth_sheet_physical_readout(self.active_barge_manifests[key], forecast.chosen, item, self.dock_stay_estimate_model.barge_manifest_reference)})
        return {'budget': budget, 'freeze': self.manifest_correction_window.manifest_correction_frozen_at.isoformat(), 'audit': audit,
                'model_validated': self.tide_clearance_report.usable, 'rows': rows, 'districts': districts(tidal_berth_sheet)}

    def preview_tidal_berth_sheet(self, budget=DEFAULT_BUDGET):
        tidal_berth_sheet = self.tidal_berth_sheet(budget)
        return {'plan': tidal_berth_sheet, 'document': digest(tidal_berth_sheet), 'backcheck': self.tide_clearance_report.serialize(),
                'replay': self.replay(budget), 'dataset': self.barge_manifest_population.counts(),
                'model': MODEL_LABEL, 'capacity_label': CAPACITY_LABEL, 'target': TARGET_NAME, 'channels': CHANNELS}

    def ingest_settlement_inputs(self, kind, text):
        """Validate and fold field records into the live settlement workbook."""
        from .berth_settlement.contracts import SettlementInputRejection
        from .berth_settlement.csvio import import_stoppages, import_work_actuals
        parser = import_work_actuals if kind == 'actuals' else import_stoppages
        records, rejections, retries = parser(text)
        before = self.settlement_inputs
        merged = self.settlement_inputs.merge(
            kind, records, [SettlementInputRejection(line, key, reason) for line, key, reason in rejections], retries)
        self.settlement_inputs = merged
        conflicts = [{'key': row.key, 'reason': row.reason} for row in merged.rejections[len(before.rejections) + len(rejections):]]
        return {'kind': kind, 'accepted': len(records), 'retries': retries,
                'rejected': [{'line': line, 'key': key, 'reason': reason} for line, key, reason in rejections],
                'conflicts': conflicts, 'counts': merged.counts()}

    def cohort_backcheck(self):
        """Current same-cohort error bands, used only to release accrued lines."""
        return {cohort: {'tolerance_half_hours': metrics.dock_stay_estimate_error_width,
                         'count': metrics.count, 'error_metric': self.tide_clearance_report.metric}
                for cohort, metrics in self.tide_clearance_report.groups.items()
                if metrics.count >= MIN_GROUP and metrics.dock_stay_estimate_error_width is not None}

    def settlement_preview(self, plan, cutoff=None, settled_before=(), kind='settlement'):
        """Settlement lines for a signed plan; the digest is added by the register."""
        from .berth_settlement.service import settle_release
        return settle_release(plan, self.settlement_inputs, cutoff or SETTLEMENT_CUTOFF,
                              settled_before, release_version=None, kind=kind,
                              cohort_backcheck=self.cohort_backcheck())

    def survey(self):
        return {'counts': self.barge_manifest_population.counts(), 'retries': self.barge_manifest_intake.barge_manifest_retries,
                'rejected': [asdict(entry) for entry in self.barge_manifest_intake.barge_manifest_rejections],
                'invalid_receipts': [asdict(entry) for entry in self.berthing_receipt_rejections],
                'settlement_inputs': self.settlement_inputs.counts(),
                'settlement_rejected': [asdict(entry) for entry in self.settlement_inputs.rejections]}

    def detail(self, key):
        if key not in self.active_barge_manifests:
            evidence = trace_manifest_correction(self.barge_manifest_population, key)
            return {'key': key, 'evidence': evidence} if evidence else None
        row = self.active_barge_manifests[key]
        measurements = {label: value for (_, label, *_), value in zip(SIGNALS, row.values, strict=True)}
        return {'key': key, 'area': row.wharf_sector, 'cohort': row.hull_class, 'due_at': row.sail_tide_limit.isoformat(),
                'evidence': trace_manifest_correction(self.barge_manifest_population, key), 'measurements': measurements,
                'indicators': explain_indicators(self.dock_stay_estimate_model.barge_manifest_reference, row),
                'estimator': self.dock_stay_estimates[key].display(), 'review': self.forecasts[key].serialize()}

    def tidal_berth_sheet_channel_audit(self):
        from .dredge_balance.service import operations_readout
        from .dock_sked.service import prepare_tidal_berth_sheet, propose_tidal_berth_sheet_line
        choices = [propose_tidal_berth_sheet_line(row, self.forecasts[key], self.manifest_correction_window.manifest_correction_frozen_at) for key, row in self.active_barge_manifests.items()]
        sheet = prepare_tidal_berth_sheet(choices, self.tidal_berth_sheet_capacity(DEFAULT_BUDGET))
        berthing_receipt_outcomes = {key: dock_stay_estimate.value for key, dock_stay_estimate in self.dock_stay_estimates.items()}
        return operations_readout(sheet, berthing_receipt_outcomes)

    def features(self):
        return describe_dock_stay_estimate_inputs(self.dock_stay_estimate_model.barge_manifest_reference)

    def dock_stay_estimate_stability(self, key):
        from .mooring_poisson.service import dock_stay_estimate_sensitivity
        barge_manifest = self.active_barge_manifests.get(key)
        return dock_stay_estimate_sensitivity(self.dock_stay_estimate_model, barge_manifest) if barge_manifest else None

    def stamps(self, key):
        from .tide_clearance.service import barge_manifest_offered_versions
        return barge_manifest_offered_versions(self.barge_manifest_population, self.barge_manifest_intake.records, key)

    def tide_clearance_signal_summary(self):
        from .dock_signals.service import drift_report
        from .tide_replay.service import tide_clearance_register
        return {'population': drift_report(self.barge_manifest_population.dock_stay_estimate_training, self.active_barge_manifests.values()),
                'cohorts': tide_clearance_register(self.active_barge_manifests.values(), self.dock_stay_estimates, self.tide_clearance_report)}

    def alternatives(self, before, after):
        from .dock_sked.service import scenario
        tidal_berth_sheet_candidates = [propose_tidal_berth_sheet_line(row, self.forecasts[key], self.manifest_correction_window.manifest_correction_frozen_at) for key, row in self.active_barge_manifests.items()]
        return scenario(tidal_berth_sheet_candidates, self.tidal_berth_sheet_capacity(before), self.tidal_berth_sheet_capacity(after))
