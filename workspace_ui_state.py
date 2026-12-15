"""UI helpers on session state, plus the per-session and app-wide limits of Desarrollo
password attempts. No external writes or payroll calculations."""
from datetime import datetime, timedelta
import hashlib
import hmac
import threading

DEV_TTL=timedelta(minutes=30)
CONNECTION_TTL=timedelta(minutes=15)
# Contraseña de Desarrollo, dos límites:
# - Por sesión: MAX_ATTEMPTS fallos dentro de LOCKOUT cierran esa sesión durante LOCKOUT.
#   Un error de dedo solo afecta a quien lo comete.
# - Para toda la app (todas las sesiones del proceso): APP_MAX_ATTEMPTS fallos dentro de
#   APP_LOCKOUT cierran Desarrollo a todos durante APP_LOCKOUT. Frena a quien prueba
#   contraseñas recargando la página o abriendo sesiones. Cualquier tope común se puede
#   forzar a propósito; por eso es alto, el aviso lo dice y reiniciar la app lo libera.
#   La defensa de fondo es una contraseña larga.
# Las sesiones que ya entraron a Desarrollo no se cierran por ninguno de los dos.
MAX_ATTEMPTS=5
LOCKOUT=timedelta(minutes=5)
APP_MAX_ATTEMPTS=15
APP_LOCKOUT=timedelta(minutes=15)
_ATTEMPTS={'failures':[],'until':None}
_ATTEMPTS_LOCK=threading.Lock()


def valid_password(password, app_password):
    """La de Desarrollo no puede ser la de la app ni solo diferir en mayúsculas o espacios."""
    if not (password and password.strip() and app_password):
        return False
    return not hmac.compare_digest(password.strip().casefold().encode(),app_password.strip().casefold().encode())


def lock(state):
    for k in ('development_auth','development_until','dev_login','dev_tool'):
        state.pop(k,None)


def lockout_scope(state,now,attempts=None):
    """'app' si Desarrollo está cerrado para todos, 'sesion' si solo para esta sesión, None si no."""
    shared=(_ATTEMPTS if attempts is None else attempts).get('until')
    if shared and now<shared: return 'app'
    until=state.get('development_lockout_until')
    if until and now<until: return 'sesion'
    return None


def locked_out(state,now,attempts=None):
    return lockout_scope(state,now,attempts) is not None


def _recent(times,now,window):
    # Una sesión viva puede traer otro formato de una versión anterior (un entero): se ignora.
    if not isinstance(times,list): return []
    return [t for t in times if isinstance(t,datetime) and now-t<window]


def authenticate(state, value, password, app_password, now, attempts=None):
    lock(state)
    attempts=_ATTEMPTS if attempts is None else attempts
    with _ATTEMPTS_LOCK:
        if locked_out(state,now,attempts):
            return False
        if not valid_password(password, app_password) or not hmac.compare_digest(value.encode(),password.encode()):
            mine=_recent(state.get('development_failures'),now,LOCKOUT)+[now]
            if len(mine)>=MAX_ATTEMPTS:
                state['development_lockout_until']=now+LOCKOUT; mine=[]
            state['development_failures']=mine
            shared=_recent(attempts.get('failures'),now,APP_LOCKOUT)+[now]
            if len(shared)>=APP_MAX_ATTEMPTS:
                attempts['until']=now+APP_LOCKOUT; shared=[]
            attempts['failures']=shared
            return False
    # Los fallos de la app no se borran al acertar: vencen solos tras APP_LOCKOUT.
    state.pop('development_failures',None); state.pop('development_lockout_until',None)
    state['development_auth']=hashlib.sha256(password.encode()).digest()
    state['development_until']=now+DEV_TTL
    return True


def unlocked(state,password,now):
    return bool(password and state.get('development_until') and now<state['development_until'] and hmac.compare_digest(state.get('development_auth',b''),hashlib.sha256(password.encode()).digest()))


def record(state,system,company,ok,now,scope,period=None):
    checks=state.setdefault('connection_checks',{}).setdefault(system,{})
    prev=checks.get(company,{})
    checks[company]={**prev,'ok':bool(ok),'attempt':now,'scope':scope}
    if ok:
        checks[company]['success']=now
        if period is not None:
            checks[company]['data_at']=now
            checks[company]['period']=tuple(map(str,period))


def connection_status(state,system,companies,now):
    checks=state.get('connection_checks',{}).get(system,{})
    entries=[checks.get(c,{}) for c in companies]
    successes=[e['success'] for e in entries if e.get('success')]
    # Timestamp is the oldest of the last successful company checks, only if all succeeded at least once.
    last=min(successes) if len(successes)==len(entries) and successes else None
    if not any(entries): return 'Sin verificar',last
    if not all(e.get('ok') for e in entries): return 'Consulta pendiente',last
    if not last or now-last>CONNECTION_TTL: return 'No actualizado',last
    return 'Conectado',last


def public_checks(state):
    return {system:{c:{k:v.isoformat() if hasattr(v,'isoformat') else v for k,v in data.items()} for c,data in entries.items()} for system,entries in state.get('connection_checks',{}).items()}


def action_cases(found,result,gm,delivery):
    """Only actual unplaced obligations or unlinked workers, not advisory wage flags."""
    cases={}
    shift_company={s.get('toast_guid'):c for c,ss in result.get('gusto_shift_snapshot',{}).items() for s in ss}
    def add_person(c,g):
        if c not in found or not g: return False
        _,d,a,_,summary=found[c]
        person=next((p for p in d['people'] if gm.text(p.get('guid'))==g),None)
        if person is None: return False
        e=d['effective']; linked=e.get('identity_links',{}).get(g)
        code=e['employees'].get(g,{}).get('gusto_employee_id')
        jobs={r['job'] for r in summary['rows'] if r['person']==g and r['category']=='jobs'}
        # "Revisar puesto" solo cuando el análisis marcó un puesto; si no, el motivo de la
        # partida retenida (que se muestra en la tarjeta) dice qué falta.
        action='Vincular empleado' if not linked else 'Completar perfil en Gusto' if not code else 'Revisar puesto' if jobs else 'Revisar destino'
        if linked and code and not jobs:
            jobs={s['toast_job_id'] for s in a['shifts'] if s['toast_id']==g}
        key=('person',c,g)
        if key not in cases:
            # held y tip_rows dicen qué partidas cubre el pendiente: con eso payroll_casos
            # comprueba qué mensajes técnicos de bloqueo solo repiten los casos.
            cases[key]={'kind':'person','company':c,'person':g,'jobs':jobs,'hours':0,'tips':0,'premium':0,'held':[],'tip_rows':[],'reasons':[],'label':action+' · '+gm.toast_name(person)+' · '+('Plaza Bonita' if 'bonita' in c else 'Gaslamp')}
        return True
    for h in result.get('held_back',[]):
        if delivery.number(h.get('horas')) or delivery.number(h.get('prima')):
            g=h.get('toast_guid'); c=shift_company.get(g)
            if c is None: c=next((cc for cc,(_,d,_,_,_) in found.items() if any(gm.text(t.get('guid'))==g for t in d['people'])),None)
            if add_person(c,g):
                case=cases['person',c,g]; case['hours']+=float(delivery.number(h.get('horas'))); case['premium']+=float(delivery.number(h.get('prima')))
                case['held'].append(h.get('clave'))
                motivo=str(h.get('motivo') or '').strip()
                if motivo and motivo[:1].upper()+motivo[1:] not in case['reasons']: case['reasons'].append(motivo[:1].upper()+motivo[1:])
    for c,(_,d,a,_,_) in found.items():
        for s in a['shifts']:
            g=s['toast_id']
            if s.get('hours',0)>0 and g not in d['effective'].get('identity_links',{}): add_person(c,g)
            if s.get('open'):
                person=next((p for p in d['people'] if gm.text(p.get('guid'))==g),{})
                name=gm.toast_name(person) or 'Empleado sin identificar'
                cases['time',c,g,s['date']]={'kind':'time','company':c,'name':name,'date':s['date'],'label':'Cerrar turno en Toast · '+name+' · '+str(s['date'])}
    for r in delivery.pending_tips(result):
        c=r['company']; g=r.get('toast_guid')
        if r['reason'] not in ('nombre_ambiguo','confirmacion_propina_no_vigente','cuenta_sistema'):
            # If a person needs linking or lacks an eligible profile, use the same action card.
            g=g or (r['candidates'][0] if len(r.get('candidates',[]))==1 else None)
            if g and c in found:
                e=found[c][1]['effective']
                if (not e['employees'].get(g,{}).get('gusto_employee_id') or r['reason'] in ('puesto_sin_equivalencia','puesto_no_autorizado')) and add_person(c,g):
                    case=cases['person',c,g]; case['tips']+=float(delivery.number(r['total'])); case['tip_rows'].append((c,r['row']))
                    if r['reason'] in ('puesto_sin_equivalencia','puesto_no_autorizado'):
                        case['jobs'].update(gm.text(j.get('guid')) for j in found[c][1]['jobs'] if not j.get('deleted') and gm.title(j.get('title'))==gm.title(r['job']))
                    continue
        cases[('tip',c,r['row'])]={'kind':'tip','company':c,'row':r,'label':'Revisar propinas · '+r['employee']+' · $'+f"{r['total']:,.2f}"}
    return cases


def period_read_times(state,companies,period):
    target=tuple(map(str,period)); out={}
    for system in ('Toast','Gusto'):
        entries=state.get('connection_checks',{}).get(system,{})
        values=[entries.get(c,{}).get('data_at') if entries.get(c,{}).get('period')==target else None for c in companies]
        out[system]=min(values) if values and all(values) else None
    return out


def run_read_times(result,companies):
    def stamp(value):
        try:
            v=value if isinstance(value,datetime) else datetime.fromisoformat(value)
            return v if v.tzinfo is not None else None
        except (TypeError,ValueError): return None
    toast=stamp(result.get('toast_leido_en')) if set(companies)<=set(result.get('by_company',{})) and not result.get('companias_sin_procesar') else None
    audits=result.get('gusto_run_audit',{})
    dates=[stamp(audits.get(c,{}).get('time')) if not audits.get(c,{}).get('error') else None for c in companies]
    return {'Toast':toast,'Gusto':min(dates) if dates and all(dates) else None}
