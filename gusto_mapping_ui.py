"""V4 Streamlit mapping administration. No Gusto writes."""
from datetime import datetime, timezone, timedelta
import streamlit as st
import gusto_mapping as gm
import gusto_debug as gd
import gusto_preflight as pf
import gusto_audit_v7 as av
import gusto_dashboard as dash
import secrets
from gusto_sync import fingerprint
import gusto_streamlit as gs
import gusto_export as ge
import toast_payroll as tp
from gusto_client import GustoError


def store(location):
    c=gs.client(location['company'])
    return gm.MappingStore(c.vault,c.environment,c.company_uuid,location['guid'])


def base_config(location):
    return (tp.load_employee_map(),ge.confirmed_job_map(),ge.load_template(location['template']))


def config_hash(base):
    return fingerprint([base[0], sorted((str(k),v) for k,v in base[1].items()),base[2]])


def recalculate(d, location, base):
    d['effective']=gm.effective(location,d['scope'][1],d['roster'],d['people'],d['jobs'],*base,d['state'])
    d['config_hash']=config_hash(base)
    return d


def remember(d, company, base):
    st.session_state.setdefault('debug_catalogs_v5',{})[company]=gd.capture_catalog(d,base[0])
    for stage in ('catalog:', 'mapping_read:', 'mapping_save:'):
        st.session_state.setdefault('debug_errors_v5',{}).pop(stage+company,None)


def record_error(stage,e):
    st.session_state.setdefault('debug_errors_v5',{})[stage]=gd.safe_error(e)


def fetch(toast, location):
    c=gs.client(location['company'])
    s=gm.MappingStore(c.vault,c.environment,c.company_uuid,location['guid'])
    revision,state=s.read()
    all_roster=c.employees(include_identity_hints=True,status="all")
    roster=[e for e in all_roster if gm.active(e)]
    historical=[e for e in all_roster if not gm.active(e)]
    people=toast.get_employees(location['guid']); jobs=toast.get_jobs(location['guid'])
    base=base_config(location)
    d=recalculate(dict(revision=revision,state=state,roster=roster,historical=historical,people=people,jobs=jobs,scope=s.scope,time=datetime.now(timezone.utc)),location,base)
    remember(d,location['company'],base)
    return d


def current_revisions(locations):
    return {l['company']:store(l).read()[0] for l in locations if l['configured'] and l['company'] in gs.COMPANIES}


def snapshot(toast, locations):
    employees={}; jobs={}; individual_jobs={}; templates={}; verified=set(); revisions={}; rosters={}; issues=[]
    for location in locations:
        if not location['configured']: continue
        if location['company'] not in gs.COMPANIES: raise GustoError('Empresa sin integración Gusto V4.')
        company=location['company']
        try: data=fetch(toast,location)
        except Exception as e:
            record_error('catalog:'+company,e); raise
        st.session_state['mapping_snapshot_'+company]=data
        e=data['effective']
        if company in templates or set(employees)&set(e['employees']): raise GustoError('Sucursales o GUID ambiguos: no se genera.')
        employees.update(e['employees']); jobs.update(e['jobs']); individual_jobs.update(e['individual_jobs']); templates[company]=e['template']; verified.update(e['verified']); revisions[company]=data['revision']; rosters[company]=data['roster']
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
    return dict(employees=employees,jobs=jobs,individual_jobs=individual_jobs,templates=templates,verified=verified,revisions=revisions,rosters=clean_rosters,issues=issues,cross=cross,identity=gs.connection_identity())


def invalidate():
    for k in ('resultado','huella','dir_csv','periodo_csv','gusto_cli_state','gusto_catalog_v3'):
        st.session_state.pop(k,None)


def work_index(result,period):
    # Include companies with no shifts only when actually processed.
    from collections import defaultdict
    worked={}; jobs={}
    for c in set(result.get('by_company',{})) | set(result.get('gusto_shift_snapshot',{})):
        people=defaultdict(float); roles=defaultdict(float)
        for r in result.get('gusto_shift_snapshot',{}).get(c,[]):
            h=float(r.get('hours') or 0)
            if h>0:
                if r.get('toast_guid'): people[str(r['toast_guid'])]+=h
                if r.get('job_guid'): roles[str(r['job_guid'])]+=h
        worked[c]=dict(people); jobs[c]=dict(roles)
    return {'period':tuple(str(x) for x in period),'worked':worked,'jobs':jobs}


def _save(s,d,location,kind,guid,target,reason,actor,key):
    """Persist once; keep the queue open and reuse the fetched catalogs."""
    change=gm.decision(kind,guid,target,reason)
    next_state=gm.apply_decision(d['state'],change)
    base=base_config(location)
    if config_hash(base)!=d['config_hash']:
        raise GustoError('Cambió la configuración base. Actualiza antes de guardar.')
    next_data=recalculate({**d,'state':next_state},location,base)
    if kind=='employee' and not next_data['effective']['employees'][guid].get('gusto_employee_id'):
        raise GustoError('El vínculo no es utilizable: revisa destino, duplicados o relación entre LLCs.')
    if kind=='job' and not any(r['GUID']==guid and r['Estado']=='OK' for r in next_data['effective']['job_status']):
        raise GustoError('El puesto no es utilizable: revisa duplicados o destino.')
    if kind=='individual_job' and not next_data['effective']['individual_jobs'].get(av.parse_key(guid)):
        raise GustoError('El puesto individual no pertenece al empleado vinculado o no está vigente.')
    next_data['revision']=s.save(d['revision'],[change],actor)
    invalidate()
    verify_saved(s,next_data,location,key)
    remember(next_data,location['company'],base)
    st.session_state[key]=next_data
    st.session_state['mapping_notice_v5']=f"Decisión guardada y verificada en Neon · {gs.COMPANIES[location['company']]} · revisión {next_data['revision']}. Indicadores recalculados."
    st.rerun()


def verify_saved(s,next_data,location,key):
    # Commit may already have succeeded; do not claim success or invite blind retries.
    try:
        rev,state=s.read()
        if rev!=next_data['revision'] or state!=next_data['state']:
            raise GustoError('La revisión leída no coincide con la guardada.')
    except Exception:
        st.session_state.pop(key,None)
        st.session_state.get('debug_catalogs_v5',{}).pop(location['company'],None)
        raise GustoError('No se pudo verificar el guardado. Puede haberse aplicado: pulsa Analizar periodo antes de intentar otra vez.') from None


def alias_key():
    if 'debug_alias_key_v5' not in st.session_state: st.session_state['debug_alias_key_v5']=secrets.token_bytes(32)
    return st.session_state['debug_alias_key_v5']


def current_analysis(location, period):
    a=st.session_state.get('mapping_analysis_v6',{}).get(location['company'])
    if not a or a['period']!=tuple(str(x) for x in period) or a['location']!=location['guid'] or a.get('identity')!=gs.connection_identity():
        return None
    if datetime.now(timezone.utc)-datetime.fromisoformat(a['captured_at'])>timedelta(minutes=30): return None
    return a


def ready_for_period(locations, period, companies):
    return all(c in st.session_state.get('v8_verified_analysis',[]) and any(l['company']==c and current_analysis(l,period) is not None for l in locations) for c in companies)


def reverse_panel(s,d,location,analysis,actor,key):
    company=location['company']; rev=d['revision']; base=base_config(location)
    rows=pf.reverse_queue(d,base[0],analysis)
    recommended=sorted([r for r in rows if r['status']=='recommended'],key=lambda r:-(r['suggested']['hours'] or 0))
    labels={'recommended':'Coincidencia recomendada','manual':'Revisión manual','missing':'Sin candidato',
            'catalog_issue':'Catálogo Gusto incompleto','saved_unusable':'Vínculo guardado no utilizable','linked':'Vinculado'}
    st.caption('Revisa las coincidencias y marca sólo las que reconoces. No se guarda ninguna automáticamente.')
    if recommended:
        chosen=[]
        with st.form(f'mapping_batch_v6_{company}_{rev}'):
            for r in recommended:
                v=r['suggested']; h=v['hours']
                label=f"{r['name']} ↔ {v['name']} · {v['evidence']}"+(f' · {h:.2f} h' if h is not None else '')
                if st.checkbox(label,key=f"batch_{company}_{rev}_{r['gusto_id']}"):
                    chosen.append((v['toast_id'],r['gusto_id']))
            submit=st.form_submit_button('Guardar vínculos seleccionados',type='primary',disabled=not actor.strip())
        if submit:
            try:
                if config_hash(base)!=d['config_hash']: raise GustoError('Cambió la configuración; actualiza.')
                state,changes=pf.batch_state(d,chosen)
                next_data=recalculate({**d,'state':state},location,base)
                idx={e['uuid']:e for e in d['roster']}
                if any(next_data['effective']['employees'][g].get('gusto_employee_id')!=gm.text(idx[e]['employee_code']) for g,e in chosen):
                    raise GustoError('Algún vínculo no es utilizable. Revisa identidad entre sucursales o duplicados.')
                next_data['revision']=s.save(rev,changes,actor)
                invalidate(); verify_saved(s,next_data,location,key); remember(next_data,company,base); st.session_state[key]=next_data
                st.session_state['mapping_notice_v5']=f"{len(changes)} vínculos guardados y verificados · {gs.COMPANIES[company]} · revisión {next_data['revision']}."
                st.rerun()
            except Exception as e: record_error('mapping_save:'+company,e); gs.show_error(e)
    unresolved=[r for r in rows if r['status'] not in ('linked','recommended')]
    if unresolved:
        st.markdown('**Otras correspondencias pendientes**')
        st.dataframe([{'Gusto':r['name'],'Estado':labels[r['status']], 'Candidatos Toast':len(r['candidates']), 'Referencia':gd.Aliases(alias_key()).id(company,'gusto',r['gusto_id'])} for r in unresolved],hide_index=True)
    manual=[r for r in rows if r['status'] in ('manual','missing','recommended')]
    if manual:
        with st.expander('Buscar y ligar manualmente desde Gusto'):
            targets={r['gusto_id']:r for r in manual}
            eid=st.selectbox('Empleado Gusto',list(targets),format_func=lambda x:targets[x]['name'],key=f'reverse_target_{company}_{rev}')
            r=targets[eid]; people={gm.text(t.get('guid')):t for t in d['people'] if t.get('guid')}
            occupied={g for g,m in d['effective']['employees'].items() if m.get('gusto_employee_id') or m.get('excluir')}
            occupied.update(g for g,v in d['state']['employees'].items() if v.get('kind')=='employee')
            include=st.checkbox('Incluir registros archivados',key='reverse_archived_'+company)
            opts=[g for g,t in people.items() if g not in occupied and (include or not t.get('deleted') or g in (analysis or {}).get('people',{}))]
            ranked=[v['toast_id'] for v in r['candidates'] if v['toast_id'] in opts]
            opts=[None]+ranked+sorted(set(opts)-set(ranked),key=lambda g:gm.toast_name(people[g]).casefold())
            g=st.selectbox('Empleado Toast',opts,format_func=lambda g:'Seleccionar' if g is None else gm.toast_name(people[g])+' · '+gd.Aliases(alias_key()).id(company,'toast',g)[-8:],key=f'reverse_source_{company}_{rev}_{eid}')
            if st.button('Guardar correspondencia',disabled=not g or not actor.strip(),key='reverse_save_'+company):
                try: _save(s,d,location,'employee',g,eid,'Identidad verificada desde Gusto V6',actor,key)
                except Exception as e: record_error('mapping_save:'+company,e); gs.show_error(e)
    if d['effective']['issues']:
        st.warning('Hay empleados cuyo catálogo de Gusto impide construir una fila de nómina. Corrige los datos en Gusto y vuelve a analizar.')
        st.dataframe(d['effective']['issues'],hide_index=True)
    if not recommended and not unresolved: st.success('Todos los empleados activos de Gusto tienen vínculo utilizable.')
    with st.expander('Ver empleados ya vinculados'):
        st.dataframe([{'Gusto':r['name'],'Toast':d['effective']['employees'].get(r['toast_id'],{}).get('toast_name','')} for r in rows if r['status']=='linked'],hide_index=True)


def individual_panel(s,d,location,analysis,actor,key,section='all'):
    if analysis is None:
        st.info('Analiza el periodo para revisar puestos y salarios.'); return
    company=location['company']; eff=d['effective']; rev=d['revision']
    people={gm.text(t.get('guid')):gm.toast_name(t) for t in d['people']}
    roles={gm.text(j.get('guid')):gm.text(j.get('title')) for j in d['jobs'] if not j.get('deleted')}
    bycode={gm.text(e.get('employee_code')):e for e in d['roster'] if gm.active(e)}
    if section!='wages':
        cases={}
        for r in pf.period_issues(d,analysis):
            if not set(r['reasons']) & {'job_unlinked_or_missing','job_not_assigned_to_employee'}: continue
            g,j=r['toast_id'],r['toast_job_id']
            if g in people and j in roles and eff['employees'].get(g,{}).get('gusto_employee_id'):
                cases[(g,j)]=cases.get((g,j),0)+r['hours']
        show_saved=st.checkbox('Mostrar equivalencias individuales ya guardadas',key='individual_saved_'+company)
        if show_saved:
            for g,j in eff.get('individual_jobs',{}):
                if g in people and j in roles and eff['employees'].get(g,{}).get('gusto_employee_id'):
                    cases.setdefault((g,j),sum(r['hours'] for r in analysis['shifts'] if (r['toast_id'],r['toast_job_id'])==(g,j)))
        if cases:
            st.markdown('**Puestos por empleado**')
            ordered=sorted(cases,key=lambda k:-cases[k]); w='individual_source_'+company
            if st.session_state.get(w) not in ordered: st.session_state.pop(w,None)
            g,j=st.selectbox('Empleado y puesto Toast',ordered,format_func=lambda k:f"{people[k[0]]} · {roles[k[1]]} · {cases[k]:.2f} h",key=w)
            code=eff['employees'][g]['gusto_employee_id']; e=bycode[code]
            allowed={gm.title(r['title']) for r in eff['template'] if r['gusto_employee_id']==code}
            opts={x['uuid']:x for x in e['jobs'] if gm.title(x['title']) in allowed}
            source_rates=sorted({str(r['rate']) for r in analysis['shifts'] if (r['toast_id'],r['toast_job_id'])==(g,j)})
            st.caption(f"Toast: {roles[j]} · tarifas: {', '.join(source_rates)} USD/h. Gusto: {gm.name(e)}.")
            existing=eff.get('individual_jobs',{}).get((g,j))
            choices=[None]+list(opts); target=st.selectbox('Puesto autorizado de este empleado en Gusto',choices,format_func=lambda v:'Selecciona puesto' if v is None else f"{opts[v]['title']} · {opts[v].get('rate','?')} USD / {opts[v].get('payment_unit','?')}",key=f'individual_target_{company}_{g}_{j}_{rev}')
            st.caption('Confirma sólo si el puesto corresponde al trabajo y a la compensación aplicable. No modifica salarios ni puestos en Gusto.')
            if existing: st.caption('Equivalencia individual actual: '+existing)
            if st.button('Guardar equivalencia individual',type='primary',disabled=not actor.strip() or not target,key='individual_save_'+company):
                try:
                    change=av.binding(g,j,e['uuid'],target,'Equivalencia de puesto revisada por operador V7')
                    _save(s,d,location,change['kind'],change['source'],change['target'],change['reason'],actor,key)
                except Exception as ex: record_error('mapping_save:'+company,ex); gs.show_error(ex)
            if (g,j) in eff.get('individual_jobs',{}) and st.button('Dejar equivalencia individual pendiente',disabled=not actor.strip(),key='individual_pending_'+company):
                try: _save(s,d,location,'individual_job_pending',av.key(g,j),'','Equivalencia retirada por operador',actor,key)
                except Exception as ex: record_error('mapping_save:'+company,ex); gs.show_error(ex)
        else: st.success('No hay puestos individuales pendientes para empleados vinculados con turnos.')
    if section=='jobs': return
    st.markdown('**Auditoría salarial previa**')
    rates=av.salary_audit(d,analysis); grouped=av.grouped_rates(rates)
    if grouped:
        summary=dash.summarize(d,analysis)
        c1,c2=st.columns(2)
        c1.metric('Impacto base neto',f"${summary['net']:,.2f}")
        c2.metric('Diferencia absoluta',f"${summary['absolute']:,.2f}")
        st.caption('Estimación Gusto − Toast × horas, sin OT ni primas; no es una deuda salarial confirmada.')
        st.warning('Corrige el salario o verifica el historial en el sistema correspondiente y vuelve a analizar. No se cambian las tarifas automáticamente.')
        selected_people=list(dict.fromkeys(r['GUID Toast'] for r in grouped))
        wage_key='v8_salary_person_'+company
        if st.session_state.get(wage_key) not in [None]+selected_people: st.session_state.pop(wage_key,None)
        chosen=st.selectbox('Filtrar diferencias por empleado',[None]+selected_people,format_func=lambda g:'Todos' if g is None else people.get(g,'Sin registro'),key=wage_key)
        visible=[r for r in grouped if chosen is None or r['GUID Toast']==chosen]
        if visible:
            sample=visible[0]
            st.caption(f"Comparación · {people.get(sample['GUID Toast'],'Sin registro')} · {sample['Horas del turno']:.2f} h · {sample['Puesto Toast']} → {sample['Puesto Gusto']}")
            x,y,z=st.columns(3)
            with x: dash.card(st,'Tarifa Toast',f"${sample['Tarifa Toast']}/h" if sample['Tarifa Toast'] is not None else 'No verificable','Turnos recuperados','#2563eb')
            with y: dash.card(st,'Tarifa Gusto',f"${sample['Tarifa Gusto']}/h" if sample['Tarifa Gusto'] is not None else 'No verificable','Compensación aplicable','#7c3aed')
            delta=sample.get('Diferencia USD/h')
            with z: dash.card(st,'Impacto base',f"${float(delta)*sample['Horas del turno']:,.2f}" if delta is not None else 'No calculable','Sin OT ni primas','#b91c1c')
        st.dataframe([{'Empleado':people.get(r['GUID Toast'],'Sin registro'),'Puesto Toast':r['Puesto Toast'],'Puesto Gusto':r['Puesto Gusto'],'Horas':round(r['Horas del turno'],2),'Turnos':r['Turnos'],'Toast USD/h':r['Tarifa Toast'],'Gusto USD/h':r['Tarifa Gusto'],'Impacto base USD':round(float(r['Diferencia USD/h'])*r['Horas del turno'],2) if r.get('Diferencia USD/h') is not None else None,'Estado':r['Estado']} for r in grouped if chosen is None or r['GUID Toast']==chosen],hide_index=True,width='stretch')
    else: st.info('No hay diferencias en los turnos horarios comparables. Los turnos sin identidad o puesto se revisan por separado.')


def panel(toast,locations,period=None,nav_slot=None):
    if not gs.configured(): return False
    locs=[l for l in locations if l['configured'] and l['company'] in gs.COMPANIES]
    if not locs: return False
    st.subheader('2. Centro de control')
    st.caption('Analiza, resuelve y verifica. Los vínculos confirmados se guardan en Neon.')
    modes=['Gusto + mapeos guardados (recomendado)','CSV locales (respaldo)']
    with st.expander('Configuración del origen de mapeos',expanded=False):
        mode=st.radio('Fuente de mapeos',modes,horizontal=True,key='mapping_mode_v5')
    managed=mode==modes[0]
    if not managed: st.warning('Modo respaldo: los cambios guardados en Neon NO se aplican a esta corrida.')
    notice=st.session_state.pop('mapping_notice_v5',None)
    if notice: st.success(notice)
    if st.button('↻ Analizar ambas empresas',key='mapping_refresh_v5',type='primary',width='stretch'):
        # One click reads both catalogs and period activity; failures stay separate.
        st.session_state['mapping_analysis_v6']={}
        st.session_state['debug_catalogs_v5']={}
        invalidate()
        for l in locs:
            c=l['company']; k='mapping_snapshot_'+c
            previous=st.session_state.pop(k,None)
            st.session_state.setdefault('debug_errors_v5',{}).pop('period:'+c,None)
            try:
                with st.spinner(f'Consultando {gs.COMPANIES[c]}…'):
                    fresh=fetch(toast,l)
                    fresh['catalog_changes']=dash.catalog_changes(previous,fresh)
                    st.session_state[k]=fresh
            except Exception as e: record_error('catalog:'+c,e); gs.show_error(e); continue
            try:
                with st.spinner(f'Leyendo turnos de {gs.COMPANIES[c]}…'):
                    st.session_state['mapping_analysis_v6'][c]={**pf.read_period(toast,l,period),'identity':gs.connection_identity()}
                st.session_state.setdefault('debug_errors_v5',{}).pop('period:'+c,None)
            except Exception as e: record_error('period:'+c,e); gs.show_error(e)
    verified={}; summaries={}; stores={}
    for l in locs:
        c=l['company']; k='mapping_snapshot_'+c; d=st.session_state.get(k)
        if not d: continue
        try:
            s=store(l); rev,_=s.read()
            if d['scope']!=s.scope or d['revision']!=rev or d.get('config_hash')!=config_hash(base_config(l)) or datetime.now(timezone.utc)-d['time']>timedelta(minutes=15):
                st.session_state.pop(k,None); st.warning(gs.COMPANIES[c]+': datos vencidos o modificados. Analiza de nuevo.'); continue
            a=current_analysis(l,period)
            if a is not None: summaries[c]=dash.summarize(d,a)
            verified[c]=d; stores[c]=s
            st.session_state.setdefault('debug_errors_v5',{}).pop('mapping_read:'+c,None)
        except Exception as ex:
            record_error('mapping_read:'+c,ex); st.warning(gs.COMPANIES[c]+': no se pudo verificar la revisión o calcular el resumen.')
    st.session_state['v8_verified_analysis']=list(summaries)
    with st.container(border=True):
        st.markdown('**Resumen del periodo**')
        filter_options=['Ambas']+[gs.COMPANIES[l['company']] for l in locs]
        selected=st.radio('Filtro del resumen',filter_options,horizontal=True,key='v8_summary_filter',label_visibility='collapsed')
        visible={c:v for c,v in summaries.items() if selected=='Ambas' or gs.COMPANIES[c]==selected}
        dash.overview(st,visible,len(locs) if selected=='Ambas' else 1)
        statuscols=st.columns(len(locs))
        for col,l in zip(statuscols,locs):
            c=l['company']; d=verified.get(c)
            with col:
                dash.flag(st,gs.COMPANIES[c],'blue' if gs.COMPANIES[c]=='BONITA' else 'purple')
                st.caption(f"Neon · revisión {d['revision']} verificada" if d else 'Neon · sin verificación vigente')
                if d and d.get('catalog_changes') is not None:
                    ch=d['catalog_changes']
                    st.caption(f"Desde la consulta anterior: +{ch['newly_active']} activos · −{ch['no_longer_active']} activos · {ch['changed_jobs_or_rates']} con cambios en puestos/tarifas.")
        if visible:
            st.markdown('**Bandeja prioritaria**')
            st.caption('Selecciona una incidencia para abrir su resolución. Los importes y horas se recalculan después de guardar.')
            queue=[(c,r) for c,v in visible.items() for r in v['rows']]
            queue.sort(key=lambda x:(dash.CATEGORIES.index(x[1]['category']),-x[1]['hours']))
            types=['Todas','Identidad','Puestos','Salarios','Marcajes','Otros controles']
            kind=st.selectbox('Tipo de incidencia',types,key='v8_queue_filter')
            allowed={'Identidad':{'identity'},'Puestos':{'jobs'},'Salarios':{'wages'},'Marcajes':{'time'},'Otros controles':{'salaried','unchecked'}}
            queue=[x for x in queue if kind=='Todas' or x[1]['category'] in allowed[kind]]
            limit=st.selectbox('Incidencias visibles',[5,10,25,100],key='v8_queue_limit')
            if not queue: st.caption('No hay incidencias con este filtro.')
            for n,(c,r) in enumerate(queue[:limit]):
                a,b,e=st.columns([5,2,2],vertical_alignment='center')
                a.write(f"{r['name']} · {dash.LABELS[r['category']]}")
                a.caption(gs.COMPANIES[c]+(' · '+r['title'] if r['category']!='identity' else '')+(f" · Δ base ${r['impact']:,.2f}" if r['category']=='wages' and r['toast_rate'] is not None and r['gusto_rate'] is not None else ''))
                with b:
                    dash.flag(st,('CRÍTICA' if r['category'] in ('identity','jobs','wages','time') else 'REVISAR')+f" · {r['hours']:,.2f} h",'red' if r['category'] in ('identity','jobs','wages','time') else 'gray')
                def open_issue(c=c,r=r):
                    st.session_state['v8_workspace_company']=c
                    section={'identity':'Empleados','jobs':'Puestos','wages':'Salarios'}.get(r['category'],'Marcajes y controles')
                    if 'employee_missing_toast' in r['flags'] or (section=='Puestos' and r['job'] not in {gm.text(j.get('guid')) for j in verified[c]['jobs'] if not j.get('deleted')}): section='Marcajes y controles'
                    st.session_state['v8_workspace_view']=section
                    if section=='Empleados':
                        st.session_state['mapping_emp_v5_'+c]=r['person']
                        st.session_state['mapping_only_worked_v6_'+c]=True
                        st.session_state['mapping_show_all_'+c]=False
                    if section=='Salarios': st.session_state['v8_salary_person_'+c]=r['person']
                    if section=='Puestos': st.session_state['individual_source_'+c]=(r['person'],r['job'])
                e.button('Resolver' if r['category'] in ('identity','jobs','wages') else 'Revisar',key=f'v8_issue_{c}_{r["category"]}_{r["person"]}_{r["job"]}_{n}',on_click=open_issue,width='stretch')
            if len(queue)>limit: st.caption(f'{len(queue)-limit} incidencias adicionales; aumenta el límite o filtra por tipo.')
    company=st.selectbox('Sucursal de trabajo',[l['company'] for l in locs],format_func=lambda c:gs.COMPANIES[c],key='v8_workspace_company')
    location=next(l for l in locs if l['company']==company); key='mapping_snapshot_'+company
    d=verified.get(company)
    if not d:
        st.info('Pulsa Analizar periodo para consultar los turnos y ver las correspondencias pendientes antes de generar.')
        return managed
    s=stores[company]; rev=d['revision']
    eff=d['effective']; roster=d['roster']; idx={e['uuid']:e for e in roster if gm.active(e)}
    analysis=current_analysis(location,period)
    worked=analysis['people'] if analysis is not None else None
    worked_jobs=analysis['jobs'] if analysis is not None else None
    if analysis is None: st.warning('No hay lectura vigente de turnos para este periodo. Pulsa Analizar ambas empresas.')
    pending=gm.employee_queue(d,worked,True)
    pending_jobs=[r for r in eff['job_status'] if r['Estado']!='OK']
    actor=st.text_input('Operador responsable (se conserva durante esta sesión)',key='mapping_actor',placeholder='Tu nombre para guardar decisiones')
    if not actor.strip(): st.caption('Introduce tu nombre para habilitar los botones de guardado.')
    views=['Empleados','Confirmación múltiple','Puestos','Salarios','Marcajes y controles','Avanzado']
    if nav_slot is not None:
        with nav_slot.container():
            view=st.radio('Navegación · resolver incidencias',views,key='v8_workspace_view')
    else:
        view=st.radio('Área de resolución',views,horizontal=True,key='v8_workspace_view')
    st.markdown('### '+view+' · '+gs.COMPANIES[company])
    if view=='Confirmación múltiple':
        reverse_panel(s,d,location,analysis,actor,key)
    if view=='Empleados':
        show_all=st.checkbox('Mostrar también los empleados ligados o excluidos',key='mapping_show_all_'+company)
        only_worked=st.checkbox('Sólo empleados con turnos en este periodo',value=True,disabled=worked is None,key='mapping_only_worked_v6_'+company)
        rows=gm.employee_queue(d,worked,False,include_archived=True) if show_all else pending
        if only_worked and worked is not None and not show_all: rows=[r for r in rows if r['GUID Toast'] in worked]
        if not rows: st.success('No hay empleados por revisar con este filtro.')
        else:
            by={r['GUID Toast']:r for r in rows}; people={gm.text(t.get('guid')):t for t in d['people'] if t.get('guid')}
            emp_key='mapping_emp_v5_'+company
            if st.session_state.get(emp_key) not in by: st.session_state.pop(emp_key,None)
            guid=st.selectbox('Empleado en Toast',list(by),format_func=lambda g:(by[g]['Toast'] or '(sin nombre actual)')+' · '+(f"{by[g]['hours']:.2f} h · " if by[g]['hours'] is not None else '')+by[g]['Estado']+(' · archivado/no visible' if by[g]['archived'] else ''),key=emp_key)
            r=by[guid]; t=people.get(guid,{}); old=tp.load_employee_map().get(guid,{})
            cands=[x for x in gm.suggestions(t,roster,old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto','')) if x[1] in idx]
            for other in locs:
                oc=other['company']
                if oc==company: continue
                od=verified.get(oc)
                if od and t:
                    other_idx={x['uuid']:x for x in od['roster'] if gm.active(x)}
                    matches=[(score,eid,why) for score,eid,why in gm.suggestions(t,od['roster']) if score>=40]
                    if matches: st.info('Posibles coincidencias en '+gs.COMPANIES[oc]+': '+', '.join(gm.name(other_idx[eid])+' ('+why+')' for score,eid,why in matches[:5])+'. Sólo investigación; no se vinculan entre LLCs.')
            historic=[]
            for hc,hd in verified.items():
                for score,e,why in dash.historical_candidates(t,hd.get('historical',[]),old.get('gusto_employee_id','') if hc==company else ''):
                    historic.append({'Empresa':gs.COMPANIES[hc],'Gusto':gm.name(e),'Estado':'Baja' if e.get('terminated') else 'Onboarding / no activo','Evidencia':why,'Puntos':score})
            if historic:
                st.warning('Coincidencias históricas: sólo investigación. No autorizan un pago ni un cambio de LLC.')
                st.dataframe(sorted(historic,key=lambda x:-x['Puntos'])[:10],hide_index=True)
            ranked=[i for _,i,_ in cands]; evidence={i:why for _,i,why in cands}
            current=next((i for i,e in idx.items() if r['Código'] and r['Código']==gm.text(e.get('employee_code'))),None)
            options=[None]+ranked+sorted(set(idx)-set(ranked),key=lambda i:gm.name(idx[i]).casefold())
            suggested=current or gm.preferred_candidate(cands)
            # Do not retain another employee's selection when moving the queue.
            select_key=f'mapping_target_v5_{company}_{guid}_{rev}'
            a,b=st.columns(2)
            with a:
                with st.container(border=True):
                    dash.flag(st,'TOAST · ORIGEN','blue'); st.markdown('**'+(r['Toast'] or 'Sin nombre actual')+'**'); st.caption(r['Estado'])
                    st.caption(f"{r['hours']:.2f} h en el periodo" if r['hours'] is not None else 'Sin análisis de horas')
                    st.caption('Ref. técnica: '+gd.Aliases(alias_key()).id(company,'toast',guid))
            with b:
                with st.container(border=True):
                    dash.flag(st,'GUSTO · DESTINO','purple')
                    if suggested:
                        st.write(gm.name(idx[suggested])); st.caption(evidence.get(suggested,'Vínculo vigente'))
                        score=next((v for v,e,_ in cands if e==suggested),None)
                        if score is not None: st.caption(f'{score} puntos de evidencia · no es probabilidad')
                    else: st.caption('Selecciona manualmente; no hay candidato inequívoco para sugerir.')
            target=st.selectbox('Vincular con este empleado en Gusto',options,index=options.index(suggested) if suggested in options else 0,
                format_func=lambda i:'Selecciona un empleado' if i is None else gm.name(idx[i])+' · '+gm.text(idx[i]['employee_code'])+(' · '+evidence[i] if i in evidence else ''),key=select_key)
            payable={r['gusto_employee_id'] for r in eff['template']}
            usable=bool(target and gm.text(idx[target].get('employee_code')) in payable)
            linked_elsewhere=[]
            if target:
                code=gm.text(idx[target].get('employee_code'))
                linked_elsewhere=[g for g,m in eff['employees'].items() if g!=guid and m.get('gusto_employee_id')==code]
                linked_elsewhere+= [g for g,v in d['state']['employees'].items() if g!=guid and v.get('kind')=='employee' and v.get('target')==target and g not in linked_elsewhere]
                if linked_elsewhere:
                    usable=False
                    st.warning('Este destino ya está vinculado a otro registro Toast. Activa Mostrar también los empleados ligados o excluidos y revisa el vínculo anterior: '+', '.join(eff['employees'].get(g,{}).get('toast_name') or '(registro archivado)' for g in linked_elsewhere))
            if target:
                st.caption('Puestos Gusto: '+', '.join(gm.text(j.get('title')) or '(sin título)' for j in idx[target].get('jobs',[])))
                if gm.text(idx[target].get('employee_code')) not in payable: st.warning('El empleado existe, pero su catálogo Gusto tiene datos incompletos (código o puesto). Corrige en Gusto y actualiza antes de ligar.')
            if st.button('Confirmar vínculo Toast → Gusto',type='primary',disabled=not actor.strip() or not usable,key='mapping_link_'+company):
                try: _save(s,d,location,'employee',guid,target,'Identidad verificada por el operador en la bandeja V5',actor,key)
                except Exception as e: record_error('mapping_save:'+company,e); gs.show_error(e)
            with st.expander('Otras acciones: dejar pendiente o excluir cuenta no personal'):
                action=st.radio('Acción',['Dejar pendiente','Excluir cuenta no personal'],key='mapping_other_'+guid)
                reason=st.text_input('Motivo obligatorio (sin datos sensibles)',key='mapping_reason_'+guid)
                can_exclude=worked is not None and guid not in worked
                if action.startswith('Excluir') and not can_exclude: st.warning('Para excluir, primero analiza el periodo y comprueba que no tenga turnos. Revisa también tips y pagos pendientes.')
                if st.button('Guardar otra acción',disabled=not actor.strip() or not reason.strip() or (action.startswith('Excluir') and not can_exclude),key='mapping_other_save_'+guid):
                    try: _save(s,d,location,'employee_exclusion' if action.startswith('Excluir') else 'employee_pending',guid,'',reason,actor,key)
                    except Exception as e: record_error('mapping_save:'+company,e); gs.show_error(e)
            if len(cands)>1:
                st.caption('Otros candidatos (no se ligan automáticamente)')
                st.dataframe([{'Empleado Gusto':gm.name(idx[i]),'Evidencia':why,'Puntos':score} for score,i,why in cands],hide_index=True)
    if view=='Salarios':
        individual_panel(s,d,location,analysis,actor,key,section='wages')
    if view=='Puestos':
        individual_panel(s,d,location,analysis,actor,key,section='jobs')
        st.markdown('**Equivalencias generales de puestos**')
        show_jobs=st.checkbox('Mostrar también los puestos ligados',key='mapping_jobs_all_'+company)
        jr=eff['job_status'] if show_jobs else [r for r in pending_jobs if worked_jobs is None or r['GUID'] in worked_jobs]
        jr=sorted(jr,key=lambda r:(r['Estado']=='OK',-(worked_jobs or {}).get(r['GUID'],0),r['Puesto Toast']))
        if not jr: st.success('No hay puestos pendientes.')
        else:
            by={r['GUID']:r for r in jr}; job_key='mapping_job_v5_'+company
            if st.session_state.get(job_key) not in by: st.session_state.pop(job_key,None)
            guid=st.selectbox('Puesto en Toast',list(by),format_func=lambda g:by[g]['Puesto Toast']+ (f" · {(worked_jobs or {}).get(g,0):.2f} h" if worked_jobs is not None else ''),key=job_key)
            row=by[guid]; dest=sorted({r['title'].removesuffix(' (Primary)') for r in eff['template']})
            exact=[v for v in dest if gm.title(v)==gm.title(row['Puesto Toast'])]
            suggested=row['Destino'] if row['Destino'] in dest else exact[0] if len(exact)==1 else None
            opts=[None]+dest
            target=st.selectbox('Puesto equivalente en Gusto',opts,index=opts.index(suggested) if suggested in opts else 0,format_func=lambda i:i or 'Selecciona el puesto',key=f'mapping_job_target_{company}_{guid}_{rev}')
            if st.button('Confirmar equivalencia de puesto',type='primary',disabled=not actor.strip() or not target,key='mapping_job_link_'+company):
                try: _save(s,d,location,'job',guid,target,'Equivalencia verificada por el operador en la bandeja V5',actor,key)
                except Exception as e: record_error('mapping_save:'+company,e); gs.show_error(e)
            if row['Destino'] and st.button('Dejar puesto pendiente',disabled=not actor.strip(),key='mapping_job_pending_'+company):
                try: _save(s,d,location,'job_pending',guid,'','Equivalencia retirada por el operador',actor,key)
                except Exception as e: record_error('mapping_save:'+company,e); gs.show_error(e)
    if view=='Marcajes y controles':
        if analysis is not None:
            rows=dash.summarize(d,analysis)['rows']
            details=[{'Empleado':r['name'],'Puesto':r['title'],'Horas':round(r['hours'],2),'Turnos':r['shifts'],'Estado':dash.LABELS[r['category']], 'Motivo':', '.join(r['flags'])} for r in rows if r['category'] in ('time','salaried','unchecked') or 'employee_missing_toast' in r['flags'] or r['job'] not in {gm.text(j.get('guid')) for j in d['jobs'] if not j.get('deleted')}]
            if details: st.dataframe(details,hide_index=True,width='stretch')
            else: st.success('Sin incidencias de marcaje o turnos no comparables en este análisis.')
            st.caption(f"Duplicados descartados: {analysis['duplicate_shifts']} · Eliminados: {analysis['deleted_shifts']}. Asalariados: revisar por separado; no equivalen a tarifas horarias validadas.")
        else: st.info('Analiza el periodo primero.')
    if view=='Avanzado':
        st.caption(f"Revisión Neon: {rev}. Catálogo consultado: {d['time'].isoformat()}. No modifica Gusto.")
        st.dataframe(eff['status'],hide_index=True)
        st.dataframe(eff['job_status'],hide_index=True)
        if eff['unlinked']: st.caption('Empleados activos Gusto sin vínculo Toast'); st.dataframe(eff['unlinked'],hide_index=True)
        if eff['issues']: st.warning('Catálogo Gusto incompleto o ambiguo'); st.dataframe(eff['issues'],hide_index=True)
        st.download_button('Descargar plantilla dinámica',ge.csv_de_gusto(eff['template']),file_name=f'plantilla_dinamica_{company}.csv',mime='text/csv',key='mapping_template_'+company)
        if st.button('Consultar historial',key='mapping_history_'+company):
            try: st.dataframe(s.history(),hide_index=True)
            except Exception as e: record_error('history:'+company,e); gs.show_error(e)
    return managed


def debug_panel(result, period, managed, stale=False, tips_loaded=()):
    catalogs=st.session_state.get('debug_catalogs_v5',{})
    errors=st.session_state.get('debug_errors_v5',{})
    with st.expander('Soporte técnico · descargar JSON',expanded=False):
        st.caption('Un solo archivo para depurar las dos empresas. Identificadores seudonimizados; incluye horas, salarios, importes y evidencias de coincidencia. No contiene credenciales, nombres, correos, teléfonos ni respuestas API crudas. Las referencias técnicas coinciden con las de la bandeja durante esta sesión. Trátalo como confidencial.')
        try:
            analysis={}
            for c,p in st.session_state.get('mapping_analysis_v6',{}).items():
                analysis[c]={**p,'fresh':c in st.session_state.get('v8_verified_analysis',[]) and tuple(str(x) for x in period)==p['period'], 'tips_manager_loaded':c in tips_loaded and tuple(str(x) for x in period)==p['period']}
                d=st.session_state.get('mapping_snapshot_'+c)
                if d and d['scope'][2]==p['location'] and analysis[c]['fresh']:
                    analysis[c]['dashboard']=dash.summarize(d,p)
                    analysis[c]['historical_count']=len(d.get('historical',[]))
                    analysis[c]['catalog_changes']=d.get('catalog_changes')
                    analysis[c]['issues']=pf.period_issues(d,p)
                    analysis[c]['salary']=av.salary_audit(d,p)
                    analysis[c]['individual_jobs']=d['effective'].get('individual_jobs',{})
                    analysis[c]['review']=pf.reverse_queue(d,tp.load_employee_map(),p)
            data=gd.dumps(catalogs,result,period,errors,'managed' if managed else 'legacy',st.session_state.get('gusto_calendar_result'),stale,alias_key=alias_key(),run_period=st.session_state.get('debug_run_period_v5'),analysis=analysis)
            st.download_button('Descargar diagnóstico técnico JSON',data,file_name=f'diagnostico_v8_{period[0]}_{period[1]}.json',mime='application/json',key='debug_v5_json')
        except Exception as e:
            record_error('debug_export',e); st.error('No se pudo crear el diagnóstico JSON.')
