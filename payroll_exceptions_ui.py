"""Streamlit follow-up and exact-row tips confirmation; storage via existing CAS."""
import hashlib
import json
import streamlit as st
import payroll_exceptions as ex
import gusto_mapping as gm
import payroll_resolution as guided
from payroll_workspace import LABEL


def follow_up(c,d,actor,period,kind,subject,save,context=None):
    source=ex.case_key(period,kind,subject)
    previous=d['state'].get('period_exceptions',{}).get(source)
    old=ex.note_details(previous['target']) if previous else {}
    context=context or {}
    ref=f'exc_{c}_{hashlib.sha256(source.encode()).hexdigest()[:20]}_{d["revision"]}'
    with st.container(border=True):
        st.markdown('**Registrar seguimiento de esta incidencia**')
        st.caption('Solo para este periodo. Guarda operador y justificación en Neon; no modifica Gusto ni Toast y no libera obligaciones pendientes.')
        if previous:
            st.info('Seguimiento guardado: '+ex.STATUSES[old['status']])
            st.text(previous['reason'])
            st.caption('Importes observados cuando se guardó: '+json.dumps(old['amounts'],ensure_ascii=False))
        values=list(ex.STATUSES)
        status=st.selectbox('Acción acordada',values,index=values.index(old['status']) if previous else 0,format_func=ex.STATUSES.get,key=ref+'_action')
        note=st.text_area('Justificación y referencia de evidencia (sin datos sensibles)',value=previous['reason'] if previous else '',max_chars=300,key=ref+'_note')
        names={'source_hours':'Horas observadas','held_hours':'Horas retenidas','held_tips':'Propinas retenidas (USD)','held_premium':'Primas retenidas (h)','cash':'Efectivo (USD)','non_cash':'Cheque (USD)','gratuity':'Cargos (USD)'}
        st.caption('Importes observados ahora: '+', '.join(f'{names[k]}: {v if v is not None else "sin corrida vigente"}' for k,v in context.items()))
        if status=='separate': st.warning('Una declaración no verifica un pago ni autoriza omitir horas o propinas. Confirma la obligación con el responsable de nómina.')
        left,right=st.columns(2)
        if left.button('Guardar seguimiento',disabled=not actor.strip() or not note.strip(),key=ref+'_save'):
            save(c,'period_exception',source,ex.note_target(status,context),note,actor)
        if right.button('Retirar seguimiento',disabled=not previous or not actor.strip(),key=ref+'_clear'):
            save(c,'period_exception_clear',source,'','Seguimiento retirado por el operador; se conserva auditoría.',actor)
        if not actor.strip(): st.caption('Indica el operador para habilitar Guardar.')


def tip_panel(r,found,reports,period,actor,save):
    c=r['company']; d=found[c][1]; a=found[c][2]; e=d['effective']
    source=ex.row_key(period,reports[c]['digest'],r['row'],reports[c]['rows'][r['row']-2])
    previous=d['state'].get('tip_rows',{}).get(source)
    ref=f'tip_{c}_{r["row"]}_{d["revision"]}_{reports[c]["digest"][:12]}'
    if r['reason']=='cuenta_sistema':
        st.write('**Cuenta de sistema · '+r['employee']+' · $'+format(r['total'],',.2f')+'**')
        follow_up(c,d,actor,period,'tip_system',source,save,context={k:r[k] for k in ('cash','non_cash','gratuity')} | {'source_hours':r['hours'],'held_tips':r['total']})
        return
    if r['reason'] not in ('nombre_ambiguo','confirmacion_propina_no_vigente') and not previous: return
    people={gm.text(t.get('guid')):t for t in d['people']}
    roster={x['uuid']:x for x in d['roster']}
    candidates={}
    for g in r['candidates']:
        eid=e.get('identity_links',{}).get(g)
        if g in e['verified'] and eid in roster and g in people and guided.job_options(d,roster[eid]):
            candidates[g]=(eid,roster[eid])
    with st.container(border=True):
        st.markdown('**Confirmar destinatario de propinas · '+LABEL.get(c,c)+' · fila '+str(r['row'])+'**')
        st.write(r['employee']+' · '+r['job']+' · '+str(r['hours'])+' h · $'+format(r['total'],',.2f'))
        st.caption('Aplica solo a esta fila exacta del archivo y periodo. No modifica el vínculo permanente ni el reparto original.')
        evidence=[]
        for g in r['candidates']:
            eid=e.get('identity_links',{}).get(g); emp=roster.get(eid,{})
            roles=guided.worked_roles(d,a,g)
            evidence.append({'Toast':gm.toast_name(people.get(g,{})),'Estado Toast':'Archivado' if people.get(g,{}).get('deleted') else 'Vigente','Horas periodo':round(a['people'].get(g,0),2),'Puestos y horas Toast':'; '.join(str(x['Puesto Toast'])+' '+str(x['Horas'])+' h' for x in roles),'Gusto':gm.name(emp) or 'Sin destino válido','Puestos Gusto':'; '.join(x['Puesto Gusto'] for x in guided.gusto_roles(emp)),'Seleccionable':g in candidates})
        if evidence: st.dataframe(evidence,hide_index=True)
        if previous:
            chosen,eid=json.loads(previous['target'])
            st.caption('Decisión guardada: '+(gm.toast_name(people.get(chosen,{})) or 'Registro no disponible')+' · '+(gm.name(roster.get(eid,{})) or 'Destino no disponible'))
        dest=st.selectbox('Empleado confirmado',[None,*candidates],format_func=lambda g:'Seleccionar empleado' if g is None else gm.toast_name(people[g])+' → '+gm.name(candidates[g][1])+' · '+str(candidates[g][1].get('employee_code') or ''),key=ref+'_dest')
        note=st.text_area('Motivo y evidencia de la identidad correcta',max_chars=300,key=ref+'_reason')
        checked=st.checkbox('Verifiqué el destinatario en el reparto original de Toast; no seleccioné únicamente por importe.',key=ref+'_check')
        if st.button('Guardar destinatario de esta fila',disabled=not dest or not checked or not actor.strip() or not note.strip(),key=ref+'_save',type='primary'):
            save(c,'tip_row',source,ex.canonical([dest,candidates[dest][0]]),note,actor)
        if previous and st.button('Retirar destinatario confirmado',disabled=not actor.strip(),key=ref+'_clear'):
            save(c,'tip_row_clear',source,'','Confirmación de fila retirada por el operador.',actor)
        if not candidates: st.warning('Ningún candidato tiene destino laboral válido. Corrige el vínculo o el reporte de origen.')
        st.caption('Después de guardar, calcula de nuevo. El puesto se valida con las reglas existentes.')
