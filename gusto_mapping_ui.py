"""V4 Streamlit mapping administration. No Gusto writes."""
from datetime import datetime, timezone, timedelta
import streamlit as st
import gusto_mapping as gm
import gusto_streamlit as gs
import gusto_export as ge
import toast_payroll as tp
from gusto_client import GustoError


def store(location):
    c=gs.client(location['company'])
    return gm.MappingStore(c.vault,c.environment,c.company_uuid,location['guid'])


def fetch(toast, location):
    c=gs.client(location['company'])
    s=gm.MappingStore(c.vault,c.environment,c.company_uuid,location['guid'])
    revision,state=s.read()
    roster=c.employees(include_identity_hints=True)
    people=toast.get_employees(location['guid']); jobs=toast.get_jobs(location['guid'])
    effective=gm.effective(location,c.company_uuid,roster,people,jobs,tp.load_employee_map(),ge.confirmed_job_map(),ge.load_template(location['template']),state)
    return dict(revision=revision,state=state,roster=roster,people=people,jobs=jobs,effective=effective,scope=s.scope,time=datetime.now(timezone.utc))


def current_revisions(locations):
    return {l['company']:store(l).read()[0] for l in locations if l['configured'] and l['company'] in gs.COMPANIES}


def snapshot(toast, locations):
    employees={}; jobs={}; templates={}; verified=set(); revisions={}; rosters={}; issues=[]
    for location in locations:
        if not location['configured']: continue
        if location['company'] not in gs.COMPANIES: raise GustoError('Empresa sin integración Gusto V4.')
        data=fetch(toast,location); e=data['effective']; company=location['company']
        if company in templates or set(employees)&set(e['employees']): raise GustoError('Sucursales o GUID ambiguos: no se genera.')
        employees.update(e['employees']); jobs.update(e['jobs']); templates[company]=e['template']; verified.update(e['verified']); revisions[company]=data['revision']; rosters[company]=data['roster']
        issues.extend([dict(x,Empresa=gs.COMPANIES[company]) for x in e['issues']])
    if current_revisions(locations)!=revisions: raise GustoError('Cambió el mapa durante la consulta. Regenera.')
    # Employee code is used as a person key by legacy engine. Do not allow collision across LLCs.
    codes={}
    for company,rows in templates.items():
        for row in rows:
            code=row['gusto_employee_id']
            if code in codes and codes[code]!=company: raise GustoError('Código de empleado repetido entre empresas; requiere revisión antes de calcular.')
            codes[code]=company
    # Potential cross-LLC identity candidates only: never decide joint-employer status.
    people_by_key={}
    for company,roster in rosters.items():
        for e in roster:
            for mail in {gm.text(e.get('email')).casefold(),gm.text(e.get('work_email')).casefold()}:
                if tp.is_usable_email(mail): people_by_key.setdefault(mail,[]).append((company,e))
    cross=[]
    for matches in people_by_key.values():
        if len({c for c,e in matches})>1:
            labels=sorted({gs.COMPANIES[c]+': '+gm.name(e) for c,e in matches})
            if labels not in cross: cross.append(labels)
    # Do not keep contact data in the run snapshot.
    clean_rosters={c:[{k:v for k,v in e.items() if k not in ('email','work_email')} for e in r] for c,r in rosters.items()}
    return dict(employees=employees,jobs=jobs,templates=templates,verified=verified,revisions=revisions,rosters=clean_rosters,issues=issues,cross=cross,identity=gs.connection_identity())


def invalidate():
    for k in ('resultado','huella','dir_csv','periodo_csv','gusto_cli_state','gusto_catalog_v3'):
        st.session_state.pop(k,None)


def panel(toast,locations,period=None):
    if not gs.configured(): return False
    locs=[l for l in locations if l['configured'] and l['company'] in gs.COMPANIES]
    if not locs: return False
    with st.expander('V4 — Administrador de mapeos persistentes',expanded=False):
        st.caption('Guarda decisiones en Neon, no en Gusto. Las sugerencias no son autorizaciones. Ejecuta gusto_mapping_schema.sql una sola vez. El CSV anterior se mantiene como respaldo explícito.')
        location=st.selectbox('Empresa',locs,format_func=lambda l:gs.COMPANIES[l['company']],key='mapping_company_v4')
        company=location['company']; key='mapping_snapshot_'+company
        if st.button('Actualizar catálogo y mapeos',key='mapping_refresh_v4'):
            st.session_state.pop(key,None)
            try:
                with st.spinner('Leyendo Toast, Gusto y Neon…'): st.session_state[key]=fetch(toast,location)
            except Exception as e: gs.show_error(e)
        d=st.session_state.get(key)
        try:
            s=store(location)
            rev,_=s.read()
            if d and (d['scope']!=s.scope or d['revision']!=rev or datetime.now(timezone.utc)-d['time']>timedelta(minutes=15)):
                st.session_state.pop(key,None); d=None; st.warning('Instantánea vencida o modificada. Actualiza el catálogo.')
            st.caption(f'Revisión persistente: {rev}.')
        except Exception as e:
            gs.show_error(e); d=None
        if d:
            eff=d['effective']; status=eff['status']; roster=d['roster']
            # Prioritize actual worked shifts after a successful generation, never assume
            # that an absent row means zero hours for an unprocessed company.
            prior=st.session_state.get('mapping_work_index_v4') or {}
            snap=prior.get('worked',{})
            if period and prior.get('period')==tuple(str(x) for x in period) and company in snap:
                worked=snap[company]
                status=[dict(r,**{'Con horas en la corrida':r['GUID Toast'] in worked}) for r in status]
                if st.checkbox('Priorizar únicamente registros con horas en la última corrida',key='mapping_worked_'+company):
                    status=[r for r in status if r['Con horas en la corrida']]
            cols=st.columns(3)
            cols[0].metric('Vínculos utilizables',sum(bool(m['gusto_employee_id']) for m in eff['employees'].values()))
            cols[1].metric('Activos Gusto sin vínculo',len(eff['unlinked']))
            cols[2].metric('Filas de plantilla dinámica',len(eff['template']))
            st.dataframe(status,hide_index=True)
            if eff['unlinked']:
                st.caption('Activos en Gusto sin vínculo Toast validado (no implica que hayan trabajado).')
                st.dataframe(eff['unlinked'],hide_index=True)
            if eff['issues']: st.warning('Puestos/identidades de Gusto incompletos. Se excluyen de la plantilla dinámica y sus horas quedan pendientes.'); st.dataframe(eff['issues'],hide_index=True)
            st.download_button('Descargar plantilla dinámica (revisar formato en Gusto)',ge.csv_de_gusto(eff['template']),file_name=f'plantilla_dinamica_{company}.csv',mime='text/csv',key='mapping_template_'+company)
            st.caption('Catálogo activo: las bajas con horas pendientes se conservan como incidencias del motor; no se inventan puestos históricos.')
            actor=st.text_input('Operador responsable (nombre declarado)',key='mapping_actor')
            tab1,tab2,tab3=st.tabs(['Empleados','Puestos','Historial'])
            with tab1:
                by={gm.text(t.get('guid')):t for t in d['people'] if t.get('guid') and not t.get('deleted')}
                if period and prior.get('period')==tuple(str(x) for x in period) and company in snap and st.session_state.get('mapping_worked_'+company):
                    by={g:t for g,t in by.items() if g in snap[company]}
                if by:
                    guid=st.selectbox('Registro Toast',sorted(by,key=lambda g:gm.toast_name(by[g])),format_func=lambda g:gm.toast_name(by[g])+' · '+g[-8:],key='mapping_emp_'+company)
                    t=by[guid]; old=tp.load_employee_map().get(guid,{})
                    sug=gm.suggestions(t,roster,old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto',''))
                    idx={e['uuid']:e for e in roster if gm.active(e)}; ranked=[i for _,i,_ in sug if i in idx]
                    if sug: st.dataframe([{'Candidato':gm.name(idx[i]),'Código':idx[i]['employee_code'],'Evidencia':why} for _,i,why in sug if i in idx],hide_index=True)
                    st.caption('Verifica la identidad antes de confirmar. Una coincidencia de correo o nombre no autoriza el pago.')
                    with st.form('mapping_emp_form_'+company+'_'+guid):
                        action=st.radio('Decisión',['Confirmar vínculo','Dejar pendiente','Excluir cuenta no personal'],horizontal=True)
                        target=st.selectbox('Empleado Gusto',[None]+ranked+sorted(set(idx)-set(ranked),key=lambda i:gm.name(idx[i])),format_func=lambda i:'Selecciona explícitamente' if i is None else gm.name(idx[i])+' · '+gm.text(idx[i]['employee_code']))
                        reason=st.text_input('Motivo de la decisión (sin datos sensibles)')
                        confirm=st.checkbox('Verifiqué empresa, identidad y destino; las exclusiones no eliminan obligaciones de pago.')
                        save=st.form_submit_button('Guardar decisión de empleado')
                    if save:
                        try:
                            if not confirm or (action=='Confirmar vínculo' and target not in idx): raise GustoError('Confirma la revisión y selecciona el destino.')
                            kind={'Confirmar vínculo':'employee','Dejar pendiente':'employee_pending','Excluir cuenta no personal':'employee_exclusion'}[action]
                            # Block duplicating even existing legacy effective mappings.
                            if kind=='employee':
                                code=gm.text(idx[target]['employee_code'])
                                if any(g!=guid and m.get('gusto_employee_id')==code for g,m in eff['employees'].items()): raise GustoError('Este código ya está vinculado. Revisa el otro registro antes de confirmar.')
                            s.save(rev,[gm.decision(kind,guid,target if kind=='employee' else '',reason)],actor)
                            invalidate(); st.session_state.pop(key,None); st.rerun()
                        except Exception as e: gs.show_error(e)
            with tab2:
                st.dataframe(eff['job_status'],hide_index=True)
                by={gm.text(j.get('guid')):j for j in d['jobs'] if j.get('guid') and not j.get('deleted')}
                dest=sorted({r['title'].removesuffix(' (Primary)') for r in eff['template']})
                if by:
                    guid=st.selectbox('Puesto Toast',sorted(by,key=lambda g:gm.text(by[g].get('title'))),format_func=lambda g:gm.text(by[g].get('title'))+' · '+g[-8:],key='mapping_job_'+company)
                    with st.form('mapping_job_form_'+company+'_'+guid):
                        target=st.selectbox('Puesto Gusto',[None]+sorted(dest,key=lambda x:(gm.title(x)!=gm.title(by[guid].get('title')),x)),format_func=lambda i:i or 'Sin correspondencia / pendiente')
                        reason=st.text_input('Motivo (sin datos sensibles)')
                        confirm=st.checkbox('Revisé la equivalencia; el empleado debe tener ese puesto en Gusto.')
                        save=st.form_submit_button('Guardar decisión de puesto')
                    if save:
                        try:
                            if not confirm: raise GustoError('Confirma la revisión.')
                            s.save(rev,[gm.decision('job' if target else 'job_pending',guid,target,reason)],actor)
                            invalidate(); st.session_state.pop(key,None); st.rerun()
                        except Exception as e: gs.show_error(e)
            with tab3:
                if st.button('Consultar historial',key='mapping_history_'+company):
                    try: st.dataframe(s.history(),hide_index=True)
                    except Exception as e: gs.show_error(e)
    mode=st.radio('Fuente de mapeos para generar nómina', ['PostgreSQL + catálogo activo de Gusto (V4)','CSV locales (respaldo anterior)'],index=1,key='mapping_mode_v4',horizontal=False)
    managed=mode.startswith('PostgreSQL')
    if managed: st.warning('V4 requiere revisión de los vínculos, puestos, bajas y tarifas históricas. No reemplaza salarios ni confirma relaciones laborales entre LLCs. Los puestos sin mapeo no se asignan por descarte.')
    else: st.caption('Respaldo local seleccionado: las decisiones persistentes no se aplican a esta corrida.')
    return managed
