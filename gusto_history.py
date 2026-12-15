"""Read-only historical evidence; never prepares, updates or submits payroll."""
from decimal import Decimal, InvalidOperation
from gusto_client import GustoError, uuid
from gusto_debug import job_title


def numeric(value):
    try:
        n = Decimal(str(value))
        if not n.is_finite(): raise ValueError()
        return str(n)
    except (InvalidOperation, ValueError, TypeError):
        raise GustoError('Importe u horas históricas inválidos o ausentes.') from None


def read_processed(client, period, state, company, aliases):
    if state.get('state') != 'processed' or not state.get('payroll_id'):
        raise GustoError('Selecciona una nómina regular procesada e identificada.')
    pid = uuid(state['payroll_id'])
    data = client.payroll_show_all(pid)
    pp = data.get('pay_period') or {}
    if (uuid(data.get('uuid') or data.get('payroll_uuid')) != pid
        or uuid(data.get('company_uuid')) != uuid(client.company_uuid)
        or data.get('processed') is not True
        or data.get('off_cycle') is True or data.get('external') is True
        or (pp.get('start_date'), pp.get('end_date')) != tuple(map(str, period))
        or str(data.get('check_date')) != str(state.get('check'))):
        raise GustoError('El detalle no coincide con empresa, periodo y nómina procesada.')
    entries = data.get('employee_compensations')
    if not isinstance(entries, list) or not entries:
        raise GustoError('Gusto no devolvió detalle por empleado; revisa permisos y versión de API.')
    # The CLI rejects envelope.next, but an API may paginate inside the object.
    # Do not certify completeness from a page count alone.
    seen=set(); rows=[]; employees=[]
    for e in entries:
        if not isinstance(e,dict): raise GustoError('Compensación histórica inválida.')
        eid=uuid(e.get('employee_uuid'))
        if eid in seen: raise GustoError('Empleado duplicado en el detalle histórico.')
        seen.add(eid); alias=aliases.id(company,'gusto',eid)
        excluded=e.get('excluded') if isinstance(e.get('excluded'),bool) else None
        employees.append({'employee':alias,'excluded':excluded})
        for group,key in (('hourly_compensations','hours'),('fixed_compensations','amount'),('paid_time_off','hours')):
            records=e.get(group)
            if group=='paid_time_off' and records is None: continue
            if not isinstance(records,list): raise GustoError('Detalle histórico incompleto de horas o compensaciones fijas.')
            for r in records:
                if not isinstance(r,dict) or not r.get('name'): raise GustoError('Concepto histórico sin identificar.')
                job=uuid(r['job_uuid']) if r.get('job_uuid') else None
                row={'employee':alias,'job':aliases.id(company,'gusto_job',job),'group':group,
                     'concept':job_title(r['name']),'excluded':excluded,key:numeric(r.get(key))}
                if group=='hourly_compensations' and r.get('rate') is not None: row['rate']=numeric(r['rate'])
                if group=='hourly_compensations' and r.get('amount') is not None: row['amount']=numeric(r['amount'])
                rows.append(row)
    totals=data.get('totals')
    allowed=('gross_pay','net_pay','gross_earnings','total_hours','paycheck_tips','cash_tips','total_payroll')
    safe_totals={k:numeric(totals[k]) for k in allowed if isinstance(totals,dict) and totals.get(k) is not None}
    return {'company':company,'period':list(map(str,period)), 'payroll':aliases.id(company,'payroll',pid),
            'check_date':str(state['check']),'employee_count':len(employees),'employees':employees,'concepts':rows,
            'totals':safe_totals,'pagination':data.get('_history_pagination'), 'completeness':'pages_traversed' if data.get('_history_pagination') else 'not_certified','purpose':'historical_read_only'}
