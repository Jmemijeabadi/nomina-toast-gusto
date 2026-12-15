"""V6 read-only period analysis and review queues. No automatic payment mappings."""
from collections import defaultdict
from datetime import datetime, timezone
import math
import gusto_mapping as gm
import gusto_export as ge
import ca_overtime
from gusto_client import GustoError
from toast_payroll import audit_time_entry


def read_period(toast, location, period):
    start,end=period
    raw=toast.get_time_entries_by_business_date(location['guid'],start,end)
    live,duplicates=ge.turnos_vivos_sin_repetir(raw)
    people=defaultdict(float); jobs=defaultdict(float); shifts=[]
    for entry in live:
        row=audit_time_entry(entry)
        day=ca_overtime.parse_business_date(row['business_date'])
        if not start<=day<=end: continue
        h=row['payable_hours']
        if not math.isfinite(h): raise GustoError('Horas Toast inválidas.')
        person=gm.text(row['employee_guid']); job=gm.text((entry.get('jobReference') or {}).get('guid'))
        # Include zero-hour/open/salaried/tip-only shifts, not just positive hours.
        if person: people[person]+=h
        if job: jobs[job]+=h
        shifts.append(dict(toast_id=person,toast_job_id=job,date=str(day),hours=h,
            rate=row['hourly_wage'],open=row['is_open_shift'],salaried=row['is_salaried_shift'],
            cash_tips=row['declared_cash_tips'],non_cash_tips=row['non_cash_tips'],
            service_charges=row['cash_service_charges']+row['non_cash_service_charges']))
    return dict(period=tuple(str(x) for x in period),location=location['guid'],
        captured_at=datetime.now(timezone.utc).isoformat(),people=dict(people),jobs=dict(jobs),
        shifts=shifts,duplicate_shifts=len(duplicates),deleted_shifts=sum(bool(x.get('deleted')) for x in raw),
        missing_employee=sum(not r['toast_id'] for r in shifts),missing_job=sum(not r['toast_job_id'] for r in shifts))


def reverse_queue(data, legacy, analysis=None):
    """One row per active Gusto employee; rank unoccupied Toast candidates.
    Historical candidates are shown only with period activity. No implicit save.
    """
    eff=data['effective']; roster=[e for e in data['roster'] if gm.active(e)]
    worked=(analysis or {}).get('people',{})
    bycode=defaultdict(list)
    for r in roster: bycode[gm.text(r.get('employee_code'))].append(r['uuid'])
    linked={}; occupied={}
    for g,m in eff['employees'].items():
        ids=bycode.get(m.get('gusto_employee_id'),[])
        if m.get('gusto_employee_id') and len(ids)==1: linked[ids[0]]=g; occupied[g]=ids[0]
    reserved={g:d['target'] for g,d in data['state']['employees'].items() if d.get('kind')=='employee'}
    reserved_targets=set(reserved.values()) | set(eff.get('identity_links',{}).values())
    candidates=defaultdict(list)
    for t in data['people']:
        g=gm.text(t.get('guid')); m=eff['employees'].get(g,{})
        if not g or g in occupied or g in reserved or g in eff.get('identity_links',{}) or m.get('excluir') or (t.get('deleted') and g not in worked): continue
        old=legacy.get(g,{})
        ranked=gm.suggestions(t,roster,old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto',''))
        preferred=gm.preferred_candidate(ranked)
        for score,eid,why in ranked:
            if eid not in linked and eid not in reserved_targets:
                candidates[eid].append(dict(toast_id=g,name=gm.toast_name(t),score=score,evidence=why,
                    strong=preferred==eid, hours=worked.get(g) if analysis is not None else None))
    payable={r['gusto_employee_id'] for r in eff['template']}
    out=[]
    for e in roster:
        eid=e['uuid']; code=gm.text(e.get('employee_code')); opts=sorted(candidates[eid],key=lambda x:(-x['score'],x['toast_id']))
        suggested=opts[0] if opts and opts[0]['strong'] and (len(opts)==1 or opts[0]['score']>opts[1]['score']) else None
        status='linked' if eid in linked else 'saved_unusable' if eid in reserved_targets else 'catalog_issue' if code not in payable else 'recommended' if suggested else 'manual' if opts else 'missing'
        out.append(dict(gusto_id=eid,name=gm.name(e),code=code,status=status,toast_id=linked.get(eid),candidates=opts,suggested=suggested))
    return sorted(out,key=lambda r:({'recommended':0,'manual':1,'missing':2,'catalog_issue':3,'saved_unusable':4,'linked':5}[r['status']],r['name'].casefold()))


def period_issues(data, analysis):
    eff=data['effective']; employees=eff['employees']; actual={gm.text(t.get('guid')) for t in data['people']}; jobs={r['GUID']:r for r in eff['job_status']}
    templates=defaultdict(set)
    for r in eff['template']: templates[r['gusto_employee_id']].add(gm.title(r['title']))
    issues=[]
    for shift_index,r in enumerate(analysis['shifts']):
        g,j=r['toast_id'],r['toast_job_id']; m=employees.get(g,{}); job=jobs.get(j,{})
        reasons=[]
        if not g or g not in actual: reasons.append('employee_missing_toast')
        if not m.get('gusto_employee_id'):
            reasons.append('employee_excluded' if m.get('excluir') else 'job_employee_catalog_incomplete' if g in eff.get('identity_links',{}) else 'employee_unlinked')
        individual=eff.get('individual_jobs',{})
        dest=individual.get((g,j),job.get('Destino','') if job.get('Estado')=='OK' else '')
        if not j or not dest: reasons.append('job_unlinked_or_missing')
        elif m.get('gusto_employee_id') and gm.title(dest) not in templates[m['gusto_employee_id']]: reasons.append('job_not_assigned_to_employee')
        if r['open']: reasons.append('open_shift')
        if reasons: issues.append(dict(shift_index=shift_index,toast_id=g,toast_job_id=j,date=r['date'],hours=r['hours'],reasons=reasons))
    return issues


def batch_state(data, pairs):
    """Validate all targets in a single transaction preview; do not infer links."""
    if not pairs or len({g for g,e in pairs})!=len(pairs) or len({e for g,e in pairs})!=len(pairs):
        raise GustoError('Selecciona vínculos únicos, sin duplicados.')
    people={gm.text(t.get('guid')) for t in data['people']}; idx={e['uuid']:e for e in data['roster'] if gm.active(e)}
    payable={r['gusto_employee_id'] for r in data['effective']['template']}
    state=data['state']; changes=[]
    for g,eid in pairs:
        if g not in people or eid not in idx or gm.text(idx[eid].get('employee_code')) not in payable:
            raise GustoError('Empleado no disponible o catálogo Gusto incompleto.')
        code=gm.text(idx[eid]['employee_code'])
        if any(k!=g and m.get('gusto_employee_id')==code for k,m in data['effective']['employees'].items()):
            raise GustoError('Destino ya vinculado; corrige el vínculo anterior primero.')
        d=gm.decision('employee',g,eid,'Identidad revisada por operador en V6')
        state=gm.apply_decision(state,d); changes.append(d)
    return state,changes
