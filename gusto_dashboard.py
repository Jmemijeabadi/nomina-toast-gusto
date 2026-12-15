"""V8 dashboard: exclusive shift coverage, actionable flags, read-only evidence.
No database or Gusto writes in this module. All resolution uses existing handlers.
"""
from decimal import Decimal
from html import escape
import gusto_mapping as gm
import gusto_preflight as pf
import gusto_audit_v7 as av

CATEGORIES = ('identity','jobs','wages','time','salaried','unchecked','clear')
LABELS = {'identity':'Identidad','jobs':'Puestos','wages':'Salarios','time':'Marcajes','salaried':'Asalariados sin comparar','unchecked':'Sin verificar','clear':'Sin incidencias detectadas'}
COLORS = {'identity':'#b45309','jobs':'#c2410c','wages':'#b91c1c','time':'#b91c1c','salaried':'#64748b','unchecked':'#64748b','clear':'#15803d'}


def summarize(data, analysis):
    """One exclusive category per shift, plus all issue flags. No double counting."""
    issues={r['shift_index']:r['reasons'] for r in pf.period_issues(data,analysis)}
    salaries={r['shift_index']:r for r in av.salary_audit(data,analysis)}
    hours={k:0.0 for k in CATEGORIES}; groups={}; net=Decimal(0); absolute=Decimal(0)
    names={gm.text(t.get('guid')):gm.toast_name(t) for t in data['people']}
    jobs={gm.text(t.get('guid')):gm.text(t.get('title')) for t in data['jobs']}
    for i,r in enumerate(analysis['shifts']):
        g,j=r['toast_id'],r['toast_job_id']; h=float(r['hours']); flags=issues.get(i,[]); rate=salaries.get(i,{})
        categories=[]
        if any(x.startswith('employee_') for x in flags): categories.append('identity')
        if any(x.startswith('job_') for x in flags) and 'identity' not in categories: categories.append('jobs')
        if 'open_shift' in flags: categories.append('time')
        status=rate.get('Estado')
        if status and status!='OK' and status!='Identidad o puesto sin verificar' and status!='Turno abierto: revisar': categories.append('wages')
        if not categories:
            categories=['salaried' if r.get('salaried') else 'clear' if status=='OK' else 'unchecked']
        primary=categories[0]; hours[primary]+=h
        for k in categories:
            if k=='clear': continue
            # One identity issue per employee, role and wage issues per job / rate pair.
            key=(k,g,'' if k=='identity' else j, str(rate.get('Tarifa Toast')) if k=='wages' else '', str(rate.get('Tarifa Gusto')) if k=='wages' else '', status if k=='wages' else '')
            item=groups.setdefault(key,dict(category=k,person=g,job=j,name=names.get(g,'Registro sin catálogo'),title=jobs.get(j,'Puesto desconocido'),hours=0.0,shifts=0,flags=set(),toast_rate=rate.get('Tarifa Toast'),gusto_rate=rate.get('Tarifa Gusto'),impact=Decimal(0)))
            item['hours']+=h; item['shifts']+=1; item['flags'].update(flags)
            if k=='wages':
                item['flags'].add(status)
                if status=='Diferencia salarial' and rate.get('Diferencia USD/h') is not None:
                    delta=Decimal(str(h))*Decimal(rate['Diferencia USD/h']); item['impact']+=delta; net+=delta; absolute+=abs(delta)
    rows=[{**r,'flags':sorted(r['flags']),'impact':float(r['impact'])} for r in groups.values()]
    rows.sort(key=lambda r:(CATEGORIES.index(r['category']),-r['hours'],r['name']))
    return dict(hours=hours,total=sum(hours.values()),flagged=sum(hours[k] for k in ('identity','jobs','wages','time')),unverified=hours['salaried']+hours['unchecked'],clear=hours['clear'],net=float(net),absolute=float(absolute),rows=rows,shifts=len(analysis['shifts']),people=len(analysis['people']))


def combine(summaries):
    return dict(hours={k:sum(s['hours'][k] for s in summaries) for k in CATEGORIES},**{k:sum(s[k] for s in summaries) for k in ('total','flagged','unverified','clear','net','absolute','shifts','people')},rows=[r for s in summaries for r in s['rows']])


def historical_candidates(t, roster, legacy_code=''):
    """Rank inactive records solely for investigation, never for mapping."""
    inactive=[e for e in roster if not gm.active(e)]
    byid={e['uuid']:e for e in inactive}
    # Use the same evidence rules, not the same eligibility rules.
    ranked=gm.suggestions(t,[{**e,'terminated':False,'onboarding_status':'onboarding_completed'} for e in inactive],legacy_code)
    return [(score,byid[eid],why) for score,eid,why in ranked if score>=40]


def catalog_changes(previous, current):
    """Compare observations in the same session/scope; not employment effective dates."""
    if not previous or previous.get('scope')!=current.get('scope') or 'historical' not in previous or 'historical' not in current:
        return None
    def index(d):
        return {e['uuid']:e for e in d['roster']+d['historical']}
    before,after=index(previous),index(current)
    active_before={k for k,e in before.items() if gm.active(e)}; active_after={k for k,e in after.items() if gm.active(e)}
    def jobs(e):
        return {j.get('uuid'):(j.get('title'),j.get('rate'),j.get('payment_unit'),j.get('current_compensation_uuid')) for j in e.get('jobs',[])}
    return {'new_records':len(after.keys()-before.keys()),'missing_records':len(before.keys()-after.keys()),
            'newly_active':len(active_after-active_before),'no_longer_active':len(active_before-active_after),
            'changed_jobs_or_rates':sum(jobs(before[k])!=jobs(after[k]) for k in active_before&active_after)}


def style(st):
    st.markdown('''<style>
    .block-container {max-width: 1440px; padding-top: 2rem; padding-bottom: 3rem;}
    [data-testid="stSidebar"] {border-right:1px solid #94a3b833;}
    [data-testid="stMetric"] {border:1px solid #94a3b844; border-radius:12px;padding:12px 16px;}
    .pay-card {border:1px solid #94a3b855;border-left:5px solid var(--accent);border-radius:12px;padding:14px 16px;min-height:106px;margin-bottom:8px;}
    .pay-card small {font-size:.8rem;opacity:.85;} .pay-card strong {display:block;font-size:1.65rem;line-height:1.4; font-variant-numeric:tabular-nums;}
    .pay-track {background:#94a3b833;height:12px;border-radius:7px;overflow:hidden;display:flex;margin:8px 0;}
    .pay-flag {display:inline-block;border-radius:6px;padding:3px 9px;color:var(--fg);background:var(--bg);font-weight:650;font-size:.82rem;}
    </style>''',unsafe_allow_html=True)


def card(st,label,value,detail,accent):
    st.markdown(f'<div class="pay-card" style="--accent:{accent}"><small>{escape(label)}</small><strong>{escape(value)}</strong><small>{escape(detail)}</small></div>',unsafe_allow_html=True)


def flag(st,label,kind):
    fg,bg={'red':('#991b1b','#fee2e2'),'amber':('#92400e','#fef3c7'),'green':('#166534','#dcfce7'),'blue':('#1e40af','#dbeafe'),'purple':('#6b21a8','#f3e8ff'),'gray':('#334155','#e2e8f0')}[kind]
    st.markdown(f'<span class="pay-flag" style="--fg:{fg};--bg:{bg}">{escape(label)}</span>',unsafe_allow_html=True)


def overview(st,summaries,expected):
    if not summaries:
        flag(st,'SIN ANALIZAR','gray'); st.info('Selecciona el periodo y pulsa Analizar ambas empresas.'); return
    s=combine(list(summaries.values())); partial=len(summaries)!=expected
    flag(st,'ANÁLISIS PARCIAL' if partial else 'REQUIERE REVISIÓN' if s['rows'] else 'SIN INCIDENCIAS PREVIAS', 'amber' if partial or s['rows'] else 'green')
    if partial: st.warning('No hay análisis vigente de todas las sucursales; estos totales son parciales.')
    cols=st.columns(5)
    vals=[('Horas Toast',f"{s['total']:,.2f}",f"{s['shifts']} turnos",'#2563eb'),('Horas con alertas',f"{s['flagged']:,.2f}",'Identidad, puestos, salarios y marcajes','#b91c1c'),('Identidades por revisar',str(sum(r['category']=='identity' for r in s['rows'])),'Con actividad en el periodo','#b45309'),('Impacto base neto',f"${s['net']:,.2f}",f"Absoluto: ${s['absolute']:,.2f} USD",'#b91c1c'),('Cobertura previa',f"{s['clear']/s['total']:.1%}" if s['total']>0 else '—','Horas sin incidencias detectadas','#15803d')]
    for col,v in zip(cols,vals):
        with col: card(st,*v)
    if s['total']>0:
        bars=''.join(f'<span style="background:{COLORS[k]};width:{max(0,s["hours"][k])/s["total"]*100:.6f}%"></span>' for k in CATEGORIES)
        st.markdown(f'<div class="pay-track">{bars}</div>',unsafe_allow_html=True)
    st.caption(' · '.join(f'{LABELS[k]}: {s["hours"][k]:,.2f} h' for k in CATEGORIES if s['hours'][k]))
    st.caption(' · '.join(f"{LABELS[k]}: {sum(r['category']==k for r in s['rows'])} incidencias" for k in ('identity','jobs','wages','time')))
    st.caption('Impacto base = (Gusto − Toast) × horas comparables, sin OT, impuestos ni primas. Cobertura previa no certifica la nómina ni incluye Tips Manager.')
