"""Payroll workbench policy. Independent of Streamlit, no external writes."""
from datetime import date, timedelta
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO, StringIO
import csv
import re
import math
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
    reader=csv.DictReader(StringIO(raw.decode('utf-8-sig')), strict=True)
    numeric=('Hours worked','Cash tips after pooling','Non-cash tips after pooling','Cash gratuity after pooling','Non-cash gratuity after pooling','Tips and gratuity after pooling')
    required={'Employee','Job',*numeric}
    if not reader.fieldnames or not required.issubset(reader.fieldnames) or len(set(reader.fieldnames))!=len(reader.fieldnames):
        raise ValueError('El reporte no tiene encabezados únicos del formato EmployeeTipTotals.')
    count=0
    for n,row in enumerate(reader,2):
        count+=1
        if None in row or any(v is None for v in row.values()):
            raise ValueError(f'Fila incompleta o con columnas sobrantes: {n}.')
        values=[]
        for k in numeric:
            val=row[k].strip()
            if val and not re.fullmatch(r'[-+]?\$?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?',val):
                raise ValueError(f'Importe inválido en la fila {n}. Descarga nuevamente el reporte.')
            try:
                x=Decimal(val.replace('$','').replace(',','') or '0')
                if not x.is_finite() or not math.isfinite(float(x)): raise ValueError()
            except (InvalidOperation, ValueError, OverflowError):
                raise ValueError(f'Importe inválido en la fila {n}.') from None
            values.append(x)
        if values[0]<0: raise ValueError(f'Horas negativas en la fila {n}.')
        if abs(sum(values[1:5])-values[-1])>Decimal('0.05'):
            raise ValueError(f'Las propinas y cargos no cuadran en la fila {n}.')
    if not count: raise ValueError('Reporte sin registros. Verifica la sucursal y el periodo en Toast; no se interpreta como cero propinas.')
    rows=ge.load_tip_report(BytesIO(raw))
    scores=ge.coincidencia_por_sucursal(rows,names_by_company)
    winner=ge.sucursal_mas_probable(scores)
    if winner and winner!=company: raise ValueError('El contenido parece corresponder a la otra sucursal. Revisa el archivo.')
    if not winner and not manually_verified: raise ValueError('No se pudo reconocer la sucursal por el contenido. Verifica el reporte en Toast y confirma su origen.')
    return {'rows':rows,'digest':sha256(raw).hexdigest(),'content_digest':report_content_digest(rows),'total':sum(Decimal(str(r[k])) for r in rows for k in ('cash','non_cash','gratuity')),'manual_origin':not bool(winner)}


def report_content_digest(rows):
    # Ignore row order, filename, BOM and line endings. Preserve multiplicity.
    return fingerprint(sorted((ge.norm(r['employee']),ge.norm(r['job']),
        *(str(Decimal(str(r[k])).normalize()) for k in ('hours','cash','non_cash','gratuity'))) for r in rows))


def duplicate_reports(reports):
    return (len({r['digest'] for r in reports.values()})!=len(reports) or
            len({r.get('content_digest',r['digest']) for r in reports.values()})!=len(reports))


def case_people(summary):
    """One queue row per worker; do not add overlapping case hours."""
    people=defaultdict(list)
    for r in summary.get('rows',[]): people[r['person']].append(r)
    priority={'identity':0,'jobs':1,'time':2,'wages':3,'unchecked':4,'salaried':5}
    return sorted(people.items(),key=lambda pair:(min(priority.get(r['category'],9) for r in pair[1]),-max(r['hours'] for r in pair[1]),pair[1][0]['name']))


def content_signature(result):
    """Compare outputs and audit evidence, ignoring retrieval timestamps."""
    keys=('delivery_policy','confirmed_identities','tip_delivery','tip_trace','tips_a_mano_por_renglon','held_back','hours_excluded','descansos_sin_clasificar','explicaciones_incompletas','horas_de_toast','reparto_distinto','gusto_shift_snapshot','avisos','warnings','revisar','problems','turnos_tocados_despues_del_cierre','excluidos_con_horas','tips_held','tips_no_persona','companias_sin_procesar')
    evidence={k:result.get(k) for k in keys}
    evidence['mapping']={k:result.get('mapping_v4',{}).get(k) for k in ('revisions','templates','issues','cross','identity')}
    audits={c:{k:r.get(k) for k in ('salary','reports','missing','error')} for c,r in result.get('gusto_run_audit',{}).items()}
    return fingerprint([{c:sha256(ge.csv_de_gusto(rows).encode()).hexdigest() for c,rows in result.get('by_company',{}).items()},balance(result),evidence,audits])


def result_signature(period, reports, revisions, identity, result):
    return fingerprint([list(map(str,period)),{c:v['digest'] for c,v in reports.items()},revisions,identity,content_signature(result),result.get(ge.CLAVE_HORA_DE_LECTURA)])

def balance(result):
    return {'Horas':(result.get('hours_reported',0),result.get('hours_placed',0),result.get('hours_held',0),0),
            'Propinas y cargos':(result.get('tips_reported',0),result.get('tips_placed',0),sum((result.get('tips_held') or {}).values())+sum((result.get('tips_no_persona') or {}).values()),result.get('tips_a_mano',0)),
            'Primas de descanso (h)':(result.get('premium_reported',0),result.get('premium_placed',0),result.get('premium_held',0),0)}


def output_reasons(result):
    """Verify the actual serialized files and manual capture detail, independently of totals."""
    from gusto_sync import title
    errors=[]; totals=dict(hours_placed=Decimal(0),premium_placed=Decimal(0),tips_placed=Decimal(0),tips_a_mano=Decimal(0))
    hours=('regular_hours','overtime_hours','double_overtime_hours')
    seen=set(); manual_seen=set()
    def number(v,nonnegative=False):
        n=Decimal(str(v if v not in (None,'') else 0))
        if not n.is_finite() or (nonnegative and n<0): raise ValueError()
        return n
    try:
        for c,rows in result.get('by_company',{}).items():
            actual=list(csv.DictReader(StringIO(ge.csv_de_gusto(rows))))
            if not actual: errors.append(f'{LABEL.get(c,c)}: archivo sin filas de empleados.')
            for r in actual:
                k=(c,r['gusto_employee_id'].strip(),title(r['title']))
                if not all(k) or k in seen: errors.append(f'{LABEL.get(c,c)}: destino de empleado/puesto vacío o duplicado en CSV.')
                seen.add(k)
                totals['hours_placed']+=sum(number(r[x],True) for x in hours)
                totals['premium_placed']+=number(r[ge.MEAL_PREMIUM_COLUMN],True)
                money=sum(number(r[x]) for x in ge.COLUMNAS_DE_DINERO_POR_PUESTO)
                if c in ge.manual_tip_companies(result) and any(number(r[x]) for x in ge.COLUMNAS_DE_DINERO_POR_PUESTO):
                    errors.append(f'{LABEL.get(c,c)}: propinas manuales también incluidas en el CSV.')
                totals['tips_placed']+=money
        for r in result.get('tips_a_mano_por_renglon') or []:
            k=(r['company'],str(r['gusto_employee_id']).strip(),title(r['puesto']))
            if k not in seen or k in manual_seen or k[0] not in ge.manual_tip_companies(result):
                errors.append('Captura manual sin destino válido, duplicada o en empresa incorrecta.')
            manual_seen.add(k)
            totals['tips_a_mano']+=sum(number(r[x]) for x in ('cheque','efectivo','gratuity'))
        for k,value in totals.items():
            if abs(value-number(result.get(k)))>Decimal('0.01'):
                errors.append(f'El contenido del archivo o detalle manual no coincide con el total declarado ({k}).')
    except (KeyError,TypeError,ValueError,InvalidOperation,OverflowError):
        errors.append('Archivo de nómina o captura manual con campos o importes inválidos.')
    return list(dict.fromkeys(errors))


def manual_csv(result):
    fields=('company','gusto_employee_id','nombre','puesto','cheque','efectivo','gratuity')
    out=StringIO(); writer=csv.DictWriter(out,fieldnames=fields,extrasaction='ignore'); writer.writeheader()
    # This file is for human review, not Gusto import. Protect spreadsheet formulas.
    def safe(v):
        return "'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@','\t','\r')) else v
    for row in result.get('tips_a_mano_por_renglon') or []:
        writer.writerow({k:safe(row.get(k,'')) if k in fields[:4] else row.get(k,0) for k in fields})
    return out.getvalue()


def tip_trace_reasons(result):
    """Compare source components to the actual destination, not only net totals.
    Existing snapshots without trace still follow the original release gates.
    """
    if 'tip_trace' not in result: return []
    from gusto_sync import title
    errors=[]; expected=defaultdict(lambda:[Decimal(0)]*3); actual=defaultdict(lambda:[Decimal(0)]*3)
    def n(v):
        x=Decimal(str(v if v not in (None,'') else 0))
        if not x.is_finite(): raise ValueError()
        return x
    try:
        seen=set(); source=Decimal(0)
        for r in result['tip_trace']:
            c=r['company']; key=(c,r['row']); values=[n(r[k]) for k in ('cash','non_cash','gratuity')]; source+=sum(values)
            if key in seen or c not in result['by_company'] or abs(sum(values)-n(r['total']))>Decimal('.01'):
                errors.append('Trazabilidad de propinas: fila duplicada, empresa o importe incoherente.')
            seen.add(key)
            if r['status'] in ('csv','captura_manual'):
                if (r['status']=='captura_manual')!=(c in ge.manual_tip_companies(result)) or not r['code'] or not title(r['title']):
                    errors.append('Trazabilidad de propinas: destino no válido.')
                k=(c,r['code'],title(r['title']))
                for i,v in enumerate(values): expected[k][i]+=v
        for c,rows in result['by_company'].items():
            for r in rows:
                k=(c,r['gusto_employee_id'],title(r['title']))
                for i,col in enumerate(('cash_tips','paycheck_tips','custom_earning_distributed_service_charges')): actual[k][i]+=n(r.get(col))
        for r in result.get('tips_a_mano_por_renglon',[]):
            k=(r['company'],r['gusto_employee_id'],title(r['puesto']))
            for i,col in enumerate(('efectivo','cheque','gratuity')): actual[k][i]+=n(r[col])
        if abs(source-n(result['tips_reported']))>Decimal('.01'): errors.append('Trazabilidad de propinas: no cuadra el total del reporte.')
        for k in set(expected)|set(actual):
            if any(abs(a-b)>Decimal('.01') for a,b in zip(expected[k],actual[k])):
                errors.append(f'{LABEL.get(k[0],k[0])}: una o más partidas de propinas no coinciden con su destino preparado.')
    except (KeyError,TypeError,ValueError,InvalidOperation,OverflowError):
        errors.append('No se pudo verificar la trazabilidad de propinas.')
    return list(dict.fromkeys(errors))


def common_reasons(result, expected=COMPANIES, *, complete_csv=False, balances=None):
    out=output_reasons(result)
    if complete_csv and (result.get('tip_delivery')!='csv_completo' or result.get('tips_a_mano_por_renglon') or result.get('tips_a_mano')!=0 or 'tip_trace' not in result):
        out.append('La entrega exige ambos CSV completos, sin captura manual; vuelve a calcular.')
    if any(a.get('tipo')=='semana_sin_confirmar' for a in result.get('avisos',[])): out.append('La semana laboral no está confirmada.')
    if set(result.get('by_company',{}))!=set(expected): out.append('Falta una empresa en la corrida.')
    if result.get('version')!=ge.VERSION_DEL_RESULTADO: out.append('La corrida corresponde a otra versión del motor.')
    if result.get('companias_sin_procesar'): out.append('Hay empresas sin procesar.')
    if result.get('descansos_sin_clasificar'): out.append('Hay descansos sin clasificar; revisa las reglas antes de exportar.')
    if result.get('explicaciones_incompletas'): out.append('Hay controles de cálculo incompletos.')
    for label,(received,placed,held,manual) in (balances if balances is not None else balance(result)).items():
        tol=ge.TOLERANCIA_TIPS if label=='Propinas y cargos' else ge.TOLERANCIA_HORAS
        if abs(received-placed-held-manual)>tol: out.append(f'{label}: diferencia sin explicar.')
    if any(not e.get('explicado',True) for e in result.get('reparto_distinto',[])): out.append('Hay diferencias de reparto sin explicar.')
    if any(a.get('tipo')=='explicacion_incompleta' for a in result.get('avisos',[])): out.append('No se pudo completar una explicación de auditoría.')
    return list(dict.fromkeys(out))



def final_reasons(result, expected=COMPANIES, *, complete_csv=False, with_warnings=False):
    if not result: return ['Genera una vista previa.']
    if with_warnings:
        import payroll_delivery as delivery
        return delivery.policy_reasons(result)
    out=list(result.get('problems') or [])+audit.final_blockers(result,True)+tip_trace_reasons(result)
    if any(a.get('nivel')=='bloquea' for a in result.get('avisos',[])): out.append('El motor registró un aviso bloqueante.')
    out.extend(common_reasons(result,expected,complete_csv=complete_csv))
    return list(dict.fromkeys(out))


def release_reasons(*,states, reports, current, result, approved, checks, closed, fresh, complete_csv=False, with_warnings=False):
    reasons=[]
    if not closed: reasons.append('El periodo no está cerrado.')
    if not pending_period(states): reasons.append('No hay una nómina regular pendiente inequívoca para ambas empresas en Gusto.')
    if set(reports)!=set(COMPANIES): reasons.append('Faltan reportes de propinas válidos.')
    elif duplicate_reports(reports): reasons.append('Los reportes de ambas empresas son idénticos.')
    elif result and all('total' in v for v in reports.values()):
        try:
            received=sum(Decimal(str(v['total'])) for v in reports.values())
            reported=Decimal(str(result['tips_reported']))
            if not received.is_finite() or not reported.is_finite() or abs(received-reported)>Decimal(str(ge.TOLERANCIA_TIPS)):
                reasons.append('Los importes de los reportes cargados no coinciden con los procesados.')
        except (InvalidOperation,KeyError,TypeError,ValueError):
            reasons.append('No se pudo verificar el total de los reportes cargados.')
    if not current or not fresh: reasons.append('La vista previa o su verificación está vencida; vuelve a calcular o validar.')
    reasons.extend(final_reasons(result,complete_csv=complete_csv,with_warnings=with_warnings))
    if with_warnings and result and set(reports)==set(COMPANIES):
        import payroll_delivery as delivery
        reasons.extend(delivery.source_reasons(result,reports))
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
    if len(reports)==len(COMPANIES) and duplicate_reports(reports):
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
