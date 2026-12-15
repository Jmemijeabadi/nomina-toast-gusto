"""Explicit individual job bindings and preventive payroll auditing. No Gusto writes."""
from collections import defaultdict
import json
import gusto_reconcile as gr
from gusto_client import GustoError, uuid
from gusto_export import norm
from gusto_sync import title


def key(person, job):
    return json.dumps([person,job],separators=(',',':'))


def parse_key(source):
    try:
        a,b=json.loads(source)
        if not isinstance(a,str) or not isinstance(b,str) or not a or not b: raise ValueError
        return a,b
    except (TypeError,ValueError): raise GustoError('Origen de puesto individual inválido.') from None


def binding(person, job, employee_id, job_id, reason):
    import gusto_mapping as gm
    return gm.decision('individual_job',key(person,job),json.dumps([uuid(employee_id),uuid(job_id)]),reason)


def effective_bindings(state, employees, roster, toast_jobs, template):
    """An invalid saved override is a tombstone, never falls back to global mapping."""
    by_code={str(e.get('employee_code') or '').strip():e for e in roster}
    valid={(r['gusto_employee_id'],title(r['title'])) for r in template}
    available={j.get('guid'):j for j in toast_jobs if not j.get('deleted')}
    out={}
    for source,d in state.get('individual_jobs',{}).items():
        g,j=parse_key(source); out[(g,j)]=''
        if d['kind']!='individual_job' or j not in available: continue
        eid,jid=json.loads(d['target']); code=employees.get(g,{}).get('gusto_employee_id')
        e=by_code.get(code,{})
        if e.get('uuid')!=eid: continue
        matches=[x for x in e.get('jobs',[]) if x.get('uuid')==jid and (code,title(x.get('title'))) in valid]
        if len(matches)==1: out[(g,j)]=matches[0]['title'].strip()
    return out


def resolve(individual, global_map, person, job, location, toast_title):
    return individual.get((person,job),global_map.get((location,norm(toast_title)),''))


def tip_destination(individual, global_map, jobs, person, location, toast_title):
    matches=[guid for (loc,guid),(_,name) in jobs.items() if loc==location and norm(name)==norm(toast_title)]
    destinations={resolve(individual,global_map,person,g,location,toast_title) for g in matches}
    return next(iter(destinations)) if len(destinations)==1 and '' not in destinations else ''


def salary_audit(data, analysis):
    """Same historical compensation validation as post-run audit; never alter wages."""
    eff=data['effective']; roster=data['roster']; statuses={j['GUID']:j for j in eff['job_status']}
    shifts=[]; indexes=[]
    for i,r in enumerate(analysis['shifts']):
        g,j=r['toast_id'],r['toast_job_id']; m=eff['employees'].get(g,{})
        dest=eff.get('individual_jobs',{}).get((g,j),statuses.get(j,{}).get('Destino','') if statuses.get(j,{}).get('Estado')=='OK' else '')
        if r.get('salaried') or r['hours']<=0: continue
        indexes.append(i)
        shifts.append(dict(toast_guid=g,job_guid=j,code=m.get('gusto_employee_id'),gusto_title=dest,toast_title=statuses.get(j,{}).get('Puesto Toast',''),date=r['date'],hours=r['hours'],rate=r['rate'],open=r['open'],pending=m.get('pendiente',True),excluded=m.get('excluir'),identity_verified=g in eff['verified'],employee=m.get('toast_name')))
    return [{**row,'shift_index':i} for i,row in zip(indexes,gr.shift_rates(shifts,roster,eff['template']))]


def grouped_rates(rows):
    grouped={}
    for r in rows:
        if r['Estado'] in ('OK','Identidad o puesto sin verificar'): continue
        k=tuple(r.get(x) for x in ('GUID Toast','GUID puesto Toast','Tarifa Toast','Tarifa Gusto','Estado'))
        if k not in grouped: grouped[k]={**r,'Horas del turno':0,'Turnos':0}
        grouped[k]['Horas del turno']+=float(r['Horas del turno'] or 0); grouped[k]['Turnos']+=1
    return sorted(grouped.values(),key=lambda r:-r['Horas del turno'])


def final_blockers(result, managed):
    """Fail closed on unpaid obligations; allow previews, never a final export."""
    reasons=[]
    if any(abs(float(result.get(k) or 0))>0.005 for k in ('hours_held','premium_held','hours_excluded')) or any(abs(float(v))>0.005 for k in ('tips_held','tips_no_persona') for v in (result.get(k) or {}).values()):
        reasons.append('Hay horas, primas o propinas sin destino de pago.')
    if any(any(abs(float(h.get(k) or 0))>0.005 for k in ('horas','prima','tips')) for h in result.get('held_back',[])):
        reasons.append('Existen partidas retenidas que requieren resolución.')
    if any(r.get('status') not in ('csv','captura_manual') and any(abs(float(r.get(k) or 0))>.005 for k in ('cash','non_cash','gratuity')) for r in result.get('tip_trace',[])):
        reasons.append('Hay partidas de Tips Manager pendientes de asignación o revisión.')
    if any(a.get('tipo') in ('tips_sin_ubicar','excluido_con_horas') for a in result.get('avisos',[])):
        reasons.append('Hay propinas sin ubicar o registros excluidos con actividad.')
    if managed:
        audits=result.get('gusto_run_audit',{})
        for c in result.get('by_company',{}):
            info=audits.get(c,{})
            shifts=result.get('gusto_shift_snapshot',{}).get(c)
            rates=info.get('salary')
            if info.get('error') or rates is None or shifts is None or len(rates)!=len(shifts):
                reasons.append(f'{c}: auditoría salarial final no disponible o incompleta.'); continue
            if any(r['Estado']!='OK' and float(r.get('Horas del turno') or 0)>0 and not r.get('Salaried',False) for r in rates):
                reasons.append(f'{c}: tarifas o destinos sin verificar en la corrida final.')
            if any(s.get('open') for s in shifts): reasons.append(f'{c}: turnos abiertos.')
    return reasons
