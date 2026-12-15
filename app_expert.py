"""Alternate production-connected workbench candidate. streamlit run app_expert.py.
Read-only Gusto; mapping decisions stored using the existing encrypted store.
The V9 entry point remains unchanged until acceptance testing is complete.
"""
from datetime import datetime, timedelta, timezone
from html import escape
import hmac
import os
import json
import pandas as pd
import streamlit as st
import gusto_streamlit as gs
import gusto_mapping_ui as ui
import gusto_mapping as gm
import gusto_preflight as pf
import gusto_dashboard as dash
import gusto_audit_v7 as av
import gusto_export as ge
import toast_payroll as tp
import payroll_workspace as w
from gusto_debug import Aliases, report as debug_report

st.set_page_config(page_title='Nómina · Tacos El Franc',page_icon='💳',layout='wide',initial_sidebar_state='collapsed')
S=st.session_state
C=w.COMPANIES
LABEL=w.LABEL

def now(): return datetime.now(timezone.utc)
def secret(k): return str(gs.setting(k,''))
def fmt(x): return f'{float(x):,.2f}'
def usd(x): return '$'+fmt(x)
def closed(end): return end<tp.dia_de_negocio()

def access():
    password=secret('APP_PASSWORD')
    if not password: st.error('Acceso no configurado. Contacta al administrador.'); st.stop()
    if S.get('expert_access'): return
    st.title('Nómina · Tacos El Franc')
    with st.form('expert_login'):
        value=st.text_input('Contraseña',type='password')
        if st.form_submit_button('Entrar',type='primary'):
            if hmac.compare_digest(value.encode(),password.encode()): S['expert_access']=True; st.rerun()
            else: st.error('Contraseña incorrecta.')
    st.stop()
access()
st.markdown('''<style>
.block-container{max-width:1180px;padding-top:2rem;padding-bottom:3rem}
h1{font-size:2.15rem!important;letter-spacing:-.05em;margin-bottom:0!important}h2{font-size:1.4rem!important;letter-spacing:-.025em}h3{font-size:1.1rem!important}
[data-testid="stVerticalBlock"]{gap:.65rem}[data-testid="stMetric"]{border:1px solid #e2e8f0;padding:14px;border-radius:10px;background:white}
[data-testid="stSidebar"]{border-right:1px solid #e2e8f0}.eyebrow{font-size:.73rem;letter-spacing:.12em;text-transform:uppercase;color:#64748b;font-weight:700}
.state{font-size:.78rem;font-weight:700;padding:4px 9px;border-radius:5px;display:inline-block}.good{color:#166534;background:#dcfce7}.warn{color:#92400e;background:#fef3c7}.bad{color:#991b1b;background:#fee2e2}.neutral{color:#475569;background:#f1f5f9}
[data-testid="stVerticalBlockBorderWrapper"]{border-radius:12px!important} @media(max-width:700px){.block-container{padding-left:1rem;padding-right:1rem}}
</style>''',unsafe_allow_html=True)

def flag(text,style='neutral'):
    st.markdown(f'<span class="state {style}">{escape(text)}</span>',unsafe_allow_html=True)
def invalidate():
    for k in ('expert_run','expert_approval','expert_approval_at','expert_release_states','expert_release_at'): S.pop(k,None)

def error(stage,exc):
    ui.record_error(stage,exc); st.error('No se pudo completar la operación. Vuelve a consultar; si persiste, descarga el diagnóstico en Configuración.')

def toast():
    for key in ('TOAST_CLIENT_ID','TOAST_CLIENT_SECRET'):
        if not os.environ.get(key): os.environ[key]=secret(key)
    return tp.ToastClient.from_env()

def refresh_calendar():
    calendars={}; errors=[]; today=tp.dia_de_negocio()
    for c in C:
        try: calendars[c]=w.calendar_rows(gs.client(c),today-timedelta(days=120),today+timedelta(days=30))
        except Exception as e: ui.record_error('calendar:'+c,e); errors.append(LABEL[c])
    S['expert_calendars']=calendars; S['expert_calendar_at']=now(); S['expert_identity']=gs.connection_identity(); S['expert_calendar_errors']=errors
    return errors

def refresh_analysis(period):
    invalidate(); S['mapping_analysis_v6']={}; S['debug_catalogs_v5']={}; S['v8_verified_analysis']=[]
    for c in C: S.pop('mapping_snapshot_'+c,None)
    t=toast(); tp.set_session_data_dir(None)
    locations=tp.resolve_locations(t); configured=[l for l in locations if l['configured']]
    if sorted(l['company'] for l in configured)!=sorted(C): raise RuntimeError('La configuración de empresas no coincide.')
    S['expert_locations']=locations
    for l in configured:
        c=l['company']
        try:
            with st.spinner('Analizando '+LABEL[c]+'…'):
                S['mapping_snapshot_'+c]=ui.fetch(t,l)
                S['mapping_analysis_v6'][c]={**pf.read_period(t,l,period),'identity':gs.connection_identity()}
                S.setdefault('debug_errors_v5',{}).pop('period:'+c,None)
        except Exception as e: error('period:'+c,e)


def verified(period):
    found={}; S['v8_verified_analysis']=[]
    for l in S.get('expert_locations',[]):
        c=l['company']; d=S.get('mapping_snapshot_'+c)
        if c not in C or not d: continue
        try:
            store=ui.store(l); rev,_=store.read(); a=ui.current_analysis(l,period)
            if a is None or rev!=d['revision'] or store.scope!=d['scope'] or ui.config_hash(ui.base_config(l))!=d['config_hash'] or now()-d['time']>timedelta(minutes=15): continue
            found[c]=(l,d,a,store,dash.summarize(d,a)); S['v8_verified_analysis'].append(c)
        except Exception as e: ui.record_error('mapping_read:'+c,e)
    return found

def roster_names(found):
    return {c:{ge.tokens_de_nombre(f"{first} {p.get('lastName','')}") for p in d['people'] for first in (p.get('firstName'),p.get('chosenName')) if first} for c,(_,d,_,_,_) in found.items()}

def save(l,d,store,kind,source,target,actor):
    invalidate()
    try: ui._save(store,d,l,kind,source,target,'Verificado por el operador en el centro de nómina',actor,'mapping_snapshot_'+l['company'])
    except Exception as e: error('mapping_save:'+l['company'],e)

def person_panel(c,g,found,actor,allow_correction=False):
    l,d,a,store,summary=found[c]; e=d['effective']; people={gm.text(t.get('guid')):t for t in d['people'] if t.get('guid')}; t=people.get(g,{})
    mapping=e['employees'].get(g,{}); code=mapping.get('gusto_employee_id'); roster=d['roster']; idx={x['uuid']:x for x in roster if gm.active(x)}
    linked=next((x for x in idx.values() if gm.text(x.get('employee_code'))==code),None) if code else None
    cases=[r for r in summary['rows'] if r['person']==g]; alias=(Aliases(ui.alias_key()).id(c,'toast',g) or 'sin referencia')[-8:]
    st.subheader(gm.toast_name(t) or 'Registro sin catálogo'); st.caption(f'{LABEL[c]} · {fmt(a["people"].get(g,0))} horas · Ref. {alias}')
    if not linked or allow_correction:
        payable={x['gusto_employee_id'] for x in e['template']}; occupied={v.get('gusto_employee_id') for k,v in e['employees'].items() if k!=g and v.get('gusto_employee_id')}
        targets={i:x for i,x in idx.items() if gm.text(x.get('employee_code')) in payable and gm.text(x.get('employee_code')) not in occupied}
        old=tp.load_employee_map().get(g,{})
        ranked=gm.suggestions(t,roster,old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto','')) if t else []
        ranks={i:(score,why) for score,i,why in ranked if i in targets}
        options=[None]+list(ranks)+sorted(set(targets)-set(ranks),key=lambda i:gm.name(targets[i]).casefold())
        left,right=st.columns(2)
        with left:
            flag('TOAST'); st.markdown('**'+(gm.toast_name(t) or 'Sin registro')+'**'); st.caption('Origen de horas y marcajes')
        with right:
            flag('GUSTO'); dest=st.selectbox('Empleado de destino',options,format_func=lambda i:'Seleccionar empleado' if i is None else gm.name(targets[i])+(' · '+ranks[i][1] if i in ranks else ''),key=f'expert_emp_{c}_{g}_{d["revision"]}')
        if not linked: st.warning('Identidad pendiente. Confirma solamente si es la misma persona y corresponde a esta empresa.')
        if st.button('Confirmar vínculo',type='primary',disabled=not dest or not actor.strip() or not t,key=f'expert_save_emp_{c}_{g}'): save(l,d,store,'employee',g,dest,actor)
        evidence=[]
        for cc,(_,dd,_,_,_) in found.items():
            for score,x,why in dash.historical_candidates(t,dd.get('historical',[]),old.get('gusto_employee_id','')) if t else []:
                evidence.append((LABEL[cc],gm.name(x),'Inactivo / onboarding',why))
            if cc!=c and t:
                others={x['uuid']:x for x in dd['roster']}
                for score,i,why in gm.suggestions(t,dd['roster']):
                    if score>=40: evidence.append((LABEL[cc],gm.name(others[i]),'Otra LLC',why))
        if evidence:
            with st.expander('Otras coincidencias (solo investigación)'):
                st.dataframe(pd.DataFrame(evidence,columns=['Empresa','Empleado','Estado','Evidencia']),hide_index=True)
                st.caption('No son destinos de pago autorizados para esta sucursal.')
        if not linked: return
    else:
        flag('Identidad vinculada','good'); st.caption('Gusto: '+gm.name(linked))
    # Keep each case in the same employee workspace, not a separate catalog screen.
    roles={gm.text(j.get('guid')):gm.text(j.get('title')) for j in d['jobs'] if not j.get('deleted')}
    for r in cases:
        j=r['job']; category=r['category']
        if category=='jobs':
            st.markdown('**Puesto pendiente · '+r['title']+' · '+fmt(r['hours'])+' h**')
            allowed={gm.title(x['title']) for x in e['template'] if x['gusto_employee_id']==code}
            opts={x['uuid']:x for x in linked['jobs'] if gm.title(x['title']) in allowed}
            dest=st.selectbox('Puesto Gusto',[None]+list(opts),format_func=lambda i:'Seleccionar puesto' if i is None else opts[i]['title']+' · '+str(opts[i].get('rate','?')),key=f'expert_job_{c}_{g}_{j}_{d["revision"]}')
            if st.button('Confirmar equivalencia',disabled=not dest or j not in roles or not actor.strip(),key=f'expert_job_save_{c}_{g}_{j}'):
                b=av.binding(g,j,linked['uuid'],dest,'Equivalencia individual revisada')
                save(l,d,store,b['kind'],b['source'],b['target'],actor)
        elif category=='wages':
            st.markdown('**Tarifa por revisar · '+r['title']+' · '+fmt(r['hours'])+' h**')
            x,y,z=st.columns(3); x.metric('Toast / h',str(r['toast_rate'] or '—')); y.metric('Gusto / h',str(r['gusto_rate'] or '—')); z.metric('Impacto base',usd(r['impact']) if 'Diferencia salarial' in r['flags'] else 'No calculable')
            st.caption('Corrige la fuente autorizada y analiza nuevamente. No se sustituye una tarifa ni se omite la alerta.')
        elif category in ('time','unchecked','salaried'):
            st.warning(dash.LABELS[category]+' · '+fmt(r['hours'])+' h. Verifica marcajes o compensación en el sistema original.')
    if not cases: st.success('Sin incidencias previas para este registro.')

if not gs.configured(): st.error('La conexión de Gusto no está configurada. Contacta al administrador.'); st.stop()
if S.get('expert_identity')!=gs.connection_identity():
    invalidate(); S.pop('expert_calendars',None); S.pop('expert_locations',None); S['mapping_analysis_v6']={}; S['expert_identity']=gs.connection_identity()
notice=S.pop('mapping_notice_v5',None)
if notice: st.success('Correspondencia guardada y verificada. Los pendientes se actualizaron.')
st.markdown('<div class="eyebrow">Tacos El Franc / Operaciones</div>',unsafe_allow_html=True)
head,nav=st.columns([1,1.5],vertical_alignment='center'); head.title('Nómina')
with nav: page=st.radio('Sección',['Nómina','Empleados','Historial','Configuración'],horizontal=True,label_visibility='collapsed',key='expert_page')
if page=='Configuración':
    st.subheader('Administración'); st.caption('Conexiones, soporte y nombre del operador. No es parte del proceso diario.')
    S['expert_operator_saved']=st.text_input('Nombre del operador',value=S.get('expert_operator_saved',''),key='expert_config_operator')
    st.caption('El nombre es declarado, no sustituye autenticación individual. Las conexiones utilizan los Secrets existentes.')
    if st.button('Actualizar calendario Gusto'):
        failures=refresh_calendar()
        if failures: st.warning('Consulta parcial: '+', '.join(failures))
        else: st.success('Calendario consultado.')
    run=S.get('expert_run',{}); period=run.get('period') or S.get('expert_selected_period') or tp.previous_closed_pay_period()[:2]
    analysis={}
    for c,(_,d,a,_,summary) in verified(period).items():
        analysis[c]={**a,'fresh':True,'tips_manager_loaded':c in run.get('reports',{}),'dashboard':summary,'historical_count':len(d.get('historical',[])),'catalog_changes':d.get('catalog_changes'),'issues':pf.period_issues(d,a),'salary':av.salary_audit(d,a),'individual_jobs':d['effective'].get('individual_jobs',{}),'review':pf.reverse_queue(d,tp.load_employee_map(),a)}
    try:
        payload=debug_report(S.get('debug_catalogs_v5',{}),run.get('result'),period,S.get('debug_errors_v5',{}),'managed',stale=True,alias_key=ui.alias_key(),run_period=S.get('debug_run_period_v5'),analysis=analysis)
        payload['app_version']='Payroll Workspace candidate'; payload['workspace']={'companies_verified':list(analysis),'calendar_states':{c:v['state'] for c,v in w.period_state(S.get('expert_calendars',{}),period).items()},'approval_in_session':bool(S.get('expert_approval')),'result_in_session':bool(run)}
        st.download_button('Descargar diagnóstico técnico',json.dumps(payload,ensure_ascii=False,indent=2,allow_nan=False),f'diagnostico_workspace_{period[0]}_{period[1]}.json',mime='application/json')
    except Exception as e: error('debug_export',e)
    st.caption('Los mapas CSV del repositorio siguen disponibles en V9 para administración. Gusto permanece en solo lectura.')
    st.stop()
if not S.get('expert_calendars'):
    if S.get('expert_calendar_errors'): st.warning('No se pudo consultar: '+', '.join(S['expert_calendar_errors']))
    st.write('Consulta el calendario para identificar el periodo pendiente de pago.')
    if st.button('Consultar periodos',type='primary'):
        with st.spinner('Consultando Gusto…'): failures=refresh_calendar()
        if failures: st.warning('No se pudo consultar: '+', '.join(failures))
        st.rerun()
    st.stop()
cal=S['expert_calendars']; options=w.period_options(cal,closed)
if S.get('expert_calendar_errors'): st.warning('Consulta parcial: '+', '.join(S['expert_calendar_errors']))
if page=='Historial':
    st.subheader('Periodos en Gusto'); st.caption('Estado consultado en Gusto. No es un registro de aprobaciones locales.')
    if st.button('Actualizar historial'): refresh_calendar(); st.rerun()
    st.dataframe([{'Periodo':f'{a:%d/%m/%Y} – {b:%d/%m/%Y}','Empresa':LABEL[c],'Estado':{'pending':'Pendiente','processed':'Procesada','unknown':'No identificado'}[v['state']],'Cheque':v['check']} for (a,b) in options for c,v in w.period_state(cal,(a,b)).items()],hide_index=True)
    st.stop()
if not options: st.warning('No hay periodos cerrados identificados. Actualiza el calendario en Configuración.'); st.stop()
pending=[p for p in options if w.pending_period(w.period_state(cal,p))]
preferred=(pending or options)[0]
if S.get('expert_period') not in options: S['expert_period']=preferred
pcol,acol=st.columns([3,1],vertical_alignment='bottom')
with pcol: period=st.selectbox('Periodo de pago',options,format_func=lambda p:f'{p[0]:%d/%m/%Y} – {p[1]:%d/%m/%Y}'+(' · pendiente' if p in pending else ' · histórico / verificar'),key='expert_period')
if S.get('expert_selected_period')!=period: invalidate()
S['expert_selected_period']=period; states=w.period_state(cal,period)
with acol:
    if st.button('Analizar / actualizar',type='primary',width='stretch'):
        try:
            refresh_calendar(); refresh_analysis(period)
        except Exception as e: error('analysis',e)
        st.rerun()
for col,c in zip(st.columns(2),C):
    with col:
        v=states[c]; flag(LABEL[c]+' · '+{'pending':'Pendiente','processed':'Procesada','unknown':'No identificado'}[v['state']],{'pending':'good','processed':'neutral','unknown':'warn'}[v['state']]); st.caption('Cheque: '+(v['check'].strftime('%d/%m/%Y') if v['check'] else 'Sin verificar'))
if not w.pending_period(states): st.info('Modo revisión histórica o calendario no confirmado. Puedes analizar y calcular una vista previa, pero no exportar para pago.')
found=verified(period)
if len(found)!=len(C): st.info('Analiza el periodo para consultar los turnos, salarios y correspondencias actuales de ambas empresas.'); st.stop()
if page=='Empleados':
    st.subheader('Directorio y correspondencias'); c=st.selectbox('Empresa',C,format_func=LABEL.get,key='expert_directory_company'); l,d,a,store,_=found[c]
    rows=gm.employee_queue(d,a['people'],False,include_archived=True)
    q=st.text_input('Buscar empleado').casefold().strip(); rows=[r for r in rows if q in r['Toast'].casefold()]
    if not rows: st.info('Sin resultados.'); st.stop()
    by={r['GUID Toast']:r for r in rows}; g=st.selectbox('Empleado',list(by),format_func=lambda g:by[g]['Toast']+' · '+by[g]['Estado'])
    actor=st.text_input('Operador',value=S.get('expert_operator_saved',''),key='expert_directory_actor'); S['expert_operator_saved']=actor
    person_panel(c,g,found,actor,True)
    with st.expander('Historial de decisiones'):
        if st.button('Consultar cambios guardados'):
            try: st.dataframe(store.history(),hide_index=True)
            except Exception as e: error('history:'+c,e)
    st.stop()

summ=dash.combine([v[4] for v in found.values()]); queue=[(c,g,rs) for c in C for g,rs in w.case_people(found[c][4])]
identity=sum(any(r['category']=='identity' for r in rs) for _,_,rs in queue)
stats=st.columns(3); stats[0].metric('Horas trabajadas',fmt(summ['total'])); stats[1].metric('Empleados por revisar',len(queue)); stats[2].metric('Horas con alertas',fmt(summ['flagged']))
st.caption(f'{summ["people"]} registros con actividad · {identity} identidades pendientes · {fmt(summ["unverified"])} h sin comparación horaria. La auditoría previa no certifica el pago.')
# Uploads always render so Streamlit keeps their state across the workflow.
with st.container(border=True):
    st.subheader('1. Reportes de propinas'); st.caption('EmployeeTipTotals · un CSV por sucursal, del periodo seleccionado.')
    reports={}; issues=[]; names=roster_names(found)
    for col,c in zip(st.columns(2),C):
        with col:
            f=st.file_uploader(LABEL[c],type=['csv'],key=f'expert_tips_{c}_{period[0]}')
            if f:
                raw=f.getvalue(); manual=False
                try:
                    r=w.report(f.name,raw,period,c,names)
                except ValueError as e:
                    if 'No se pudo reconocer' in str(e):
                        manual=st.checkbox('Verifiqué la sucursal en Toast',key=f'expert_tip_verify_{c}_{w.sha256(raw).hexdigest()}')
                    try: r=w.report(f.name,raw,period,c,names,manual)
                    except Exception as e: r=None; issues.append(c); st.error(str(e) if isinstance(e,ValueError) else 'Reporte inválido. Descárgalo nuevamente.')
                except Exception as e: r=None; issues.append(c); st.error('Reporte inválido. Descárgalo nuevamente.')
                if r: reports[c]=r; flag('Reporte recibido · '+usd(r['total']),'good')
            else: flag('Falta reporte','warn')
    if len(reports)==2 and reports[C[0]]['digest']==reports[C[1]]['digest']: issues.append('duplicate'); st.error('Los dos archivos son idénticos. Verifica que cada uno corresponda a su sucursal.')
    with st.expander('Cómo descargar los reportes'): st.caption('Toast → Reports → Labor → Tip management → By Day. Selecciona el periodo y exporta EmployeeTipTotals.')
with st.container(border=True):
    st.subheader('2. Revisar empleados'); st.caption('Una ficha por persona. Resuelve identidad, puesto y salario en el mismo lugar.')
    if queue:
        choices=[(c,g) for c,g,rs in queue]; by={(c,g):rs for c,g,rs in queue}
        if S.get('expert_case') not in choices: S['expert_case']=choices[0]
        c,g=st.selectbox('Empleado por revisar',choices,format_func=lambda k:LABEL[k[0]]+' · '+by[k][0]['name']+' · '+', '.join(dict.fromkeys(dash.LABELS[r['category']] for r in by[k])),key='expert_case')
        actor=st.text_input('Operador',value=S.get('expert_operator_saved',''),key='expert_operator'); S['expert_operator_saved']=actor
        person_panel(c,g,found,actor)
        with st.expander('Confirmar varias identidades recomendadas'):
            b=st.selectbox('Empresa',C,format_func=LABEL.get,key='expert_batch_company'); l,d,a,store,_=found[b]; ui.reverse_panel(store,d,l,a,actor,'mapping_snapshot_'+b)
    else: st.success('No se encontraron incidencias en el análisis previo.')
with st.container(border=True):
    st.subheader('3. Calcular y revisar')
    revisions={c:v[1]['revision'] for c,v in found.items()}; identity=gs.connection_identity(); report_hash={c:r['digest'] for c,r in reports.items()}
    ready=len(reports)==len(C) and not issues and closed(period[1])
    if not ready: st.info('Carga los dos reportes válidos para calcular.')
    if st.button('Calcular vista previa',type='primary',disabled=not ready,width='stretch'):
        invalidate()
        try:
            with st.spinner('Calculando y conciliando horas, primas y propinas…'):
                t=toast(); locations=S['expert_locations']; snapshot=ui.snapshot(t,locations)
                result=ge.build(t,*period,{c:v['rows'] for c,v in reports.items()},companias=set(C),mapping_snapshot=snapshot)
                if ui.current_revisions(locations)!=snapshot['revisions']: raise RuntimeError('Mapeos cambiaron.')
                result['mapping_v4']={k:snapshot[k] for k in ('revisions','templates','issues','cross','identity')}; result['mapping_v4']['period']=tuple(map(str,period))
                result['gusto_run_audit']=gs.compare_run(result,locations); result['v7_export_blockers']=av.final_blockers(result,True)
                sig=w.result_signature(period,reports,snapshot['revisions'],identity,result)
                S['expert_run']={'period':period,'result':result,'revisions':snapshot['revisions'],'identity':identity,'reports':report_hash,'created':now(),'sig':sig}
                S['debug_run_period_v5']=tuple(map(str,period))
        except Exception as e: error('generate',e)
    run=S.get('expert_run'); current=bool(run and ready and run['period']==period and run['revisions']==revisions and run['identity']==identity and run['reports']==report_hash and now()-run['created']<timedelta(minutes=15))
    if not current:
        if run: st.warning('La vista previa ya no corresponde a las entradas vigentes. Calcula nuevamente.')
        st.stop()
    result=run['result']; blockers=w.final_reasons(result)
    flag('Vista previa con bloqueos' if blockers else 'Cuadre completado · falta aprobación','bad' if blockers else 'good')
    if blockers:
        for reason in blockers: st.error(reason)
    rows=[]
    for c,fs in result.get('by_company',{}).items():
        def sumcol(k): return sum(float(f.get(k) or 0) for f in fs)
        rows.append({'Empresa':LABEL.get(c,c),'Regular':sumcol('regular_hours'),'OT':sumcol('overtime_hours'),'Doble OT':sumcol('double_overtime_hours'),'Primas (h)':sumcol('missed_break_hours'),'Tips cheque':sumcol('paycheck_tips'),'Tips efectivo':sumcol('cash_tips'),'Cargos':sumcol('custom_earning_distributed_service_charges')})
    st.dataframe(pd.DataFrame(rows),hide_index=True)
    with st.expander('Cuadre: origen, archivo, retenido y captura manual',expanded=bool(blockers)):
        st.dataframe([{'Concepto':k,'Origen':v[0],'CSV':v[1],'Retenido / sin destino':v[2],'Manual':v[3],'Diferencia':v[0]-sum(v[1:])} for k,v in w.balance(result).items()],hide_index=True)
        if result.get('held_back'): st.dataframe(result['held_back'],hide_index=True)
    with st.expander('Detalle de empleados y archivos'):
        for c,fs in result.get('by_company',{}).items(): st.write(LABEL.get(c,c)); st.dataframe(fs,hide_index=True)
    manual=result.get('tips_a_mano_por_renglon') or []; salaried=[s for ss in result.get('gusto_shift_snapshot',{}).values() for s in ss if s.get('salaried')]
    if manual: st.warning('Captura manual en Gusto pendiente. Estos importes no viajan en el CSV.'); st.dataframe(manual,hide_index=True)
    if salaried: st.warning('Hay turnos asalariados: valida clasificación, salario del periodo y posibles primas fuera de la comparación horaria.')
    if result.get('avisos') or result.get('mapping_v4',{}).get('cross'):
        with st.expander('Avisos y controles adicionales',expanded=True):
            for a in result.get('avisos',[]): st.write(a.get('texto',''))
            if result.get('mapping_v4',{}).get('cross'): st.warning('Posibles relaciones entre LLCs. Valida jornada y reglas de empleador conjunto con el responsable de nómina.'); st.write(result['mapping_v4']['cross'])
    st.subheader('4. Aprobar y entregar a Gusto')
    signature=run['sig']; actor=st.text_input('Responsable de revisión',value=S.get('expert_operator_saved',''),key='expert_final_actor')
    checked=st.checkbox('Revisé horas, primas, propinas, tarifas, clasificación salarial, avisos y partidas manuales. Entiendo que todavía no se ha pagado.',key='expert_check_'+signature)
    if st.button('Validar estado en Gusto y aprobar',disabled=bool(blockers) or not checked or not actor.strip() or not w.pending_period(states),type='primary'):
        S.pop('expert_approval',None)
        try:
            with st.spinner('Verificando nuevamente los datos antes de liberar…'):
                failures=refresh_calendar(); latest=w.period_state(S['expert_calendars'],period)
                if failures or not w.pending_period(latest) or latest!=states: raise RuntimeError('Estado de nómina modificado.')
                t=toast(); locations=S['expert_locations']; snapshot=ui.snapshot(t,locations)
                if snapshot['revisions']!=revisions: raise RuntimeError('Revisión modificada.')
                fresh_result=ge.build(t,*period,{c:v['rows'] for c,v in reports.items()},companias=set(C),mapping_snapshot=snapshot)
                fresh_result['mapping_v4']={k:snapshot[k] for k in ('revisions','templates','issues','cross','identity')}
                fresh_result['gusto_run_audit']=gs.compare_run(fresh_result,locations)
                if w.final_reasons(fresh_result) or w.content_signature(fresh_result)!=w.content_signature(result) or ui.current_revisions(locations)!=revisions:
                    raise RuntimeError('Cambió el resultado o no pudo verificarse.')
                S['expert_approval']=(signature,actor.strip()); S['expert_approval_at']=now(); S['expert_release_states']=latest
                st.success('Aprobación de esta sesión registrada. No se ejecutó ningún pago.')
        except Exception as e:
            invalidate(); ui.record_error('approve',e); st.error('No se pudo confirmar que el resultado siga vigente. Vuelve a calcular antes de exportar.'); st.stop()
    approved=S.get('expert_approval')==(signature,actor.strip())
    fresh=bool(S.get('expert_approval_at') and now()-S['expert_approval_at']<timedelta(minutes=5) and S.get('expert_release_states')==w.period_state(S['expert_calendars'],period))
    reasons=w.release_reasons(states=w.period_state(S['expert_calendars'],period),reports=reports,current=current,result=result,approved=approved,checks=checked and bool(actor.strip()),closed=closed(period[1]),fresh=fresh)
    if not reasons:
        for col,c in zip(st.columns(2),C):
            with col: st.download_button('Descargar '+LABEL[c],ge.csv_de_gusto(result['by_company'][c]),ge.nombre_de_descarga(c,ge.marca_del_periodo(*period),result.get(ge.CLAVE_HORA_DE_LECTURA)),mime='text/csv',type='primary',width='stretch')
        st.caption('Importa los archivos en Gusto, registra las partidas manuales, verifica los resultados y aprueba el pago en Gusto. La aprobación local no equivale a pago.')
    else: st.caption('Exportación no disponible: '+ ' · '.join(reasons[:3]))
