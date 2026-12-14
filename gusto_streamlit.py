"""Panel opcional de Gusto; sólo se invoca después del acceso de app.py."""
import os
from uuid import uuid4
import streamlit as st
from gusto_client import GustoClient, GustoError, cli_binary
from datetime import date, timedelta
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
        if 'gusto_calendar_result' in st.session_state:
            summaries, calendars = st.session_state['gusto_calendar_result']
            st.dataframe(summaries,hide_index=True)
            if calendars:
                st.dataframe(calendars,hide_index=True)
                st.caption('Calendario informativo: compara con el periodo seleccionado abajo. No cambia fechas ni prepara nóminas.')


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
