"""Conciliación sin modificar el motor Toast ni sus CSV de respaldo."""
from __future__ import annotations
from decimal import Decimal, InvalidOperation
from collections import defaultdict
import hashlib
import json
from gusto_client import GustoError, uuid

FIELDS = {'regular_hours': ('hourly_compensations', 'Regular Hours', 'hours'),
          'overtime_hours': ('hourly_compensations', 'Overtime', 'hours'),
          'double_overtime_hours': ('hourly_compensations', 'Double overtime', 'hours'),
          'cash_tips': ('fixed_compensations', 'Cash Tips', 'amount'),
          'paycheck_tips': ('fixed_compensations', 'Paycheck Tips', 'amount')}
UNSUPPORTED = ('missed_break_hours', 'custom_earning_distributed_service_charges',
               'custom_earning_meal_break_violation', 'bonus', 'commission', 'correction_payment', 'reimbursement')


def amount(value):
    try:
        result = Decimal(str(value if value not in (None, '') else '0'))
        if not result.is_finite() or result < 0 or result != result.quantize(Decimal('0.01')):
            raise ValueError
        return result.quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError, TypeError):
        raise GustoError('Importe u horas inválidos; no se convierte a cero.') from None


def title(value):
    return str(value or '').removesuffix(' (Primary)').strip().casefold()


def target_rows(result, company):
    rows = [dict(r) for r in result['by_company'].get(company, [])]
    manual = {}
    for item in result.get('tips_a_mano_por_renglon', []):
        if item['company'] != company:
            continue
        key = (item['gusto_employee_id'], title(item['puesto']))
        if key in manual:
            raise GustoError('Tips manuales duplicados.')
        manual[key] = item
    for row in rows:
        key = (row['gusto_employee_id'], title(row['title']))
        if key in manual:
            item = manual.pop(key)
            for dest, source in [('paycheck_tips', 'cheque'), ('cash_tips', 'efectivo'),
                                 ('custom_earning_distributed_service_charges', 'gratuity')]:
                if amount(row.get(dest)):
                    raise GustoError('Tips duplicados entre el CSV y la captura manual.')
                row[dest] = str(amount(item[source]))
    if manual:
        raise GustoError('Existen tips manuales sin fila en el resultado.')
    return rows


def audit(rows, employees):
    """No inferir identidad por nombre. Código exacto por empresa y puesto único."""
    by_code = defaultdict(list)
    for e in employees:
        code = str(e.get('employee_code') or '').strip()
        if code:
            by_code[code].append(e)
    reports, mapped = [], []
    seen = set()
    for r in rows:
        code = str(r.get('gusto_employee_id') or '').strip()
        label = f"{r.get('first_name', '')} {r.get('last_name', '')}".strip()
        candidates = by_code[code]
        report = {'Empleado': label, 'Código': code, 'Puesto': r['title']}
        status = 'OK'
        if not code or len(candidates) != 1:
            status = 'Código ausente o ambiguo en Gusto'
        else:
            e = candidates[0]
            # Una diferencia de nombre requiere revisar la correspondencia, nunca remapear.
            norm = lambda x: ' '.join(str(x or '').casefold().split())
            if norm(e.get('first_name')) != norm(r.get('first_name')) or norm(e.get('last_name')) != norm(r.get('last_name')):
                status = 'Nombre diferente en Gusto: revisar identidad'
            elif e.get('terminated') is not False or e.get('onboarding_status') not in ('onboarding_completed', 'completed'):
                status = 'Estado laboral requiere revisión'
            else:
                jobs = [j for j in e.get('jobs', []) or [] if title(j.get('title')) == title(r['title'])]
                if len(jobs) != 1:
                    status = 'Puesto ausente o ambiguo en Gusto'
                else:
                    j = jobs[0]
                    try:
                        eu, ju = uuid(e.get('uuid')), uuid(j.get('uuid'))
                        if (eu, ju) in seen:
                            raise GustoError('Fila duplicada')
                        seen.add((eu, ju))
                        report['Tarifa Gusto'] = j.get('rate')
                        report['Unidad'] = j.get('payment_unit')
                        mapped.append({**r, 'employee_uuid': eu, 'job_uuid': ju, 'rate': j.get('rate'),
                                       'payment_unit': j.get('payment_unit')})
                    except GustoError:
                        status = 'UUID inválido o fila repetida'
        report['Estado'] = status
        reports.append(report)
    known = {str(r.get('gusto_employee_id') or '').strip() for r in rows}
    extra = [{'Empleado': f"{e.get('first_name','')} {e.get('last_name','')}",
              'Código': e.get('employee_code'), 'Estado': 'No está en plantilla'}
             for e in employees if e.get('terminated') is False and str(e.get('employee_code') or '').strip() not in known]
    return reports, mapped, extra


def select_payroll(payrolls, start, end):
    matches = [p for p in payrolls if p.get('processed') is False and
               p.get('pay_period', {}).get('start_date') == str(start) and
               p.get('pay_period', {}).get('end_date') == str(end)]
    if len(matches) != 1:
        raise GustoError('No hay exactamente una nómina regular pendiente para el periodo. Revisa Gusto.')
    return uuid(matches[0].get('uuid'))


def prepared_index(prepared, payroll_uuid, start, end):
    if (uuid(prepared.get('uuid')) != payroll_uuid or prepared.get('processed') is not False or
        prepared.get('pay_period', {}).get('start_date') != str(start) or
        prepared.get('pay_period', {}).get('end_date') != str(end)):
        raise GustoError('El borrador preparado no coincide con el periodo o ya se procesó.')
    index = {}
    entries = prepared.get('employee_compensations')
    if not isinstance(entries, list):
        raise GustoError('Gusto no devolvió compensaciones del borrador.')
    for e in entries:
        key = uuid(e.get('employee_uuid'))
        if key in index:
            raise GustoError('Compensación de empleado duplicada.')
        index[key] = e
    return index


def current(entry, job, field):
    group, name, value = FIELDS[field]
    entries = entry.get(group)
    if not isinstance(entries, list):
        raise GustoError('Compensaciones incompletas en Gusto.')
    found = [c for c in entries if c.get('name') == name and c.get('job_uuid') == job]
    if len(found) != 1 or found[0].get(value) is None:
        raise GustoError(f'Concepto {name} ausente o ambiguo en el puesto; requiere revisión.')
    return amount(found[0][value])


def plan(mapped, prepared, payroll_uuid, start, end, tips_only=True):
    index = prepared_index(prepared, payroll_uuid, start, end)
    changes, pending, output = [], [], []
    for r in mapped:
        eu, ju = r['employee_uuid'], r['job_uuid']
        label = f"{r['first_name']} {r['last_name']} — {r['title']}"
        for f in UNSUPPORTED:
            if amount(r.get(f)):
                pending.append({'Empleado / puesto': label, 'Concepto manual': f, 'Valor': str(amount(r[f]))})
        if tips_only:
            for f in ('regular_hours', 'overtime_hours', 'double_overtime_hours'):
                if amount(r.get(f)):
                    pending.append({'Empleado / puesto': label, 'Concepto manual': f, 'Valor': str(amount(r[f]))})
        fields = [f for f in FIELDS if not tips_only or f.endswith('tips')]
        if not any(amount(r.get(f)) for f in fields):
            continue  # no se sobrescriben empleados sin datos
        entry = index.get(eu)
        if not entry or entry.get('excluded') is not False or not entry.get('version'):
            raise GustoError(f'Empleado sin compensación vigente o excluido del borrador: {label}')
        payload = {'employee_uuid': eu, 'job_uuid': ju, 'version': entry['version']}
        for f in fields:
            desired = amount(r.get(f))
            # El motor usa blancos para no tocar. No borrar cantidades existentes automáticamente.
            if desired == 0:
                continue
            if not f.endswith('tips') and (str(r.get('payment_unit', '')).lower() != 'hour' or not r.get('rate')):
                raise GustoError('Horas con tarifa o unidad no verificable; usa modo tips solamente.')
            before = current(entry, ju, f)
            if before != desired:
                payload[f] = str(desired)
                changes.append({'Empleado / puesto': label, 'Concepto': f, 'En Gusto': str(before), 'Propuesto': str(desired)})
        if len(payload) > 3:
            output.append(payload)
    return {'changes': changes, 'pending': pending, 'rows': output}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def verify(payload, prepared, payroll_uuid, start, end):
    index = prepared_index(prepared, payroll_uuid, start, end)
    for row in payload:
        for field in FIELDS.keys() & row.keys():
            if current(index[row['employee_uuid']], row['job_uuid'], field) != amount(row[field]):
                raise GustoError('La lectura posterior no coincide con lo enviado. No repitas la escritura sin revisar.')
