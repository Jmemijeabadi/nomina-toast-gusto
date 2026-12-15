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
    """Identity selection is company-scoped; payroll eligibility is separate."""
    people={gm.text(t.get('guid')):t for t in data['people'] if t.get('guid')}
    person=people.get(guid,{})
    roster=data['roster']+data.get('historical',[])
    eff=data['effective']
    occupied={v for k,v in eff.get('identity_links',{}).items() if k!=guid}
    reserved={v['target'] for k,v in data['state']['employees'].items() if k!=guid and v.get('kind')=='employee'}
    targets={x['uuid']:x for x in roster if x['uuid'] not in occupied|reserved}
    # Search the full roster for identity evidence, without granting payment eligibility.
    evidence_roster=[{**x,'terminated':False,'onboarding_status':'onboarding_completed'} for x in roster]
    def rank(g,t):
        old=legacy.get(g,{})
        return gm.suggestions(t,evidence_roster,old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto',''))
    ranked=rank(guid,person) if person else []
    ranks={i:(score,why) for score,i,why in ranked if i in targets}
    suggested=gm.preferred_candidate(ranked)
    if suggested not in targets: suggested=None
    if suggested:
        score=ranks[suggested][0]
        for g,t in people.items():
            if g==guid or (t.get('deleted') and g not in analysis['people']): continue
            if any(i==suggested and points>=score for points,i,_ in rank(g,t)):
                suggested=None; break
    invalid=[(gm.name(x),why,'Ya está vinculado o reservado a otro registro de Toast.') for _,eid,why in ranked if eid not in targets for x in roster if x['uuid']==eid]
    options=[None]+list(ranks)+sorted(set(targets)-set(ranks),key=lambda i:gm.name(targets[i]).casefold())
    return targets,ranks,options,suggested,invalid


def worked_roles(data, analysis, guid):
    """Show actual Toast jobs and rates observed during the selected period."""
    names={gm.text(j.get('guid')):gm.text(j.get('title')) for j in data['jobs']}
    groups={}
    for r in analysis['shifts']:
        if r['toast_id']!=guid: continue
        key=(r['toast_job_id'],r.get('rate'))
        groups[key]=groups.get(key,0)+float(r['hours'])
    rows=[{'Puesto Toast':names.get(j) or 'Sin puesto identificado','Tarifa Toast':str(rate) if rate is not None else 'Sin tarifa','Horas':round(h,2),'Origen':'Turnos del periodo'} for (j,rate),h in groups.items()]
    t=next((t for t in data['people'] if gm.text(t.get('guid'))==guid),{})
    registered={gm.text(ref.get('guid')) for ref in t.get('jobReferences') or [] if isinstance(ref,dict) and ref.get('guid')}
    for j in sorted(registered-{j for j,_ in groups}):
        rows.append({'Puesto Toast':names.get(j) or 'Sin puesto identificado','Tarifa Toast':'Sin tarifa observada','Horas':0.0,'Origen':'Asignado en Toast, sin turnos'})
    return rows


def gusto_roles(employee):
    return [{'Puesto Gusto':gm.text(j.get('title')) or 'Sin título','Tarifa Gusto':str(j['rate']) if j.get('rate') not in (None,'') else 'Sin tarifa','Unidad':j.get('payment_unit') or 'Sin unidad','Principal':'Sí' if j.get('primary') else 'No'} for j in employee.get('jobs',[]) or []]


def job_options(data, employee):
    """Only exact employee-owned UUIDs represented by the current template."""
    code=gm.text(employee.get('employee_code'))
    allowed={gm.title(r['title']) for r in data['effective']['template'] if r['gusto_employee_id']==code}
    return {j['uuid']:j for j in employee.get('jobs',[]) if gm.title(j.get('title')) and gm.title(j.get('title')) in allowed} if code and gm.active(employee) else {}


def tip_action(reason):
    return {
        'nombre_ambiguo':'Confirma el destinatario exacto con evidencia del reparto de Toast en su tarjeta de Preparar nómina (en Desarrollo: Revisar y exportar → Resolver pendientes); no elijas por importe.',
        'confirmacion_propina_no_vigente':'Revisa o retira el destinatario guardado; el vínculo ya no es válido.',
        'nombre_no_encontrado':'Comprueba el nombre del reporte contra el empleado de Toast. Corrige el origen y descarga el reporte nuevamente.',
        'vinculo_no_verificado':'Vincula la persona correcta en Incidencias o Directorio.',
        'puesto_sin_equivalencia':'Revisa el puesto de esta persona en Incidencias o Directorio.',
        'puesto_no_autorizado':'Verifica el puesto autorizado del empleado en Gusto; corrige el catálogo si corresponde.',
        'cuenta_sistema':'Consulta con el responsable a qué trabajador(es) corresponde el importe y corrige el reparto en Toast. No asignar a una persona al azar.',
        'registro_excluido':'Verifica por qué se excluyó el registro y corrige la correspondencia en Directorio si corresponde.',
    }.get(reason,'Revisa la fila del reporte y corrige los datos de origen antes de recalcular.')


def action_for(data, guid, rows):
    if guid in data['effective'].get('identity_links',{}) and not data['effective']['employees'].get(guid,{}).get('gusto_employee_id'):
        return 'Completar perfil en Gusto','Identidad confirmada. Falta un destino laboral válido para incluir estas partidas en el CSV.'
    return ACTIONS[primary(rows)]
