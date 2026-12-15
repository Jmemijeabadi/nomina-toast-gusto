"""Payroll workbench policy. Independent of Streamlit, no external writes."""
from datetime import date, timedelta
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, StringIO
import csv
import re
import gusto_export as ge
import gusto_audit_v7 as audit
import gusto_dashboard as dash
from gusto_sync import fingerprint

COMPANIES = ('tacos-franc-bonita-llc','tacos-franc-gaslamp-llc')
LABEL = dict(zip(COMPANIES, ('Plaza Bonita','Gaslamp')))


def calendar_rows(client, start, end):
    """Classify regular internal payrolls; unknown is never pending."""
    periods = client.pay_periods(start,end)
    payrolls = client.payrolls(start,end,status='processed,unprocessed')
    grouped = defaultdict(list)
    for p in payrolls:
        if p.get('off_cycle') is True or p.get('external') is True: continue
        pp = p.get('pay_period') or {}
        grouped[(pp.get('start_date'),pp.get('end_date'))].append(p)
    counts = defaultdict(int)
    for p in periods: counts[(p.get('start_date'),p.get('end_date'))]+=1
    out = {}
    for pair,n in counts.items():
        try: a,b = map(date.fromisoformat,pair)
        except (ValueError,TypeError): continue
        if a.weekday()!=5 or b-a!=timedelta(days=13): continue
        matches = grouped[pair]
        p = matches[0] if n==1 and len(matches)==1 else {}
        state = 'processed' if p.get('processed') is True else 'pending' if p.get('processed') is False else 'unknown'
        try:
            check = date.fromisoformat(p.get('check_date'))
            if check<b: raise ValueError()
        except (TypeError,ValueError): check=None; state='unknown'
        pid=p.get('uuid') or p.get('payroll_uuid')
        if not pid: state='unknown'
        out[(a,b)] = {'state':state,'check':check,'payroll_id':pid}
    return out


def period_options(calendars, closed):
    pairs=set().union(*(set(x) for x in calendars.values()))
    return sorted((p for p in pairs if closed(p[1])),reverse=True)


def period_state(calendars, period):
    return {c:calendars.get(c,{}).get(period,{'state':'unknown','check':None,'payroll_id':None}) for c in COMPANIES}


def pending_period(states):
    return all(states.get(c,{}).get('state')=='pending' and states[c].get('check') and states[c].get('payroll_id') for c in COMPANIES)


def report_range(name):
    found=re.findall(r'(\d{4})[_-](\d{2})[_-](\d{2})', name or '')
    try: return tuple(date(*map(int,x)) for x in found[:2]) if len(found)>=2 else None
    except ValueError: return None


def report(name, raw, period, company, names_by_company, manually_verified=False):
    """Never silently accept a wrong date or a clearly crossed report."""
    if report_range(name)!=period: raise ValueError('El nombre del reporte no confirma el periodo seleccionado. Descárgalo nuevamente desde Toast con las fechas correctas.')
    # The old parser accepts invalid currency strings as zero. Reject those here.
    reader=csv.DictReader(StringIO(raw.decode('utf-8-sig')))
    numeric=('Hours worked','Cash tips after pooling','Non-cash tips after pooling','Cash gratuity after pooling','Non-cash gratuity after pooling','Tips and gratuity after pooling')
    if not reader.fieldnames or not set(numeric).issubset(reader.fieldnames): raise ValueError('El reporte no tiene el formato EmployeeTipTotals.')
    for n,row in enumerate(reader,2):
        for k in numeric:
            val=(row.get(k) or '').strip()
            if val and not re.fullmatch(r'[-+]?\$?(?:\d+(?:,\d{3})*|\d*)(?:\.\d+)?',val): raise ValueError(f'Importe inválido en la fila {n}. Descarga nuevamente el reporte.')
        try:
            parts=sum(Decimal((row.get(k) or '0').replace('$','').replace(',','').strip() or '0') for k in numeric[1:5])
            reported=Decimal((row.get(numeric[-1]) or '0').replace('$','').replace(',','').strip() or '0')
        except Exception: raise ValueError(f'Importe inválido en la fila {n}.') from None
        if abs(parts-reported)>Decimal('0.05'): raise ValueError(f'Las propinas y cargos no cuadran en la fila {n}.')
    rows=ge.load_tip_report(BytesIO(raw))
    scores=ge.coincidencia_por_sucursal(rows,names_by_company)
    winner=ge.sucursal_mas_probable(scores)
    if winner and winner!=company: raise ValueError('El contenido parece corresponder a la otra sucursal. Revisa el archivo.')
    if not winner and not manually_verified: raise ValueError('No se pudo reconocer la sucursal por el contenido. Verifica el reporte en Toast y confirma su origen.')
    return {'rows':rows,'digest':sha256(raw).hexdigest(),'total':sum(Decimal(str(r[k])) for r in rows for k in ('cash','non_cash','gratuity')),'manual_origin':not bool(winner)}


def case_people(summary):
    """One queue row per worker; do not add overlapping case hours."""
    people=defaultdict(list)
    for r in summary.get('rows',[]): people[r['person']].append(r)
    priority={'identity':0,'jobs':1,'time':2,'wages':3,'unchecked':4,'salaried':5}
    return sorted(people.items(),key=lambda pair:(min(priority.get(r['category'],9) for r in pair[1]),-max(r['hours'] for r in pair[1]),pair[1][0]['name']))


def content_signature(result):
    """Compare outputs and audit evidence, ignoring retrieval timestamps."""
    keys=('tips_a_mano_por_renglon','held_back','hours_excluded','descansos_sin_clasificar','explicaciones_incompletas','horas_de_toast','reparto_distinto','gusto_shift_snapshot')
    evidence={k:result.get(k) for k in keys}
    audits={c:{k:r.get(k) for k in ('salary','reports','missing','error')} for c,r in result.get('gusto_run_audit',{}).items()}
    return fingerprint([{c:sha256(ge.csv_de_gusto(rows).encode()).hexdigest() for c,rows in result.get('by_company',{}).items()},balance(result),evidence,audits])


def result_signature(period, reports, revisions, identity, result):
    return fingerprint([list(map(str,period)),{c:v['digest'] for c,v in reports.items()},revisions,identity,content_signature(result),result.get(ge.CLAVE_HORA_DE_LECTURA)])

def balance(result):
    return {'Horas':(result.get('hours_reported',0),result.get('hours_placed',0),result.get('hours_held',0),0),
            'Propinas y cargos':(result.get('tips_reported',0),result.get('tips_placed',0),sum((result.get('tips_held') or {}).values())+sum((result.get('tips_no_persona') or {}).values()),result.get('tips_a_mano',0)),
            'Primas de descanso (h)':(result.get('premium_reported',0),result.get('premium_placed',0),result.get('premium_held',0),0)}


def final_reasons(result, expected=COMPANIES):
    if not result: return ['Genera una vista previa.']
    out=list(result.get('problems') or [])+audit.final_blockers(result,True)
    if set(result.get('by_company',{}))!=set(expected): out.append('Falta una empresa en la corrida.')
    if result.get('version')!=ge.VERSION_DEL_RESULTADO: out.append('La corrida corresponde a otra versión del motor.')
    if result.get('companias_sin_procesar'): out.append('Hay empresas sin procesar.')
    if result.get('descansos_sin_clasificar'): out.append('Hay descansos sin clasificar; revisa las reglas antes de exportar.')
    if result.get('explicaciones_incompletas'): out.append('Hay controles de cálculo incompletos.')
    for label,(received,placed,held,manual) in balance(result).items():
        tol=ge.TOLERANCIA_TIPS if label=='Propinas y cargos' else ge.TOLERANCIA_HORAS
        if abs(received-placed-held-manual)>tol: out.append(f'{label}: diferencia sin explicar.')
    if any(not e.get('explicado',True) for e in result.get('reparto_distinto',[])): out.append('Hay diferencias de reparto sin explicar.')
    if any(a.get('tipo')=='explicacion_incompleta' for a in result.get('avisos',[])): out.append('No se pudo completar una explicación de auditoría.')
    return list(dict.fromkeys(out))


def release_reasons(*,states, reports, current, result, approved, checks, closed, fresh):
    reasons=[]
    if not closed: reasons.append('El periodo no está cerrado.')
    if not pending_period(states): reasons.append('No hay una nómina regular pendiente inequívoca para ambas empresas en Gusto.')
    if set(reports)!=set(COMPANIES): reasons.append('Faltan reportes de propinas válidos.')
    elif len({v['digest'] for v in reports.values()})!=len(COMPANIES): reasons.append('Los reportes de ambas empresas son idénticos.')
    if not current or not fresh: reasons.append('La vista previa o su verificación está vencida; vuelve a calcular o validar.')
    reasons.extend(final_reasons(result))
    if not checks: reasons.append('Falta revisar y confirmar las partidas especiales y el resultado.')
    if not approved: reasons.append('Falta aprobación explícita de esta corrida.')
    return list(dict.fromkeys(reasons))

# Navigation and session-only report persistence; no storage of report bytes in Neon.
NAVIGATION = {
    'Resumen': 'Consulta el periodo y sigue los pasos necesarios para preparar la nómina.',
    'Incidencias': 'Resuelve los problemas de identidad, puesto, tarifa y marcajes de cada empleado.',
    'Propinas': 'Carga y valida los reportes de propinas distribuidas de ambas sucursales.',
    'Revisar y exportar': 'Calcula, verifica los totales y aprueba los archivos para importar a Gusto.',
    'Directorio': 'Busca empleados y consulta o corrige sus correspondencias entre Toast y Gusto.',
    'Historial': 'Consulta los periodos y estados de nómina registrados en Gusto.',
    'Configuración': 'Administra preferencias y descarga información para soporte técnico.',
}


def saved_report(name, raw, period, company, manually_verified=False):
    return {'name':name,'raw':bytes(raw),'period':tuple(period),'company':company,'digest':sha256(raw).hexdigest(),'manual':bool(manually_verified)}


def validate_saved_reports(inputs, period, names):
    """Revalidate saved bytes against current period/company/catalog each screen visit."""
    reports, errors = {}, {}
    for c in COMPANIES:
        if c not in inputs: continue
        try:
            item=inputs[c]
            if item['company']!=c or item['period']!=tuple(period) or item['digest']!=sha256(item['raw']).hexdigest():
                raise ValueError('El reporte guardado no corresponde al periodo o sucursal. Carga el archivo correcto.')
            reports[c]=report(item['name'],item['raw'],period,c,names,item['manual'])
        except ValueError as e: errors[c]=str(e)
        except Exception: errors[c]='No se pudo validar el reporte guardado. Cárgalo nuevamente.'
    if len(reports)==len(COMPANIES) and len({r['digest'] for r in reports.values()})!=len(COMPANIES):
        errors['duplicate']='Los dos reportes son idénticos. Corrige los archivos antes de calcular.'
    return reports,errors


def next_steps(queue,reports,issues,current,blockers,pending):
    """UI status only; release_reasons remains the independent release gate."""
    n=len(queue); missing=len(COMPANIES)-len(reports)
    return [
        ('Resolver incidencias',f'{n} registros de empleado requieren atención.' if n else 'No se encontraron incidencias previas; falta el cuadre final.',
         'Requiere revisión' if n else 'Análisis sin alertas','warn' if n else 'good','Incidencias','Resolver' if n else 'Consultar'),
        ('Cargar propinas','Corrige los reportes inválidos o duplicados.' if issues else f'{len(reports)} de 2 reportes validados para el periodo.',
         'Corregir reportes' if issues else 'Faltan reportes' if missing else 'Reportes validados','bad' if issues else 'warn' if missing else 'good','Propinas','Cargar' if missing or issues else 'Consultar'),
        ('Calcular y revisar','Periodo histórico o no confirmado: solo revisión, sin liberación para pago.' if not pending else 'Corrige los bloqueos de la corrida.' if current and blockers else 'Revisa y aprueba la vista previa.' if current else 'Calcula los importes y comprueba el cuadre.',
         'Solo revisión' if not pending else 'Con bloqueos' if current and blockers else 'Vista previa disponible' if current else 'Por calcular','neutral' if not pending else 'bad' if current and blockers else 'neutral','Revisar y exportar','Abrir resultado' if current else 'Revisar nómina'),
    ]
