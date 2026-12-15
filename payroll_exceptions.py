"""Scoped administrative follow-up and explicit ambiguous Tips Manager choices.
No external payment is certified by a note. No release gate is waived.
"""
import csv
import hashlib
import io
import json
import re
import zipfile
from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import UUID

STATUSES = {
    'external': 'Pendiente de corrección en Gusto',
    'review': 'Pendiente de revisión administrativa',
    'separate': 'Pago separado declarado — requiere verificación',
    'incorrect': 'Corrección solicitada en Toast',
    'rate': 'Tarifa revisada — verificar sistemas de origen',
}
KINDS = {'period_exception', 'period_exception_clear', 'tip_row', 'tip_row_clear'}
GROUPS = {k: 'tip_rows' if k.startswith('tip_row') else 'period_exceptions' for k in KINDS}
HEX = re.compile(r'[0-9a-f]{64}')
AMOUNTS = ('source_hours','held_hours','held_tips','held_premium','cash','non_cash','gratuity')


def canonical(v):
    return json.dumps(v, ensure_ascii=False, separators=(',', ':'), sort_keys=True, allow_nan=False)


def period_parts(period):
    p = [str(x) for x in period]
    if len(p) != 2 or date.fromisoformat(p[0]) > date.fromisoformat(p[1]):
        raise ValueError('Periodo inválido.')
    return p


def case_key(period, kind, subject):
    return canonical([*period_parts(period), kind, subject])


def row_key(period, digest, row, raw):
    # Exact input bytes (from the validated report) plus row content and index.
    values = [raw[k] for k in ('employee','job','hours','cash','non_cash','gratuity')]
    return canonical([*period_parts(period), digest, row, hashlib.sha256(canonical(values).encode()).hexdigest()])


def note_target(status, context):
    return canonical({'status':status,'amounts':{k:None if v is None else str(v) for k,v in context.items()}})


def note_details(target):
    value=json.loads(target)
    if set(value)!= {'status','amounts'} or value['status'] not in STATUSES or not isinstance(value['amounts'],dict) or not set(value['amounts'])<=set(AMOUNTS):
        raise ValueError('Seguimiento inválido.')
    for k,v in value['amounts'].items():
        if v is None: continue
        if not isinstance(v,str) or not Decimal(v).is_finite() or (k in ('source_hours','held_hours','held_premium') and Decimal(v)<0): raise ValueError('Importe inválido.')
    return value


def validated_change(d):
    kind = d['kind']; source = d['source']; target = d['target']
    try:
        if kind not in KINDS or not isinstance(d.get('reason'),str) or not d['reason'].strip() or len(d['reason'])>300: raise ValueError()
        p = json.loads(source)
        if canonical(p) != source or period_parts(p[:2]) != p[:2]: raise ValueError()
        if kind.startswith('tip_row'):
            if len(p)!=5 or not HEX.fullmatch(p[2]) or type(p[3]) is not int or p[3]<2 or not HEX.fullmatch(p[4]): raise ValueError()
            if kind=='tip_row':
                g,e=json.loads(target)
                if not isinstance(g,str) or not g or len(g)>120 or str(UUID(e))!=e: raise ValueError()
            elif target: raise ValueError()
        else:
            if len(p)!=4 or p[2] not in ('employee','tip_system') or not isinstance(p[3],str) or not p[3] or len(p[3])>600: raise ValueError()
            if kind=='period_exception': note_details(target)
            if kind=='period_exception_clear' and target: raise ValueError()
    except (TypeError, ValueError, KeyError, IndexError, AttributeError, InvalidOperation):
        raise ValueError('Resolución de periodo o destino inválido.') from None
    return d


def apply(state, d):
    validated_change(d)
    group = state.setdefault(GROUPS[d['kind']], {})
    if d['kind'].endswith('_clear'):
        group.pop(d['source'], None)
    else:
        group[d['source']] = dict(d)
    return state


def period_records(state, group, period):
    return {key:d for key,d in state.get(group,{}).items() if json.loads(key)[:2]==period_parts(period)}


def choose_tip(snapshot, company, period, row, raw, candidates, employees, guid, method):
    """Never overrides an unrelated identity, system account or current job authorization.
    Any invalid applicable decision holds the entire source row for review.
    """
    digest = snapshot.get('tip_report_digests',{}).get(company)
    if not digest: return guid, method
    key = row_key(period,digest,row,raw)
    d = snapshot.get('tip_rows',{}).get(company,{}).get(key)
    if not d: return guid, method
    try:
        validated_change(d)
        chosen, expected = json.loads(d['target'])
        employee = employees.get(chosen,{})
        if (d['kind']=='tip_row' and d['source']==key and chosen in candidates
            and (method=='nombre_ambiguo' or guid==chosen)
            and chosen in snapshot['verified'] and not employee.get('excluir')
            and not employee.get('pendiente') and employee.get('gusto_employee_id')
            and snapshot.get('identity_links',{}).get(chosen)==expected):
            return chosen,'nombre_confirmado_por_operador'
    except (ValueError, TypeError, KeyError):
        pass
    return None,'confirmacion_propina_no_vigente'


def review_zip(result, period):
    """Intentionally NOT Smart Import headers: human review only, never release."""
    import gusto_export as ge
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('LEER_NO_IMPORTAR.txt', 'SIMULACIÓN / REVISIÓN. NO IMPORTAR EN GUSTO.\nPeriodo: '+ ' a '.join(period_parts(period))+'\nPuede contener partidas pendientes; no representa una nómina aprobada. Encabezados alterados intencionalmente.\n')
        for c, rows in result['by_company'].items():
            stream=io.StringIO(); fields=['NO_IMPORTAR', *['revision_'+k for k in ge.GUSTO_COLUMNS]]
            writer=csv.writer(stream);writer.writerow(fields)
            def safe(value):
                if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@','\t','\r')): return "'"+value
                return value
            for r in rows:
                writer.writerow(['SIMULACION',*[safe(r.get(k,'')) if k in ('first_name','last_name','title','gusto_employee_id','personal_note') else r.get(k,'') for k in ge.GUSTO_COLUMNS]])
            z.writestr('NO_IMPORTAR_'+c+'.csv',stream.getvalue().encode('utf-8-sig'))
    return out.getvalue()
