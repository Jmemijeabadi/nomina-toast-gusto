"""Independent, read-only comparison of a calculated preview and Gusto history.
Never uses historical amounts to alter the payroll engine or mappings.
"""
from collections import defaultdict, Counter
from decimal import Decimal, InvalidOperation
import gusto_sync as sync
import gusto_export as ge
from gusto_client import GustoError

ZERO=Decimal(0)
HOURS={'regular hours':'Regular Hours','overtime':'Overtime','double overtime':'Double OT'}
FIXED={'paycheck tips':'Paycheck Tips','cash tips':'Cash Tips','distributed service charges':'Service Charges','meal break violation':'Meal Premium (USD)'}

def num(v):
    try:
        n=Decimal(str(v if v not in (None,'') else '0'))
        if not n.is_finite(): raise ValueError()
        return n
    except (InvalidOperation,TypeError,ValueError): raise GustoError('Dato monetario u horario no válido en conciliación.') from None

def evidence(history):
    rows=[r for r in history['concepts'] if r.get('excluded') is False]
    detail=sum((num(r['amount']) for r in rows if 'amount' in r),ZERO)
    gross=history.get('totals',{}).get('gross_pay')
    return {'employees':history['employee_count'],'excluded':sum(e.get('excluded') is True for e in history['employees']),
            'pages':(history.get('pagination') or {}).get('pages'), 'detail_amount':str(detail), 'gross':gross,
            'gross_minus_detail':str(num(gross)-detail) if gross is not None else None,
            'complete_pages':history.get('completeness')=='pages_traversed',
            'missing_hourly_amounts':sum(r['group']=='hourly_compensations' and 'amount' not in r for r in rows)}

def compare(result, histories, rosters, aliases, period):
    if tuple(map(str,period))!=tuple(result.get('mapping_v4',{}).get('period') or ()): raise GustoError('La vista previa no pertenece al periodo histórico.')
    out={}; target_period=list(map(str,period))
    for c,h in histories.items():
        if h.get('company')!=c or h.get('period')!=target_period: raise GustoError('Histórico de otra empresa o periodo.')
        ev=evidence(h); complete=ev['complete_pages']; expected=defaultdict(lambda:ZERO); actual=defaultdict(lambda:ZERO)
        actual_emp={e['employee']:e.get('excluded') for e in h['employees']}
        expected_jobs=set(); expected_people=set(); rows=[]; names={}; job_names={}; missing=0
        by_code=defaultdict(list)
        for e in rosters.get(c,[]):
            code=str(e.get('employee_code') or '').strip(); by_code[code].append(e)
            eid=aliases.id(c,'gusto',e.get('uuid')); names[eid]=' '.join(str(e.get(k) or '') for k in ('first_name','last_name')).strip()
            for j in e.get('jobs',[]): job_names[aliases.id(c,'gusto_job',j.get('uuid'))]=j.get('title','')
        def row(e,j,concept,a,b,unit,status):
            delta=None if a is None or b is None else a-b
            rows.append({'employee':e,'job':j,'concept':concept,'unit':unit,'calculated':None if a is None else str(a),'gusto':None if b is None else str(b),'delta':None if delta is None else str(delta),'status':status})
        for r in sync.target_rows(result,c):
            code=str(r.get('gusto_employee_id') or '').strip(); candidates=by_code[code]
            if len(candidates)==1:
                e=candidates[0]; jobs=[j for j in e.get('jobs',[]) if sync.title(j.get('title'))==sync.title(r.get('title'))]
            else: jobs=[]
            amounts={label:num(r.get(key)) for key,label in [('regular_hours','Regular Hours'),('overtime_hours','Overtime'),('double_overtime_hours','Double OT'),('paycheck_tips','Paycheck Tips'),('cash_tips','Cash Tips'),('custom_earning_distributed_service_charges','Service Charges'),(ge.MEAL_PREMIUM_COLUMN,'Meal Premium (h)')]}
            if len(jobs)!=1 or not jobs[0].get('uuid') or not e.get('uuid'):
                if any(amounts.values()):
                    missing+=1
                    for label,v in amounts.items():
                        if v: row(aliases.id(c,'code',code),None,label,v,None,'h' if label in HOURS.values() or label=='Meal Premium (h)' else 'USD','Destino no verificado')
                continue
            eid=aliases.id(c,'gusto',e['uuid']); jid=aliases.id(c,'gusto_job',jobs[0]['uuid'])
            if (eid,jid) in expected_jobs: raise GustoError('Destino duplicado en vista previa.')
            expected_jobs.add((eid,jid)); expected_people.add(eid)
            for label,v in amounts.items():
                if label=='Meal Premium (h)': expected[eid,None,label]+=v
                elif label in ('Paycheck Tips','Cash Tips','Service Charges'):
                    expected[eid,jid,label]+=v; expected[eid,None,'Tips + cargos']+=v
                else: expected[eid,jid,label]+=v
        rate_evidence=defaultdict(list)
        for a in result.get('gusto_run_audit',{}).get(c,{}).get('salary',[]):
            eid=aliases.id(c,'gusto',a.get('UUID empleado Gusto')); jid=aliases.id(c,'gusto_job',a.get('UUID puesto Gusto'))
            if eid and jid and num(a.get('Horas del turno'))>0:
                rate_evidence[eid,jid].append(a.get('Tarifa Gusto') if a.get('Estado') in ('OK','Diferencia salarial') and not a.get('Salaried') else None)
        history_jobs=set()
        for r in h['concepts']:
            if r.get('excluded') is not False: continue
            eid,jid=r['employee'],r.get('job'); group=r['group']; label=str(r['concept']).strip().casefold()
            if jid: history_jobs.add((eid,jid))
            if group=='hourly_compensations' and label in HOURS:
                actual[eid,jid,HOURS[label]]+=num(r['hours'])
                if label=='regular hours' and num(r['hours']) and 'amount' in r:
                    # Observed effective historical rate, not a replacement for dated contract rates.
                    observed=(num(r['amount'])/num(r['hours'])).quantize(Decimal('.01'))
                    rates=rate_evidence[eid,jid]
                    unique={num(v) for v in rates if v is not None}
                    applicable=next(iter(unique)) if rates and None not in rates and len(unique)==1 else None
                    status='Evidencia histórica; revisar tarifa por fecha'
                    if applicable is not None and complete:
                        status='Coincide' if abs(applicable-observed)<=Decimal('.01') else 'Diferencia de tarifa histórica por revisar'
                    row(eid,jid,'Tarifa regular efectiva histórica',applicable,observed,'USD/h',status)
            elif group=='fixed_compensations' and label in FIXED:
                k=FIXED[label]; v=num(r['amount'])
                if k=='Meal Premium (USD)': actual[eid,None,k]+=v
                else: actual[eid,jid,k]+=v; actual[eid,None,'Tips + cargos']+=v
            elif group=='paid_time_off':
                if num(r.get('hours')): row(eid,None,r['concept'],None,num(r['hours']),'h','Concepto histórico fuera del cálculo de turnos')
            elif num(r.get('amount')) or num(r.get('hours')):
                row(eid,jid,r['concept'],None,num(r.get('amount') if 'amount' in r else r.get('hours')),'USD' if 'amount' in r else 'h','Concepto histórico no homologado')
        for key in sorted(set(expected)|set(actual),key=lambda k:tuple(str(x or '') for x in k)):
            eid,jid,label=key; a=expected.get(key,ZERO); b=actual.get(key,ZERO)
            if not a and not b: continue
            unit='h' if label in HOURS.values() or label=='Meal Premium (h)' else 'USD'
            if label.startswith('Meal Premium'):
                row(eid,jid,label,a if label.endswith('(h)') else None,b if label.endswith('(USD)') else None,unit,'Revisar prima: horas y dólares no equivalentes'); continue
            if eid not in expected_people or (jid is not None and (eid,jid) not in expected_jobs):
                row(eid,jid,label,None,b,unit,'Sin destino actual verificado'); continue
            if eid not in actual_emp or actual_emp[eid] is not False:
                row(eid,jid,label,a,None,unit,'No consta en histórico incluido' if complete else 'Histórico parcial'); continue
            if not complete:
                row(eid,jid,label,a,b if key in actual else None,unit,'Histórico parcial; comparación no concluyente'); continue
            # Bonita's manual cash/paycheck classification may differ from Toast;
            # keep both labels visible, never silently reclassify.
            delta=a-b; tol=Decimal('.01')
            status='Coincide' if abs(delta)<=tol else 'Diferencia por revisar'
            if abs(delta)>tol:
                if c in ge.manual_tip_companies(result) and label in ('Paycheck Tips','Cash Tips','Service Charges'):
                    status='Revisar clasificación manual de propinas'
                elif label in ('Tips + cargos','Paycheck Tips','Cash Tips','Service Charges'):
                    status='Variación histórica; verificar ajuste de propinas'
            row(eid,jid,label,a,b,unit,status)
        out[c]={'evidence':ev,'counts':dict(Counter(r['status'] for r in rows)), 'rows':rows,'unmapped_preview_rows':missing,
                'names':names,'job_names':job_names}
    return out
