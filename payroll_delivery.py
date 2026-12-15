"""Complete Smart Import delivery with advisory wage differences. No external writes.
Unassigned obligations are visible in preview, never in a production download.
"""
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from io import StringIO, BytesIO
import csv
import zipfile
import gusto_export as ge
import gusto_reconcile
import salario_minimo
from gusto_sync import title

POLICY = 'csv_completo_v2'
TIP_FIELDS = ('cash', 'non_cash', 'gratuity')
# Estados de gusto_reconcile.rate_for_day que no son una diferencia de tarifa sino que
# no se sabe si Gusto pagará esas horas por hora. Bloquean (salvo turnos de asalariados,
# como en el control anterior), también cuando Toast no trae tarifa. 'Diferencia salarial',
# 'Turno anterior a tarifa vigente' y 'Tarifa Toast ausente' siguen siendo avisos.
UNVERIFIABLE_RATE = gusto_reconcile.UNVERIFIABLE_GUSTO
# Avisos de propinas que no bloquean pero el operador debe ver antes de confirmar: el
# dinero entra al CSV (o falta en alguien) y solo se corrige en Tips Manager.
TIP_NOTICES = ('propina_a_puesto_unico_revisar', 'sin_tips_del_pool', 'efectivo_en_puesto_inesperado')
HOUR_FIELDS = ('regular', 'overtime', 'doble')
STATUSES = {'csv','identidad_pendiente','sin_destino','cuenta_no_persona'}
ZERO = Decimal(0)
CENT = Decimal('.01')
HOUR_TOL = Decimal(str(ge.TOLERANCIA_HORAS))


def number(v, *, nonnegative=False):
    x = Decimal(str(v if v not in ('', None) else 0))
    if not x.is_finite() or (nonnegative and x < 0):
        raise ValueError('Invalid amount')
    return x


def pending_tips(result):
    return [r for r in result.get('tip_trace', []) if r.get('status') != 'csv'
            and any(number(r[k]) != 0 for k in TIP_FIELDS)]


def totals(result):
    tips = pending_tips(result)
    return {'hours':number(result.get('hours_held'), nonnegative=True),
            'premium':number(result.get('premium_held'), nonnegative=True),
            'tips':sum((sum(number(r[k]) for k in TIP_FIELDS) for r in tips), ZERO),
            'tip_rows':len(tips),
            'hour_rows':sum(bool(number(r.get('horas')) or number(r.get('prima'))) for r in result.get('held_back',[]))}


def tip_notices(result):
    """Textos de los avisos de TIP_NOTICES, sin repetir, para enseñarlos antes de confirmar."""
    return list(dict.fromkeys(a.get('texto') for a in result.get('avisos', [])
                              if a.get('tipo') in TIP_NOTICES and a.get('nivel') != 'bloquea' and a.get('texto')))


def has_pending(result):
    t=totals(result)
    return bool(t['hour_rows'] or t['tip_rows'] or t['hours'] or t['premium']
                or any(number(r.get('tips')) for r in result.get('held_back', []))
                or any(number(v) for k in ('tips_held','tips_no_persona') for v in (result.get(k) or {}).values()))


def balance(result):
    import payroll_workspace as w
    b=w.balance(result)
    old=b['Propinas y cargos']
    b['Propinas y cargos']=(old[0],old[1],float(totals(result)['tips']),old[3])
    return b


def attach(result, snapshot):
    """Bind the policy to the exact confirmed identity snapshot used for calculation."""
    result['delivery_policy']=POLICY
    result['confirmed_identities']=dict(snapshot['identity_links'])
    return result


def source_reasons(result, reports):
    """Every source row, including zero and offsetting money, must be accounted for."""
    try:
        expected={}
        for c,report in reports.items():
            for i,r in enumerate(report['rows'],2):
                expected[c,i]=(r['employee'],r['job'],number(r['hours']),*(number(r[k]) for k in TIP_FIELDS))
        actual={}
        for r in result['tip_trace']:
            key=(r['company'],r['row'])
            if key in actual: raise ValueError()
            actual[key]=(r['employee'],r['job'],number(r['hours']),*(number(r[k]) for k in TIP_FIELDS))
        if actual!=expected: raise ValueError()
    except (KeyError,TypeError,ValueError,InvalidOperation,OverflowError):
        return ['El detalle de Tips Manager no coincide fila por fila con los reportes cargados.']
    return []


def trace_reasons(result):
    """Permit only explicitly accounted pending rows, never an unexplained gap."""
    import payroll_workspace as w
    out=w.tip_trace_reasons(result)
    try:
        if not isinstance(result.get('tip_trace'),list): raise ValueError()
        for r in result['tip_trace']:
            if r['status'] not in STATUSES or not r.get('reason') or not r.get('employee'):
                raise ValueError()
            if r['status']!='csv' and r.get('title'): raise ValueError()
        t=totals(result)
        for k in ('hours_reported','hours_placed','hours_held','hours_excluded','premium_reported','premium_placed','premium_held'):
            number(result[k],nonnegative=True)
        if abs(number(result['tips_reported'])-number(result['tips_placed'])-t['tips'])>CENT:
            out.append('Propinas y cargos: diferencia sin explicar en el detalle por fila.')
        if abs(sum((number(r['horas'],nonnegative=True) for r in result['held_back']),ZERO)-t['hours'])>HOUR_TOL:
            out.append('Horas pendientes: el detalle no coincide con el total retenido.')
        if abs(sum((number(r['prima'],nonnegative=True) for r in result['held_back']),ZERO)-t['premium'])>HOUR_TOL:
            out.append('Primas pendientes: el detalle no coincide con el total retenido.')
        keys=set()
        for r in result['held_back']:
            if not r.get('clave') or r['clave'] in keys: raise ValueError()
            keys.add(r['clave'])
            h=number(r['horas'],nonnegative=True)
            if h and (any(r.get(k) is None for k in HOUR_FIELDS) or abs(sum(number(r[k],nonnegative=True) for k in HOUR_FIELDS)-h)>HOUR_TOL):
                out.append('Horas pendientes: falta el desglose regular, OT y doble OT.')
            if (h or number(r['prima'])) and (not r.get('nombre') or not r.get('sucursal')):
                out.append('Horas o primas pendientes sin identificación de sucursal o persona.')
    except (KeyError,TypeError,ValueError,InvalidOperation,OverflowError):
        out.append('No se pudo verificar el detalle de partidas pendientes.')
    return list(dict.fromkeys(out))


def completeness_reasons(result):
    """No source obligation can be removed by a note, or offset by another row.
    Money reconciles to cents per destination and component in the serialized CSV.
    Hours retain the engine's existing rounding tolerance; no held time is allowed.
    """
    out=[]
    try:
        t=totals(result)
        if t['hours'] or t['premium'] or t['hour_rows'] or number(result['hours_excluded']):
            out.append('Quedan horas o primas sin destino válido. Resuelve el perfil o puesto antes de descargar.')
        if t['tip_rows'] or any(number(r.get('tips')) for r in result.get('held_back',[])) or any(number(v) for k in ('tips_held','tips_no_persona') for v in (result.get(k) or {}).values()):
            out.append('Quedan propinas o cargos sin destino válido. Confirma el destinatario o corrige el reporte original.')
        expected=defaultdict(lambda:[ZERO]*3)
        actual=defaultdict(lambda:[ZERO]*3)
        for r in result['tip_trace']:
            if r['status']=='csv':
                if not result['confirmed_identities'].get(r.get('toast_guid')):
                    out.append('Una fila de propinas en el CSV no tiene identidad confirmada.')
                k=(r['company'],str(r['code']),title(r['title']))
                for i,f in enumerate(TIP_FIELDS): expected[k][i]+=number(r[f])
        for c,rows in result['by_company'].items():
            for r in csv.DictReader(StringIO(ge.csv_de_gusto(rows))):
                k=(c,r['gusto_employee_id'],title(r['title']))
                for i,f in enumerate(('cash_tips','paycheck_tips','custom_earning_distributed_service_charges')):
                    actual[k][i]+=number(r[f])
        if any(a.quantize(CENT)!=b.quantize(CENT) for k in set(expected)|set(actual) for a,b in zip(expected[k],actual[k])):
            out.append('Los componentes de propinas por empleado y puesto no coinciden al centavo con el CSV.')
        if number(result['tips_reported']).quantize(CENT)!=sum((sum(v) for v in actual.values()),ZERO).quantize(CENT):
            out.append('El total monetario de los CSV no coincide al centavo con Tips Manager.')
    except (KeyError,TypeError,ValueError,InvalidOperation,OverflowError):
        out.append('No se pudo comprobar la cobertura completa de la nómina.')
    return list(dict.fromkeys(out))


def policy_reasons(result):
    """Complete coverage, verified destinations and integrity; wage differences are advisory."""
    import payroll_workspace as w
    if not result: return ['Genera una vista previa.']
    out=trace_reasons(result)
    trace_ok=not out
    try:
        if result.get('delivery_policy')!=POLICY or not isinstance(result.get('confirmed_identities'),dict):
            return out+['Vuelve a calcular con la política de CSV completo vigente.']
        identities=result['confirmed_identities']
        out.extend(completeness_reasons(result))
        blocking=[a for a in result.get('avisos',[]) if a.get('nivel')=='bloquea']
        # El cuadre de tips del motor no descuenta las filas sin destino: con filas pendientes
        # dice "Faltan $X sin explicar" aunque el detalle por fila cuadre al centavo
        # (trace_reasons) y esas filas ya bloqueen arriba con su propio mensaje. Solo en ese
        # caso se omite ese texto; cualquier otro bloqueo del motor sigue apareciendo.
        explained={a.get('texto') for a in blocking if a.get('tipo')=='cuadre_tips'} if trace_ok and pending_tips(result) else set()
        out.extend(p for p in result.get('problems',[]) if p not in explained)
        if any(a.get('texto') not in explained for a in blocking):
            out.append('El motor registró un aviso bloqueante de integridad.')
        # Turnos en una sucursal de Toast que no tiene empresa de Gusto: esas horas no
        # entran a ningún CSV. El aviso también sale si no se pudieron leer sus turnos.
        orphan=[a.get('texto','') for a in result.get('avisos',[]) if a.get('tipo')=='sucursal_sin_empresa_con_horas']
        if orphan:
            out.append('Toast tiene una sucursal sin empresa de Gusto con turnos en el periodo (o no se pudieron leer). Esas horas no entran a ningún CSV; avisa a Desarrollo. '+' | '.join(orphan))
        if number(result.get('hours_excluded'),nonnegative=True) or result.get('excluidos_con_horas'):
            out.append('Hay registros excluidos con horas; confirma su identidad antes de exportar.')
        if any(number(r.get('horas')) or number(r.get('prima')) for r in result['held_back'] if not identities.get(r.get('toast_guid'))):
            out.append('Hay horas o primas pendientes sin empleado vinculado.')
        if any(r.get('toast_guid') and not identities.get(r['toast_guid']) for r in pending_tips(result) if r.get('status')=='identidad_pendiente' or r.get('reason')=='registro_excluido'):
            out.append('Hay empleados identificados en el reporte de propinas que aún no están vinculados.')
        if any(len(r.get('candidates',[]))==1 and not identities.get(r['candidates'][0]) for r in pending_tips(result) if r['status']!='cuenta_no_persona'):
            out.append('Hay empleados de Tips Manager sin vinculación confirmada.')
        for c in result['by_company']:
            info=result.get('gusto_run_audit',{}).get(c,{})
            shifts=result.get('gusto_shift_snapshot',{}).get(c)
            rates=info.get('salary'); reports=info.get('reports')
            if info.get('error') or not isinstance(shifts,list) or not isinstance(rates,list) or len(rates)!=len(shifts) or not isinstance(reports,list):
                out.append(f'{c}: verificación final de Gusto no disponible o incompleta.'); continue
            if any(s.get('open') for s in shifts): out.append(f'{c}: turnos abiertos.')
            if any(number(s.get('hours'),nonnegative=True)>0 and not identities.get(s.get('toast_guid')) for s in shifts):
                out.append(f'{c}: hay empleados con actividad sin vincular.')
            key=lambda code,t:(str(code or '').strip(),title(t))
            live=Counter(key(r['Código'],r['Puesto']) for r in reports if r['Estado']=='OK')
            template=result['mapping_v4']['templates'][c]
            base={(str(r['gusto_employee_id']),str(r['title'])):(str(r.get('first_name','')),str(r.get('last_name',''))) for r in template}
            for r in result['by_company'][c]:
                k=key(r['gusto_employee_id'],r['title'])
                if live[k]!=1 or base.get((str(r['gusto_employee_id']),str(r['title'])))!=(str(r.get('first_name','')),str(r.get('last_name',''))):
                    out.append(f'{c}: el CSV contiene un destino no verificado en el catálogo vigente.'); break
            # A difference in rates is not a missing destination. Every worked
            # shift still needs an authorized employee and job in the output.
            destinations={key(r['gusto_employee_id'],r['title']) for r in result['by_company'][c]}
            worked=defaultdict(Decimal); written=defaultdict(Decimal)
            for shift,rate in zip(shifts,rates):
                h=number(shift.get('hours'),nonnegative=True)
                if h==0: continue
                k=key(shift.get('code'),shift.get('gusto_title'))
                if k not in destinations or live[k]!=1 or shift.get('excluded') or shift.get('pending') or not shift.get('identity_verified') or rate.get('UUID empleado Gusto')!=identities.get(shift.get('toast_guid')):
                    out.append(f'{c}: hay turnos sin destino laboral verificado en el CSV.')
                if rate.get('Estado') in UNVERIFIABLE_RATE and not rate.get('Salaried'):
                    out.append(f'{c}: hay turnos en un puesto de Gusto que no es por hora o cuya compensación no se puede verificar. Revisa el puesto en Gusto.')
                worked[k]+=h
            for r in csv.DictReader(StringIO(ge.csv_de_gusto(result['by_company'][c]))):
                k=key(r['gusto_employee_id'],r['title'])
                written[k]+=sum(number(r[f],nonnegative=True) for f in ('regular_hours','overtime_hours','double_overtime_hours'))
            if any(abs(worked[k]-written[k])>HOUR_TOL for k in set(worked)|set(written)):
                out.append(f'{c}: las horas de uno o más destinos no cuadran con sus turnos de origen.')
        out.extend(w.common_reasons(result,complete_csv=True,balances=balance(result)))
    except (KeyError,TypeError,ValueError,InvalidOperation,OverflowError):
        out.append('No se pudo verificar la integridad de la entrega completa.')
    return list(dict.fromkeys(out))


def safe_cell(v):
    if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@','\t','\r')): return "'"+v
    return v


def pending_rows(result):
    """Separate hour rows and original tip rows so no obligation is counted twice."""
    rows=[]
    shifts={s.get('toast_guid'):c for c,ss in result.get('gusto_shift_snapshot',{}).items() for s in ss}
    for h in result.get('held_back',[]):
        if not (number(h.get('horas')) or number(h.get('prima'))): continue
        rows.append(dict(Tipo='Horas / primas',Empresa=shifts.get(h.get('toast_guid'),h.get('sucursal','')),Empleado=h['nombre'],Referencia=h.get('toast_guid',''),
                         Puesto='',Fila_Tips_Manager='',Horas=h['horas'],Regular=h.get('regular'),OT=h.get('overtime'),Doble_OT=h.get('doble'),Primas=h['prima'],
                         Efectivo='',Cheque='',Cargos='',Total_propinas='',Motivo=h.get('motivo',''),Accion=h.get('que_hacer','Revisar antes de procesar.')))
    for r in pending_tips(result):
        rows.append(dict(Tipo='Propinas / cargos',Empresa=r['company'],Empleado=r['employee'],Referencia=r.get('toast_guid') or '',Puesto=r['job'],Fila_Tips_Manager=r['row'],
                         Horas='',Regular='',OT='',Doble_OT='',Primas='',Efectivo=r['cash'],Cheque=r['non_cash'],Cargos=r['gratuity'],Total_propinas=str(sum(number(r[k]) for k in TIP_FIELDS)),
                         Motivo=r['reason'],Accion='Confirmar destinatario y tratamiento antes de procesar; no está en Smart Import.'))
    return rows


FIELDS=('Tipo','Empresa','Empleado','Referencia','Puesto','Fila_Tips_Manager','Horas','Regular','OT','Doble_OT','Primas','Efectivo','Cheque','Cargos','Total_propinas','Motivo','Accion')


def delivery_zip(result, period):
    """Production archive: exactly two complete Smart Import CSVs and notes.
    Called only after calendar/approval checks in app.py; also reject partial
    results at the serializer boundary so no bypass can emit pending files.
    """
    blockers=policy_reasons(result)
    if blockers: raise ValueError('Entrega no válida: '+ '; '.join(blockers))
    low,missing=salario_minimo.revisar(result)
    minimum='\n\nTARIFAS DE GUSTO BAJO EL SALARIO MÍNIMO (corrígelas en Gusto antes de pagar):\n'+'\n'.join(f"{r['Empresa']} | {r['Empleado']} | {r['Fecha']} | {r['Puesto Gusto']} | Gusto {r['Tarifa Gusto']} / mínimo {r['Mínimo']}" for r in low) if low else ''
    minimum+=''.join(f'\nSin salario mínimo registrado para {y} en {c}: no se comparó.' for c,y in missing)
    out=BytesIO(); mark=ge.marca_del_periodo(*period)
    with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
        for c,rows in result['by_company'].items():
            filename=ge.nombre_de_descarga(c,mark,result.get(ge.CLAVE_HORA_DE_LECTURA))
            z.writestr(filename,ge.csv_de_gusto(rows).encode('utf-8'))
        z.writestr('LEER_ANTES_DE_PROCESAR.txt','ENTREGA COMPLETA DE PARTIDAS DE ORIGEN\n'+f'Periodo: {period[0]} a {period[1]}\nHoras en CSV: {result["hours_placed"]}\nPrimas (h): {result["premium_placed"]}\nPropinas y cargos (USD): {result["tips_placed"]}\nSin partidas retenidas. Importar únicamente los dos CSV gusto_import en su respectiva empresa, una sola vez.\nLas tarifas aplicables y avisos requieren revisión de nómina; no se modifica Gusto desde esta aplicación. Los ajustes posteriores en Gusto no son supervisados por esta herramienta.\n'+ '\n'.join(str(x) for x in dict.fromkeys([a.get('texto','') for a in result.get('avisos',[])]+list(result.get('warnings',[]))+list(result.get('revisar',[]))) if x) + '\n\nAVISOS DE TARIFAS (no modifican Gusto):\n' + '\n'.join(f"{c} | {r.get('Empleado Toast','')} | {r.get('Fecha','')} | {r.get('Puesto Toast','')} → {r.get('Puesto Gusto','')} | Toast {r.get('Tarifa Toast','')} / Gusto {r.get('Tarifa Gusto','')} | {r.get('Estado','')}" for c,a in result.get('gusto_run_audit',{}).items() for r in a.get('salary',[]) if r.get('Estado')!='OK' and number(r.get('Horas del turno'))>0)+minimum)
    return out.getvalue()
