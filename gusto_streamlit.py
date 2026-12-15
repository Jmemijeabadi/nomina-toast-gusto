"""Panel opcional de Gusto; sólo se invoca después del acceso de app.py."""
import os
from uuid import uuid4
import streamlit as st
from gusto_client import GustoClient, GustoError, cli_binary
from datetime import date, timedelta, datetime, timezone
import gusto_reconcile as reconcile
import toast_payroll
import gusto_export
from gusto_vault import Vault
from gusto_sync import (audit, target_rows, select_payroll, plan, verify, fingerprint,
                        amount, FIELDS, UNSUPPORTED)

COMPANIES = {'tacos-franc-bonita-llc': 'BONITA', 'tacos-franc-gaslamp-llc': 'GASLAMP'}


def setting(key, default=''):
    try:
        return st.secrets.get(key, os.environ.get(key, default))
    except Exception:
        return os.environ.get(key, default)


def client(company):
    env = str(setting('GUSTO_ENVIRONMENT', 'sandbox'))
    suffix = COMPANIES[company]
    company_id = str(setting(f'GUSTO_COMPANY_UUID_{suffix}')).strip()
    other = next(x for x in COMPANIES.values() if x != suffix)
    other_id = str(setting(f'GUSTO_COMPANY_UUID_{other}')).strip()
    if company_id and company_id.lower() == other_id.lower():
        raise GustoError('Bonita y Gaslamp no pueden usar el mismo company_uuid.')
    vault = Vault(setting('GUSTO_DATABASE_URL'), setting('GUSTO_VAULT_KEY'))
    return GustoClient(cli_binary(str(setting('GUSTO_CLI_PATH')), str(setting('GUSTO_CLI_SHA256'))),
                       company_id, environment=env, vault=vault)


def configured():
    return bool(setting('GUSTO_DATABASE_URL') and setting('GUSTO_VAULT_KEY'))


def calendar_panel():
    """Read-only connection check before processing. Never replace dates silently."""
    if not configured():
        st.caption('Gusto no configurado: calendario local y CSV disponibles.')
        return
    with st.expander('Gusto — conexión y calendario oficial', expanded=False):
        st.caption('Sólo lectura. Las sesiones OAuth se renuevan y guardan en PostgreSQL. Los empleados inactivos requieren revisión por separado.')
        if st.button('Consultar ambas empresas en Gusto', key='gusto_calendar_query'):
            st.session_state.pop('gusto_calendar_result', None)
            summaries, calendars = [], []
            today = date.today()
            for company, suffix in COMPANIES.items():
                try:
                    with st.spinner(f'Consultando {suffix}…'):
                        c = client(company)
                        employees = c.employees()
                        periods = c.pay_periods(today - timedelta(days=90), today + timedelta(days=60))
                        payrolls = c.payrolls(today - timedelta(days=90), today + timedelta(days=60), status='processed,unprocessed')
                    summaries.append({'Empresa':suffix, 'Empleados activos':len(employees),
                                      'Puestos':sum(len(e['jobs']) for e in employees), 'Conexión':'OK'})
                    for row in periods:
                        pair = (row.get('start_date'),row.get('end_date'))
                        matching = [p for p in payrolls if (p.get('pay_period',{}).get('start_date'),p.get('pay_period',{}).get('end_date')) == pair]
                        payroll = matching[0] if len(matching)==1 else {}
                        calendars.append({'Empresa':suffix,'Inicio':pair[0],'Fin':pair[1],
                                          'Cheque':payroll.get('check_date'),
                                          'Estado':('Procesada' if payroll.get('processed') is True else 'Pendiente' if payroll.get('processed') is False else 'No identificada / ambigua')})
                except Exception as exc:
                    summaries.append({'Empresa':suffix,'Conexión':str(exc) if isinstance(exc,GustoError) else 'Error de consulta'})
            st.session_state['gusto_calendar_result'] = (summaries,calendars)
            st.session_state['gusto_calendar_time'] = datetime.now(timezone.utc)
            st.session_state['gusto_calendar_identity'] = connection_identity()
        if 'gusto_calendar_result' in st.session_state:
            summaries, calendars = st.session_state['gusto_calendar_result']
            st.dataframe(summaries,hide_index=True)
            if calendars:
                st.dataframe(calendars,hide_index=True)
                st.caption('Calendario oficial de consulta: puedes seleccionar un periodo cerrado común a ambas empresas en el paso 1. No prepara nóminas.')


def connection_identity():
    return (str(setting('GUSTO_ENVIRONMENT', 'sandbox')),
            *(str(setting(f'GUSTO_COMPANY_UUID_{suffix}')) for suffix in COMPANIES.values()))


def official_options(closed):
    if not configured() or st.session_state.get('gusto_calendar_identity') != connection_identity():
        return []
    when = st.session_state.get('gusto_calendar_time')
    if not when or datetime.now(timezone.utc) - when > timedelta(minutes=30):
        return []
    summaries, calendars = st.session_state.get('gusto_calendar_result', ([], []))
    if len(summaries) != len(COMPANIES) or any(r.get('Conexión') != 'OK' for r in summaries):
        return []
    return reconcile.common_periods(calendars, list(COMPANIES.values()), closed)


def catalog_panel(toast, locations):
    if not configured():
        return
    with st.expander('Conciliación de catálogo — empleados y puestos Toast / Gusto', expanded=False):
        st.caption('Consulta en vivo y compara con los mapas y plantillas actuales. No confirma identidades por nombre ni modifica archivos. Un activo de Gusto sin correspondencia puede ser un alta, un cambio de nombre o un registro no mapeado; no se interpreta como baja.')
        try:
            config = fingerprint([connection_identity(), toast_payroll.load_employee_map(),
                                  sorted((str(k),v) for k,v in gusto_export.confirmed_job_map().items()),
                                  [(l['guid'], l['company'], gusto_export.load_template(l['template']))
                                   for l in locations if l['configured'] and l['company'] in COMPANIES]])
        except Exception:
            st.warning('No se pudieron leer los mapas / plantillas para la conciliación. Revisa la configuración.')
            return
        key = 'gusto_catalog_v3'
        if st.session_state.get(key, {}).get('config') != config:
            st.session_state.pop(key, None)
        if st.button('Comparar catálogos actuales de Toast y Gusto', key='gusto_catalog_compare'):
            result = {'config':config, 'companies':{}, 'time':datetime.now(timezone.utc).isoformat()}
            for location in locations:
                company = location['company']
                if not location['configured'] or company not in COMPANIES:
                    continue
                try:
                    with st.spinner(f'Conciliando {COMPANIES[company]}…'):
                        employees = client(company).employees()
                        template = gusto_export.load_template(location['template'])
                        reports, missing = reconcile.catalog(template, employees)
                        toast_reports, missing_toast = reconcile.toast_roster(
                            toast.get_employees(location['guid']), toast_payroll.load_employee_map(),
                            location['short'], employees)
                        job_reports = reconcile.job_catalog(toast.get_jobs(location['guid']),
                            gusto_export.confirmed_job_map(), location['short'], employees, gusto_export.norm)
                    result['companies'][location['guid']] = {'company':company, 'reports':reports,
                        'missing':missing,'toast':toast_reports,'missing_toast':missing_toast,'jobs':job_reports}
                except Exception as exc:
                    result['companies'][location['guid']] = {'company':company,
                        'error':str(exc) if isinstance(exc,GustoError) else 'Consulta incompleta de Toast/Gusto; no se puede validar el catálogo.'}
            st.session_state[key] = result
        state = st.session_state.get(key)
        if state:
            st.caption('Instantánea de consulta UTC: ' + state['time'] + '. Actualiza después de cambios en Gusto o Toast.')
            if not state['companies']:
                st.warning('No hay sucursales configuradas para comparar.')
            only_issues = st.checkbox('Mostrar sólo discrepancias', value=True, key='gusto_catalog_issues')
            for r in state['companies'].values():
                st.markdown('**' + COMPANIES[r['company']] + '**')
                if 'error' in r:
                    st.warning(r['error'])
                    continue
                for label, field in [('Empleados Toast y mapa','toast'),('Activos Gusto sin mapa validado','missing_toast'),
                                      ('Filas de plantilla','reports'),('Puestos Gusto sin fila validada','missing'),
                                      ('Catálogo de puestos Toast','jobs')]:
                    rows = r[field]
                    issues = [x for x in rows if x.get('Estado') != 'OK']
                    st.caption(f'{label}: {len(rows)} registros / {len(issues)} por revisar')
                    visible = issues if only_issues else rows
                    if visible:
                        st.dataframe(visible, hide_index=True, width='stretch')


def compare_run(result, locations):
    """Live Gusto comparison against the exact Toast snapshot used by the engine."""
    summary = {}
    if not configured():
        return summary
    for location in locations:
        company = location['company']
        if company not in COMPANIES or company not in result.get('by_company', {}):
            continue
        try:
            employees = client(company).employees()
            dynamic = result.get('mapping_v4', {}).get('templates', {})
            template = dynamic.get(company) if company in dynamic else gusto_export.load_template(location['template'])
            reports, missing = reconcile.catalog(template, employees)
            shifts = result.get('gusto_shift_snapshot', {}).get(company, [])
            salary = reconcile.shift_rates(shifts, employees, template)
            summary[company] = {'reports':reports,'missing':missing,'salary':salary,
                                'time':datetime.now(timezone.utc).isoformat(),
                                'identity':connection_identity()}
        except Exception as exc:
            summary[company] = {'error':str(exc) if isinstance(exc,GustoError) else 'No se pudo validar esta corrida contra Gusto.'}
    return summary


def run_audit_panel(result, locations):
    if not configured():
        return
    with st.expander('Detalle de auditoría salarial final', expanded=False):
        st.caption('Compara los turnos originales usados por el motor con la compensación actual de Gusto cuando su fecha de vigencia cubre el turno. No reconstruye un historial salarial completo. No modifica el cálculo, los CSV ni las primas. Revisa diferencias antes de pagar.')
        if st.button('Actualizar conciliación de esta corrida', key='gusto_refresh_run'):
            with st.spinner('Consultando Gusto…'):
                result['gusto_run_audit'] = compare_run(result, locations)
            import gusto_audit_v7
            result['v7_export_blockers'] = gusto_audit_v7.final_blockers(result, bool(result.get('mapping_v4')))
            st.rerun()
        data = result.get('gusto_run_audit', {})
        if not data:
            st.warning('Sin verificación salarial de Gusto para esta corrida. Actualiza para comparar.')
            return
        only_issues = st.checkbox('Mostrar sólo diferencias y pendientes', value=True, key='gusto_run_issues')
        for company, info in data.items():
            st.markdown('**' + COMPANIES[company] + '**')
            if 'error' in info:
                st.warning(info['error'] + ' CSV de respaldo sigue disponible; no equivale a conciliación exitosa.')
                continue
            if info.get('identity') != connection_identity():
                st.warning('Cambió la configuración Gusto. Actualiza la conciliación.')
                continue
            rates = info['salary']
            issues = [r for r in rates if r['Estado'] != 'OK']
            differences = sum(r['Estado'] == 'Diferencia salarial' for r in rates)
            cols = st.columns(3)
            cols[0].metric('Turnos comparados',len(rates)-len(issues)+differences)
            cols[1].metric('Diferencias salariales',differences)
            cols[2].metric('Turnos sin verificar',len(issues)-differences)
            st.caption('Consulta Gusto UTC: '+info['time'])
            if not rates:
                st.info('Sin turnos en la instantánea; no se confirma cobertura salarial.')
            elif issues:
                st.warning('Hay diferencias o turnos sin verificar. Revisión humana necesaria; no se corrigen automáticamente.')
            else:
                st.success('Las tarifas comparables coinciden en todos los turnos de esta instantánea.')
            visible = issues if only_issues else rates
            if visible:
                st.dataframe([{k:v for k,v in r.items() if k not in ('GUID Toast','GUID puesto Toast','UUID empleado Gusto','UUID puesto Gusto')} for r in visible], hide_index=True, width='stretch')
            missing = info['missing']
            template_issues = [r for r in info['reports'] if r['Estado'] != 'OK']
            if missing or template_issues:
                st.warning('La plantilla no coincide completamente con el catálogo activo de Gusto.')
                if missing: st.dataframe(missing, hide_index=True, width='stretch')
                if template_issues: st.dataframe(template_issues, hide_index=True, width='stretch')


def relevant(rows):
    return [r for r in rows if any(amount(r.get(f)) for f in (*FIELDS, *UNSUPPORTED))]


def roster(c, rows):
    employees = c.employees()
    # En v0.5.0 el listado devuelve jobs. Ausencia = discrepancia, nunca inferir.
    return employees


def show_error(e):
    st.error(str(e) if isinstance(e, GustoError) else
             'No se pudo completar la operación de Gusto. Revisa configuración y formato de respuesta; no repitas una escritura sin verificar el borrador.')


def render(result, start, end, blocked, open_period, labels):
    companies = [c for c in result.get('by_company', {}) if c in COMPANIES and result['by_company'][c]]
    if not companies:
        return
    if not configured():
        st.caption('Gusto CLI no configurado: se conserva el flujo CSV. Ver README_GUSTO.md.')
        return
    with st.expander('Gusto CLI — sincronización y borrador (OAuth externo)', expanded=False):
        env = str(setting('GUSTO_ENVIRONMENT', 'sandbox'))
        st.caption(f'Ambiente configurado: {env}. Producción es sólo lectura. Sandbox permite probar la carga de tips; no autoriza pagos.')
        company = st.selectbox('Empresa para consultar Gusto', companies, format_func=lambda c: labels.get(c, c), key='gusto_company')
        if not setting(f'GUSTO_COMPANY_UUID_{COMPANIES[company]}'):
            st.info('Integración opcional. Configura los Secrets Gusto descritos en README_GUSTO.md. Los CSV siguen disponibles.')
            return
        try:
            rows = target_rows(result, company)
            active_rows = relevant(rows)
        except Exception as e:
            show_error(e)
            return
        key = fingerprint([company, env, str(start), str(end), rows, result.get('version'),
                           result.get('horas_de_toast'), setting(f'GUSTO_COMPANY_UUID_{COMPANIES[company]}')])
        state_key = 'gusto_cli_state'
        state = st.session_state.get(state_key, {})
        if state.get('key') != key:
            state = {'key': key}
            st.session_state[state_key] = state
        if st.button('Consultar empleados, puestos y nómina en Gusto', key='gusto_read'):
            state = {'key': key}
            st.session_state[state_key] = state
            try:
                with st.spinner('Consultando Gusto…'):
                    c = client(company)
                    employees = roster(c, rows)
                    reports, _, extra = audit(rows, employees)
                    state.update(reports=reports, extra=extra)
                    state['payroll'] = select_payroll(c.payrolls(start, end), start, end)
                    state['periods'] = c.pay_periods(start, end)
            except Exception as e:
                show_error(e)
        if 'reports' in state:
            st.dataframe(state['reports'], hide_index=True, width='stretch')
            if state.get('extra'):
                st.warning('Gusto tiene empleados no incluidos en la plantilla. Revisa si falta un mapeo.')
                st.dataframe(state['extra'], hide_index=True, width='stretch')
        if state.get('payroll'):
            st.success(f'Nómina regular pendiente encontrada para {start} — {end}.')
        if env != 'sandbox':
            st.caption('La consulta en producción no prepara ni modifica la nómina. La escritura se habilitará sólo después de validar el piloto.')
            return
        unsafe = (blocked or open_period or bool(result.get('held_back')) or
                  bool(result.get('excluidos_con_horas')) or
                  bool(result.get('explicaciones_incompletas')) or
                  bool(result.get('descansos_sin_clasificar')) or
                  bool(sum((result.get('tips_held') or {}).values())))
        if unsafe:
            st.warning('No se habilita el borrador de prueba: hay periodo abierto, retenidos, exclusiones o excepciones de conciliación. Corrige y regenera.')
            return
        st.info('Piloto de tips voluntarios exclusivamente. No envía horas, meal premiums ni distributed service charges. El CSV y los pendientes siguen siendo necesarios.')
        if st.button('Preparar borrador SANDBOX y comparar tips', disabled=not state.get('payroll'), key='gusto_prepare'):
            state.pop('plan', None)
            state.pop('verified', None)
            try:
                with st.spinner('Preparando borrador de prueba…'):
                    c = client(company)
                    employees = roster(c, active_rows)
                    reports, mapped, _ = audit(active_rows, employees)
                    failures = [r for r in reports if r['Estado'] != 'OK']
                    if failures:
                        st.dataframe(failures, hide_index=True, width='stretch')
                        raise GustoError('Hay filas con datos cuya identidad o puesto no pudo verificarse.')
                    payroll = select_payroll(c.payrolls(start, end), start, end)
                    if payroll != state['payroll']:
                        raise GustoError('Cambió la nómina seleccionada; vuelve a consultar.')
                    draft = c.prepare(payroll)
                    state['plan'] = plan(mapped, draft, payroll, start, end, tips_only=True)
                    state['mapped_hash'] = fingerprint(mapped)
                    state['approval_id'] = uuid4().hex
            except Exception as e:
                show_error(e)
        preview = state.get('plan')
        if preview:
            if preview['changes']:
                st.dataframe(preview['changes'], hide_index=True, width='stretch')
            else:
                st.info('No se encontraron cambios de tips positivos para enviar.')
            if preview['pending']:
                st.warning('Conceptos fuera del piloto; NO se enviarán. Requieren revisión y captura por separado.')
                st.dataframe(preview['pending'], hide_index=True, width='stretch')
            approved = st.checkbox('Revisé el periodo, los importes y los conceptos que quedan pendientes. Autorizo modificar sólo el borrador SANDBOX.', key='gusto_approve_' + state['approval_id'])
            if st.button('Actualizar tips en SANDBOX', disabled=not approved or not preview['rows'], key='gusto_write'):
                # Consumir el plan antes de escribir: ni rerun ni timeout debe repetir el envío.
                state.pop('plan', None)
                try:
                    with st.spinner('Validando y actualizando borrador de prueba…'):
                        c = client(company)
                        if c.environment != 'sandbox':
                            raise GustoError('Ambiente cambiado; no se escribió.')
                        payroll = select_payroll(c.payrolls(start, end), start, end)
                        if payroll != state['payroll']:
                            raise GustoError('Cambió la nómina; vuelve a consultar.')
                        reports, mapped, _ = audit(active_rows, roster(c, active_rows))
                        if any(r['Estado'] != 'OK' for r in reports) or fingerprint(mapped) != state['mapped_hash']:
                            raise GustoError('Cambió el mapeo o los puestos. Revisa de nuevo.')
                        fresh = plan(mapped, c.prepare(payroll), payroll, start, end, tips_only=True)
                        # Versiones se obtienen de la nueva lectura; sólo aplicar si los valores revisados son iguales.
                        def without_version(p):
                            return {**p, 'rows': [{k:v for k,v in row.items() if k != 'version'} for row in p['rows']]}
                        if fingerprint(without_version(fresh)) != fingerprint(without_version(preview)):
                            raise GustoError('Los importes del borrador cambiaron. Prepara y revisa nuevamente.')
                        c.update(payroll, fresh['rows'])
                        verify(fresh['rows'], c.prepare(payroll), payroll, start, end)
                        state['verified'] = len(fresh['rows'])
                    st.rerun()
                except Exception as e:
                    show_error(e)
                    st.warning('Plan descartado. Si el envío llegó a Gusto, revisa el borrador antes de volver a preparar. No hay reintentos automáticos.')
        if state.get('verified'):
            st.success(f"Tips verificados después de la escritura en {state['verified']} filas de empleado/puesto en sandbox. No se procesó ningún pago.")
