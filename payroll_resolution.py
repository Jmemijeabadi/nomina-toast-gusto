"""Guided review presentation only. No payment or mapping writes."""
import gusto_mapping as gm
import gusto_preflight as pf

PRIORITY={'identity':0,'jobs':1,'time':2,'wages':3,'unchecked':4,'salaried':5}
ACTIONS={
    'identity':('Vincular empleado','Confirma quién es esta persona en Gusto.'),
    'jobs':('Elegir puesto','Confirma el puesto autorizado para estas horas.'),
    'time':('Corregir marcaje','Corrige el turno en Toast y vuelve a analizar.'),
    'wages':('Verificar tarifa','Confirma la tarifa autorizada y corrige el sistema que corresponda.'),
    'unchecked':('Verificar datos','Comprueba los datos del empleado y del turno en los sistemas de origen.'),
    'salaried':('Revisar salario fijo','Verifica salario y clasificación; no conviertas automáticamente estas horas en salario por hora.'),
}

def primary(rows):
    return min((r['category'] for r in rows),key=lambda k:PRIORITY.get(k,99))

def ordered(queue, recommended=()):
    return sorted(queue,key=lambda x:(PRIORITY.get(primary(x[2]),99), 0 if (x[0],x[1]) in recommended else 1,-max(r['hours'] for r in x[2]),x[2][0]['name'].casefold(),x[0],x[1]))

def recommendations(data, legacy, analysis):
    # Reuse the existing bilateral recommendation logic, including occupancy and ties.
    return {r['suggested']['toast_id']:r for r in pf.reverse_queue(data,legacy,analysis)
            if r['status']=='recommended' and r['suggested']['toast_id'] in analysis['people']}

def identity_options(data, guid, legacy, analysis):
    people={gm.text(t.get('guid')):t for t in data['people'] if t.get('guid')}
    person=people.get(guid,{})
    roster=[x for x in data['roster'] if gm.active(x)]
    eff=data['effective']; payable={r['gusto_employee_id'] for r in eff['template']}
    occupied={v.get('gusto_employee_id') for k,v in eff['employees'].items() if k!=guid and v.get('gusto_employee_id')}
    reserved={v['target'] for k,v in data['state']['employees'].items() if k!=guid and v.get('kind')=='employee'}
    targets={x['uuid']:x for x in roster if gm.text(x.get('employee_code')) in payable and gm.text(x.get('employee_code')) not in occupied and x['uuid'] not in reserved}
    old=legacy.get(guid,{})
    ranked=gm.suggestions(person,roster,old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto','')) if person else []
    ranks={i:(score,why) for score,i,why in ranked if i in targets}
    recommendation=recommendations(data,legacy,analysis).get(guid)
    suggested=recommendation['gusto_id'] if recommendation and recommendation['gusto_id'] in targets else None
    invalid=[]
    for _,eid,why in ranked:
        if eid in targets: continue
        e=next((x for x in roster if x['uuid']==eid),None)
        if not e: continue
        code=gm.text(e.get('employee_code'))
        if code in occupied or eid in reserved:
            why_not='Ya está vinculado o reservado a otro registro de Toast.'
        else:
            causes=[r['Motivos'] for r in eff.get('issues',[]) if r.get('Código')==code and r.get('Empleado')==gm.name(e)]
            why_not='; '.join(causes) or 'No tiene una fila válida en la plantilla de Gusto.'
        invalid.append((gm.name(e),why,why_not))
    options=[None]+list(ranks)+sorted(set(targets)-set(ranks),key=lambda i:gm.name(targets[i]).casefold())
    return targets,ranks,options,suggested,invalid

def tip_action(reason):
    return {
        'nombre_ambiguo':'Verifica cuál registro de Toast corresponde al empleado. Corrige el nombre o los registros duplicados en origen; no elijas por importe.',
        'nombre_no_encontrado':'Comprueba el nombre del reporte contra el empleado de Toast. Corrige el origen y descarga el reporte nuevamente.',
        'vinculo_no_verificado':'Vincula la persona correcta en Incidencias o Directorio.',
        'puesto_sin_equivalencia':'Revisa el puesto de esta persona en Incidencias o Directorio.',
        'puesto_no_autorizado':'Verifica el puesto autorizado del empleado en Gusto; corrige el catálogo si corresponde.',
        'cuenta_sistema':'Consulta con el responsable a qué trabajador(es) corresponde el importe y corrige el reparto en Toast. No asignar a una persona al azar.',
        'registro_excluido':'Verifica por qué se excluyó el registro y corrige la correspondencia en Directorio si corresponde.',
    }.get(reason,'Revisa la fila del reporte y corrige los datos de origen antes de recalcular.')
