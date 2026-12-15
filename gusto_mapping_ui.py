"""V4 Streamlit mapping administration. No Gusto writes."""
from datetime import datetime, timezone, timedelta
import streamlit as st
import gusto_mapping as gm
import gusto_debug as gd
import gusto_preflight as pf
import gusto_audit_v7 as av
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
    roster=c.employees(include_identity_hints=True)
    people=toast.get_employees(location['guid']); jobs=toast.get_jobs(location['guid'])
    base=base_config(location)
    d=recalculate(dict(revision=revision,state=state,roster=roster,people=people,jobs=jobs,scope=s.scope,time=datetime.now(timezone.utc)),location,base)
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
    remember(next_data,location['company'],base)
    st.session_state[key]=next_data
    st.session_state['mapping_notice_v5']='Decisión guardada. Se aplicará al volver a generar la nómina en modo Gusto.'
    st.rerun()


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
    return all(any(l['company']==c and current_analysis(l,period) is not None for l in locations) for c in companies)


def reverse_panel(s,d,location,analysis,actor,key):
    company=location['company']; rev=d['revision']; base=base_config(location)
    rows=pf.reverse_queue(d,base[0],analysis)
    recommended=[r for r in rows if r['status']=='recommended']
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
                invalidate(); remember(next_data,company,base); st.session_state[key]=next_data
                st.session_state['mapping_notice_v5']=f'{len(changes)} vínculos guardados.'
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


def individual_panel(s,d,location,analysis,actor,key):
    if analysis is None:
        st.info('Analiza el periodo para revisar puestos y salarios.'); return
    company=location['company']; eff=d['effective']; rev=d['revision']
    people={gm.text(t.get('guid')):gm.toast_name(t) for t in d['people']}
    roles={gm.text(j.get('guid')):gm.text(j.get('title')) for j in d['jobs'] if not j.get('deleted')}
    bycode={gm.text(e.get('employee_code')):e for e in d['roster'] if gm.active(e)}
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
    st.markdown('**Auditoría salarial previa**')
    rates=av.salary_audit(d,analysis); grouped=av.grouped_rates(rates)
    if grouped:
        st.warning('Corrige el salario o verifica el historial en el sistema correspondiente y vuelve a analizar. No se cambian las tarifas automáticamente.')
        st.dataframe([{'Empleado':people.get(r['GUID Toast'],'Sin registro'),'Puesto Toast':r['Puesto Toast'],'Puesto Gusto':r['Puesto Gusto'],'Horas':round(r['Horas del turno'],2),'Turnos':r['Turnos'],'Toast USD/h':r['Tarifa Toast'],'Gusto USD/h':r['Tarifa Gusto'],'Estado':r['Estado']} for r in grouped],hide_index=True,width='stretch')
    else: st.info('No hay diferencias en los turnos horarios comparables. Los turnos sin identidad o puesto se revisan por separado.')


def panel(toast,locations,period=None):
    if not gs.configured(): return False
    locs=[l for l in locations if l['configured'] and l['company'] in gs.COMPANIES]
    if not locs: return False
    st.subheader('2. Analiza el periodo y resuelve incidencias')
    modes=['Gusto + mapeos guardados (recomendado)','CSV locales (respaldo)']
    mode=st.radio('Fuente de mapeos',modes,horizontal=True,key='mapping_mode_v5')
    managed=mode==modes[0]
    if not managed: st.warning('Modo respaldo: los cambios guardados en Neon NO se aplican a esta corrida.')
    notice=st.session_state.pop('mapping_notice_v5',None)
    if notice: st.success(notice)
    left,right=st.columns([2,1])
    location=left.selectbox('Sucursal',locs,format_func=lambda l:gs.COMPANIES[l['company']],key='mapping_company_v5')
    company=location['company']; key='mapping_snapshot_'+company
    if right.button('Analizar periodo',key='mapping_refresh_v5',width='stretch'):
        # One click reads both catalogs and period activity; failures stay separate.
        st.session_state['mapping_analysis_v6']={}
        invalidate()
        for l in locs:
            c=l['company']; k='mapping_snapshot_'+c
            st.session_state.pop(k,None)
            try:
                with st.spinner(f'Consultando {gs.COMPANIES[c]}…'): st.session_state[k]=fetch(toast,l)
            except Exception as e: record_error('catalog:'+c,e); gs.show_error(e); continue
            try:
                with st.spinner(f'Leyendo turnos de {gs.COMPANIES[c]}…'):
                    st.session_state['mapping_analysis_v6'][c]={**pf.read_period(toast,l,period),'identity':gs.connection_identity()}
                st.session_state.setdefault('debug_errors_v5',{}).pop('period:'+c,None)
            except Exception as e: record_error('period:'+c,e); gs.show_error(e)
    d=st.session_state.get(key)
    if not d:
        st.info('Pulsa Analizar periodo para consultar los turnos y ver las correspondencias pendientes antes de generar.')
        return managed
    try:
        s=store(location); rev,_=s.read()
        if (d['scope']!=s.scope or d['revision']!=rev or d.get('config_hash')!=config_hash(base_config(location))
                or datetime.now(timezone.utc)-d['time']>timedelta(minutes=15)):
            st.session_state.pop(key,None); st.warning('Los datos cambiaron o vencieron. Actualiza los catálogos antes de ligar empleados.')
            return managed
    except Exception as e:
        record_error('mapping_read:'+company,e); gs.show_error(e); return managed
    eff=d['effective']; roster=d['roster']; idx={e['uuid']:e for e in roster if gm.active(e)}
    analysis=current_analysis(location,period)
    worked=analysis['people'] if analysis is not None else None
    worked_jobs=analysis['jobs'] if analysis is not None else None
    if analysis is None: st.warning('No hay lectura vigente de turnos para este periodo. Pulsa Analizar periodo.')
    else:
        issues=pf.period_issues(d,analysis)
        rates=av.salary_audit(d,analysis)
        wage_issues=av.grouped_rates(rates)
        st.caption(f"{len(wage_issues)} grupos de incidencias salariales · {sum(r['Horas del turno'] for r in wage_issues):.2f} h para revisar en Puestos y salarios.")
        st.caption(f"{len(analysis['shifts'])} turnos · {sum(worked.values()):.2f} h Toast · {len(issues)} turnos con incidencias de identidad, puesto o marcaje.")
        if issues:
            with st.expander('Incidencias de turnos del periodo',expanded=False):
                aliases=gd.Aliases(alias_key()); names={gm.text(t.get('guid')):gm.toast_name(t) for t in d['people']}
                st.dataframe([{'Empleado':names.get(r['toast_id'],'Registro ausente del catálogo'),'Referencia':aliases.id(company,'toast',r['toast_id']),'Fecha':r['date'],'Horas':r['hours'],'Motivo':', '.join(r['reasons'])} for r in issues],hide_index=True)
    pending=gm.employee_queue(d,worked,True)
    pending_jobs=[r for r in eff['job_status'] if r['Estado']!='OK']
    cols=st.columns(3)
    reverse=pf.reverse_queue(d,base_config(location)[0],analysis)
    cols[0].metric('Gusto activos',len(reverse))
    cols[1].metric('Gusto sin vínculo',sum(r['status']!='linked' for r in reverse))
    cols[2].metric('Puestos por revisar',sum(worked_jobs is None or r['GUID'] in worked_jobs for r in pending_jobs))
    if worked is not None:
        st.caption(f"{sum((r['hours'] or 0)>0 for r in pending)} empleados pendientes con horas en el análisis de este periodo.")
    actor=st.text_input('Operador responsable (una sola vez)',key='mapping_actor',placeholder='Tu nombre')
    tabs=st.tabs(['Vincular desde Gusto','Turnos / corregir vínculos','Puestos y salarios','Avanzado'])
    with tabs[0]:
        reverse_panel(s,d,location,analysis,actor,key)
    with tabs[1]:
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
                od=st.session_state.get('mapping_snapshot_'+oc)
                if od and t:
                    other_idx={x['uuid']:x for x in od['roster'] if gm.active(x)}
                    matches=[(score,eid,why) for score,eid,why in gm.suggestions(t,od['roster']) if score>=40]
                    if matches: st.info('Posibles coincidencias en '+gs.COMPANIES[oc]+': '+', '.join(gm.name(other_idx[eid])+' ('+why+')' for score,eid,why in matches[:5])+'. Sólo investigación; no se vinculan entre LLCs.')
            ranked=[i for _,i,_ in cands]; evidence={i:why for _,i,why in cands}
            current=next((i for i,e in idx.items() if r['Código'] and r['Código']==gm.text(e.get('employee_code'))),None)
            options=[None]+ranked+sorted(set(idx)-set(ranked),key=lambda i:gm.name(idx[i]).casefold())
            suggested=current or gm.preferred_candidate(cands)
            # Do not retain another employee's selection when moving the queue.
            select_key=f'mapping_target_v5_{company}_{guid}_{rev}'
            a,b=st.columns(2)
            a.markdown('**Toast**'); a.write(r['Toast']); a.caption(r['Estado']); a.caption('Ref. técnica: '+gd.Aliases(alias_key()).id(company,'toast',guid))
            if suggested: b.markdown('**Gusto — candidato / vínculo actual**'); b.write(gm.name(idx[suggested])); b.caption(evidence.get(suggested,'Vínculo vigente'))
            else: b.markdown('**Gusto**'); b.caption('Selecciona manualmente; no hay candidato inequívoco para sugerir.')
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
    with tabs[2]:
        individual_panel(s,d,location,analysis,actor,key)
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
    with tabs[3]:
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


def debug_panel(result, period, managed, stale=False):
    catalogs=st.session_state.get('debug_catalogs_v5',{})
    errors=st.session_state.get('debug_errors_v5',{})
    with st.expander('Soporte técnico · descargar JSON',expanded=False):
        st.caption('Un solo archivo para depurar las dos empresas. Identificadores seudonimizados; incluye horas, salarios, importes y evidencias de coincidencia. No contiene credenciales, nombres, correos, teléfonos ni respuestas API crudas. Las referencias técnicas coinciden con las de la bandeja durante esta sesión. Trátalo como confidencial.')
        try:
            analysis={}
            for c,p in st.session_state.get('mapping_analysis_v6',{}).items():
                analysis[c]={**p,'fresh':datetime.now(timezone.utc)-datetime.fromisoformat(p['captured_at'])<=timedelta(minutes=30) and p.get('identity')==gs.connection_identity()}
                d=st.session_state.get('mapping_snapshot_'+c)
                if d and d['scope'][2]==p['location']:
                    analysis[c]['issues']=pf.period_issues(d,p)
                    analysis[c]['salary']=av.salary_audit(d,p)
                    analysis[c]['individual_jobs']=d['effective'].get('individual_jobs',{})
                    analysis[c]['review']=pf.reverse_queue(d,tp.load_employee_map(),p)
            data=gd.dumps(catalogs,result,period,errors,'managed' if managed else 'legacy',st.session_state.get('gusto_calendar_result'),stale,alias_key=alias_key(),run_period=st.session_state.get('debug_run_period_v5'),analysis=analysis)
            st.download_button('Descargar diagnóstico técnico JSON',data,file_name=f'diagnostico_v7_{period[0]}_{period[1]}.json',mime='application/json',key='debug_v5_json')
        except Exception as e:
            record_error('debug_export',e); st.error('No se pudo crear el diagnóstico JSON.')
