"""V5: structured, pseudonymized troubleshooting, never a raw API/DB dump.
Aliases are consistent inside a report only; no alias key is exported.
"""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import secrets
import traceback
from pathlib import PurePath
import gusto_mapping as gm
from gusto_sync import FIELDS, UNSUPPORTED

SCHEMA = 'toast-gusto-debug/4'


def number(v):
    if v is None or v == '': return None
    try:
        n = Decimal(str(v))
        return str(n) if n.is_finite() else None
    except (InvalidOperation, ValueError, TypeError): return None


def job_title(v):
    # Titles are operational labels; don't export any arbitrary descriptions.
    # Suppress malformed values that resemble contact data or a URL.
    s = str(v or '')
    return s[:120] if '@' not in s and '://' not in s else '[redacted]'


def capture_catalog(d, legacy):
    """Allowlisted internal evidence, without names, emails, or notes."""
    eff=d['effective']; by_guid={gm.text(t.get('guid')):t for t in d['people'] if t.get('guid')}
    by_code={gm.text(e.get('employee_code')):e for e in d['roster'] if e.get('employee_code')}
    links=[]
    for r in sorted(eff['status'],key=lambda r:r['GUID Toast']):
        g=r['GUID Toast']; m=eff['employees'][g]; old=legacy.get(g,{})
        t=by_guid.get(g,{}); decision=d['state']['employees'].get(g,{})
        candidates=gm.suggestions(t,d['roster'],old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto','')) if t else []
        links.append(dict(toast_id=g, toast_present=bool(t), toast_deleted=bool(t.get('deleted')),
            status=r['Estado'], pending=bool(m.get('pendiente')), excluded=bool(m.get('excluir')),
            legacy_code=old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto',''),
            legacy_pending=bool(old.get('pendiente')), effective_code=m.get('gusto_employee_id'),
            effective_gusto_id=by_code.get(m.get('gusto_employee_id'),{}).get('uuid'),
            identity_gusto_id=eff.get('identity_links',{}).get(g),identity_confirmed=g in eff.get('identity_links',{}),payment_destination_verified=g in eff['verified'],
            decision=decision.get('kind'), decision_target=decision.get('target') if decision.get('kind')=='employee' else None,
            candidates=[dict(score=score,gusto_id=eid,evidence=evidence.split(', ')) for score,eid,evidence in candidates]))
    roster=[]
    for e in d['roster']:
        roster.append(dict(gusto_id=e.get('uuid'),code=e.get('employee_code'),active=gm.active(e),jobs=[
            dict(gusto_job_id=j.get('uuid'),title=job_title(j.get('title')),primary=j.get('primary'),rate=number(j.get('rate')),
                 unit=job_title(j.get('payment_unit')),compensations=[dict(effective_date=c.get('effective_date'),rate=number(c.get('rate')),unit=job_title(c.get('payment_unit'))) for c in j.get('compensations',[])]) for j in e.get('jobs',[])]))
    jobs=[dict(toast_job_id=r['GUID'],toast_title=job_title(r['Puesto Toast']),gusto_title=job_title(r['Destino']),status=r['Estado']) for r in eff['job_status']]
    return dict(scope=list(d['scope']),revision=d['revision'],captured_at=d['time'].isoformat(),links=links,roster=roster,jobs=jobs,
                template_rows=len(eff['template']),template_issues=[dict(code=x.get('Código'),status=x['Estado'],reasons=x.get('Motivos','')) for x in eff['issues']],
                unlinked_codes=[x.get('Código') for x in eff['unlinked']])


class Aliases:
    def __init__(self,key=None): self.key=key or secrets.token_bytes(32)
    def id(self, company, kind, value):
        if value is None or value=='': return None
        return kind+'_'+hmac.new(self.key,json.dumps([company,kind,str(value)]).encode(),hashlib.sha256).hexdigest()[:24]


def public_catalog(c, company, a):
    scope=c['scope']; alias=lambda k,v:a.id(company,k,v)
    links=[]
    for link in c['links']:
        r=dict(link)
        for k,kind in [('toast_id','toast'),('legacy_code','code'),('effective_code','code'),('effective_gusto_id','gusto'),('decision_target','gusto'),('identity_gusto_id','gusto')]:
            r[k]=alias(kind,r.get(k))
        r['candidates']=[{**s,'gusto_id':alias('gusto',s['gusto_id'])} for s in r['candidates']]
        links.append(r)
    roster=[{**e,'gusto_id':alias('gusto',e['gusto_id']),'code':alias('code',e['code']),
             'jobs':[{**j,'gusto_job_id':alias('gusto_job',j['gusto_job_id'])} for j in e['jobs']]} for e in c['roster']]
    return dict(environment=scope[0],company_id=alias('company',scope[1]),toast_location_id=alias('location',scope[2]),
                revision=c['revision'],captured_at=c['captured_at'],counts=dict(links=len(links),pending=sum(x['pending'] for x in links),excluded=sum(x['excluded'] for x in links),active_gusto=sum(x['active'] for x in roster),statuses=dict(Counter(x['status'] for x in links)),template_rows=c['template_rows']),
                links=links,roster=roster,jobs=[{**j,'toast_job_id':alias('toast_job',j['toast_job_id'])} for j in c['jobs']],
                template_issues=[{**x,'code':alias('code',x['code'])} for x in c['template_issues']],unlinked_codes=[alias('code',x) for x in c['unlinked_codes']])


def report(catalogs, result=None, period=None, errors=None, mode=None, calendar=None, stale=False, alias_key=None, run_period=None, analysis=None):
    a=Aliases(alias_key); result=result or {}; errors=errors or {}; period=period or ()
    out=dict(schema=SCHEMA,app_version='V9',created_at=datetime.now(timezone.utc).isoformat(),
             privacy='Pseudonymous IDs consistent within the Streamlit session; confidential payroll quantities; no names/contact data/raw responses/secrets/free-text notes.',
             period=[str(x) for x in period],mode=mode,stale_run=bool(stale),
             catalogs={c:public_catalog(d,c,a) for c,d in catalogs.items()},
             errors=[dict(stage=stage,**(kind if isinstance(kind,dict) else {'type':kind})) for stage,kind in errors.items()])
    if calendar:
        summaries,rows=calendar
        out['calendar']={'connections':[{'company':r.get('Empresa'),'ok':r.get('Conexión')=='OK'} for r in summaries],
                         'periods':[{k:r.get(k) for k in ('Empresa','Inicio','Fin','Cheque','Estado')} for r in rows]}
    out['stage']='payroll_generated' if result else 'period_analyzed' if analysis else 'catalog_only' if catalogs else 'not_started'
    out['preflight']={}
    for c,p in (analysis or {}).items():
        alias=lambda k,v:a.id(c,k,v)
        current=list(p['period'])==out['period']
        out['preflight'][c]=dict(period=list(p['period']),current_period=current,fresh=p.get('fresh'),captured_at=p['captured_at'],
            location_id=alias('location',p['location']),
            counts=dict(shifts=len(p['shifts']),employees=len(p['people']),jobs=len(p['jobs']),duplicate_shifts=p['duplicate_shifts'],deleted_shifts=p['deleted_shifts'],missing_employee=p['missing_employee'],missing_job=p['missing_job']),
            people=[dict(toast_id=alias('toast',g),hours=number(h)) for g,h in p['people'].items()],
            jobs=[dict(toast_job_id=alias('toast_job',g),hours=number(h)) for g,h in p['jobs'].items()],
            shifts=[dict(toast_id=alias('toast',r['toast_id']),toast_job_id=alias('toast_job',r['toast_job_id']),date=r['date'],hours=number(r['hours']),rate=number(r['rate']),open=r['open'],salaried=r['salaried'],cash_tips=number(r['cash_tips']),non_cash_tips=number(r['non_cash_tips']),service_charges=number(r['service_charges'])) for r in p['shifts']],
            issues=[dict(toast_id=alias('toast',r['toast_id']),toast_job_id=alias('toast_job',r['toast_job_id']),date=r['date'],hours=number(r['hours']),reasons=r['reasons']) for r in p.get('issues',[])],
            review=[dict(gusto_id=alias('gusto',r['gusto_id']),status=r['status'],toast_id=alias('toast',r.get('toast_id')),candidates=[dict(toast_id=alias('toast',v['toast_id']),score=v['score'],evidence=v['evidence'],hours=number(v['hours'])) for v in r['candidates']]) for r in p.get('review',[])],
            review_available='review' in p, tips_manager_loaded=bool(p.get('tips_manager_loaded')),
            salary_available='salary' in p, salary=[dict(toast_id=alias('toast',r['GUID Toast']),toast_job_id=alias('toast_job',r['GUID puesto Toast']),gusto_id=alias('gusto',r['UUID empleado Gusto']),gusto_job_id=alias('gusto_job',r['UUID puesto Gusto']),date=r['Fecha'],hours=number(r['Horas del turno']),toast_rate=number(r['Tarifa Toast']),gusto_rate=number(r['Tarifa Gusto']),status=r['Estado']) for r in p.get('salary',[])],
            individual_jobs=[dict(toast_id=alias('toast',g),toast_job_id=alias('toast_job',j),destination=job_title(v),usable=bool(v)) for (g,j),v in p.get('individual_jobs',{}).items()])
        if 'dashboard' in p:
            s=p['dashboard']
            out['preflight'][c]['dashboard']={k:number(s[k]) for k in ('total','flagged','unverified','clear','net','absolute','shifts','people')}
            out['preflight'][c]['dashboard']['hours_by_category']={k:number(v) for k,v in s['hours'].items()}
            out['preflight'][c]['dashboard']['issue_counts']=dict(Counter(r['category'] for r in s['rows']))
            out['preflight'][c]['historical_gusto_count']=int(p.get('historical_count',0))
            out['preflight'][c]['catalog_changes_since_previous_query']=p.get('catalog_changes')
    if not result: return out
    run=dict(period=list(run_period or result.get('mapping_v4',{}).get('period') or []),engine_version=result.get('version'),mapping_revisions=result.get('mapping_v4',{}).get('revisions',{}),
             totals={k:number(result.get(k)) for k in ('hours_reported','hours_placed','hours_held','hours_excluded','premium_reported','premium_placed','premium_held','tips_reported','tips_placed','tips_a_mano')},
             issue_counts={k:len(result.get(k) or []) for k in ('problems','warnings','revisar','held_back','excluidos_con_horas','descansos_sin_clasificar','explicaciones_incompletas')},
             unprocessed_companies=result.get('companias_sin_procesar',[]),companies={},
             issue_types=[dict(level=k[0],type=k[1],count=v) for k,v in Counter((r.get('nivel'),r.get('tipo')) for r in result.get('avisos',[])).items()])
    run['tip_delivery']=result.get('tip_delivery','legacy')
    if result.get('delivery_policy') in ('csv_con_pendientes_v1','csv_completo_v2'):
        import payroll_delivery as delivery
        run['delivery_policy']=result['delivery_policy']
        run['delivery_pending']={k:number(v) for k,v in delivery.totals(result).items()}
    diag=result.get('diagnostico',{})
    run['engine_settings']={k:diag.get(k) for k in ('semana_laboral_arranca','semana_laboral_confirmada','tope_prima_por_dia','primer_meal_si_pasa_de','segundo_meal_si_pasa_de','columna_de_tips','columna_de_prima','columna_de_gratuity','tips_a_mano_en','tolerancia_horas','tolerancia_tips','reportes_de_tips_recibidos','toast_leido_en','cierre_del_periodo')}
    run['cross_company_candidates_count']=len(result.get('mapping_v4',{}).get('cross',[]))
    run['tips_held_total']=number(sum(result.get('tips_held',{}).values()))
    run['tips_nonperson_total']=number(sum(result.get('tips_no_persona',{}).values()))
    run['tip_trace']=[dict(company=r['company'],row=r['row'],employee=a.id(r['company'],'tip_name',r['employee']),
        job=job_title(r['job']),hours=number(r['hours']),amounts={k:number(r[k]) for k in ('cash','non_cash','gratuity','total')},
        candidates=[a.id(r['company'],'toast',g) for g in r['candidates']],toast_id=a.id(r['company'],'toast',r['toast_guid']),
        code=a.id(r['company'],'code',r['code']),title=job_title(r['title']),status=r['status'],reason=r['reason'])
        for r in result.get('tip_trace',[])]
    # Engine's short names are mapped explicitly, not inferred from identities.
    short_to_company={'National City':'tacos-franc-bonita-llc','Gaslamp Quarter':'tacos-franc-gaslamp-llc'}
    for c in sorted(set(result.get('by_company',{}))|set(result.get('gusto_shift_snapshot',{}))):
        alias=lambda k,v:a.id(c,k,v)
        shifts=result.get('gusto_shift_snapshot',{}).get(c,[])
        audit=result.get('gusto_run_audit',{}).get(c,{})
        run['companies'][c]=dict(shifts=[dict(toast_id=alias('toast',s.get('toast_guid')),toast_job_id=alias('toast_job',s.get('job_guid')),
            code=alias('code',s.get('code')),date=s.get('date'),toast_title=job_title(s.get('toast_title')),gusto_title=job_title(s.get('gusto_title')),
            hours=number(s.get('hours')),rate=number(s.get('rate')),pending=bool(s.get('pending')),excluded=bool(s.get('excluded')),open=bool(s.get('open')),identity_verified=bool(s.get('identity_verified'))) for s in shifts],
            export_rows=[dict(code=alias('code',r.get('gusto_employee_id')),title=job_title(r.get('title')),amounts={k:number(r.get(k)) for k in (*FIELDS,*UNSUPPORTED)}) for r in result.get('by_company',{}).get(c,[])],
            salary_audit=[dict(code=alias('code',r.get('Código')),toast_id=alias('toast',r.get('GUID Toast')),toast_job_id=alias('toast_job',r.get('GUID puesto Toast')),gusto_id=alias('gusto',r.get('UUID empleado Gusto')),gusto_job_id=alias('gusto_job',r.get('UUID puesto Gusto')),date=r.get('Fecha'),toast_title=job_title(r.get('Puesto Toast')),gusto_title=job_title(r.get('Puesto Gusto')),hours=number(r.get('Horas del turno')),toast_rate=number(r.get('Tarifa Toast')),gusto_rate=number(r.get('Tarifa Gusto')),difference=number(r.get('Diferencia USD/h')),status=r.get('Estado')) for r in audit.get('salary',[])],
            audit_error=bool(audit.get('error')),audit_available='salary' in audit,audit_at=audit.get('time'),
            template_audit=[dict(code=alias('code',r.get('Código')),title=job_title(r.get('Puesto')),status=r.get('Estado')) for r in audit.get('reports',[])],
            missing_template=[dict(code=alias('code',r.get('Código')),title=job_title(r.get('Puesto')),status=r.get('Estado')) for r in audit.get('missing',[])],
            manual_tips=[dict(code=alias('code',r.get('gusto_employee_id')),title=job_title(r.get('puesto')),amounts={k:number(r.get(k)) for k in ('cheque','efectivo','gratuity')}) for r in result.get('tips_a_mano_por_renglon',[]) if r.get('company')==c])
    # Identify held records by the actual shift owner where possible; never guess company.
    owners={}
    for c,rows in result.get('gusto_shift_snapshot',{}).items():
        for s in rows: owners.setdefault(s.get('toast_guid'),set()).add(c)
    run['held'] = []
    for r in result.get('held_back',[]):
        possible=owners.get(r.get('toast_guid'),set()); c=next(iter(possible)) if len(possible)==1 else short_to_company.get(r.get('sucursal'),'unknown')
        run['held'].append(dict(company=c,toast_id=a.id(c,'toast',r.get('toast_guid')),case=job_title(r.get('caso')),
             amounts={k:number(r.get(k)) for k in ('horas','regular','overtime','doble','tips','prima')}))
    run['export_blockers']=result.get('v7_export_blockers',[])
    out['run']=run
    return out


def safe_error(exc):
    """Never export raw exception strings, local paths, request URLs or trace locals."""
    message=str(exc).casefold()
    categories=(('tls','database_tls'),('lease','oauth_lease'),('bloquead','session_locked'),
                ('credencial','credential'),('token','oauth_token'),('json','json_format'),
                ('trunc','json_truncation'),('timeout','timeout'),('tiempo de espera','timeout'),
                ('otra empresa','company_scope'),('duplicad','duplicate'),('revisión','revision_conflict'),
                ('modificó','revision_conflict'),('cambió','stale_data'),('plantilla','template'),
                ('postgresql','database'),('mapeo','mapping'),('catálogo','catalog'))
    category=next((label for phrase,label in categories if phrase in message),'other')
    allowed={'app.py','gusto_mapping_ui.py','gusto_preflight.py','gusto_audit_v7.py','gusto_dashboard.py','gusto_mapping.py','gusto_debug.py','gusto_client.py','gusto_vault.py','gusto_export.py','gusto_streamlit.py','toast_payroll.py','gusto_reconcile.py','gusto_sync.py'}
    frames=[dict(file=PurePath(f.filename).name,line=f.lineno,function=f.name) for f in traceback.extract_tb(exc.__traceback__) if PurePath(f.filename).name in allowed]
    return dict(type=type(exc).__name__,category=category,frames=frames[-8:])


def dumps(*args, **kwargs):
    return json.dumps(report(*args, **kwargs),ensure_ascii=False,indent=2,allow_nan=False)
