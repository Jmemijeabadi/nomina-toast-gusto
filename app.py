"""Production workbench. streamlit run app.py.
Read-only Gusto; mapping decisions stored using the existing encrypted store.
Single supported entry point.
"""
from datetime import datetime, timedelta, timezone
from html import escape
import hmac
import json
from io import StringIO
from zoneinfo import ZoneInfo
import workspace_ui_state as ux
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
import payroll_delivery as delivery
import payroll_resolution as guided
import payroll_exceptions as ex
import payroll_exceptions_ui as exui
import salario_minimo
import payroll_casos as casos
import gusto_history as gh
import gusto_history_compare as hc
from gusto_debug import Aliases, report as debug_report

st.set_page_config(page_title='Nómina · Tacos El Franc',page_icon='💳',layout='wide',initial_sidebar_state='expanded')
S=st.session_state
C=w.COMPANIES
LABEL=w.LABEL

def now(): return datetime.now(timezone.utc)
def secret(k): return str(gs.setting(k,''))
def fmt(x): return f'{float(x):,.2f}'
def usd(x): return '$'+fmt(x)

def smart_import_preview(rows):
    # Render precisely the serialized CSV: preserve employee codes and empty cells.
    return pd.read_csv(StringIO(ge.csv_de_gusto(rows)), dtype=str, keep_default_na=False)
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
.block-container{max-width:1440px;padding-top:2rem;padding-bottom:3rem} [data-testid="stSidebar"]{background:#f3f6fb} .navbrand{background:#172b4d;color:white;padding:18px;border-radius:12px;margin-bottom:12px} .navbrand strong{display:block;font-size:1.25rem} .navbrand small{color:#cbd5e1} .workspace-note{color:#475569;font-size:.9rem}
h1{font-size:2.15rem!important;letter-spacing:-.05em;margin-bottom:0!important}h2{font-size:1.4rem!important;letter-spacing:-.025em}h3{font-size:1.1rem!important}
[data-testid="stVerticalBlock"]{gap:.65rem}[data-testid="stMetric"]{border:1px solid #e2e8f0;padding:14px;border-radius:10px;background:white}
[data-testid="stSidebar"]{border-right:1px solid #e2e8f0}.eyebrow{font-size:.73rem;letter-spacing:.12em;text-transform:uppercase;color:#64748b;font-weight:700}
.state{font-size:.78rem;font-weight:700;padding:4px 9px;border-radius:5px;display:inline-block}.good{color:#166534;background:#dcfce7}.warn{color:#92400e;background:#fef3c7}.bad{color:#991b1b;background:#fee2e2}.neutral{color:#475569;background:#f1f5f9}
[data-testid="stVerticalBlockBorderWrapper"]{border-radius:12px!important} @media(max-width:700px){.block-container{padding-left:1rem;padding-right:1rem}}
</style>''',unsafe_allow_html=True)

def flag(text,style='neutral'):
    st.markdown(f'<span class="state {style}">{escape(text)}</span>',unsafe_allow_html=True)
def invalidate(retry=True):
    for k in ('expert_run','expert_approval','expert_approval_at','expert_release_states','expert_release_at'): S.pop(k,None)
    # Un cambio a propósito (reporte, vínculo, periodo, conexión, Actualizar datos o un
    # Confirmar nómina que falló) permite un cálculo automático más de la vista previa. Al
    # limpiar una corrida que dejó de estar vigente no (retry=False): así una falla no se
    # vuelve a calcular en cada clic.
    if retry: S.pop('expert_preview_attempt',None)

def error(stage,exc):
    ui.record_error(stage,exc); st.error('No se pudo completar la operación. Vuelve a consultar; si persiste, pide apoyo en Desarrollo.')

def toast():
    return tp.ToastClient(secret('TOAST_CLIENT_ID'),secret('TOAST_CLIENT_SECRET'))

def refresh_calendar():
    calendars={}; errors=[]; today=tp.dia_de_negocio()
    for c in C:
        try:
            calendars[c]=w.calendar_rows(gs.client(c),today-timedelta(days=120),today+timedelta(days=30))
            ux.record(S,'Gusto',c,True,now(),'Calendario')
            S.setdefault('debug_errors_v5',{}).pop('calendar:'+c,None)
        except Exception as e:
            ux.record(S,'Gusto',c,False,now(),'Calendario'); ui.record_error('calendar:'+c,e); errors.append(LABEL[c])
    S['expert_calendars']=calendars; S['expert_calendar_at']=now(); S['expert_identity']=gs.connection_identity(); S['expert_calendar_errors']=errors
    render_connection_status()
    return errors

def refresh_analysis(period):
    invalidate(); S['mapping_analysis_v6']={}; S['debug_catalogs_v5']={}; S['v8_verified_analysis']=[]
    for c in C: S.pop('mapping_snapshot_'+c,None)
    S['expert_analysis_stages']={}
    t=toast(); tp.set_session_data_dir(None)
    locations=toast_locations(t); configured=[l for l in locations if l['configured']]
    S['expert_locations']=locations
    for l in configured:
        c=l['company']
        try:
            with st.spinner('Analizando '+LABEL[c]+'…'):
                S['expert_analysis_stages'][c]='Consultar empleados, puestos y vínculos'
                S['mapping_snapshot_'+c]=ui.fetch(t,l)
                S['expert_analysis_stages'][c]='Consultar turnos de Toast'
                S['mapping_analysis_v6'][c]={**pf.read_period(t,l,period),'identity':gs.connection_identity()}
                ux.record(S,'Toast',c,True,now(),'Turnos y empleados',period)
                ux.record(S,'Gusto',c,True,now(),'Empleados y puestos',period)
                S.setdefault('debug_errors_v5',{}).pop('period:'+c,None)
                S['expert_analysis_stages'][c]='Datos consultados'
        except Exception as e:
            # Empleados y puestos lee Toast, Gusto y Neon: no se adivina cuál falló. Si
            # falló la lectura de turnos, Gusto ya respondió en el paso anterior.
            failed=('Toast',) if S['expert_analysis_stages'].get(c)=='Consultar turnos de Toast' else ('Toast','Gusto')
            for system in failed: ux.record(S,system,c,False,now(),'Consulta de nómina no verificada')
            error('period:'+c,e)


def verified(period):
    found={}; S['v8_verified_analysis']=[]; reasons={}
    S['expert_verification_reasons']=reasons
    for l in S.get('expert_locations',[]):
        c=l['company']; d=S.get('mapping_snapshot_'+c)
        if c not in C: continue
        if not d:
            reasons[c]='Falta consultar empleados y puestos'; continue
        try:
            store=ui.store(l); rev,_=store.read(); a=ui.current_analysis(l,period)
            if a is None: reasons[c]='Turnos no consultados, vencidos o de otro periodo'; continue
            if rev!=d['revision'] or store.scope!=d['scope'] or ui.config_hash(ui.base_config(l))!=d['config_hash']:
                reasons[c]='Los vínculos o la configuración cambiaron; actualiza datos'; continue
            if now()-d['time']>timedelta(minutes=15): reasons[c]='Catálogo vencido; actualiza datos'; continue
            found[c]=(l,d,a,store,dash.summarize(d,a)); S['v8_verified_analysis'].append(c)
            S.setdefault('debug_errors_v5',{}).pop('mapping_read:'+c,None)
        except Exception as e:
            reasons[c]='No se pudieron verificar los vínculos en Neon'; ui.record_error('mapping_read:'+c,e)
    return found

def refresh_period_once(period, *, calendar=False):
    """Persist attempt outcome across reruns; never silently retry a failed click."""
    S['auto_analysis_period']=period
    invalidate(); S.pop('expert_preview_attempt',None)
    S['mapping_analysis_v6']={}; S['v8_verified_analysis']=[]; S['expert_analysis_stages']={}
    for key in ('analysis',*(prefix+c for prefix in ('period:','mapping_read:') for c in C)):
        S.setdefault('debug_errors_v5',{}).pop(key,None)
    feedback={'period':period,'ok':False,'stage':'Calendario de Gusto' if calendar else 'Sucursales de Toast','companies':[]}
    S['expert_refresh_feedback']=feedback
    try:
        if calendar and refresh_calendar():
            feedback['message']='No se pudo consultar el calendario de ambas empresas en Gusto.'
            return False
        feedback['stage']='Sucursales, empleados y turnos'
        refresh_analysis(period)
        feedback['stage']='Verificación de datos y vínculos'
        found=verified(period)
        feedback['companies']=list(found)
        feedback['ok']=len(found)==len(C)
        feedback['message']='Datos de ambas sucursales actualizados.' if feedback['ok'] else 'No se pudieron verificar todos los datos del periodo.'
        return feedback['ok']
    except Exception as exc:
        ui.record_error('analysis',exc)
        feedback['message']='La consulta se interrumpió. Comprueba las conexiones y vuelve a intentarlo.'
        return False
    finally:
        feedback['finished']=now()
        S['expert_refresh_feedback']=feedback


def show_refresh_feedback(period, found):
    feedback=S.get('expert_refresh_feedback',{})
    if feedback.get('period')!=period: return
    if feedback.get('ok') and len(found)==len(C):
        st.success('Datos de ambas sucursales actualizados. Continúa con los reportes de propinas.')
        return
    message='Los datos ya no están vigentes. Pulsa Actualizar datos.' if feedback.get('ok') else feedback.get('message','Consulta no completada.')
    st.warning(message+' Etapa: '+feedback.get('stage','Verificación'))
    for c in C:
        if c in found: continue
        stage=S.get('expert_analysis_stages',{}).get(c)
        reason=S.get('expert_verification_reasons',{}).get(c)
        errors=S.get('debug_errors_v5',{})
        detail=errors.get('period:'+c) or errors.get('mapping_read:'+c) or errors.get('calendar:'+c) or errors.get('analysis')
        text=LABEL[c]+': '+(stage if stage and stage!='Datos consultados' else reason or 'Consulta pendiente')
        if detail: text+=' · '+detail.get('type','Error')+' / '+detail.get('category','other')
        st.caption(text)


def fetch_history(period):
    S.pop('expert_historical_detail',None)
    failures=refresh_calendar()
    if failures: raise RuntimeError('Calendario incompleto')
    hs=w.period_state(S['expert_calendars'],period)
    a=Aliases(ui.alias_key()); data={}
    for c in C: data[c]=gh.read_processed(gs.client(c),period,hs[c],c,a)
    S['expert_historical_detail']={'identity':gs.connection_identity(),'period':period,'data':data}
    return data


def historical_panel(period,run):
    st.subheader('Conciliación contra nómina procesada')
    st.caption('Solo lectura. Las propinas originales son de Toast; Gusto procesado puede incluir ajustes manuales. Las diferencias históricas no prueban errores ni autorizan cambios.')
    cached=S.get('expert_historical_detail',{})
    if st.button('Consultar histórico y conciliar',key='expert_reconcile_history',type='primary'):
        try:
            with st.spinner('Recuperando todas las páginas de Gusto…'): fetch_history(period)
        except Exception as e:
            error('historical_payroll',e)
            if isinstance(e,gs.GustoError): st.warning(str(e))
        cached=S.get('expert_historical_detail',{})
    if cached.get('period')!=period or cached.get('identity')!=gs.connection_identity():
        st.info('Consulta el histórico para comparar esta vista previa.'); return
    try:
        compared=hc.compare(run['result'],cached['data'],run.get('rosters',{}),Aliases(ui.alias_key()),period)
        only=st.checkbox('Mostrar diferencias y pendientes',value=True,key='expert_history_only_issues')
        for c in C:
            info=compared[c]; ev=info['evidence']; st.markdown('**'+LABEL[c]+'**')
            st.write(f"{ev['employees']} registros · {ev['pages'] or 'sin verificar'} páginas · {info['counts'].get('Coincide',0)} conceptos coincidentes")
            if not ev['complete_pages']: st.error('Histórico parcial: no se puede concluir la conciliación.')
            if ev['gross_minus_detail'] is not None and abs(float(ev['gross_minus_detail']))>.01:
                st.warning('Gross pay no cuadra con los importes detallados: '+usd(ev['gross_minus_detail'])+'. Puede incluir PTO u otros conceptos; revisar.')
            display=[]
            for r in info['rows']:
                if only and r['status']=='Coincide': continue
                display.append({'Empleado':info['names'].get(r['employee']) or r['employee'],'Puesto':info['job_names'].get(r['job']) or (r['job'] or 'Empleado'), 'Concepto':r['concept'],'Unidad':r['unit'],'Calculado':r['calculated'],'Gusto':r['gusto'],'Diferencia':r['delta'],'Estado':r['status']})
            st.dataframe(display,hide_index=True)
        safe={c:{k:v for k,v in x.items() if k not in ('names','job_names')} for c,x in compared.items()}
        st.download_button('Descargar conciliación histórica (JSON)',json.dumps({'schema':'toast-gusto-reconciliation/1','period':list(map(str,period)),'companies':safe,'history':cached['data'],'preview_blockers':bool(w.final_reasons(run['result'],complete_csv=True,with_warnings=True))},ensure_ascii=False,indent=2),f'conciliacion_{period[0]}_{period[1]}.json',mime='application/json')
        st.warning('La coincidencia de conceptos no certifica la nómina: revisa partidas retenidas, diferencias salariales, primas, PTO y clasificación de propinas.')
    except Exception as e: error('historical_comparison',e)


def roster_names(found):
    return {c:{ge.tokens_de_nombre(f"{first} {p.get('lastName','')}") for p in d['people'] for first in (p.get('firstName'),p.get('chosenName')) if first} for c,(_,d,_,_,_) in found.items()}

def save(l,d,store,kind,source,target,actor):
    invalidate()
    S['expert_case_reset']=True
    try: ui._save(store,d,l,kind,source,target,'Verificado por el operador en el centro de nómina',actor,'mapping_snapshot_'+l['company'])
    except Exception as e:
        S.pop('expert_case_reset',None); error('mapping_save:'+l['company'],e)

def save_resolution(c, found, kind, source, target, reason, actor):
    l,d,_,store,_=found[c]
    invalidate()
    try:
        ui._save(store,d,l,kind,source,target,reason,actor,'mapping_snapshot_'+c)
    except Exception as e:
        error('exception_save:'+c,e)


def person_follow_up(c,g,found,actor):
    period=S['expert_selected_period']; run=S.get('expert_run') or {}
    context={'source_hours':round(found[c][2]['people'].get(g,0),2),'held_hours':None,'held_tips':None,'held_premium':None}
    if run and run.get('period')==period and run.get('revisions')=={cc:v[1]['revision'] for cc,v in found.items()} and run.get('identity')==gs.connection_identity() and now()-run['created']<timedelta(minutes=15):
        held=[r for r in run['result'].get('held_back',[]) if r.get('toast_guid')==g]
        for k,src in [('held_hours','horas'),('held_tips','tips'),('held_premium','prima')]: context[k]=round(sum(float(r.get(src) or 0) for r in held),2)
    exui.follow_up(c,found[c][1],actor,period,'employee',g,lambda c,k,src,tgt,reason,op:save_resolution(c,found,k,src,tgt,reason,op),context=context)


def person_panel(c,g,found,actor,allow_correction=False):
    l,d,a,store,summary=found[c]; e=d['effective']; people={gm.text(t.get('guid')):t for t in d['people'] if t.get('guid')}; t=people.get(g,{})
    mapping=e['employees'].get(g,{}); code=mapping.get('gusto_employee_id'); roster=d['roster']+d.get('historical',[]); idx={x['uuid']:x for x in roster}
    linked=idx.get(e.get('identity_links',{}).get(g))
    cases=[r for r in summary['rows'] if r['person']==g]; alias=(Aliases(ui.alias_key()).id(c,'toast',g) or 'sin referencia')[-8:]
    st.subheader(gm.toast_name(t) or 'Registro sin catálogo'); st.caption(f'{LABEL[c]} · {fmt(a["people"].get(g,0))} horas · Ref. {alias}')
    if not linked or allow_correction:
        legacy=tp.load_employee_map(); old=legacy.get(g,{})
        targets,ranks,options,suggested,invalid=guided.identity_options(d,g,legacy,a)
        if linked: flag('Identidad vinculada','good')
        if not linked:
            st.info('Acción: elige en Gusto a la misma persona que aparece en Toast. Guardarás el vínculo para las próximas nóminas.')
        if suggested and not linked:
            st.success('Coincidencia recomendada: '+gm.name(targets[suggested]))
            st.caption('Evidencia: '+ranks[suggested][1]+'. Verifica que sea la misma persona antes de guardar.')
        elif not linked:
            st.warning('No hay una coincidencia inequívoca. Si no encuentras a la persona, verifica su alta o empresa en Gusto; no elijas a otra persona.')
        if invalid:
            for employee,why,reason in invalid:
                st.warning(f'{employee} · {why}. No se puede seleccionar: {reason}')
            st.caption('Los registros reservados no se pueden vincular a otra persona. Revisa el vínculo existente en Directorio.')
        left,right=st.columns(2)
        with left:
            flag('TOAST'); st.write(gm.toast_name(t) or 'Sin registro'); st.caption('Puestos registrados y trabajados; tarifas observadas en el periodo')
            st.caption('Registro archivado' if t.get('deleted') else 'Registro vigente' if t else 'Sin registro')
            tr=guided.worked_roles(d,a,g)
            if tr: st.dataframe(tr,hide_index=True)
            else: st.caption('Sin turnos registrados en este periodo.')
        with right:
            flag('GUSTO'); dest=st.selectbox('¿Quién es esta persona en Gusto?',options,index=options.index(linked['uuid']) if linked and linked['uuid'] in options else options.index(suggested) if suggested else 0,format_func=lambda i:'Seleccionar empleado' if i is None else gm.name(targets[i])+(' · '+ranks[i][1] if i in ranks else ''),key=f'expert_emp_{c}_{g}_{d["revision"]}')
            if dest:
                selected=targets[dest]; st.caption('Activo' if gm.active(selected) else 'Inactivo / alta incompleta')
                st.caption('Código: '+(gm.text(selected.get('employee_code')) or 'Sin código'))
                gr=guided.gusto_roles(selected)
                if gr: st.dataframe(gr,hide_index=True)
                else: st.warning('Sin puestos registrados en Gusto.')
                if not guided.job_options(d,selected):
                    st.warning('Puedes confirmar la identidad. El catálogo laboral no permite exportar sus horas todavía.')
                    causes=[r['Motivos'] for r in e['issues'] if r.get('Empleado')==gm.name(selected) and r.get('Código')==gm.text(selected.get('employee_code'))]
                    if causes: st.caption('Motivos: '+'; '.join(causes))
        history=S.get('expert_historical_detail',{})
        if history.get('period')==S.get('expert_selected_period') and history.get('identity')==gs.connection_identity() and c in history.get('data',{}):
            hd=history['data'][c]; aa=Aliases(ui.alias_key())
            if dest:
                historical_id=aa.id(c,'gusto',dest)
                hh=sum(float(r.get('hours') or 0) for r in hd['concepts'] if r['employee']==historical_id and r['group']=='hourly_compensations' and r.get('excluded') is False and r['concept'].strip().casefold() in hc.HOURS)
                if any(e['employee']==historical_id and e['excluded'] is False for e in hd['employees']):
                    st.caption(f'Evidencia adicional: el destino figura en el histórico con {fmt(hh)} h. Toast: {fmt(a["people"].get(g,0))} h. No prueba identidad por sí solo.')
                else: st.caption('El destino no figura en el detalle histórico recuperado; esto no descarta una identidad.')
        if not actor.strip(): st.caption('Escribe el nombre del operador arriba para habilitar Guardar.')
        if not targets: st.info('No hay empleados disponibles para vincular en esta empresa. Verifica el alta o los vínculos existentes.')
        if st.button('Guardar: es la misma persona',type='primary',disabled=not dest or not actor.strip() or not t or (linked is not None and dest==linked['uuid']),key=f'expert_save_emp_{c}_{g}'): save(l,d,store,'employee',g,dest,actor)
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
        if not linked or dest!=linked['uuid']:
            person_follow_up(c,g,found,actor)
            return
    else:
        flag('Identidad vinculada','good'); st.caption('Gusto: '+gm.name(linked))
        left,right=st.columns(2)
        with left:
            flag('TOAST'); st.write(gm.toast_name(t)); tr=guided.worked_roles(d,a,g)
            if tr: st.dataframe(tr,hide_index=True)
            else: st.caption('Sin turnos registrados en este periodo.')
        with right:
            flag('GUSTO'); st.write(gm.name(linked)); st.caption('Activo' if gm.active(linked) else 'Inactivo / alta incompleta')
            st.caption('Código: '+(gm.text(linked.get('employee_code')) or 'Sin código'))
            gr=guided.gusto_roles(linked)
            if gr: st.dataframe(gr,hide_index=True)
            else: st.warning('Sin puestos registrados en Gusto.')
    if not code:
        st.warning('Identidad vinculada. Falta habilitar el destino de nómina en Gusto (estado, código o puestos). No necesitas volver a vincular. Corrige el perfil laboral en Gusto cuando corresponda y vuelve a analizar. Hasta entonces las partidas se conservan en la vista previa, sin liberar un CSV incompleto.')
        causes=[r['Motivos'] for r in e['issues'] if r.get('Empleado')==gm.name(linked) and r.get('Código')==gm.text(linked.get('employee_code'))]
        if causes: st.caption('Motivos: '+'; '.join(causes))
        state_label=next((r['Estado'] for r in e['status'] if r['GUID Toast']==g),'')
        if state_label: st.caption(state_label)
        person_follow_up(c,g,found,actor)
        return
    # Keep each case in the same employee workspace, not a separate catalog screen.
    roles={gm.text(j.get('guid')):gm.text(j.get('title')) for j in d['jobs'] if not j.get('deleted')}
    job_cases={r['job'] for r in cases if r['category']=='jobs'}
    if allow_correction:
        for j in {r['toast_job_id'] for r in a['shifts'] if r['toast_id']==g} - job_cases:
            cases.append(dict(job=j,category='jobs',title=roles.get(j,'Sin puesto identificado'),hours=sum(r['hours'] for r in a['shifts'] if r['toast_id']==g and r['toast_job_id']==j)))
    for r in cases:
        j=r['job']; category=r['category']
        if category=='jobs':
            st.markdown('**Elegir puesto autorizado · '+r['title']+' · '+fmt(r['hours'])+' h**')
            st.caption('Toast registró estas horas en '+r['title']+'. Selecciona únicamente el puesto de Gusto que el responsable de nómina autorice para este trabajo y tarifa.')
            opts=guided.job_options(d,linked)
            current=av.resolve(e.get('individual_jobs',{}),e['jobs'],g,j,l['short'],roles.get(j,''))
            choices=[None]+list(opts)
            existing=next((i for i,x in opts.items() if gm.title(x['title'])==gm.title(current)),None)
            dest=st.selectbox('Puesto Gusto',choices,index=choices.index(existing),format_func=lambda i:'Seleccionar puesto' if i is None else opts[i]['title']+' · '+str(opts[i].get('rate') or 'Sin tarifa')+' / '+str(opts[i].get('payment_unit') or 'Sin unidad'),key=f'expert_job_{c}_{g}_{j}_{d["revision"]}')
            st.caption('Tarifas observadas en Toast para este puesto: '+', '.join(sorted({str(x.get('rate') if x.get('rate') is not None else 'Sin tarifa') for x in a['shifts'] if x['toast_id']==g and x['toast_job_id']==j})))
            if dest: st.caption('La selección determina el renglón del CSV y puede afectar la tarifa de pago. Verifica la autorización laboral.')
            if not opts or j not in roles: st.warning('No hay puesto utilizable. Corrige el catálogo o puesto de origen y pulsa Analizar periodo.')
            if st.button('Guardar puesto para este empleado',type='primary',disabled=not dest or j not in roles or not actor.strip(),key=f'expert_job_save_{c}_{g}_{j}'):
                b=av.binding(g,j,linked['uuid'],dest,'Equivalencia individual revisada')
                save(l,d,store,b['kind'],b['source'],b['target'],actor)
        elif category=='wages':
            st.markdown('**Tarifa por revisar · '+r['title']+' · '+fmt(r['hours'])+' h**')
            x,y,z=st.columns(3); x.metric('Toast / h',str(r['toast_rate'] or '—')); y.metric('Gusto / h',str(r['gusto_rate'] or '—')); z.metric('Impacto base',usd(r['impact']) if 'Diferencia salarial' in r['flags'] else 'No calculable')
            st.info('Acción fuera de la app: verifica la tarifa autorizada con nómina. Si Toast está desactualizado, corrige Toast; si Gusto está incorrecto, corrige Gusto. Después pulsa Analizar periodo. No se ajusta la tarifa automáticamente.')
        elif category in ('time','unchecked','salaried'):
            st.warning(guided.ACTIONS[category][0]+' · '+fmt(r['hours'])+' h. '+guided.ACTIONS[category][1])
    if not cases: st.success('Sin incidencias previas para este registro.')
    if cases or ex.case_key(S['expert_selected_period'],'employee',g) in d['state'].get('period_exceptions',{}):
        person_follow_up(c,g,found,actor)

def toast_locations(t):
    try:
        locations=tp.resolve_locations(t)
        configured=[l for l in locations if l['configured']]
        if sorted(l['company'] for l in configured)!=sorted(C):
            raise RuntimeError('La configuración de empresas no coincide.')
        # Una sucursal de Toast sin empresa de Gusto no detiene la consulta de las dos
        # configuradas: el motor mide sus turnos del periodo y, si tuvo horas (o no se
        # pudieron leer), payroll_delivery.policy_reasons bloquea la descarga.
        S['toast_unconfigured_locations']=[l.get('toast_name') or l['guid'] for l in locations if not l['configured']]
        for c in C: ux.record(S,'Toast',c,True,now(),'Sucursales')
        return locations
    except Exception:
        for c in C: ux.record(S,'Toast',c,False,now(),'Sucursales')
        raise

def check_connections():
    for k in ('expert_approval','expert_approval_at','expert_release_states'): S.pop(k,None)
    # Independent live reads: neither presence of secrets nor a cached catalog is a health check.
    try: toast_locations(toast())
    except Exception as e: ui.record_error('toast_connection',e)
    refresh_calendar()

def record_run_connections(result,period):
    stamp=now()
    for c in C:
        toast_ok=c in result.get('by_company',{}) and c not in result.get('companias_sin_procesar',[])
        ux.record(S,'Toast',c,toast_ok,stamp,'Turnos usados en la corrida',period if toast_ok else None)
        audit=result.get('gusto_run_audit',{}).get(c,{})
        gusto_ok=bool(audit and not audit.get('error') and isinstance(audit.get('reports'),list))
        ux.record(S,'Gusto',c,gusto_ok,stamp,'Catálogo comprobado para la corrida',period if gusto_ok else None)
    render_connection_status()

def render_connection_status():
    slot=globals().get('connection_slot')
    if slot is None: return
    with slot.container():
        _connection_status_contents()

def _connection_status_contents():
    for system in ('Toast','Gusto'):
        status,last=ux.connection_status(S,system,C,now())
        flag(system+' · '+status,{'Conectado':'good','Sin verificar':'neutral','Consulta pendiente':'warn','No actualizado':'warn'}.get(status,'warn'))
        if last: st.caption('Ambas sucursales · última comprobación: '+last.astimezone(ZoneInfo('America/Los_Angeles')).strftime('%d/%m %H:%M:%S')+' PT')
        entries=S.get('connection_checks',{}).get(system,{})
        for c in C:
            e=entries.get(c,{})
            if e.get('attempt') and not e.get('ok'): st.caption(LABEL[c]+': consulta no verificada')
    others=S.get('toast_unconfigured_locations')
    if others:
        st.caption('Toast también reporta '+', '.join(others)+' sin empresa de Gusto. No entra a estos CSV; si tiene turnos en el periodo, la descarga se bloquea hasta configurarla.')
def connection_panel():
    global connection_slot
    connection_slot=st.empty()
    render_connection_status()
    st.caption('Comprobar conexiones consulta sucursales de Toast y calendario de Gusto. Actualizar datos lee los turnos y empleados del periodo. No es monitoreo continuo.')
    if st.button('Comprobar conexiones',key='live_connections',width='stretch'):
        with st.spinner('Consultando Toast y Gusto…'): check_connections()
        st.rerun()

def require_development():
    password=secret('DEVELOPMENT_PASSWORD')
    if not ux.valid_password(password,secret('APP_PASSWORD')):
        ux.lock(S); st.info('Desarrollo no está habilitado. Configura una contraseña independiente en los Secrets.'); st.stop()
    if ux.unlocked(S,password,now()):
        if st.button('Bloquear Desarrollo',key='lock_dev'):
            ux.lock(S); st.rerun()
        return
    ux.lock(S)
    st.title('Desarrollo')
    st.caption('Acceso reservado al equipo técnico.')
    with st.form('dev_login',clear_on_submit=True):
        value=st.text_input('Contraseña de Desarrollo',type='password')
        if st.form_submit_button('Entrar a Desarrollo',type='primary'):
            if ux.authenticate(S,value,password,secret('APP_PASSWORD'),now()): st.rerun()
            elif ux.lockout_scope(S,now())=='app': st.error(f'Desarrollo quedó cerrado {ux.APP_LOCKOUT.seconds//60} minutos para toda la app por demasiados intentos fallidos. Si no fuiste tú, reinicia la app en Streamlit y cambia DEVELOPMENT_PASSWORD en los Secrets.')
            elif ux.locked_out(S,now()): st.error(f'Demasiados intentos en esta sesión. Espera {ux.LOCKOUT.seconds//60} minutos antes de volver a intentar.')
            else: st.error('Contraseña incorrecta.')
    st.stop()

def operator_input():
    # One operator field across the operational flow; not an individual authentication claim.
    actor=st.text_input('Tu nombre (una vez por sesión)',value=S.get('expert_operator_saved',''),key='payroll_operator')
    S['expert_operator_saved']=actor
    if not actor.strip(): st.caption('Necesario solo para guardar vínculos y confirmar la nómina.')
    return actor

def compact_person(c,g,found,actor,*,correction=False,job_filter=None,advice=True):
    # advice=False cuando la tarjeta del pendiente ya enseña qué hacer (payroll_casos).
    l,d,a,store,_=found[c]; e=d['effective']; people={gm.text(t.get('guid')):t for t in d['people']}; t=people.get(g,{})
    idx={x['uuid']:x for x in d['roster']+d.get('historical',[])}; linked=idx.get(e.get('identity_links',{}).get(g)); code=e['employees'].get(g,{}).get('gusto_employee_id')
    st.markdown('**'+(gm.toast_name(t) or 'Empleado sin registro en Toast')+'**')
    st.caption(LABEL[c]+' · '+fmt(a['people'].get(g,0))+' h en Toast')
    if not linked or correction:
        targets,ranks,options,suggested,_=guided.identity_options(d,g,tp.load_employee_map(),a)
        default=linked['uuid'] if linked and linked['uuid'] in options else suggested
        dest=st.selectbox('Misma persona en Gusto',options,index=options.index(default) if default in options else 0,format_func=lambda i:'Seleccionar empleado' if i is None else gm.name(targets[i])+(' · inactivo' if not gm.active(targets[i]) else '')+(' · recomendado' if i==suggested else ''),key=f'compact_emp_{c}_{g}_{d["revision"]}')
        if dest: st.caption('Código Gusto: '+(gm.text(targets[dest].get('employee_code')) or 'sin código'))
        if st.button('Vincular empleado',disabled=not dest or not actor.strip() or not t or bool(linked and dest==linked['uuid']),key=f'compact_save_{c}_{g}',type='primary'):
            save(l,d,store,'employee',g,dest,actor)
        if not linked: return
    st.caption('Gusto: '+gm.name(linked))
    if not code:
        if advice:
            try: texto=casos.accion_persona(c,g,found,legacy=tp.load_employee_map(),sucursal=LABEL[c])
            except Exception: texto='Falta un perfil o puesto válido en Gusto. '+casos.DESARROLLO
            st.warning(casos.md(texto))
        return
    opts=guided.job_options(d,linked)
    roles={gm.text(j.get('guid')):gm.text(j.get('title')) for j in d['jobs'] if not j.get('deleted')}
    worked={r['toast_job_id'] for r in a['shifts'] if r['toast_id']==g}
    requested=worked if correction else set(job_filter or ())
    # Con advice=False el qué hacer exacto ya está arriba (payroll_casos): estos avisos
    # generales lo contradecían (p. ej. "solicita apoyo a Desarrollo" para un turno sin
    # puesto, que se corrige en Toast).
    if not correction and not requested and advice:
        st.info('El vínculo existe. El destino no se puede resolver con el catálogo actual; solicita apoyo a Desarrollo.')
    for j in sorted(requested):
        if j not in roles or not opts:
            if advice: st.warning('Corrige el puesto de origen o el perfil de Gusto y actualiza los datos.')
            continue
        current=av.resolve(e.get('individual_jobs',{}),e['jobs'],g,j,l['short'],roles[j])
        choices=[None,*opts]; existing=next((i for i,x in opts.items() if gm.title(x['title'])==gm.title(current)),None)
        st.caption('Toast: '+roles[j]+' · '+fmt(sum(x['hours'] for x in a['shifts'] if x['toast_id']==g and x['toast_job_id']==j))+' h · '+', '.join(sorted({str(x.get('rate') or 'sin tarifa') for x in a['shifts'] if x['toast_id']==g and x['toast_job_id']==j})))
        dest=st.selectbox('Puesto de Gusto',[None,*opts],index=choices.index(existing),format_func=lambda i:'Seleccionar puesto' if i is None else opts[i]['title']+' · '+str(opts[i].get('rate') or 'sin tarifa'),key=f'compact_job_{c}_{g}_{j}_{d["revision"]}')
        if st.button('Guardar puesto',disabled=not dest or not actor.strip(),key=f'compact_job_save_{c}_{g}_{j}'):
            b=av.binding(g,j,linked['uuid'],dest,'Puesto confirmado por nómina'); save(l,d,store,b['kind'],b['source'],b['target'],actor)

TIP_COLUMNS=('paycheck_tips','cash_tips','custom_earning_distributed_service_charges')

def tips_confirmation(result,signature):
    """paycheck_tips se paga en el cheque. Si esas propinas ya se entregaron en efectivo,
    importar el CSV las pagaría dos veces. Quien confirma ve los totales y lo declara."""
    totals={c:{k:sum((delivery.number(r.get(k)) for r in result.get('by_company',{}).get(c,[])),delivery.ZERO) for k in TIP_COLUMNS} for c in C}
    if not any(t['paycheck_tips'] for t in totals.values()): return True
    st.markdown('**Propinas en estos archivos**')
    for c in C:
        t=totals[c]
        st.caption(f"{LABEL[c]}: {usd(t['paycheck_tips'])} en el cheque (paycheck_tips) · {usd(t['cash_tips'])} como efectivo ya entregado (cash_tips) · {usd(t['custom_earning_distributed_service_charges'])} en cargos de servicio")
    st.warning('Las propinas en cheque se pagan con esta nómina. En Plaza Bonita se capturaban como Cash Tips, es decir, ya entregadas en efectivo: si alguna de estas ya se entregó en efectivo, no importes, porque se pagaría dos veces, y avisa a Desarrollo.')
    return st.checkbox('Confirmo que las propinas en cheque no se entregaron ya en efectivo.',key='expert_tips_check_'+signature)

def save_tip_decision(found):
    return lambda c,k,src,tgt,reason,op:save_resolution(c,found,k,src,tgt,reason,op)

def compact_tip(r,found,reports,period,actor,advice=True):
    if r['reason'] in ('nombre_ambiguo','confirmacion_propina_no_vigente'):
        # La misma tarjeta que en Desarrollo: evidencia de TODOS los candidatos (horas y
        # puestos en Toast, destino en Gusto), motivo obligatorio y la opción de retirar
        # una confirmación anterior. Antes el operador veía solo a los elegibles, sin horas.
        exui.tip_panel(r,found,reports,period,actor,save_tip_decision(found))
        return
    st.write(casos.md(r['employee']+' · '+r['job']+' · '+usd(r['total'])))
    if advice: st.info(casos.md(casos.accion_propina(r)))

def confirmed_tip_rows(found,result,reports,period,actor):
    """Filas de propinas que ya entraron al CSV por una confirmación del operador: verlas y retirarlas."""
    rows=[]
    for r in result.get('tip_trace',[]):
        c=r.get('company')
        if r.get('status')!='csv' or c not in found or c not in reports: continue
        key=ex.row_key(period,reports[c]['digest'],r['row'],reports[c]['rows'][r['row']-2])
        if key in found[c][1]['state'].get('tip_rows',{}): rows.append(r)
    if not rows: return
    with st.expander(f'Propinas confirmadas a mano en este periodo ({len(rows)})'):
        st.caption('Cada fila entró al CSV por una confirmación guardada. Si alguna persona está mal, retírala y vuelve a confirmar con la evidencia.')
        for r in rows: exui.tip_panel(r,found,reports,period,actor,save_tip_decision(found))

def pending_table(found,result,blockers):
    """Pendientes de action_cases y la tabla de payroll_casos: qué falta y qué hacer."""
    cases=ux.action_cases(found,result,gm,delivery)
    rows,by_case,explained=casos.tabla(found,result,cases,blockers,LABEL,legacy=tp.load_employee_map())
    return cases,rows,by_case,explained

def show_case_table(rows):
    st.table(pd.DataFrame([{k:casos.md(r[k]) for k in casos.COLUMNAS} for r in rows],columns=casos.COLUMNAS),hide_index=True)

def compact_pending(found,result,reports,period,actor,blockers,processed=False):
    cases,rows,by_case,explained=pending_table(found,result,blockers)
    if not cases and not blockers: return
    # Una fila por caso con lo que hay que hacer y dónde. Antes se veía un pendiente a la
    # vez, con el motivo del motor ("pagarle a mano"), y una lista de mensajes técnicos
    # que repetían los mismos casos como si fueran problemas distintos.
    st.subheader('Qué falta para poder descargar')
    st.caption('Una fila por caso. Si lo corriges en Gusto o en los turnos de Toast, pulsa Actualizar datos. Si cambias el reparto de propinas, vuelve a bajar el reporte y, aquí, pulsa Quitar reporte guardado y sube el nuevo. Si lo resuelves aquí, la vista previa se recalcula sola. Las diferencias de tarifa son solo avisos y no están en esta tabla.')
    if processed:
        # Un periodo ya procesado pudo dejar a alguien sin pagar (sus horas no estaban en el CSV). Pero
        # la tabla usa los datos de hoy (alguien dado de baja después sale aquí aunque sí se le
        # pagó): se dice como algo que hay que revisar, no como hecho.
        st.warning('Este periodo ya se procesó en Gusto, y esta tabla usa los datos de hoy de Toast y Gusto, no los de cuando se procesó. Antes de pagar algo aparte, revisa en Gusto la nómina de ese periodo: si a una persona de la tabla de verdad no se le pagaron esas horas o propinas (ni en el CSV ni a mano), págaselas en Gusto con una nómina off-cycle y corrige la causa para que no se repita.')
    show_case_table(rows)
    if cases:
        ids=list(cases)
        if S.get('compact_case') not in ids: S['compact_case']=ids[0]
        k=st.selectbox('Ver o resolver un caso',ids,format_func=lambda k:cases[k]['label'],key='compact_case')
        case=cases[k]; c=case['company']
        with st.container(border=True):
            st.info(casos.md(by_case[k]['Qué hacer']))
            if case['kind']=='person':
                st.caption(casos.md('Sin incluir: '+by_case[k]['Qué está pendiente']))
                compact_person(c,case['person'],found,actor,job_filter=case['jobs'],advice=False)
            elif case['kind']=='tip': compact_tip(case['row'],found,reports,period,actor,advice=False)
    if blockers:
        with st.expander('Mensajes técnicos del control de descarga',expanded=False):
            for b in blockers:
                for cc in C: b=b.replace(cc,LABEL[cc])
                st.write('• '+casos.md(b))
            if set(blockers)<=explained: st.caption('Todos salen de los casos de la tabla: desaparecen al resolverlos.')
            else: st.caption('Los que no salen de un caso de la tabla tienen ahí su propia fila. Si después de resolver todo la descarga sigue bloqueada, pide apoyo a Desarrollo con el diagnóstico.')

missing_secrets=[name for name,ok in (('Gusto',gs.configured()),('Toast',bool(secret('TOAST_CLIENT_ID').strip() and secret('TOAST_CLIENT_SECRET').strip()))) if not ok]
if missing_secrets:
    st.error('La conexión de '+' y '.join(missing_secrets)+' no está configurada en los Secrets. Contacta al administrador.'); st.stop()
if S.get('expert_identity')!=gs.connection_identity():
    invalidate(); S.pop('expert_calendars',None); S.pop('expert_locations',None); S['mapping_analysis_v6']={}; S['expert_identity']=gs.connection_identity(); S.pop('expert_tip_inputs',None); S.pop('expert_historical_detail',None); S.pop('connection_checks',None); S.pop('auto_analysis_period',None)
notice=S.pop('mapping_notice_v5',None)
if notice: st.success('Correspondencia guardada y verificada. Los pendientes se actualizaron.')
# Navigation is server-side. Technical routes are not evaluated until the second password is verified.
NAV=('Preparar nómina','Empleados','Historial','Desarrollo')
if S.get('main_nav') not in NAV: S['main_nav']='Preparar nómina'
def go(page):
    # Internal navigation only; no route can bypass require_development.
    if S.get('main_nav')=='Desarrollo' and page in ('Configuración','Incidencias','Directorio','Revisar y exportar','Historial'):
        S['dev_tool']=page
    else:
        S['main_nav']='Empleados' if page=='Directorio' else 'Preparar nómina'
with st.sidebar:
    st.markdown('<div class="navbrand"><small>TACOS EL FRANC</small><strong>Payroll</strong><small>Toast ↔ Gusto</small></div>',unsafe_allow_html=True)
    route=st.radio('Navegación',NAV,key='main_nav',label_visibility='collapsed')
    st.divider(); connection_panel(); st.divider()
    side_status=st.empty()
    st.caption('Gusto: solo lectura · Sin ejecución de pagos')
    if st.button('Cerrar sesión',key='expert_logout'):
        S.clear(); st.rerun()
technical=route=='Desarrollo'
if technical:
    require_development()
    page=st.selectbox('Herramienta técnica',['Configuración','Incidencias','Directorio','Revisar y exportar','Historial'],key='dev_tool')
else:
    ux.lock(S)
    page={'Preparar nómina':'Preparar nómina','Empleados':'Directorio','Historial':'Historial'}[route]
st.title('Desarrollo · '+page if technical else route)
if page=='Configuración':
    side_status.caption('Administración y soporte')
    st.subheader('Preferencias y soporte'); st.caption('Las conexiones se administran mediante los Secrets existentes.')
    S['expert_operator_saved']=st.text_input('Nombre del operador',value=S.get('expert_operator_saved',''),key='expert_config_operator')
    st.caption('El nombre es declarado, no sustituye autenticación individual. Las conexiones utilizan los Secrets existentes.')
    if st.button('Actualizar calendario Gusto'):
        failures=refresh_calendar()
        if failures: st.warning('Consulta parcial: '+', '.join(failures))
        else: st.success('Calendario consultado.')
    run=S.get('expert_run',{}); period=run.get('period') or S.get('expert_selected_period') or tp.previous_closed_pay_period()[:2]
    analysis={}; found_debug=verified(period)
    for c,(_,d,a,_,summary) in found_debug.items():
        analysis[c]={**a,'fresh':True,'tips_manager_loaded':c in run.get('reports',{}),'dashboard':summary,'historical_count':len(d.get('historical',[])),'catalog_changes':d.get('catalog_changes'),'issues':pf.period_issues(d,a),'salary':av.salary_audit(d,a),'individual_jobs':d['effective'].get('individual_jobs',{}),'review':pf.reverse_queue(d,tp.load_employee_map(),a)}
    try:
        debug_reports,debug_errors=w.validate_saved_reports(S.get('expert_tip_inputs',{}),period,roster_names(found_debug))
        valid_debug=bool(run and len(found_debug)==len(C) and len(debug_reports)==len(C) and not debug_errors and run.get('period')==period and run.get('revisions')=={c:v[1]['revision'] for c,v in found_debug.items()} and run.get('identity')==gs.connection_identity() and run.get('reports')=={c:r['digest'] for c,r in debug_reports.items()} and now()-run['created']<timedelta(minutes=15))
        payload=debug_report(S.get('debug_catalogs_v5',{}),run.get('result'),period,S.get('debug_errors_v5',{}),'managed',stale=not valid_debug,alias_key=ui.alias_key(),run_period=S.get('debug_run_period_v5'),analysis=analysis)
        payload['app_version']='Payroll Workspace RC3 revisión 15 dic'; payload['workspace']={'companies_verified':list(analysis),'calendar_states':{c:v['state'] for c,v in w.period_state(S.get('expert_calendars',{}),period).items()},'approval_in_session':bool(S.get('expert_approval')),'result_in_session':bool(run)}
        payload['workspace']['connections']=ux.public_checks(S)
        fb=S.get('expert_refresh_feedback',{}); payload['workspace']['last_refresh']={k:(list(map(str,v)) if k=='period' else v.isoformat() if hasattr(v,'isoformat') else v) for k,v in fb.items()}
        payload['workspace']['verification_reasons']=S.get('expert_verification_reasons',{})
        payload['workspace']['analysis_stages']=S.get('expert_analysis_stages',{})
        # Nombres de sucursal (no de personas): sin ellos, la caída del 15 dic no se podía diagnosticar.
        payload['workspace']['toast_unconfigured_locations']=S.get('toast_unconfigured_locations',[])
        payload['workspace']['period_exceptions']={c:{'follow_up_count':len(ex.period_records(d['state'],'period_exceptions',period)),'tip_confirmations_count':len(ex.period_records(d['state'],'tip_rows',period))} for c,(_,d,_,_,_) in found_debug.items()}
        st.download_button('Descargar diagnóstico técnico',json.dumps(payload,ensure_ascii=False,indent=2,allow_nan=False),f'diagnostico_workspace_{period[0]}_{period[1]}.json',mime='application/json')
    except Exception as e: error('debug_export',e)
    st.subheader('Estado técnico de las conexiones')
    st.dataframe([{'Sistema':system,'Sucursal':LABEL.get(c,c),'Resultado':'OK' if e['ok'] else 'No verificado','Consulta':e['scope'],'Última consulta':e.get('attempt'),'Última lectura válida':e.get('success'),'Datos del periodo':e.get('data_at'),'Periodo':e.get('period')} for system,entries in S.get('connection_checks',{}).items() for c,e in entries.items()],hide_index=True)
    st.caption('Gusto permanece en solo lectura. Las contraseñas se administran en Secrets.')
    st.stop()
if not S.get('expert_calendars'):
    side_status.info('Calendario pendiente de consultar')
    if S.get('expert_calendar_errors'): st.warning('No se pudo consultar: '+', '.join(S['expert_calendar_errors']))
    st.write('Consulta el calendario para identificar el periodo pendiente de pago.')
    if S.get('expert_calendar_feedback'): st.warning(S['expert_calendar_feedback'])
    if st.button('Consultar periodos',type='primary'):
        S.pop('expert_calendar_feedback',None)
        try:
            with st.spinner('Consultando Toast y Gusto…'): check_connections()
            if not S.get('expert_calendars'): S['expert_calendar_feedback']='Gusto no devolvió un calendario utilizable. Comprueba las conexiones.'
        except Exception as exc:
            ui.record_error('calendar_start',exc); S['expert_calendar_feedback']='La consulta del calendario se interrumpió. Comprueba las conexiones.'
        st.rerun()
    st.stop()
cal=S['expert_calendars']; options=w.period_options(cal,closed)
if S.get('expert_calendar_errors'): st.warning('Consulta parcial: '+', '.join(S['expert_calendar_errors']))
if page=='Historial':
    side_status.caption('Consulta de periodos anteriores')
    st.subheader('Periodos en Gusto'); st.caption('Estado consultado en Gusto. No es un registro de aprobaciones locales.')
    if st.button('Actualizar historial'): refresh_calendar(); st.rerun()
    st.dataframe([{'Periodo':f'{a:%d/%m/%Y} – {b:%d/%m/%Y}','Empresa':LABEL[c],'Estado':{'pending':'Pendiente','processed':'Procesada','unknown':'No identificado'}[v['state']],'Cheque':v['check']} for (a,b) in options for c,v in w.period_state(cal,(a,b)).items()],hide_index=True)
    processed=[p for p in options if all(v['state']=='processed' for v in w.period_state(cal,p).values())]
    if processed and technical:
        st.divider(); st.subheader('Detalle de una nómina procesada')
        st.caption('Consulta de solo lectura. No prepara, modifica ni vuelve a pagar una nómina.')
        historical=st.selectbox('Periodo histórico',processed,format_func=lambda p:f'{p[0]:%d/%m/%Y} – {p[1]:%d/%m/%Y}',key='expert_history_period')
        if st.button('Consultar detalle en Gusto',type='primary'):
            S.pop('expert_historical_detail',None)
            try:
                with st.spinner('Verificando y consultando ambas empresas…'):
                    fetch_history(historical)
            except Exception as e:
                error('historical_payroll',e)
                if isinstance(e,gs.GustoError): st.warning(str(e))
        cached=S.get('expert_historical_detail',{})
        if cached.get('period')==historical and cached.get('identity')==gs.connection_identity():
            result=cached['data']
            for c in C:
                st.write(f"**{LABEL[c]}** · {result[c]['employee_count']} registros de compensación")
                ev=hc.evidence(result[c]); st.write({'Páginas':ev['pages'],'Gross pay':ev['gross'],'Detalle monetario':ev['detail_amount'],'Diferencia':ev['gross_minus_detail']})
                with st.expander('Detalle '+LABEL[c]): st.dataframe(pd.DataFrame(result[c]['concepts']),hide_index=True)
            st.warning('Consulta paginada de solo lectura. El recorrido de páginas no certifica por sí solo la integridad financiera.')
            st.download_button('Descargar detalle histórico (JSON)',json.dumps({'schema':'toast-gusto-history/1','period':list(map(str,historical)), 'companies':result},ensure_ascii=False,indent=2),f'historico_gusto_{historical[0]}_{historical[1]}.json',mime='application/json')
            st.caption('Descarga también el diagnóstico del mismo periodo sin cerrar sesión para conservar los mismos identificadores anonimizados. No contiene nombres, datos bancarios ni credenciales.')
    st.stop()
if not options: st.warning('No hay periodos cerrados identificados. Pulsa Comprobar conexiones.'); st.stop()
pending=[p for p in options if w.pending_period(w.period_state(cal,p))]
preferred=(pending or options)[0]
if S.get('expert_period') not in options: S['expert_period']=S.get('expert_selected_period') if S.get('expert_selected_period') in options else preferred
pcol,acol=st.columns([3,1],vertical_alignment='bottom')
with pcol: period=st.selectbox('Periodo de pago',options,format_func=lambda p:f'{p[0]:%d/%m/%Y} – {p[1]:%d/%m/%Y}'+(' · pendiente' if p in pending else ' · histórico / verificar'),key='expert_period')
if S.get('expert_selected_period')!=period:
    invalidate(); S.pop('expert_tip_inputs',None)
    for k in list(S):
        if k.startswith('workspace_upload_') or k.startswith('workspace_verify_'): S.pop(k,None)
S['expert_selected_period']=period; states=w.period_state(cal,period)
with side_status.container():
    st.caption('PERIODO SELECCIONADO')
    st.write(f'{period[0]:%d/%m} – {period[1]:%d/%m/%Y}')
    if w.pending_period(states): flag('Pendiente de preparación','warn')
    else: flag('Histórico / verificar','neutral')
with acol:
    if st.button('Actualizar datos',type='primary',width='stretch'):
        with st.spinner('Consultando calendario, empleados y turnos de ambas sucursales…'):
            refresh_period_once(period,calendar=True)
        st.rerun()
for col,c in zip(st.columns(2),C):
    with col:
        v=states[c]; flag(LABEL[c]+' · '+{'pending':'Pendiente','processed':'Procesada','unknown':'No identificado'}[v['state']],{'pending':'good','processed':'neutral','unknown':'warn'}[v['state']]); st.caption('Cheque: '+(v['check'].strftime('%d/%m/%Y') if v['check'] else 'Sin verificar'))
if not w.pending_period(states) and page not in ('Revisar y exportar','Preparar nómina'): st.info('Modo revisión histórica o calendario no confirmado. Puedes analizar y calcular una vista previa, pero no exportar para pago.')
found=verified(period)
# Initial period load once; explicit refresh after errors or expiration.
if not technical and len(found)!=len(C) and S.get('auto_analysis_period')!=period:
    with st.spinner('Consultando empleados y turnos del periodo…'):
        refresh_period_once(period)
    st.rerun()
show_refresh_feedback(period,found)
if len(found)!=len(C):
    st.info('Pulsa Actualizar datos para consultar ambas empresas y habilitar esta sección. Los reportes guardados en esta sesión se conservan si no cambias el periodo.')
    st.stop()
if page=='Directorio':
    st.subheader('Directorio y correspondencias'); c=st.selectbox('Empresa',C,format_func=LABEL.get,key='expert_directory_company'); l,d,a,store,_=found[c]
    rows=gm.employee_queue(d,a['people'],False,include_archived=True)
    q=st.text_input('Buscar empleado por nombre').casefold().strip(); show_archived=st.checkbox('Incluir registros archivados',value=False); rows=[r for r in rows if q in r['Toast'].casefold() and (show_archived or not r['archived'] or r['GUID Toast'] in a['people'])]
    if not rows: st.info('Sin resultados.'); st.stop()
    by={r['GUID Toast']:r for r in rows}; g=st.selectbox('Empleado',list(by),format_func=lambda g:by[g]['Toast']+' · '+by[g]['Estado'])
    actor=st.text_input('Operador',value=S.get('expert_operator_saved',''),key='expert_directory_actor'); S['expert_operator_saved']=actor
    if not technical:
        compact_person(c,g,found,actor,correction=True); st.stop()
    person_panel(c,g,found,actor,True)
    with st.expander('Historial de decisiones'):
        if st.button('Consultar cambios guardados'):
            try: st.dataframe(store.history(),hide_index=True)
            except Exception as e: error('history:'+c,e)
    st.stop()

summ=dash.combine([v[4] for v in found.values()]); queue=[(c,g,rs) for c in C for g,rs in w.case_people(found[c][4])]
identity_count=sum(any(r['category']=='identity' for r in rs) and g not in found[c][1]['effective'].get('identity_links',{}) for c,g,rs in queue)
names=roster_names(found)
inputs=S.setdefault('expert_tip_inputs',{})
reports,report_errors=w.validate_saved_reports(inputs,period,names)
issues=list(report_errors)
revisions={c:v[1]['revision'] for c,v in found.items()}
identity=gs.connection_identity()
report_hash={c:r['digest'] for c,r in reports.items()}
ready=len(reports)==len(C) and not issues and closed(period[1])
run=S.get('expert_run'); current=bool(run and ready and run['period']==period and run['revisions']==revisions and run['identity']==identity and run['reports']==report_hash and run['result'].get('delivery_policy')==delivery.POLICY and now()-run['created']<timedelta(minutes=15))
if run and not current: invalidate(retry=False); run=None
if page=='Preparar nómina':
    actor=operator_input()
    stamps=ux.period_read_times(S,C,period)
    st.caption('Lectura del periodo: '+ ' · '.join(system+' '+(stamp.astimezone(ZoneInfo('America/Los_Angeles')).strftime('%d/%m %H:%M:%S')+' PT' if stamp else 'sin verificar') for system,stamp in stamps.items()))
    st.subheader('Reportes de propinas')
    st.caption('Carga un CSV EmployeeTipTotals por sucursal. Se guardan durante esta sesión.')
    for c,upload_col in zip(C,st.columns(2)):
        with upload_col:
            st.markdown('**'+LABEL[c]+'**')
            stored=inputs.get(c)
            if c in reports: flag('Guardado · '+usd(reports[c]['total']),'good')
            elif c in report_errors: st.error(report_errors[c])
            else: flag('Pendiente de guardar','warn')
            if stored:
                st.caption(stored['name'])
                if st.button('Quitar reporte guardado',key='remove_'+c):
                    inputs.pop(c,None); invalidate(); S['workspace_upload_generation_'+c]=S.get('workspace_upload_generation_'+c,0)+1; st.rerun()
            f=st.file_uploader('Seleccionar CSV · '+LABEL[c],type=['csv'],key=f'workspace_upload_{c}_{period[0]}_{S.get("workspace_upload_generation_"+c,0)}')
            if f:
                raw=f.getvalue(); digest=w.sha256(raw).hexdigest()
                # A new or invalid selection must never leave an older report eligible for release.
                if stored and (stored['digest']!=digest or stored['name']!=f.name):
                    inputs.pop(c,None); invalidate(); stored=None
                manual=False; candidate=None
                try: candidate=w.report(f.name,raw,period,c,names)
                except ValueError as e:
                    if 'No se pudo reconocer' in str(e):
                        manual=st.checkbox('Verifiqué la sucursal en Toast',key=f'workspace_verify_{c}_{digest}')
                        try: candidate=w.report(f.name,raw,period,c,names,manual)
                        except ValueError as e: st.warning(str(e))
                    else: st.error(str(e))
                except Exception: st.error('Reporte inválido. Descárgalo nuevamente.')
                if candidate and (not stored or c in report_errors):
                    inputs[c]=w.saved_report(f.name,raw,period,c,manual); invalidate(); st.rerun()
    if issues and 'duplicate' in issues: st.error(report_errors['duplicate'])
    with st.expander('Dónde descargar el archivo'):
        st.write('Toast → Reports → Labor → Tip management → By Day. Selecciona las fechas del periodo y exporta EmployeeTipTotals por sucursal.')
    reports,report_errors=w.validate_saved_reports(inputs,period,names); issues=list(report_errors)
    if len(reports)!=len(C) or issues:
        st.info('Carga ambos reportes correctos para calcular la vista previa.')
        if identity_count:
            st.subheader('Empleados por vincular')
            missing=[(c,g) for c,g,rs in queue if g not in found[c][1]['effective'].get('identity_links',{}) and any(r['category']=='identity' for r in rs)]
            if missing:
                c,g=st.selectbox('Empleado pendiente',missing,format_func=lambda k:LABEL[k[0]]+' · '+next(rs[0]['name'] for cc,gg,rs in queue if (cc,gg)==k),key='before_preview_employee')
                compact_person(c,g,found,actor)
        st.stop()
    st.divider()
if technical and page=='Incidencias':
    st.caption('Vincula los empleados nuevos. Los vínculos y puestos guardados se reutilizan. Si hay un único puesto horario válido se asigna automáticamente. Solo resuelve puestos cuando falte un destino; las diferencias salariales son advertencias.')
    if not queue:
        st.success('Sin incidencias previas. Todavía falta comprobar el cuadre final y las propinas.')
        st.button('Continuar a propinas',on_click=go,args=('Propinas',),type='primary'); st.stop()
    legacy=tp.load_employee_map()
    suggested_keys={(c,g) for c,(_,d,a,_,_) in found.items() for g in guided.recommendations(d,legacy,a)}
    queue=guided.ordered(queue,suggested_keys)
    counts={k:sum(guided.primary(rs)==k for _,_,rs in queue) for k in guided.PRIORITY}
    cols=st.columns(3)
    cols[0].metric('Vincular personas',identity_count)
    cols[0].caption(f'{sum((c,g) in suggested_keys and guided.primary(rs)=="identity" for c,g,rs in queue)} disponibles para confirmar en lote')
    cols[1].metric('Puestos / catálogo',counts['jobs'])
    cols[2].metric('Otros controles',len(queue)-counts['identity']-counts['jobs'])
    st.caption(f'{identity_count} identidades pendientes. Calcula la vista previa para ver únicamente las partidas que aún necesitan destino; no es obligatorio resolver cada aviso.')
    actor=st.text_input('Tu nombre (para guardar las decisiones)',value=S.get('expert_operator_saved',''),key='expert_operator'); S['expert_operator_saved']=actor
    if not actor.strip(): st.info('Escribe tu nombre una vez. Luego podrás guardar los vínculos y puestos que verifiques.')
    branch='all'; query=''; category='identity' if identity_count else 'all'
    with st.expander('Buscar o filtrar (opcional)'):
        filtercol,searchcol=st.columns(2)
        with filtercol: branch=st.selectbox('Sucursal',['all',*C],format_func=lambda x:'Ambas sucursales' if x=='all' else LABEL[x],key='guided_branch')
        with searchcol: query=st.text_input('Buscar empleado',key='guided_search').strip().casefold()
        category=st.selectbox('Tipo de acción',['identity','all','jobs','time','wages','unchecked','salaried'],index=0 if identity_count else 1,format_func=lambda x:'Todas' if x=='all' else guided.ACTIONS[x][0],key='guided_category')
    filtered=[(c,g,rs) for c,g,rs in queue if (branch=='all' or branch==c) and query in rs[0]['name'].casefold() and (category=='all' or guided.primary(rs)==category)]
    if not filtered:
        st.info('No hay casos de este tipo. Puedes continuar a propinas o ampliar el filtro para revisar otras advertencias.')
    else:
        choices=[(c,g) for c,g,rs in filtered]; by={(c,g):rs for c,g,rs in filtered}
        if S.pop('expert_case_reset',False) or S.get('expert_case') not in choices: S['expert_case']=choices[0]
        c,g=st.selectbox('Persona por revisar',choices,format_func=lambda k:LABEL[k[0]]+' · '+by[k][0]['name']+' · '+guided.action_for(found[k[0]][1],k[1],by[k])[0],key='expert_case')
        pos=choices.index((c,g)); action,detail=guided.action_for(found[c][1],g,by[c,g])
        st.caption(f'Persona {pos+1} de {len(choices)} · {len(queue)} registros con avisos')
        with st.container(border=True):
            st.markdown('### '+action)
            st.write(detail)
            person_panel(c,g,found,actor)
        def choose_case(value): S['expert_case']=value
        prev,nxt=st.columns(2)
        prev.button('Anterior',disabled=pos==0,on_click=choose_case,args=(choices[max(0,pos-1)],),key='guided_prev',width='stretch')
        nxt.button('Revisar siguiente (sin resolver esta)',disabled=pos==len(choices)-1,on_click=choose_case,args=(choices[min(len(choices)-1,pos+1)],),key='guided_next',width='stretch')
        st.caption('Las identidades con actividad deben vincularse. Resuelve solamente los puestos o perfiles que impidan completar la nómina; las tarifas son informativas.')
    with st.expander('Confirmar varias coincidencias a la vez (opcional)'):
        b=st.selectbox('Empresa',C,format_func=LABEL.get,key='expert_batch_company'); l,d,a,store,_=found[b]; ui.reverse_panel(store,d,l,a,actor,'mapping_snapshot_'+b)
    st.divider()
    st.button('Ir a propinas y continuar revisión',on_click=go,args=('Propinas',),type='secondary')
    st.caption('Puedes calcular aunque haya advertencias. La descarga definitiva exige que todas las partidas de origen tengan destino válido.')
    st.stop()
# Preview and release are deliberately independent: unresolved items never hide a calculated table.
with st.container(border=True):
    st.subheader('Vista previa de Gusto')
    preview_area=st.container()
    revisions={c:v[1]['revision'] for c,v in found.items()}; identity=gs.connection_identity(); report_hash={c:r['digest'] for c,r in reports.items()}
    ready=len(reports)==len(C) and not issues and closed(period[1])
    if not ready:
        st.info(f'Reportes de propinas validados: {len(reports)}/2. Guarda los dos archivos correctos para ver la nómina completa.')
        st.caption('Carga los reportes en Preparar nómina.')
        st.stop()
    # Calculate once on entry for the current verified inputs. Do not retry on every rerun.
    # Sin la hora del catálogo: ui.snapshot la reescribe en cada intento y, si el cálculo
    # fallaba, cada clic volvía a consultar Toast y Gusto. Actualizar datos borra el
    # intento (refresh_period_once) para que el cálculo automático corra una vez más.
    attempt=(period,identity,tuple(sorted(revisions.items())),tuple(sorted(report_hash.items())))
    recalc=st.button('Actualizar vista previa' if current else 'Calcular vista previa',type='secondary',width='stretch',key='review_recalc')
    if recalc or (not current and S.get('expert_preview_attempt')!=attempt):
        invalidate()
        S['expert_preview_attempt']=attempt
        try:
            with st.spinner('Preparando la tabla de Gusto…'):
                t=toast(); locations=S['expert_locations']; snapshot=ui.snapshot(t,locations)
                snapshot['tip_report_digests']=report_hash; snapshot['single_job_fallback']=True
                result=ge.build(t,*period,{c:v['rows'] for c,v in reports.items()},companias=set(C),mapping_snapshot=snapshot,complete_csv=True)
                if ui.current_revisions(locations)!=snapshot['revisions']: raise RuntimeError('Mapeos cambiaron.')
                result['mapping_v4']={k:snapshot[k] for k in ('revisions','templates','issues','cross','identity')}; result['mapping_v4']['period']=tuple(map(str,period))
                delivery.attach(result,snapshot)
                result['gusto_run_audit']=gs.compare_run(result,locations); record_run_connections(result,period); result['v7_export_blockers']=w.final_reasons(result,complete_csv=True,with_warnings=True)+delivery.source_reasons(result,reports)
                sig=w.result_signature(period,reports,snapshot['revisions'],identity,result)
                S['expert_run']={'period':period,'result':result,'revisions':snapshot['revisions'],'identity':identity,'reports':report_hash,'created':now(),'sig':sig,'rosters':snapshot['rosters']}
                S['debug_run_period_v5']=tuple(map(str,period))
                S.setdefault('debug_errors_v5',{}).pop('generate',None)
        except Exception as e:
            for system in ('Toast','Gusto'):
                for c in C: ux.record(S,system,c,False,now(),'Corrida no verificada')
            render_connection_status()
            error('generate',e)
    run=S.get('expert_run'); current=bool(run and ready and run['period']==period and run['revisions']==revisions and run['identity']==identity and run['reports']==report_hash and run['result'].get('delivery_policy')==delivery.POLICY and now()-run['created']<timedelta(minutes=15))
    if not current:
        st.info('No hay una vista previa vigente. Pulsa Calcular vista previa o Actualizar datos.')
        failure=S.get('debug_errors_v5',{}).get('generate')
        if failure: st.warning('No se completó el cálculo: '+failure.get('type','Error')+' / '+failure.get('category','other')+'. El diagnóstico detallado está en Desarrollo.')
        st.stop()
    result=run['result']
    with preview_area:
        if not technical:
            st.caption('Vista calculada: '+run['created'].astimezone(ZoneInfo('America/Los_Angeles')).strftime('%d/%m %H:%M:%S')+' PT')
            times=ux.run_read_times(result,C)
            st.caption('Fuentes de esta vista: '+ ' · '.join(system+' '+(stamp.astimezone(ZoneInfo('America/Los_Angeles')).strftime('%d/%m %H:%M:%S')+' PT' if stamp else 'lectura no verificada') for system,stamp in times.items()))
        st.caption('Filas tal como se escribirían en Smart Import · Horas y USD · Vista previa, no aprobación de pago.')
        for c,tab in zip(C,st.tabs([LABEL[c] for c in C])):
            with tab:
                frame=smart_import_preview(result.get('by_company',{}).get(c,[]))
                # Tabla estática a propósito: st.dataframe trae "Download as CSV" y bajaría
                # un archivo con los encabezados exactos de Smart Import, aun con pendientes
                # o con el periodo ya procesado. Lo único importable es la descarga final.
                st.table(frame,hide_index=True,height=440)
                st.caption(f'{len(frame)} filas de la plantilla · Desplaza horizontalmente para ver todas las columnas. Esta tabla no se descarga: el archivo para Gusto sale solo con Confirmar nómina.')
    if not technical:
        st.caption('Incluido en los CSV: '+fmt(result['hours_placed'])+' h · '+fmt(result['premium_placed'])+' h de primas · '+usd(result['tips_placed'])+' en propinas/cargos.')
    blockers=w.final_reasons(result,complete_csv=True,with_warnings=True)+delivery.source_reasons(result,reports)
    # Aviso, no bloqueo: la tarifa la corrige nómina en Gusto.
    low_wage,missing_wage=salario_minimo.revisar(result)
    if low_wage:
        st.warning(f'{len(low_wage)} turno(s) con tarifa de Gusto por debajo del salario mínimo. Corrige la tarifa en Gusto antes de pagar; esta app no la cambia.')
        with st.expander('Turnos bajo el salario mínimo'):
            st.dataframe([{**r,'Empresa':LABEL.get(r['Empresa'],r['Empresa'])} for r in low_wage],hide_index=True)
    for c,y in missing_wage: st.caption(f'Sin salario mínimo registrado para {y} en {LABEL.get(c,c)}: no se comparó. Pide a Desarrollo agregarlo en salario_minimo.py.')
    # Aviso, no bloqueo: propinas que entran al CSV con algo raro o que no le llegaron a
    # alguien. Solo se corrigen en Tips Manager; sin esto el operador no las vería.
    tip_notes=delivery.tip_notices(result)
    if tip_notes:
        st.warning(f'{len(tip_notes)} aviso(s) de propinas para revisar en Tips Manager antes de confirmar. No bloquean la descarga.')
        with st.expander('Avisos de propinas'):
            for note in tip_notes:
                for cc in C: note=note.replace(cc,LABEL[cc])
                st.write('• '+note.replace('$','\\$'))
    historical=all(v['state']=='processed' for v in states.values())
    if historical:
        st.info('Periodo ya procesado en Gusto. Puedes revisar la tabla, pero no volver a exportarla para pago.')
    pending_summary=delivery.totals(result)
    if delivery.has_pending(result):
        st.warning(f"Vista previa incompleta: faltan {fmt(pending_summary['hours'])} h, {fmt(pending_summary['premium'])} h de primas y {usd(pending_summary['tips'])} netos en propinas/cargos. No se han perdido; resuelve sus destinos antes de exportar.")
    if blockers:
        st.caption('La tabla anterior sigue disponible. La descarga definitiva requiere resolver los pendientes o errores de integridad.')
    elif w.pending_period(states):
        flag('CSV completos · listos para aprobar','good')
    release_area=st.container()
    if not technical:
        if blockers: compact_pending(found,result,reports,period,actor,blockers,processed=historical)
        confirmed_tip_rows(found,result,reports,period,actor)
    detail_mode=st.radio('Opciones adicionales',['Vista previa','Resolver pendientes','Análisis y conciliación','Historial de decisiones'],horizontal=True,key='review_detail_mode') if technical else 'Vista previa'
    trace=result.get('tip_trace',[])
    # All details are opt-in; do not render diagnostic tables before the payroll rows.
    if detail_mode=='Resolver pendientes':
        st.button('Ir a empleados y puestos',on_click=go,args=('Incidencias',),type='primary')
        if blockers:
            # La misma tabla que ve el operador; aquí no hay tarjeta abajo ni reportes, así
            # que el qué hacer apunta a Preparar nómina.
            st.markdown('**Qué falta para poder descargar**')
            show_case_table([{**r,'Qué hacer':casos.para_desarrollo(r['Qué hacer'])} for r in pending_table(found,result,blockers)[1]])
        if delivery.has_pending(result):
            pending_rows=delivery.pending_rows(result)
            # Detalle por partida; qué hacer está en la tabla de arriba, que usa el estado
            # actual de Gusto en lugar del texto del motor ("pagarle a mano").
            st.dataframe([{'Sucursal':LABEL.get(r['Empresa'],r['Empresa']),'Empleado':r['Empleado'],'Puesto':r['Puesto'],'Horas':r['Horas'],'Primas (h)':r['Primas'],'Propinas y cargos (USD)':r['Total_propinas'],'Motivo':casos.MOTIVO_PROPINA.get(r['Motivo'],r['Motivo']) if r['Tipo']=='Propinas / cargos' else r['Motivo']} for r in pending_rows],hide_index=True,width='stretch')
        else: st.info('No hay partidas retenidas. Si la descarga está bloqueada, consulta los motivos en Análisis y conciliación.')
        if blockers and not delivery.has_pending(result):
            st.button('Ver motivos de bloqueo',on_click=lambda: S.update(review_detail_mode='Análisis y conciliación'),key='review_show_analysis')
        with st.expander('Resolver propinas ambiguas / seguimiento',expanded=True):
            exception_actor=st.text_input('Operador de excepciones',value=S.get('expert_operator_saved',''),key='exception_review_actor')
            saved_notes=[]
            for c,(_,d,a,_,_) in found.items():
                people={gm.text(t.get('guid')):t for t in d['people']}
                for key,decision in ex.period_records(d['state'],'period_exceptions',period).items():
                    _,_,kind,subject=json.loads(key)
                    saved_notes.append({'Sucursal':LABEL[c],'Incidencia':gm.toast_name(people.get(subject,{})) if kind=='employee' else 'Cuenta de sistema / fila de reporte','Seguimiento':ex.STATUSES[ex.note_details(decision['target'])['status']],'Justificación':decision['reason'],'Importes observados':json.dumps(ex.note_details(decision['target'])['amounts'],ensure_ascii=False)})
            if saved_notes:
                st.dataframe(saved_notes,hide_index=True)
                st.caption('Seguimientos administrativos: no son comprobantes de pago ni sustituyen las validaciones de la corrida.')
            if trace:
                for r in trace:
                    c=r['company']
                    key=ex.row_key(period,reports[c]['digest'],r['row'],reports[c]['rows'][r['row']-2])
                    if ((r['reason'] in ('nombre_ambiguo','confirmacion_propina_no_vigente','cuenta_sistema') and any(abs(r[k])>.005 for k in ('cash','non_cash','gratuity'))) or key in found[c][1]['state'].get('tip_rows',{})):
                        exui.tip_panel(r,found,reports,period,exception_actor,save_tip_decision(found))
    elif detail_mode=='Análisis y conciliación':
        if blockers:
            with st.expander('Motivos técnicos de bloqueo'):
                for reason in blockers: st.write(reason)
        rows=[]
        for c,fs in result.get('by_company',{}).items():
            def sumcol(k): return sum(float(f.get(k) or 0) for f in fs)
            rows.append({'Empresa':LABEL.get(c,c),'Regular':sumcol('regular_hours'),'OT':sumcol('overtime_hours'),'Doble OT':sumcol('double_overtime_hours'),'Primas (h)':sumcol('missed_break_hours'),'Tips cheque':sumcol('paycheck_tips'),'Tips efectivo':sumcol('cash_tips'),'Cargos':sumcol('custom_earning_distributed_service_charges')})
        st.dataframe(pd.DataFrame(rows),hide_index=True)
        with st.expander('Cuadre: origen, CSV y partidas pendientes',expanded=False):
            st.dataframe([{'Concepto':k,'Origen':v[0],'CSV':v[1],'Retenido / sin destino':v[2],'Captura anterior (debe ser 0)':v[3],'Diferencia':v[0]-sum(v[1:])} for k,v in delivery.balance(result).items()],hide_index=True)
            if result.get('held_back'): st.dataframe(result['held_back'],hide_index=True)
        with st.expander('Propinas: destino por fila de Tips Manager',expanded=False):
            trace=result.get('tip_trace',[])
            st.caption('Fila del CSV original (encabezado = 1). Los destinos son los preparados; el cuadre anterior comprueba lo escrito. Los ajustes posteriores en Gusto no se sobrescriben desde esta pantalla.')
            if trace:
                totals={}
                for r in trace:
                    k=(r['company'],r['status'],r['reason']); totals[k]=totals.get(k,0)+r['total']
                st.dataframe([{'Empresa':LABEL.get(c,c),'Destino':status,'Motivo':reason,'Importe':round(v,2)} for (c,status,reason),v in sorted(totals.items())],hide_index=True)
                pending=[r for r in trace if r['status'] not in ('csv','captura_manual') and any(abs(r[k])>.005 for k in ('cash','non_cash','gratuity'))]
                st.write(f'{len(pending)} partidas con dinero requieren revisión.')
                labels={'nombre_exacto':'Nombre exacto','nombre_legacy':'Mapa anterior','nombre_legal_y_horas_puesto':'Nombre legal y horas de puesto coinciden','nombre_no_encontrado':'Nombre no encontrado','nombre_ambiguo':'Más de un registro posible','registro_excluido':'Registro excluido','vinculo_no_verificado':'Identidad pendiente','puesto_sin_equivalencia':'Puesto sin equivalencia','puesto_no_autorizado':'Puesto no autorizado para empleado','cuenta_sistema':'Cuenta sin persona','captura_propina_puesto_unico':'Propina: único puesto de captura verificado','captura_puesto_unico_verificado':'Único puesto horario válido del empleado'}
                def display_tip(r):
                    return {'Empresa':LABEL.get(r['company'],r['company']),'Fila':r['row'],'Empleado':r['employee'],'Puesto':r['job'],'Horas reporte':r['hours'],'Importe':r['total'],'Destino':r['title'] or 'Pendiente','Motivo':labels.get(r['reason'],r['reason']),'Candidatos Toast':len(r['candidates'])}
                if pending:
                    st.dataframe([{**display_tip(r),'Qué hacer':guided.tip_action(r['reason'])} for r in pending],hide_index=True)
                    st.button('Buscar empleado en Directorio',on_click=go,args=('Directorio',),key='tip_go_directory')
                recovered=[r for r in trace if r['status'] in ('csv','captura_manual') and r['reason'] in ('nombre_legal_y_horas_puesto','captura_propina_puesto_unico','captura_puesto_unico_verificado') and any(abs(r[k])>.005 for k in ('cash','non_cash','gratuity'))]
                if recovered:
                    st.warning('Destinos automáticos: identidad verificada, coincidencia de horas cuando corresponde o único puesto horario válido. No se modificaron los puestos laborales ni los mapeos.')
                    st.dataframe([display_tip(r) for r in recovered],hide_index=True)
            else: st.info('Sin trazabilidad disponible; calcula nuevamente.')
        manual=result.get('tips_a_mano_por_renglon') or []; salaried=[s for ss in result.get('gusto_shift_snapshot',{}).values() for s in ss if s.get('salaried')]
        if manual: st.error('Resultado anterior con captura manual. Calcula nuevamente; no se puede liberar.'); st.dataframe(manual,hide_index=True)
        if salaried: st.warning('Hay turnos asalariados: valida clasificación, salario del periodo y posibles primas fuera de la comparación horaria.')
        if result.get('avisos') or result.get('warnings') or result.get('revisar') or result.get('mapping_v4',{}).get('cross'):
            with st.expander('Avisos y controles adicionales (informativos)',expanded=False):
                for message in dict.fromkeys([a.get('texto','') for a in result.get('avisos',[])]+list(result.get('warnings') or [])+list(result.get('revisar') or [])):
                    if message: st.write(message)
                if result.get('mapping_v4',{}).get('cross'): st.warning('Posibles relaciones entre LLCs. Valida jornada y reglas de empleador conjunto con el responsable de nómina.'); st.write(result['mapping_v4']['cross'])
        if historical: historical_panel(period,run)
    elif detail_mode=='Historial de decisiones':
        exception_actor=st.text_input('Operador de excepciones',value=S.get('expert_operator_saved',''),key='exception_history_actor')
        with st.expander('Retirar decisiones de este periodo / historial'):
            decisions={}; descriptions={}
            for c,(_,d,_,_,_) in found.items():
                people={gm.text(t.get('guid')):t for t in d['people']}
                for group in ('period_exceptions','tip_rows'):
                    for key,decision in ex.period_records(d['state'],group,period).items():
                        parts=json.loads(key); k=(c,group,key); decisions[k]=decision
                        if group=='tip_rows': label='Propinas, fila '+str(parts[3])+' · archivo '+parts[2][:10]
                        elif parts[2]=='employee': label=gm.toast_name(people.get(parts[3],{})) or 'Registro Toast no disponible'
                        else: label='Seguimiento de cuenta de sistema'
                        descriptions[k]=LABEL[c]+' · '+label
            if decisions:
                chosen=st.selectbox('Registro guardado',[None,*decisions],format_func=lambda k:'Seleccionar registro' if k is None else descriptions[k],key='exception_revoke_choice')
                if chosen:
                    st.text(decisions[chosen]['reason'])
                    if st.button('Retirar decisión seleccionada',disabled=not exception_actor.strip(),key='exception_revoke'):
                        c,group,key=chosen
                        save_resolution(c,found,'tip_row_clear' if group=='tip_rows' else 'period_exception_clear',key,'','Decisión retirada; se conserva historial.',exception_actor)
            else: st.caption('Sin decisiones de excepción guardadas para este periodo.')
            history_company=st.selectbox('Sucursal para historial',C,format_func=LABEL.get,key='exception_history_company')
            if st.button('Consultar historial en Neon',key='exception_history_read'):
                try:
                    history=[r for r in found[history_company][3].history() if r['Tipo'] in ex.KINDS and json.loads(r['Origen Toast'])[:2]==list(map(str,period))]
                    st.dataframe(history,hide_index=True) if history else st.info('Sin eventos de excepción en las últimas 30 revisiones.')
                except Exception as e: error('exception_history',e)
    if technical:
        with st.expander('Descargar archivos de revisión (NO IMPORTAR)'):
            st.warning('Archivos de prueba, posiblemente incompletos. Los encabezados son diferentes a Smart Import de forma intencional. No deben subirse a Gusto.')
            test_ack=st.checkbox('Entiendo que son únicamente para validar el contenido.',key='test_ack_'+run['sig'])
            if test_ack:
                st.download_button('Descargar ZIP de revisión — NO IMPORTAR',ex.review_zip(result,period),f'NO_IMPORTAR_revision_{period[0]}_{period[1]}.zip',mime='application/zip',key='review_zip_'+run['sig'])
    if all(v['state']=='processed' for v in states.values()):
        with release_area:
            st.button('Descargar ambos CSV completos de Gusto',disabled=True,key='preview_historical_download',width='stretch')
        st.stop()
    with release_area:
        if blockers or not w.pending_period(states):
            st.caption('Resuelve los pendientes indicados abajo para descargar.' if blockers else 'El calendario de pago no está confirmado.')
            st.button('Descargar ambos CSV completos de Gusto',disabled=True,key='preview_blocked_download',width='stretch')
            st.stop()
        st.subheader('Descargar archivos para importar en Gusto')
        signature=run['sig']; actor=st.text_input('Responsable de revisión',value=S.get('expert_operator_saved',''),key='expert_final_actor') if technical else S.get('expert_operator_saved','')
        tips_ok=tips_confirmation(result,signature)
        checked=st.checkbox('Confirmo que esta nómina no se ha pagado, revisé los totales y las tarifas aplicables e importaré los dos archivos una sola vez.',key='expert_check_'+signature)
        if st.button('Confirmar nómina',disabled=bool(blockers) or not checked or not tips_ok or not actor.strip() or not w.pending_period(states),type='primary'):
            S.pop('expert_approval',None)
            try:
                with st.spinner('Verificando nuevamente los datos antes de liberar…'):
                    failures=refresh_calendar(); latest=w.period_state(S['expert_calendars'],period)
                    if failures or not w.pending_period(latest) or latest!=states: raise RuntimeError('Estado de nómina modificado.')
                    t=toast(); locations=S['expert_locations']; snapshot=ui.snapshot(t,locations)
                    snapshot['tip_report_digests']=report_hash; snapshot['single_job_fallback']=True
                    if snapshot['revisions']!=revisions: raise RuntimeError('Revisión modificada.')
                    fresh_result=ge.build(t,*period,{c:v['rows'] for c,v in reports.items()},companias=set(C),mapping_snapshot=snapshot,complete_csv=True)
                    fresh_result['mapping_v4']={k:snapshot[k] for k in ('revisions','templates','issues','cross','identity')}
                    delivery.attach(fresh_result,snapshot)
                    fresh_result['gusto_run_audit']=gs.compare_run(fresh_result,locations)
                    record_run_connections(fresh_result,period)
                    if w.final_reasons(fresh_result,complete_csv=True,with_warnings=True) or delivery.source_reasons(fresh_result,reports) or w.content_signature(fresh_result)!=w.content_signature(result) or ui.current_revisions(locations)!=revisions:
                        raise RuntimeError('Cambió el resultado o no pudo verificarse.')
                    S['expert_approval']=(signature,actor.strip()); S['expert_approval_at']=now(); S['expert_release_states']=latest
                    st.success('Aprobación de esta sesión registrada. No se ejecutó ningún pago.')
            except Exception as e:
                invalidate(); ui.record_error('approve',e); st.error('No se pudo confirmar que el resultado siga vigente. Vuelve a calcular antes de exportar.'); st.stop()
        approved=S.get('expert_approval')==(signature,actor.strip())
        fresh=bool(S.get('expert_approval_at') and now()-S['expert_approval_at']<timedelta(minutes=5) and S.get('expert_release_states')==w.period_state(S['expert_calendars'],period))
        reasons=w.release_reasons(states=w.period_state(S['expert_calendars'],period),reports=reports,current=current,result=result,approved=approved,checks=checked and tips_ok and bool(actor.strip()),closed=closed(period[1]),fresh=fresh,complete_csv=True,with_warnings=True)
        if not reasons:
            st.download_button('Descargar ambos CSV completos de Gusto',delivery.delivery_zip(result,period),f'Nomina_Gusto_{period[0]}_{period[1]}.zip',mime='application/zip',type='primary',width='stretch')
            st.warning('Importa una sola vez, antes de los ajustes de Tany. No reimportes sobre un borrador modificado sin revisar los importes: podrías sobrescribir cambios o duplicar pagos.')
            st.caption('Importa únicamente los dos CSV Smart Import, uno por empresa. No hay partidas retenidas. Las advertencias se incluyen en un archivo de texto. La aprobación local no equivale a pago.')
        else: st.caption('Exportación no disponible: '+ ' · '.join(reasons[:3]) if technical else 'Confirma la nómina para habilitar la descarga.')
