"""CSV intake for field actuals, unloading facts and stoppage intervals."""
import csv
from datetime import timedelta
from io import StringIO

from .contracts import SettlementInputError, StoppageInterval, WorkActual
from ..barge_manifests.csvio import instant, unsigned

ACTUAL_FIELDS = ('key', 'revision', 'unberthed_at', 'occupied_half_hours',
                 'unloading_started_at', 'unloading_finished_at', 'received_at')
NATIVE_ACTUAL_COLUMNS = ('voyage_manifest', 'manifest_revision', 'unberthed_at', 'occupied_half_hours',
                         'unloading_started_at', 'unloading_finished_at', 'tide_slip_received')
STOPPAGE_FIELDS = ('key', 'revision', 'stopped_from', 'stopped_to', 'evidence_ref', 'received_at')
NATIVE_STOPPAGE_COLUMNS = ('voyage_manifest', 'manifest_revision', 'stopped_from', 'stopped_to', 'evidence_ref', 'port_received')

_BLANK = ('', 'NA', 'NULL')


def _reader(text, fields, native):
    table = csv.DictReader(StringIO(text), strict=True)
    if not table.fieldnames:
        raise SettlementInputError('empty_file')
    table.fieldnames[0] = table.fieldnames[0].lstrip('﻿')
    header = tuple(table.fieldnames)
    if len(header) != len(set(header)):
        raise SettlementInputError('invalid_header')
    if set(header) not in (set(fields), set(native)):
        raise SettlementInputError('invalid_header')
    return table


def _cells(row, fields, native):
    if 'voyage_manifest' not in row:
        return {field: row[field] for field in fields}
    return {field: row[native_name] for field, native_name in zip(fields, native, strict=True)}


def _identity(cells):
    key = cells['key'].strip()
    if not key or len(key) > 48 or any(character in key for character in '\r\n\t'):
        raise SettlementInputError('invalid_ticket_key')
    return key, unsigned(cells['revision'], 1, 999, 'invalid_revision')


def parse_work_actual(row) -> WorkActual:
    cells = _cells(row, ACTUAL_FIELDS, NATIVE_ACTUAL_COLUMNS)
    key, revision = _identity(cells)
    unberthed = instant(cells['unberthed_at'])
    received = instant(cells['received_at'])
    occupied = unsigned(cells['occupied_half_hours'], 1, 400, 'invalid_occupied_half_hours')
    if received < unberthed:
        raise SettlementInputError('invalid_date_order')
    start_raw, finish_raw = cells['unloading_started_at'].strip(), cells['unloading_finished_at'].strip()
    if (start_raw in _BLANK) != (finish_raw in _BLANK):
        raise SettlementInputError('incomplete_unloading')
    if start_raw in _BLANK:
        started = finished = None
    else:
        started, finished = instant(start_raw), instant(finish_raw)
        if finished <= started:
            raise SettlementInputError('invalid_unloading_order')
        occupancy_start = unberthed - timedelta(hours=occupied / 2)
        if started < occupancy_start or finished > unberthed:
            raise SettlementInputError('unloading_outside_occupancy')
        if received < finished:
            raise SettlementInputError('invalid_date_order')
    return WorkActual(key, revision, unberthed, occupied, started, finished, received)


def parse_stoppage(row) -> StoppageInterval:
    cells = _cells(row, STOPPAGE_FIELDS, NATIVE_STOPPAGE_COLUMNS)
    key, revision = _identity(cells)
    stopped_from, stopped_to = instant(cells['stopped_from']), instant(cells['stopped_to'])
    if stopped_to <= stopped_from:
        raise SettlementInputError('invalid_stoppage_window')
    received = instant(cells['received_at'])
    if received < stopped_to:
        raise SettlementInputError('invalid_date_order')
    evidence_ref = cells['evidence_ref'].strip()
    if len(evidence_ref) > 120 or any(character in evidence_ref for character in '\r\n\t'):
        raise SettlementInputError('invalid_evidence_ref')
    return StoppageInterval(key, revision, stopped_from, stopped_to, evidence_ref, received)


def _decode(text, fields, native, parser):
    table = _reader(text, fields, native)
    good, invalid = [], []
    try:
        for row in table:
            key = (row.get('voyage_manifest') or row.get('key') or '').strip()
            try:
                good.append((table.line_num, parser(row)))
            except (ValueError, KeyError) as failure:
                invalid.append((table.line_num, key, str(failure)))
    except csv.Error as failure:
        raise SettlementInputError(f'malformed_csv at line {table.line_num}') from failure
    return good, invalid


def _resolve_actuals(entries):
    """Duplicate transfers are retried; differing payloads for one identity are quarantined."""
    approved, invalid, retries = [], [], 0
    grouped = {}
    for line, record in entries:
        grouped.setdefault(record.identity, []).append((line, record))
    for identity in sorted(grouped):
        claims = grouped[identity]
        first = claims[0][1]
        if all(claim == first for _, claim in claims[1:]):
            approved.append(first)
            retries += len(claims) - 1
        else:
            invalid.extend((line, record.key, 'conflicting_actual') for line, record in claims)
    return approved, invalid, retries


def _resolve_stoppages(entries):
    """Exact repeats are retried; the same window with different evidence is quarantined."""
    approved, invalid, retries = [], [], 0
    seen = {}
    conflicting = set()
    for line, record in entries:
        window = (record.identity, record.stopped_from, record.stopped_to)
        if window in seen:
            if seen[window] == record:
                retries += 1
            else:
                conflicting.add(window)
                invalid.append((line, record.key, 'conflicting_stoppage'))
            continue
        seen[window] = record
        approved.append((line, record))
    if conflicting:
        invalid.extend((line, record.key, 'conflicting_stoppage') for line, record in approved
                       if (record.identity, record.stopped_from, record.stopped_to) in conflicting)
        approved = [(line, record) for line, record in approved
                    if (record.identity, record.stopped_from, record.stopped_to) not in conflicting]
    return [record for _, record in approved], invalid, retries


def import_work_actuals(text):
    entries, invalid = _decode(text, ACTUAL_FIELDS, NATIVE_ACTUAL_COLUMNS, parse_work_actual)
    records, duplicates, retries = _resolve_actuals(entries)
    return tuple(records), tuple(invalid + duplicates), retries


def import_stoppages(text):
    entries, invalid = _decode(text, STOPPAGE_FIELDS, NATIVE_STOPPAGE_COLUMNS, parse_stoppage)
    records, conflicts, retries = _resolve_stoppages(entries)
    return tuple(records), tuple(invalid + conflicts), retries


def load_settlement_inputs(directory):
    """Read optional field books.  Missing books mean no field records yet."""
    from pathlib import Path
    from .contracts import SettlementInputRejection, SettlementInputs
    directory = Path(directory)
    actual_path, stoppage_path = directory / 'work_actuals.csv', directory / 'stoppages.csv'
    actuals, actual_rejections, actual_retries = ((), (), 0) if not actual_path.is_file() else import_work_actuals(actual_path.read_text(encoding='utf-8-sig'))
    stoppages, stoppage_rejections, stoppage_retries = ((), (), 0) if not stoppage_path.is_file() else import_stoppages(stoppage_path.read_text(encoding='utf-8-sig'))
    rejections = tuple(SettlementInputRejection(line, key, reason) for line, key, reason in actual_rejections)
    rejections += tuple(SettlementInputRejection(line, key, reason) for line, key, reason in stoppage_rejections)
    return SettlementInputs(actuals, stoppages, tuple(sorted(rejections, key=lambda item: (item.line, item.key))),
                            actual_retries + stoppage_retries)


def export_settlement_csv(statement):
    """Reconcilable statement: occupancy, deduction and chargeable time per line."""
    import csv
    from io import StringIO
    from ..berth_register.export import spreadsheet
    sheet = StringIO(newline='')
    writer = csv.writer(sheet)
    writer.writerow(['单据', '修订', '分类', '结算范围', '依据', '预计占泊半小时数', '同批回验容差',
                     '允许半小时数', '实占半小时数', '扣时半小时数', '计责半小时数',
                     '重叠卸载半小时数', '停航报告半小时数', '不计责原因'])
    for line in statement['lines']:
        stoppage = line.get('stoppage') or {}
        notes = ' / '.join(f"{note['reason']}={note['half_hours']:g}" for note in stoppage.get('notes', ()))
        writer.writerow(tuple(map(spreadsheet, (
            line['key'], line['revision'], line['cohort'], line['scope'], line['reason'],
            '' if line['forecast_half_hours'] is None else line['forecast_half_hours'],
            '' if line['tolerance_half_hours'] is None else line['tolerance_half_hours'],
            '' if line['allowed_half_hours'] is None else line['allowed_half_hours'],
            '' if line['occupied_half_hours'] is None else line['occupied_half_hours'],
            '' if line['deducted_half_hours'] is None else line['deducted_half_hours'],
            '' if line['chargeable_half_hours'] is None else line['chargeable_half_hours'],
            '' if line['stoppage'] is None else stoppage.get('overlap_unloading_half_hours', ''),
            '' if line['stoppage'] is None else stoppage.get('reported_half_hours', ''),
            notes,
        ))))
    return '﻿' + sheet.getvalue()
