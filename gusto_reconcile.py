"""Read-only reconciliation. Never changes maps, rates, payrolls or engine outputs."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from gusto_sync import audit, title


def code(value):
    return str(value or '').strip()


def money(value):
    try:
        x = Decimal(str(value))
        return x if x.is_finite() and x > 0 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def name(e):
    return ' '.join(str(e.get(k) or '').strip() for k in ('first_name', 'last_name')).strip()


def validated_catalog(template, roster):
    """Audit plus stricter catalog checks; duplicate/blank/primary ambiguity is not OK."""
    reports, mapped, _ = audit(template, roster)
    key = lambda r: (code(r.get('gusto_employee_id')), title(r.get('title')))
    counts = Counter(key(r) for r in template)
    candidates = {key(r):r for r in mapped}
    jobs = {(e.get('uuid'), j.get('uuid')):j for e in roster for j in e.get('jobs', [])}
    valid = []
    for original, report in zip(template, reports):
        k = key(original)
        if counts[k] != 1:
            report['Estado'] = 'Fila duplicada en plantilla'
        elif not k[1]:
            report['Estado'] = 'Puesto vacío: revisar'
        elif report['Estado'] == 'OK':
            r = candidates[k]
            job = jobs[(r['employee_uuid'],r['job_uuid'])]
            primary = job.get('primary')
            if not isinstance(primary,bool) or primary != str(original.get('title') or '').strip().endswith(' (Primary)'):
                report['Estado'] = 'Puesto primario no coincide / no verificable'
            else:
                valid.append(r)
    return reports, valid


def catalog(template, roster):
    """Compare all template rows and live jobs, including missing secondary jobs."""
    reports, mapped = validated_catalog(template, roster)
    existing = {(r['employee_uuid'], r['job_uuid']) for r in mapped}
    missing = []
    for e in roster:
        for j in e.get('jobs', []):
            if (e.get('uuid'), j.get('uuid')) not in existing:
                missing.append({'Empleado': name(e), 'Código': code(e.get('employee_code')),
                                'Puesto': j.get('title'), 'Tarifa actual Gusto': j.get('rate'),
                                'Unidad': j.get('payment_unit'),
                                'Estado': 'Puesto sin fila de plantilla validada'})
    return reports, missing


def toast_roster(records, overrides, location, roster):
    """Existing confirmed mapping only; never infer identity by name or email."""
    by_code = defaultdict(list)
    for e in roster:
        by_code[code(e.get('employee_code'))].append(e)
    out, seen = [], set()
    for t in records:
        if t.get('deleted') is True:
            continue
        guid = t.get('guid')
        m = overrides.get(guid, {})
        c = code(m.get('gusto_employee_id'))
        label = ' '.join(str(t.get(k) or '').strip() for k in ('firstName', 'lastName')).strip()
        candidates = by_code[c]
        if m.get('excluir'):
            status = 'Excluido por mapa'
        elif not c or m.get('pendiente'):
            status = 'Mapeo pendiente / sin confirmar'
        elif m.get('toast_location') != location:
            status = 'Sucursal del mapa no coincide'
        elif len(candidates) != 1:
            status = 'Código ausente o ambiguo en activos Gusto'
        elif candidates[0].get('terminated') is not False or candidates[0].get('onboarding_status') not in ('onboarding_completed','completed'):
            status = 'Estado laboral requiere revisión'
        elif title(label) != title(name(candidates[0])):
            status = 'Nombre diferente: revisar identidad'
        else:
            status = 'OK'
        if status == 'OK':
            seen.add(c)
        out.append({'Toast':label, 'Código':c, 'Gusto':name(candidates[0]) if len(candidates)==1 else '', 'Estado':status})
    counts = Counter(r['Código'] for r in out if r['Estado']=='OK')
    for r in out:
        if r['Estado']=='OK' and counts[r['Código']]>1:
            r['Estado']='Varios registros Toast para el código: revisar'
            seen.discard(r['Código'])
    missing = [{'Empleado':name(e),'Código':code(e.get('employee_code')), 'Estado':'Sin correspondencia Toast validada'}
               for e in roster if code(e.get('employee_code')) not in seen]
    return out, missing


def job_catalog(records, mapping, location, roster, normalize):
    titles = {title(j.get('title')) for e in roster for j in e.get('jobs', []) if title(j.get('title'))}
    rows = []
    for j in records:
        if j.get('deleted') is True:
            continue
        source = j.get('title') or ''
        mapped = mapping.get((location, normalize(source)), '')
        status = 'OK' if mapped and title(mapped) in titles else 'Puesto sin mapeo o ausente en Gusto'
        rows.append({'Puesto Toast':source, 'Puesto Gusto (mapa)':mapped,'Estado':status})
    return rows


# Estados de rate_for_day en los que la compensación de Gusto no se puede usar para un
# turno por hora. 'Turno anterior a tarifa vigente' no está: es falta de historial.
UNVERIFIABLE_GUSTO = frozenset({'Compensación vigente no verificable', 'Fecha de vigencia no verificable',
                                'Puesto no horario o unidad no verificable', 'Tarifa Gusto no verificable'})


def rate_for_day(job, day):
    """Use current compensation only when its effective date covers the shift.
    List endpoint may omit history; never extrapolate before the effective date.
    A known current rate is not proof of complete historical coverage.
    """
    comps = job.get('compensations') or []
    current = [c for c in comps if c.get('uuid') and c.get('uuid') == job.get('current_compensation_uuid')]
    if len(current) != 1:
        return None, 'Compensación vigente no verificable'
    c = current[0]
    try:
        effective = date.fromisoformat(c.get('effective_date') or '')
        if date.fromisoformat(day) < effective:
            return None, 'Turno anterior a tarifa vigente: revisar historial'
    except (ValueError, TypeError):
        return None, 'Fecha de vigencia no verificable'
    if str(c.get('payment_unit') or '').casefold() != 'hour' or str(job.get('payment_unit') or '').casefold() != 'hour':
        return None, 'Puesto no horario o unidad no verificable'
    rate = money(c.get('rate'))
    if rate is None or rate != money(job.get('rate')):
        return None, 'Tarifa Gusto no verificable'
    return rate, ''


def shift_rates(shifts, roster, template):
    """Compare source shifts, including unknowns; do not change payable hours."""
    _, mapped = validated_catalog(template, roster)
    valid = {(code(r['gusto_employee_id']), title(r['title'])):r for r in mapped}
    # Reject duplicate template rows even when the first was accepted by audit.
    counts = Counter((code(r.get('gusto_employee_id')), title(r.get('title'))) for r in template)
    jobs = {(e.get('uuid'),j.get('uuid')):j for e in roster for j in e.get('jobs', [])}
    out = []
    for s in shifts:
        k = (code(s.get('code')), title(s.get('gusto_title')))
        r = valid.get(k) if counts[k]==1 else None
        actual = money(s.get('rate'))
        expected = None
        if not r or not k[1] or s.get('excluded') or s.get('pending'):
            status = 'Identidad o puesto sin verificar'
        elif not s.get('identity_verified') and title(name(s)) != title(name(r)):
            status = 'Nombre Toast y plantilla distinto: revisar identidad'
        elif s.get('open'):
            status = 'Turno abierto: revisar'
        elif actual is None:
            status = 'Tarifa Toast ausente / no positiva: revisar'
            # Las horas van igual al puesto de Gusto: se revisa su compensación aunque Toast
            # no traiga tarifa, para que un puesto que no es por hora o cuya compensación no
            # se puede verificar no quede escondido detrás de este aviso. Si Gusto sí tiene
            # tarifa, se muestra (y la revisión de salario mínimo la puede comparar).
            expected, gusto_status = rate_for_day(jobs[(r['employee_uuid'],r['job_uuid'])], s['date'])
            if expected is None and gusto_status in UNVERIFIABLE_GUSTO:
                status = gusto_status
        else:
            expected, status = rate_for_day(jobs[(r['employee_uuid'],r['job_uuid'])], s['date'])
            if expected is not None:
                status = 'OK' if expected == actual else 'Diferencia salarial'
        out.append({'Empleado Toast':s.get('employee'), 'Código':k[0], 'Fecha':s['date'],
                    'GUID Toast':s.get('toast_guid'), 'GUID puesto Toast':s.get('job_guid'),
                    'UUID empleado Gusto':r.get('employee_uuid') if r else None,
                    'UUID puesto Gusto':r.get('job_uuid') if r else None,
                    'Puesto Toast':s.get('toast_title'), 'Puesto Gusto':s.get('gusto_title'),
                    'Horas del turno':s.get('hours'), 'Tarifa Toast':str(actual) if actual is not None else None,
                    'Tarifa Gusto':str(expected) if expected is not None else None,
                    'Diferencia USD/h':str(expected-actual) if expected is not None and actual is not None else None,
                    'Estado':status,'Salaried':bool(s.get('salaried'))})
    return out


def common_periods(calendars, companies, closed):
    """Only unambiguous matching calendar rows and regular 14-day engine windows."""
    found = defaultdict(list)
    for r in calendars:
        if r.get('Empresa') in companies:
            found[(r.get('Inicio'),r.get('Fin'))].append(r)
    options = []
    for (a,b), rows in found.items():
        if Counter(r['Empresa'] for r in rows) != Counter(companies):
            continue
        if any(r.get('Estado') not in ('Procesada','Pendiente') for r in rows):
            continue
        checks = {r.get('Cheque') for r in rows}
        if len(checks)!=1:
            continue
        try:
            start,end,check = map(date.fromisoformat,(a,b,next(iter(checks))))
        except (ValueError,TypeError):
            continue
        if start.weekday()==5 and end-start==timedelta(days=13) and check>=end and closed(end):
            options.append((start,end,check))
    return sorted(options,reverse=True)
