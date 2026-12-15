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
    active_jobs={gm.text(t.get('guid')) for t in data['jobs'] if not t.get('deleted')}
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
        # Extra routing evidence is for the workspace only; the exclusive hour category is unchanged.
        if j not in active_jobs: flags=[*flags,'job_missing_catalog']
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


def needs_other_review(row):
    flags=row.get('flags',[])
    return (row['category'] in ('time','salaried','unchecked')
            or 'employee_missing_toast' in flags
            or (row['category']=='jobs' and 'job_missing_catalog' in flags))


def issue_counts(summary):
    rows=summary.get('rows',[])
    counts={k:sum(r['category']==k and not needs_other_review(r) for r in rows) for k in ('identity','jobs','wages')}
    counts['other']=sum(needs_other_review(r) for r in rows)
    return counts


def workflow_status(*, analyzed, tips_count, missing_reports, invalid_reports, result_current, blocked):
    """One next action, based on current inputs, never a declaration of payment."""
    if invalid_reports:
        return 'warning','Corrige los reportes de propinas en la pestaña 2.'
    if result_current:
        if blocked:
            return 'error','Exportación bloqueada · revisa el resultado en la pestaña 3 y resuelve los pendientes.'
        if missing_reports:
            return 'warning','Vista previa parcial · falta el reporte de otra sucursal. Revisa la pestaña 3.'
        return 'caption','Vista previa disponible · revisa la pestaña 3 antes de importar en Gusto.'
    if not analyzed:
        return 'info','Selecciona el periodo y pulsa Analizar periodo.'
    if not tips_count or missing_reports:
        return 'caption','Revisa las incidencias de la pestaña 1 y carga los reportes en la pestaña 2.'
    return 'caption','Revisa los pendientes y genera la vista previa en la pestaña 3.'


def style(st):
    st.markdown('''<style>
    .block-container {max-width: 1160px; padding-top: 2.1rem; padding-bottom: 2rem;}
    [data-testid="stSidebar"] {border-right:1px solid #e2e8f0;}
    [data-testid="stVerticalBlock"] {gap:.65rem;}
    [data-testid="stMetric"] {border:1px solid #e2e8f0; border-radius:10px;padding:10px 14px;}
    h1 {font-size:2rem!important; letter-spacing:-.035em; padding-bottom:0!important;}
    h3 {font-size:1.15rem!important; padding-top:.3rem!important;}
    .pay-card {border:1px solid #e2e8f0;border-left:4px solid var(--accent);border-radius:10px;padding:12px 14px;min-height:96px;background:#fff;}
    .pay-card small {font-size:.78rem;color:#475569;} .pay-card strong {display:block;font-size:1.55rem;line-height:1.35;color:#172b4d;font-variant-numeric:tabular-nums;}
    .pay-track {background:#e2e8f0;height:9px;border-radius:7px;overflow:hidden;display:flex;margin:5px 0;}
    .pay-flag {display:inline-block;border-radius:6px;padding:3px 9px;color:var(--fg);background:var(--bg);font-weight:650;font-size:.82rem;}
    [data-baseweb="tab-list"] {gap:1.2rem; border-bottom:1px solid #e2e8f0;}
    [data-baseweb="tab"] {font-weight:650; padding:12px 2px;}
    @media(max-width:760px) {.block-container {padding-left:1rem;padding-right:1rem;} [data-baseweb="tab-list"] {gap:.55rem;} [data-baseweb="tab"] {font-size:.83rem;}}
    </style>''',unsafe_allow_html=True)


def card(st,label,value,detail,accent):
    st.markdown(f'<div class="pay-card" style="--accent:{accent}"><small>{escape(label)}</small><strong>{escape(value)}</strong><small>{escape(detail)}</small></div>',unsafe_allow_html=True)


def flag(st,label,kind):
    fg,bg={'red':('#991b1b','#fee2e2'),'amber':('#92400e','#fef3c7'),'green':('#166534','#dcfce7'),'blue':('#1e40af','#dbeafe'),'purple':('#6b21a8','#f3e8ff'),'gray':('#334155','#e2e8f0')}[kind]
    st.markdown(f'<span class="pay-flag" style="--fg:{fg};--bg:{bg}">{escape(label)}</span>',unsafe_allow_html=True)


def overview(st,summaries,expected):
    if not summaries: return
    s=combine(list(summaries.values())); partial=len(summaries)!=expected
    flag(st,'ANÁLISIS PARCIAL' if partial else 'REQUIERE REVISIÓN' if s['rows'] else 'SIN ALERTAS PREVIAS', 'amber' if partial or s['rows'] else 'green')
    if partial: st.warning('Falta analizar una sucursal. Estos resultados son parciales.')
    cols=st.columns(3)
    vals=[('Horas registradas',f"{s['total']:,.2f}",f"{s['shifts']} turnos",'#2563eb'),('Casos por revisar',str(len(s['rows'])),'Incluye controles sin comparación','#b45309' if s['rows'] else '#15803d'),('Horas con alertas',f"{s['flagged']:,.2f}",f"{s['flagged']/s['total']:.1%} de las horas" if s['total']>0 else 'Sin horas registradas','#b91c1c' if s['flagged'] else '#15803d')]
    for col,v in zip(cols,vals):
        with col: card(st,*v)
    if s['total']>0:
        bars=''.join(f'<span style="background:{COLORS[k]};width:{max(0,s["hours"][k])/s["total"]*100:.6f}%"></span>' for k in CATEGORIES)
        st.markdown(f'<div class="pay-track">{bars}</div>',unsafe_allow_html=True)
        st.caption(f"{s['clear']/s['total']:.1%} de horas sin alertas previas · {s['unverified']:,.2f} h sin comparar · falta validación final")
