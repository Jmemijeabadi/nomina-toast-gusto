"""V4: explicit, company-scoped mapping decisions and dynamic active roster.
No writes to Gusto. No fuzzy suggestion is ever used as a payment mapping.
"""
from collections import Counter, defaultdict
from copy import deepcopy
import json
import re
import payroll_exceptions as ex
from gusto_client import GustoError, uuid
from gusto_export import norm, GUSTO_COLUMNS
from gusto_sync import title
from toast_payroll import is_usable_email


def text(v): return str(v or '').strip()
def name(e): return ' '.join(filter(None, (text(e.get('first_name')), text(e.get('last_name')))))
def toast_name(t): return ' '.join(filter(None, (text(t.get('firstName')), text(t.get('lastName')))))
def tokens(s): return set(re.findall(r"[^\W_]+", norm(s), flags=re.UNICODE))
def active(e): return e.get('terminated') is False and e.get('onboarding_status') in ('onboarding_completed','completed')


def suggestions(t, roster, legacy_code=''):
    """Rank for display only; never return a decision or persist email."""
    out = []
    n = tokens(toast_name(t))
    preferred = tokens(f"{text(t.get('chosenName'))} {text(t.get('lastName'))}") if t.get('chosenName') else set()
    mail = text(t.get('email')).casefold()
    for e in roster:
        if not active(e): continue
        reasons, score = [], 0
        code = text(e.get('employee_code'))
        if legacy_code and code == legacy_code: reasons.append('Código del mapa'); score += 100
        if mail and is_usable_email(mail) and mail in {text(e.get('email')).casefold(),text(e.get('work_email')).casefold()}:
            reasons.append('Correo coincide'); score += 80
        if code and code == text(t.get('externalEmployeeId')): reasons.append('Código externo coincide'); score += 60
        names = [tokens(name(e))]
        if e.get('preferred_first_name'):
            names.append(tokens(f"{e['preferred_first_name']} {text(e.get('last_name'))}"))
        if any(x and y and x == y for x in (n, preferred) for y in names):
            reasons.append('Nombre normalizado coincide'); score += 40
        elif any(len(x & y)>=2 and (x<=y or y<=x) for x in (n,preferred) for y in names):
            reasons.append('Nombre parcial'); score += 20
        if score: out.append((score, text(e['uuid']), ', '.join(reasons)))
    return sorted(out, key=lambda x:(-x[0],x[1]))


def employee_queue(data, worked=None, only_pending=True, include_archived=False):
    """Rows by stable Toast GUID; include deleted/absent records only if worked.
    None = no period data; an empty work index means known zero shifts.
    """
    present={text(t.get('guid')):t for t in data['people'] if t.get('guid')}
    rows=[]
    for r in data['effective']['status']:
        guid=r['GUID Toast']; t=present.get(guid); m=data['effective']['employees'][guid]
        hours=(worked or {}).get(guid,0)
        archived=not t or bool(t.get('deleted'))
        if archived and guid not in (worked or {}) and not include_archived: continue
        needs=bool(m.get('pendiente')) or (bool(m.get('excluir')) and guid in (worked or {}))
        if only_pending and not needs: continue
        rows.append({**r,'hours':hours if worked is not None else None,'needs_review':needs,'archived':archived})
    return sorted(rows,key=lambda r:(not r['needs_review'],-(r['hours'] or 0),r['Toast'].casefold(),r['GUID Toast']))


def preferred_candidate(candidates):
    """Preselect only a unique strong candidate with independent evidence.
    This is a UI hint, NEVER a saved decision or authorization.
    """
    if not candidates: return None
    score,eid,why=candidates[0]
    if score<100 or (len(candidates)>1 and score==candidates[1][0]): return None
    evidence=set(why.split(', '))
    if not evidence.intersection({'Nombre normalizado coincide','Nombre parcial'}): return None
    if not evidence.intersection({'Correo coincide','Código del mapa','Código externo coincide'}): return None
    return eid


def empty(): return {'employees':{}, 'jobs':{}}


def roster_index(roster, company_id):
    company_id = uuid(company_id)
    by_id, by_code = {}, defaultdict(list)
    for e in roster:
        if uuid(e.get('company_uuid')) != company_id: raise GustoError('Catálogo de otra empresa.')
        eid = uuid(e.get('uuid'))
        if eid in by_id: raise GustoError('UUID de empleado repetido.')
        by_id[eid]=e
        if text(e.get('employee_code')): by_code[text(e['employee_code'])].append(e)
    return by_id, by_code


def dynamic_template(roster, company_id):
    by_id, by_code = roster_index(roster,company_id)
    rows, issues = [], []
    for eid,e in by_id.items():
        code = text(e.get('employee_code')); jobs=e.get('jobs') or []
        titles = [title(j.get('title')) for j in jobs]
        try: ids = [uuid(j.get('uuid')) for j in jobs]
        except GustoError: ids=[]
        reasons=[]
        if not active(e): reasons.append('Empleado no activo')
        if not code: reasons.append('Código de empleado vacío')
        elif len(by_code[code])!=1: reasons.append('Código de empleado duplicado')
        if not jobs: reasons.append('Sin puestos')
        if not all(titles): reasons.append('Puesto sin título')
        if len(set(titles))!=len(titles): reasons.append('Títulos de puesto duplicados')
        if len(ids)!=len(jobs) or len(set(ids))!=len(ids): reasons.append('UUID de puesto inválido o duplicado')
        if sum(j.get('primary') is True for j in jobs)!=1: reasons.append('Debe existir un único puesto primario')
        if any(not isinstance(j.get('primary'),bool) for j in jobs): reasons.append('Indicador primario inválido')
        if not text(e.get('first_name')) or not text(e.get('last_name')): reasons.append('Nombre incompleto')
        if reasons:
            issues.append({'Empleado':name(e),'Código':code,'Estado':'Catálogo incompleto o ambiguo: no se genera fila','Motivos':', '.join(reasons)})
            continue
        for j in jobs:
            r = dict.fromkeys(GUSTO_COLUMNS,'')
            r.update(first_name=text(e['first_name']),last_name=text(e['last_name']),gusto_employee_id=code,
                     title=text(j['title'])+(' (Primary)' if j['primary'] else ''))
            rows.append(r)
    return rows,issues


def decision(kind, source, target, reason):
    if kind not in (*ex.KINDS,'employee','job','employee_exclusion','job_pending','employee_pending','individual_job','individual_job_pending') or not text(source) or not text(reason):
        raise GustoError('Decisión incompleta: se requiere motivo.')
    if len(text(reason))>300: raise GustoError('Motivo demasiado largo.')
    d={'kind':kind,'source':text(source),'target':text(target),'reason':text(reason)}
    if kind in ex.KINDS: ex.validated_change(d)
    return d


def apply_decision(state,d):
    out=deepcopy(state); kind=d['kind']; source=d['source']; target=d['target']
    if kind in ex.KINDS: return ex.apply(out,d)
    if kind.startswith('individual_job'):
        from gusto_audit_v7 import parse_key
        parse_key(source)
        if kind=='individual_job':
            eid,jid=json.loads(target); uuid(eid); uuid(jid)
        out.setdefault('individual_jobs',{})[source]=d
        return out
    group='employees' if kind.startswith('employee') else 'jobs'
    if kind=='employee':
        target=uuid(target)
        if any(k!=source and v['kind']=='employee' and v['target']==target for k,v in out[group].items()):
            raise GustoError('Ese UUID de Gusto ya está vinculado a otro registro Toast de esta empresa.')
    if kind=='job' and not target: raise GustoError('Puesto de destino vacío.')
    out[group][source]={**d,'target':target}
    return out


def effective(location, company_id, roster, toast_employees, toast_jobs, legacy_employees, legacy_jobs, legacy_template, state, identity_roster=None):
    """Effective engine snapshot. Stale/ambiguous links become pending, not guessed."""
    by_id, by_code=roster_index(roster,company_id)
    identity_index,_=roster_index(roster if identity_roster is None else identity_roster,company_id)
    identity_links={}
    rows,issues=dynamic_template(roster,company_id)
    payable={r['gusto_employee_id'] for r in rows}
    old_names=defaultdict(set)
    for r in legacy_template:
        old_names[text(r.get('gusto_employee_id'))].add((norm(r.get('first_name')),norm(r.get('last_name'))))
    overrides={}; verified=set(); status=[]; short=location['short']
    person_keys=Counter(m.get('person_key') for m in legacy_employees.values() if m.get('person_key'))
    # Keep historical person keys and cross-company decisions; no new joint-employer inference.
    records={text(t.get('guid')):t for t in toast_employees if text(t.get('guid'))}
    if len(records)!=sum(bool(text(t.get('guid'))) for t in toast_employees):
        raise GustoError('GUID de empleado Toast duplicado en catálogo.')
    for guid in set(records) | {g for g,m in legacy_employees.items() if m.get('toast_location')==short} | set(state['employees']):
        t=records.get(guid,{}); old=legacy_employees.get(guid,{})
        if old.get('toast_location') not in (None,'',short):
            raise GustoError('GUID Toast compartido o asociado a otra sucursal: revisión obligatoria.')
        m={**old,'toast_location':short,'toast_name':toast_name(t) or old.get('toast_name',''),
           'gusto_employee_id':'','pendiente':True,'excluir':False}
        d=state['employees'].get(guid); e=None; payee_conflict=False; label='Sin vínculo previo'
        if d and d['kind']=='employee_pending': label='Dejado pendiente por operador'
        elif old.get('pendiente'): label='Mapa previo pendiente de confirmación'
        if d and d['kind']=='employee':
            e=identity_index.get(d['target']); label='Confirmado en PostgreSQL' if e else 'UUID guardado no figura en catálogo Gusto'
            # A changed payee must not inherit a joint-employer confirmation silently.
            if (e and (old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto')) != text(e.get('employee_code'))
                    and old.get('person_key') and (old.get('persona_confirmada') or person_keys[old['person_key']]>1)):
                payee_conflict=True; label='Identidad confirmada · relación entre LLCs pendiente de revisar'
        elif d and d['kind']=='employee_exclusion':
            m['excluir']=True; m['pendiente']=False; label='Exclusión confirmada'
        elif not d and old.get('excluir'):
            m['excluir']=True; m['pendiente']=False; label='Exclusión del mapa base'
        elif not d and not old.get('pendiente') and old.get('gusto_employee_id'):
            code=text(old['gusto_employee_id']); matches=by_code[code]
            label='Código previo no figura en catálogo activo Gusto' if not matches else 'Código previo ambiguo en Gusto'
            if len(matches)==1:
                candidate=matches[0]
                toast_names=(tokens(toast_name(t)),tokens(f"{text(t.get('chosenName'))} {text(t.get('lastName'))}"))
                old_toast=tokens(old.get('toast_name',''))
                matches_toast=bool(t) and ((bool(old_toast) and old_toast in toast_names)
                    or (not old_toast and tokens(name(candidate)) in toast_names))
                template_match=old_names[code]=={(norm(candidate.get('first_name')),norm(candidate.get('last_name')))}
                if template_match and matches_toast:
                    e=candidate; label='Mapa previo revalidado por código y plantilla'
                elif not t: label='Registro previo no figura en catálogo Toast'
                elif not matches_toast: label='Nombre Toast cambió desde el mapa previo'
                else: label='Nombre Gusto no coincide con plantilla previa'
        if e:
            identity_links[guid]=e['uuid']
        if e and not payee_conflict and e['uuid'] in by_id and active(e) and text(e.get('employee_code')) in payable:
            m.update(gusto_employee_id=text(e['employee_code']),gusto_name=name(e),pendiente=False)
            if (d and d['kind']=='employee') or label=='Mapa previo revalidado por código y plantilla': verified.add(guid)
        elif e and not payee_conflict:
            label='Identidad confirmada · empleado no activo' if not active(e) else 'Identidad confirmada · catálogo laboral incompleto'
        m['nota']=d['reason'] if d else old.get('nota','')
        overrides[guid]=m
        status.append({'GUID Toast':guid,'Toast':m['toast_name'],'Código':m['gusto_employee_id'],'Estado':label})
    identity_counts=Counter(identity_links.values())
    counts=Counter(m['gusto_employee_id'] for m in overrides.values() if m['gusto_employee_id'])
    for r in status:
        g=r['GUID Toast']; m=overrides[g]
        if (g in identity_links and identity_counts[identity_links[g]]>1) or (m['gusto_employee_id'] and counts[m['gusto_employee_id']]>1):
            identity_links.pop(g,None)
            m.update(gusto_employee_id='',pendiente=True); verified.discard(g); r.update(Código='',Estado='Identidad o código duplicado: revisar')
    # Engine keys use exact destination title; ambiguous normalized Toast titles are held.
    destinations=defaultdict(set)
    for r in rows: destinations[title(r['title'])].add(r['title'].removesuffix(' (Primary)').strip())
    names=Counter(norm(j.get('title')) for j in toast_jobs if not j.get('deleted'))
    jobs={}; job_status=[]
    for j in toast_jobs:
        if j.get('deleted'): continue
        src=norm(j.get('title')); guid=text(j.get('guid')); d=state['jobs'].get(guid)
        dest=d['target'] if d and d['kind']=='job' else (legacy_jobs.get((short,src),'') if not d else '')
        candidates=destinations[title(dest)] if dest else set()
        if src and names[src]==1 and len(candidates)==1:
            jobs[(short,src)]=next(iter(candidates))
        label=('OK' if (short,src) in jobs else 'Título Toast vacío o duplicado' if not src or names[src]!=1
               else 'Sin equivalencia confirmada' if not dest else 'Destino Gusto ausente o ambiguo')
        job_status.append({'Puesto Toast':text(j.get('title')),'GUID':guid,'Destino':jobs.get((short,src),''),'Estado':label})
    linked={m['gusto_employee_id'] for m in overrides.values() if m['gusto_employee_id']}
    unlinked=[{'Empleado Gusto':name(e),'Código':text(e.get('employee_code')),'Estado':'Sin vínculo validado'} for e in by_id.values() if active(e) and text(e.get('employee_code')) not in linked]
    from gusto_audit_v7 import effective_bindings
    individual=effective_bindings(state,overrides,roster,toast_jobs,rows)
    return {'identity_links':identity_links,'individual_jobs':individual,'employees':overrides,'jobs':jobs,'template':rows,'status':status,'job_status':job_status,'issues':issues,'verified':verified,'unlinked':unlinked}


class MappingStore:
    """Encrypted per-company snapshot plus immutable-by-app append-only audit events.
    CAS revision prevents lost updates across Streamlit sessions.
    """
    def __init__(self,vault,environment,company_id,location_guid):
        self.vault=vault; self.scope=(environment,uuid(company_id),uuid(location_guid))
    def seal(self,data):
        return self.vault.cipher.encrypt(json.dumps({'scope':self.scope,'data':data},ensure_ascii=False).encode())
    def unseal(self,blob):
        try:
            r=json.loads(self.vault.cipher.decrypt(bytes(blob)))
            if tuple(r['scope'])!=self.scope: raise ValueError
            return r['data']
        except Exception: raise GustoError('No se pudo verificar el registro cifrado de mapeos.') from None
    def read(self):
        try:
            with self.vault.connect() as c, c.cursor() as cur:
                cur.execute('SELECT revision,ciphertext FROM public.payroll_mapping_state WHERE environment=%s AND company_uuid=%s AND toast_location_uuid=%s',self.scope)
                row=cur.fetchone()
            return (int(row[0]),self.unseal(row[1])) if row else (0,empty())
        except GustoError: raise
        except Exception: raise GustoError('No se pudo leer mapeos: ejecuta gusto_mapping_schema.sql y revisa permisos.') from None
    def save(self,revision,decisions,actor):
        actor=text(actor)
        if not actor or len(actor)>100 or not decisions: raise GustoError('Indica operador y decisión.')
        try:
            with self.vault.connect() as c, c.cursor() as cur:
                cur.execute('INSERT INTO public.payroll_mapping_state (environment,company_uuid,toast_location_uuid,revision,ciphertext) VALUES (%s,%s,%s,0,%s) ON CONFLICT DO NOTHING',(*self.scope,self.seal(empty())))
                cur.execute('SELECT revision,ciphertext FROM public.payroll_mapping_state WHERE environment=%s AND company_uuid=%s AND toast_location_uuid=%s FOR UPDATE',self.scope)
                current,blob=cur.fetchone()
                if current!=revision: raise GustoError('Otro operador modificó los mapeos. Actualiza el catálogo y revisa de nuevo.')
                before=self.unseal(blob); after=before
                for d in decisions: after=apply_decision(after,d)
                cur.execute('UPDATE public.payroll_mapping_state SET revision=%s,ciphertext=%s,updated_at=now() WHERE environment=%s AND company_uuid=%s AND toast_location_uuid=%s',(revision+1,self.seal(after),*self.scope))
                cur.execute('INSERT INTO public.payroll_mapping_audit (environment,company_uuid,toast_location_uuid,revision,ciphertext) VALUES (%s,%s,%s,%s,%s)',(*self.scope,revision+1,self.seal({'operator':actor,'decisions':decisions,'before':before})))
            return revision+1
        except GustoError: raise
        except Exception: raise GustoError('No se pudo guardar la decisión en PostgreSQL. Actualiza antes de repetir.') from None
    def history(self):
        try:
            with self.vault.connect() as c, c.cursor() as cur:
                cur.execute('SELECT revision,created_at,ciphertext FROM public.payroll_mapping_audit WHERE environment=%s AND company_uuid=%s AND toast_location_uuid=%s ORDER BY revision DESC LIMIT 30',self.scope)
                rows=cur.fetchall()
            out=[]
            for r,t,b in rows:
                event=self.unseal(b)
                for d in event['decisions']:
                    group=ex.GROUPS.get(d['kind']) or ('individual_jobs' if d['kind'].startswith('individual_job') else 'employees' if d['kind'].startswith('employee') else 'jobs')
                    previous=event['before'].get(group,{}).get(d['source'],{})
                    out.append({'Revisión':r,'UTC':str(t),'Operador (declarado)':event['operator'],
                        'Tipo':d['kind'],'Origen Toast':d['source'],'Destino':d['target'],
                        'Destino anterior':previous.get('target',''),'Motivo':d['reason']})
            return out
        except GustoError: raise
        except Exception: raise GustoError('No se pudo leer historial.') from None
