"""Append-only settlement statements over immutable signed releases.

A signed settlement statement is never rewritten.  Later field records are
handled by a supplementary statement that only covers work orders not yet
dispositioned; the original statement stays byte-identical.  A retry with the
same release, cutoff and field facts returns the stored statement instead of
appending a duplicate.
"""
import json
from datetime import datetime, timezone

from .contracts import SettlementError, StaleSettlement
from .service import OUT_OF_SCOPE, PENDING_ACTUAL, SETTLED, settle_release
from .storage import HEAD, version
from ..berth_register.export import canonical, digest
from ..berth_register.service import read_mooring_register

DISPOSITIONED = (SETTLED, OUT_OF_SCOPE)


def _fact_key(item):
    tail = item.stopped_to if hasattr(item, 'stopped_to') else item.unberthed_at
    return item.key, item.manifest_revision, item.port_received, tail


def settlement_input_digest(signed_plan, inputs, cutoff, cohort_backcheck=None):
    """Identity of the snapshot a statement reads.

    The cutoff is represented only through *which* field facts it admits, so a
    retry with a later cutoff but no new records is the same settlement.  New
    receipts, or a same-cohort backcheck that releases an accrued line, change
    the digest and justify a supplementary statement.
    """
    facts = []
    for actual in sorted((item for item in inputs.work_actuals if item.port_received <= cutoff), key=_fact_key):
        facts.append(['actual', actual.key, actual.manifest_revision,
                      actual.unberthed_at.isoformat(), actual.occupied_half_hours,
                      actual.unloading_started_at.isoformat() if actual.unloading_started_at else None,
                      actual.unloading_finished_at.isoformat() if actual.unloading_finished_at else None,
                      actual.port_received.isoformat()])
    for stoppage in sorted((item for item in inputs.stoppages if item.port_received <= cutoff), key=_fact_key):
        facts.append(['stoppage', stoppage.key, stoppage.manifest_revision, stoppage.stopped_from.isoformat(),
                      stoppage.stopped_to.isoformat(), stoppage.evidence_ref, stoppage.port_received.isoformat()])
    backchecks = {cohort: entry.get('tolerance_half_hours') for cohort, entry in sorted((cohort_backcheck or {}).items())}
    return digest({'plan': signed_plan, 'facts': facts, 'cohort_backcheck': backchecks})


def list_settlements(register, limit=30, before=None):
    if not 1 <= limit <= 100 or (before is not None and before < 1):
        raise SettlementError('invalid_history_window')
    with register.connection() as database:
        if before is None:
            rows = database.execute(f'SELECT {HEAD} FROM settlements ORDER BY version DESC LIMIT ?', (limit,)).fetchall()
        else:
            rows = database.execute(f'SELECT {HEAD} FROM settlements WHERE version < ? ORDER BY version DESC LIMIT ?',
                                    (before, limit)).fetchall()
    return [dict(record) for record in rows]


def read_settlement(register, requested):
    with register.connection() as database:
        row = database.execute(f'SELECT {HEAD}, body FROM settlements WHERE version = ?', (requested,)).fetchone()
    if row is None:
        return None
    metadata = dict(row)
    statement = json.loads(metadata.pop('body'))
    return {'statement': metadata, 'document': statement}


def active_settlements(register):
    with register.connection() as database:
        return version(database)


def release_statements(register, release_version):
    with register.connection() as database:
        rows = database.execute(f'SELECT {HEAD} FROM settlements WHERE release_version = ? ORDER BY version',
                                (release_version,)).fetchall()
    return [dict(record) for record in rows]


def prior_dispositions(register, release_version):
    """Latest disposition per work order across earlier statements of a release."""
    with register.connection() as database:
        rows = database.execute('SELECT version, body FROM settlements WHERE release_version = ? ORDER BY version',
                                (release_version,)).fetchall()
    dispositions = {}
    for row in rows:
        for line in json.loads(row['body'])['lines']:
            identity = (line['key'], line['revision'])
            if line['scope'] == PENDING_ACTUAL:
                continue
            dispositions[identity] = {'scope': line['scope'], 'statement': row['version']}
    return dispositions


def _blocked(dispositions):
    return {identity for identity, entry in dispositions.items() if entry['scope'] in DISPOSITIONED}


def _existing_for(register, release_version, input_digest):
    for metadata in release_statements(register, release_version):
        stored = read_settlement(register, metadata['version'])
        if stored['document'].get('input_digest') == input_digest:
            return metadata, stored['document']
    return None, None


def _build(register, mooring_register, release_version, inputs, cutoff, cohort_backcheck):
    data = read_mooring_register(mooring_register, release_version)
    if data is None:
        raise SettlementError('release_not_found')
    input_digest = settlement_input_digest(data['plan'], inputs, cutoff, cohort_backcheck)
    metadata, existing = _existing_for(register, release_version, input_digest)
    if existing is not None:
        return None, existing, metadata, True
    dispositions = prior_dispositions(register, release_version)
    previous = release_statements(register, release_version)
    kind = 'supplementary' if previous else 'settlement'
    statement = settle_release(data['plan'], inputs, cutoff, _blocked(dispositions), release_version, kind, cohort_backcheck)
    if not statement['settleable']:
        raise SettlementError('nothing_to_settle')
    statement['prior_statements'] = [entry['version'] for entry in previous]
    statement['prior_dispositions'] = {f'{key}#{revision}': entry for (key, revision), entry in sorted(dispositions.items())}
    statement['input_digest'] = input_digest
    return data, statement, None, False


def preview_settlement(register, mooring_register, release_version, inputs, cutoff, cohort_backcheck=None):
    _, statement, metadata, replay = _build(register, mooring_register, release_version, inputs, cutoff, cohort_backcheck)
    if replay:
        return {**statement, 'document': metadata['document'], 'version': metadata['version'],
                'issued_at': metadata['issued_at'], 'replay': True}
    return {**statement, 'document': digest(statement), 'replay': False}


def sign_settlement(register, mooring_register, release_version, inputs, cutoff, claimed_digest,
                    expected_version, operator, cohort_backcheck=None):
    """Record a settlement statement.  Earlier statements are never rewritten."""
    operator = operator.strip()
    if not operator or len(operator) > 40 or not operator.isprintable():
        raise SettlementError('invalid_operator')
    _, statement, metadata, replay = _build(register, mooring_register, release_version, inputs, cutoff, cohort_backcheck)
    if replay:
        if claimed_digest != metadata['document']:
            raise StaleSettlement('settlement_changed')
        return dict(metadata) | {'replay': True}
    fingerprint = digest(statement)
    if claimed_digest != fingerprint:
        raise StaleSettlement('settlement_changed')
    body = canonical(statement)
    with register.transaction() as database:
        existing = database.execute(f'SELECT {HEAD} FROM settlements WHERE document = ?', (fingerprint,)).fetchone()
        if existing:
            return dict(existing) | {'replay': True}
        latest = version(database)
        if latest != expected_version:
            raise StaleSettlement('settlement_register_changed')
        counts = statement['reconciliation']['counts']
        entry = {'version': latest + 1, 'document': fingerprint,
                 'issued_at': datetime.now(timezone.utc).isoformat(), 'operator': operator,
                 'release_version': release_version, 'kind': statement['kind'],
                 'item_count': statement['reconciliation']['settled_count'] + counts.get('accrued', 0)}
        database.execute(f'INSERT INTO settlements ({HEAD}, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                         (entry['version'], entry['document'], entry['issued_at'], entry['operator'],
                          entry['release_version'], entry['kind'], entry['item_count'], body))
    return entry | {'replay': False}


def reconciliation_by_release(register, release_version):
    """Read-only reconciliation across every statement of one signed release."""
    rows = release_statements(register, release_version)
    statements = []
    totals = {'occupied_half_hours': 0.0, 'deducted_half_hours': 0.0, 'chargeable_half_hours': 0.0,
              'allowed_half_hours': 0.0, 'overtime_half_hours': 0.0}
    for metadata in rows:
        statement = read_settlement(register, metadata['version'])['document']
        reconciliation = statement['reconciliation']
        for name in totals:
            totals[name] += reconciliation[name]
        statements.append({'version': metadata['version'], 'kind': metadata['kind'], 'cutoff': statement['cutoff'],
                           'settled_count': reconciliation['settled_count'],
                           'overtime_half_hours': reconciliation['overtime_half_hours'],
                           'reconciliation': reconciliation})
    return {'release_version': release_version, 'statements': statements,
            'totals': {name: round(value, 6) for name, value in totals.items()}}
