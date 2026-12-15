"""Qué falta para poder descargar: una fila por caso, con qué hacer exactamente.

Solo presentación: no decide qué bloquea (eso es payroll_delivery.policy_reasons), no
cambia el cálculo y no guarda nada. Toma los mismos pendientes que
workspace_ui_state.action_cases y les pone la causa exacta y la acción concreta: el
estado del perfil en Gusto (baja o alta sin terminar), los problemas del catálogo de
puestos, la fila de Tips Manager o el turno abierto.

También separa los mensajes técnicos del control de descarga que solo repiten esos
casos (las horas y propinas que no tienen a dónde ir) de los que necesitan otra
acción. Un mensaje se da por explicado solo si se comprueba con los datos; si no, sale
como fila propia. Si la comprobación se equivoca, lo peor que pasa es que el mensaje se
vea en la tabla una vuelta después: el bloqueo sigue siendo el de policy_reasons.
"""
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from io import StringIO
import csv

import gusto_export as ge
import gusto_mapping as gm
import payroll_delivery as delivery
import payroll_resolution as guided
from gusto_audit_v7 import resolve
from gusto_sync import title

COLUMNAS = ('Caso', 'Sucursal', 'Qué está pendiente', 'Qué hacer')
DESARROLLO = 'Pide apoyo a Desarrollo con el diagnóstico.'
HORA = Decimal(str(ge.TOLERANCIA_HORAS))
CENTAVO = Decimal('0.005')

# onboarding_status de Gusto (docs.gusto.com, esquema del empleado) -> (qué pasa, qué
# hacer). Los menús son los de la cuenta de Gusto, en inglés como ahí aparecen. Un valor
# que no esté aquí se muestra tal cual, con la acción general.
ALTA = {
    'admin_onboarding_incomplete': (
        'falta la parte del administrador',
        'En Gusto, entra a People > Onboarding, abre su nombre y captura sus datos personales, impuestos y forma de '
        'pago (o invítalo a que los llene él)'),
    'self_onboarding_pending_invite': (
        'todavía no le llega la invitación para llenar sus datos',
        'En Gusto, abre su perfil (People > su nombre > Personal) y pon su correo personal: Gusto le manda la '
        'invitación. Cuando llene sus datos, revísalos y aprueba su alta'),
    'self_onboarding_invited': (
        'ya tiene la invitación, pero no ha empezado a llenar sus datos',
        'Pídele que abra el correo de Gusto y llene sus datos (para reenviárselo: People > Onboarding > Send a '
        'reminder). Cuando termine, revisa sus datos y aprueba su alta'),
    'self_onboarding_invited_started': (
        'empezó a llenar sus datos y no ha terminado',
        'Pídele que termine de llenar sus datos en Gusto (si perdió el enlace, que entre con Forgot password). '
        'Cuando termine, revisa sus datos y aprueba su alta'),
    'self_onboarding_invited_overdue': (
        'ya pasó su fecha de inicio y no ha terminado de llenar sus datos',
        'Pídele que los termine hoy. Si no puede, en Gusto cancela su autoregistro (People > Onboarding) y '
        'captúralos tú. Luego aprueba su alta'),
    'self_onboarding_completed_by_employee': (
        'ya llenó sus datos y falta que el administrador los revise',
        'En Gusto, entra a People > Onboarding, revisa sus datos, contesta las preguntas de impuestos estatales y '
        'aprueba su alta'),
    'self_onboarding_awaiting_admin_review': (
        'se empezó a revisar su alta y no se terminó',
        'En Gusto, entra a People > Onboarding, termina de revisar sus datos y aprueba su alta'),
}
ALTA_TERMINADA = ('onboarding_completed', 'completed')
REVISA_PERFIL = ('En Gusto, abre su perfil en People y mira si está en Onboarding (falta terminar su alta) o en '
                 'Dismissed (está dado de baja), y corrígelo')

# Motivos de gusto_mapping.dynamic_template -> qué hacer en Gusto. {t} es el título que
# corresponde a su puesto de Toast, si se sabe.
CATALOGO = {
    'Puesto sin título': 'Su puesto en Gusto no tiene título. En Gusto, ponle {t}',
    'Sin puestos': 'No tiene puesto en Gusto. En Gusto, agrégale un puesto por hora con su tarifa y ponle {t}',
    'Títulos de puesto duplicados': ('Tiene dos puestos con el mismo título en Gusto. Deja solo uno con ese título '
                                     '(borra o renombra el repetido)'),
    'Nombre incompleto': 'Le falta nombre o apellido en Gusto. Complétalo',
}
# Estos no se corrigen desde la pantalla de Gusto (o no se sabe si se puede): Desarrollo.
CATALOGO_TECNICO = ('Código de empleado vacío', 'Código de empleado duplicado', 'UUID de puesto inválido o duplicado',
                    'Debe existir un único puesto primario', 'Indicador primario inválido')
# El mapa de puestos agrupa títulos sin distinguir mayúsculas y solo liga un puesto si en
# Gusto se escribe de una sola forma: "Busser" en uno y "busser" en otro traba las horas
# de quienes tienen más de un puesto (Destino Gusto ausente o ambiguo).
EXACTO = 'escrito exactamente así: con otras mayúsculas se pueden trabar las horas de otros empleados'
IGUAL_QUE_LOS_DEMAS = 'escrito igual que a los demás empleados de Gusto con ese puesto'
REEMPLAZA_REPORTE = ('vuelve a bajar de Toast el reporte de propinas (EmployeeTipTotals) de esa sucursal y, aquí, '
                     'pulsa Quitar reporte guardado y sube el nuevo (Actualizar datos no vuelve a leer el reporte)')

# Estados de gusto_reconcile.UNVERIFIABLE_GUSTO -> qué hacer en Gusto.
TARIFA = {
    'Compensación vigente no verificable': 'el puesto {p} no tiene una tarifa vigente clara en Gusto. Revísala en Gusto',
    'Fecha de vigencia no verificable': 'la tarifa del puesto {p} no tiene una fecha de inicio válida en Gusto. Corrígela en Gusto',
    'Puesto no horario o unidad no verificable': ('el puesto {p} no se paga por hora en Gusto. Si debe ser por hora, '
                                                  'cámbialo en Gusto; si es asalariado, avisa a Desarrollo'),
    'Tarifa Gusto no verificable': 'la tarifa del puesto {p} no coincide con su tarifa vigente en Gusto. Revísala en Gusto',
}


MARKDOWN = set('\\`*_[]<>#|~$')


def md(texto):
    """Texto literal para st.table, st.info o st.warning, que interpretan Markdown:
    sin esto, dos signos de pesos en una celda se vuelven una fórmula."""
    return ''.join('\\' + ch if ch in MARKDOWN else ch for ch in str(texto))


def _n(v):
    try:
        x = Decimal(str(v if v not in ('', None) else 0))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)
    return x if x.is_finite() else Decimal(0)


def pendiente(horas=0, propinas=0, prima=0):
    """'21.35 h y $84.60 de propinas'; sin nada, '—'."""
    partes = []
    if abs(_n(horas)) > CENTAVO: partes.append(f'{float(horas):,.2f} h')
    if abs(_n(prima)) > CENTAVO: partes.append(f'{float(prima):,.2f} h de prima de comida')
    if abs(_n(propinas)) > CENTAVO: partes.append(f'${float(propinas):,.2f} de propinas')
    if not partes: return '—'
    return partes[0] if len(partes) == 1 else ', '.join(partes[:-1]) + ' y ' + partes[-1]


def _cita(texto):
    return '“' + texto + '”'


def _lista(cosas):
    cosas = list(dict.fromkeys(c for c in cosas if c))
    if not cosas: return ''
    return cosas[0] if len(cosas) == 1 else ', '.join(cosas[:-1]) + ' y ' + cosas[-1]


def _persona(d, g):
    return next((p for p in d.get('people', []) if gm.text(p.get('guid')) == g), {})


def _empleado(d, uuid):
    return next((x for x in d.get('roster', []) + d.get('historical', []) if x.get('uuid') == uuid), None)


def _estado(d, g):
    return next((r.get('Estado', '') for r in d['effective'].get('status', []) if r.get('GUID Toast') == g), '')


def _puestos_toast(d, a, g):
    """Puestos de Toast en los que trabajó en el periodo, en orden de horas."""
    roles = {gm.text(j.get('guid')): gm.text(j.get('title')) for j in d.get('jobs', [])}
    horas = defaultdict(float)
    for s in a.get('shifts', []):
        if s.get('toast_id') == g: horas[s.get('toast_job_id')] += float(s.get('hours') or 0)
    return [(j, roles.get(j, '')) for j, _ in sorted(horas.items(), key=lambda x: -x[1])]


def _titulo_sugerido(location, d, a, g):
    """Título de Gusto que corresponde a sus puestos de Toast según el mapa de puestos."""
    e = d['effective']; short = (location or {}).get('short', '')
    destinos, origenes = [], []
    for j, t in _puestos_toast(d, a, g):
        if not t: continue
        origenes.append(t)
        destino = resolve(e.get('individual_jobs', {}), e.get('jobs', {}), g, j, short, t)
        if destino: destinos.append(destino)
    destinos = list(dict.fromkeys(destinos))
    if len(destinos) == 1:
        return _cita(destinos[0]) + ' (el que corresponde a ' + _lista(origenes) + ' de Toast), ' + EXACTO
    if origenes:
        return 'el título del puesto que hace (en Toast: ' + _lista(origenes) + '), ' + IGUAL_QUE_LOS_DEMAS
    return 'el título del puesto que hace, ' + IGUAL_QUE_LOS_DEMAS


def _estado_gusto(emp, con_horas=True):
    """(frase, acción) del perfil de Gusto que no está activo. con_horas: si tiene horas,
    propinas o prima en el periodo; sin nada, no hay pago final del que hablar."""
    if emp.get('terminated') is True and not con_horas:
        return ('su perfil de Gusto está dado de baja',
                'Si volvió a trabajar, recontrátalo en Gusto con la fecha en que volvió (People > Dismissed > su nombre > '
                'Work > Rehire) y pulsa Actualizar datos. Si ya no trabaja ahí y no tiene horas ni propinas en este '
                'periodo, no hace falta hacer nada')
    if emp.get('terminated') is True:
        # Así se hizo con una baja en octubre: sus últimas horas fueron en su pago final.
        return ('su perfil de Gusto está dado de baja',
                'Si sigue trabajando, recontrátalo en Gusto con la fecha en que volvió (People > Dismissed > su '
                'nombre > Work > Rehire) y pulsa Actualizar datos. Si ya no trabaja ahí, sus horas van en su pago '
                'final, que se hace en Gusto con una nómina off-cycle desde la pestaña Dismissed; avisa a '
                'Desarrollo, porque la app todavía no permite sacarlas de esta nómina')
    status = gm.text(emp.get('onboarding_status'))
    if emp.get('terminated') is False and status not in ALTA_TERMINADA:
        que, accion = ALTA.get(status, ('Gusto no dice en qué paso va (estado: ' + (status or 'sin dato') + ')', REVISA_PERFIL))
        return ('su alta en Gusto no está terminada: ' + que, accion + '. Después pulsa Actualizar datos')
    return ('su perfil de Gusto no está activo', REVISA_PERFIL + ', y pulsa Actualizar datos')


def _otros_activos(d, g, legacy, a, linked):
    """Perfiles activos de Gusto con su nombre completo, correo o código (no el vinculado)."""
    targets, ranks, _, _, _ = guided.identity_options(d, g, legacy, a)
    return [targets[i] for i in ranks if i != linked and gm.active(targets[i]) and ranks[i][0] >= 40]


def _ocupado(d, g, legacy):
    """(perfil de Gusto, registro de Toast que ya lo tiene) de la mejor coincidencia de
    verdad (nombre completo, correo o código: 40 puntos o más) que ya está vinculada o
    apartada para otro registro de Toast; None si no hay. identity_options no ofrece esos
    perfiles para vincular: sin esto, la tabla diría que no hay nadie en Gusto y mandaría a
    darlo de alta otra vez. Se busca por UUID con la misma evidencia que identity_options,
    para no confundir a dos personas con el mismo nombre."""
    person = _persona(d, g)
    if not person: return None
    roster = d.get('roster', []) + d.get('historical', [])
    evidencia = [{**x, 'terminated': False, 'onboarding_status': 'onboarding_completed'} for x in roster]
    old = (legacy or {}).get(g, {})
    links = {k: gm.text(v) for k, v in d['effective'].get('identity_links', {}).items() if k != g}
    reservas = {k: gm.text(v.get('target')) for k, v in d.get('state', {}).get('employees', {}).items()
                if k != g and isinstance(v, dict) and v.get('kind') == 'employee'}
    por_uuid = {gm.text(x.get('uuid')): x for x in roster}
    for score, eid, _ in gm.suggestions(person, evidencia, old.get('gusto_employee_id') or old.get('gusto_employee_id_propuesto', '')):
        if score < 40: break
        otros = [k for k, v in links.items() if v == eid] + [k for k, v in reservas.items() if v == eid and k not in links]
        if otros and eid in por_uuid: return por_uuid[eid], otros[0]
    return None


def _sin_consecuencias(motivos, emp):
    """Quita los motivos que solo son consecuencia de otro: sin ningún puesto, Gusto también
    marca que falta el puesto principal; con dos puestos sin título, también los cuenta como
    títulos repetidos. Así el texto no manda a Desarrollo por algo que se corrige en Gusto."""
    out = list(motivos)
    if 'Sin puestos' in out:
        out = [x for x in out if x != 'Debe existir un único puesto primario']
    if 'Puesto sin título' in out and 'Títulos de puesto duplicados' in out:
        llenos = [title(j.get('title')) for j in (emp or {}).get('jobs') or [] if title(j.get('title'))]
        if len(set(llenos)) == len(llenos):
            out = [x for x in out if x != 'Títulos de puesto duplicados']
    return out


def _varios_sin_titulo(n, d, a, g):
    origenes = [t for _, t in _puestos_toast(d, a, g) if t]
    return (f'Tiene {n} puestos sin título en Gusto. Ponle a cada uno el título del puesto que es' +
            (' (en Toast trabajó de ' + _lista(origenes) + ')' if origenes else '') +
            ', escrito igual que a los demás empleados de Gusto con ese puesto y sin repetir el mismo título en dos; si '
            'alguno sobra, bórralo')


def _puestos_por_elegir(d, g, code, short, origen, vigentes):
    """Los puestos de Toast que de verdad quedan sin renglón: sin destino, o con un destino
    que no es puesto suyo en la plantilla de Gusto (lo mismo que marca
    gusto_preflight.period_issues). Un puesto que ya entra bien al CSV no se pide elegir:
    cambiarlo movería horas que ya se pagan bien."""
    e = d['effective']
    plantilla = {title(r.get('title')) for r in e.get('template', []) if r.get('gusto_employee_id') == code}
    out = []
    for j in origen:
        destino = resolve(e.get('individual_jobs', {}), e.get('jobs', {}), g, j, short, vigentes[j])
        if not destino or title(destino) not in plantilla: out.append(j)
    return out


def _minuscula(texto):
    return texto[:1].lower() + texto[1:]


def _dinero(v):
    return f'${float(_n(v)):,.2f}'


def _un_puesto_por_hora(emp):
    """Con un solo puesto por hora en Gusto, el motor paga ahí los turnos sin puesto."""
    jobs = (emp or {}).get('jobs') or []
    return len(jobs) == 1 and gm.text(jobs[0].get('payment_unit')).casefold() == 'hour'


def accion_persona(c, g, found, *, legacy=None, held_cases=(), sucursal='', jobs=(), tip_rows=()):
    """Qué le pasa y qué hacer con una persona de Toast que tiene partidas fuera del CSV.

    held_cases son los 'caso' del motor de sus partidas retenidas; sucursal, el nombre
    que se muestra (Plaza Bonita o Gaslamp); jobs, los puestos de Toast que su tarjeta
    deja resolver (los de action_cases); tip_rows, sus filas de propinas pendientes.
    """
    location, d, a, _, _ = found[c]
    e = d['effective']; legacy = legacy or {}
    m = e.get('employees', {}).get(g, {})
    linked = e.get('identity_links', {}).get(g)
    code = m.get('gusto_employee_id')
    estado = _estado(d, g)
    # En Empleados también se usa este texto, con gente sin nada en el periodo.
    con_horas = _n((a or {}).get('people', {}).get(g, 0)) > 0 or bool(held_cases) or bool(tip_rows)
    if m.get('excluir'):
        return ('Está marcado como excluido (como si no fuera una persona) y tiene horas o propinas en el periodo. Si es '
                'una persona, vincúlala abajo, en este pendiente, con su perfil de Gusto. Si es una cuenta de dispositivo '
                '(KDS, Training, Login), en Toast pasa esos turnos a quien los trabajó (o borra los de prueba) y pulsa '
                'Actualizar datos.')
    if not linked:
        if estado == 'Identidad o código duplicado: revisar':
            return ('Dos registros de Toast apuntan a la misma persona de Gusto. En Empleados, deja vinculado solo el '
                    'registro correcto y vincula el otro con su persona real. Si no se deja, pide apoyo a Desarrollo con '
                    'el diagnóstico.')
        targets, ranks, _, suggested, _ = guided.identity_options(d, g, legacy, a)
        if suggested:
            x = targets[suggested]
            if gm.active(x):
                return ('No está vinculado. Abajo, en este pendiente, la app sugiere a ' + _cita(gm.name(x)) +
                        ' de Gusto: si es la misma persona, vincúlalo.')
            frase, accion = _estado_gusto(x, con_horas)
            return ('No está vinculado. La app sugiere a ' + _cita(gm.name(x)) + ', pero ' + frase + '. Vincúlalo abajo, '
                    'en este pendiente, si es la misma persona. ' + accion + '.')
        # Un perfil que coincide de verdad pero ya está vinculado a otro registro de Toast va
        # antes que los que solo se parecen en parte del nombre: vincular a uno de esos le
        # pagaría a otra persona.
        ocupado = _ocupado(d, g, legacy)
        if ocupado and not any(ranks[i][0] >= 40 for i in ranks):
            x, otro = ocupado
            p = _persona(d, otro)
            registro = ((_cita(gm.toast_name(p) or 'sin nombre') + (', archivado en Toast' if p.get('deleted') else ''))
                        if p else 'uno que Toast ya no lista')
            texto = ('No está vinculado. En Gusto ya existe ' + _cita(gm.name(x)) + ', que coincide con este registro, pero ese '
                     'perfil ya está vinculado a otro registro de Toast (' + registro + '). Si es la misma persona, no lo des de '
                     'alta otra vez en Gusto: pide apoyo a Desarrollo para pasar el vínculo a este registro. Si es otra persona, '
                     'dalo de alta en Gusto y pulsa Actualizar datos.')
            parecidos = [targets[i] for i in ranks]
            if parecidos:
                texto += (' En Gusto también aparece ' + _lista(_cita(gm.name(y)) for y in parecidos[:3]) + ', pero solo '
                          'coincide en parte del nombre: no lo vincules sin confirmar que es la misma persona.')
            return texto
        activos = [targets[i] for i in ranks if gm.active(targets[i])]
        inactivos = [targets[i] for i in ranks if not gm.active(targets[i])]
        if activos:
            return ('No está vinculado. Abajo, en este pendiente, elige quién es en Gusto (posibles: ' +
                    _lista(_cita(gm.name(x)) for x in activos[:3]) + ').')
        if inactivos:
            x = inactivos[0]; frase, accion = _estado_gusto(x, con_horas)
            return ('No está vinculado. En Gusto solo aparece ' + _cita(gm.name(x)) + ', pero ' + frase + '. Vincúlalo abajo, '
                    'en este pendiente, si es la misma persona. ' + accion + '.')
        return ('No está vinculado y no hay nadie con su nombre o correo en Gusto' + (' de ' + sucursal if sucursal else '') +
                '. Si es nuevo, dalo de alta en Gusto y pulsa Actualizar datos. Si ya existe con otro nombre, '
                'vincúlalo abajo, en este pendiente.')
    emp = _empleado(d, linked)
    if not code:
        if estado.startswith('Identidad confirmada · relación entre LLCs'):
            return ('Trabaja en las dos empresas y cambió su vínculo de Gusto. No es un problema de Gusto: pide a '
                    'Desarrollo revisar la relación entre las dos empresas antes de pagar.')
        if emp is None:
            return 'El vínculo guardado apunta a un perfil que ya no está en Gusto. Vuelve a vincularlo en Empleados.'
        if not gm.active(emp):
            frase, accion = _estado_gusto(emp, con_horas)
            otros = _otros_activos(d, g, legacy, a, linked)
            if otros:
                return ('Ya está vinculado en la app, pero ' + frase + '. En Gusto hay otro perfil activo que coincide (' +
                        _lista(_cita(gm.name(x)) for x in otros[:3]) + '): si es la misma persona, en Empleados cámbiale '
                        'el vínculo a ese perfil. Si no lo es: ' + _minuscula(accion) + '.')
            return 'Ya está vinculado en la app, pero ' + frase + '. ' + accion + '.'
        motivos = _sin_consecuencias([x.strip() for r in e.get('issues', [])
                                      if r.get('Código') == gm.text(emp.get('employee_code')) and r.get('Empleado') == gm.name(emp)
                                      for x in str(r.get('Motivos', '')).split(',') if x.strip()], emp)
        sugerido = _titulo_sugerido(location, d, a, g)
        # Con varios puestos sin título, "ponle X" al pie de la letra a todos los deja con el
        # mismo título, y Gusto los vuelve a marcar (títulos repetidos).
        sin_titulo = sum(1 for j in emp.get('jobs') or [] if not title(j.get('title')))
        acciones = [_varios_sin_titulo(sin_titulo, d, a, g) if x == 'Puesto sin título' and sin_titulo > 1
                    else CATALOGO[x].format(t=sugerido) for x in motivos if x in CATALOGO]
        if acciones:
            texto = '. '.join(acciones) + '. Luego pulsa Actualizar datos.'
            if any(x in CATALOGO_TECNICO for x in motivos):
                texto += ' Además, su perfil tiene un dato técnico inválido: ' + _minuscula(DESARROLLO)
            return texto
        if motivos:
            return 'Su perfil de Gusto tiene un dato técnico inválido (' + _lista(motivos) + '). ' + DESARROLLO
        return ('Su perfil de Gusto no tiene un puesto que se pueda usar. Revisa en Gusto su puesto y su tarifa '
                'por hora y pulsa Actualizar datos.')
    casos = set(held_cases)
    if 'id_fuera_de_la_plantilla' in casos:
        return ('Su código de Gusto no está en la plantilla que leyó la app. Pulsa Actualizar datos; si sigue, '
                'revisa su alta en Gusto.')
    if casos and casos <= {'prima_sin_renglon'}:
        return 'Su prima de comida no tiene renglón en el CSV. ' + DESARROLLO
    vigentes = {gm.text(j.get('guid')): gm.text(j.get('title')) for j in d.get('jobs', []) if not j.get('deleted')}
    partes = []
    # Un turno sin puesto (o con un puesto borrado) no se resuelve en la app: no tiene a
    # qué ligarse. Con un solo puesto por hora en Gusto el motor lo paga ahí y no retiene.
    sin_puesto = [s for s in a.get('shifts', []) if s.get('toast_id') == g and _n(s.get('hours')) > 0
                  and gm.text(s.get('toast_job_id')) not in vigentes]
    if sin_puesto and not _un_puesto_por_hora(emp):
        fechas = sorted({str(s.get('date') or '') for s in sin_puesto} - {''})
        cuando = (' (' + _lista(fechas[:5]) + (f' y {len(fechas) - 5} más' if len(fechas) > 5 else '') + ')') if fechas else ''
        partes.append(f"Tiene {len(sin_puesto)} {'turno' if len(sin_puesto) == 1 else 'turnos'} sin puesto en Toast" + cuando +
                      '. En Toast, ponles el puesto que trabajó y pulsa Actualizar datos.')
    titulos = {gm.title(t) for t in vigentes.values()}
    for r in tip_rows:
        if r.get('reason') in ('puesto_sin_equivalencia', 'puesto_no_autorizado') and gm.title(r.get('job')) not in titulos:
            partes.append('Tips Manager le repartió ' + _dinero(r.get('total')) + ' como ' + _cita(gm.text(r.get('job')) or 'sin puesto') +
                          ', que no es un puesto de Toast en ' + (sucursal or 'esta sucursal') + '. En Toast, corrige el puesto '
                          'de esos turnos o del reparto; luego ' + REEMPLAZA_REPORTE + '.')
    origen = [j for j in jobs if j in vigentes] if jobs else [j for j, _ in _puestos_toast(d, a, g) if j in vigentes]
    # Sin un puesto marcado por el análisis, la tarjeta trae todos los que trabajó: solo se
    # pide elegir el de los que no entran al CSV (no el de unas propinas de otro puesto).
    origen = _puestos_por_elegir(d, g, code, (location or {}).get('short', ''), origen, vigentes)
    puestos = _lista(vigentes[j] for j in origen)
    if puestos:
        if emp is not None and guided.job_options(d, emp):
            partes.append('Abajo, en este pendiente, elige a cuál de sus puestos de Gusto van sus horas y propinas de ' +
                          puestos + ' en Toast y pulsa Guardar puesto.')
        else:
            partes.append('En Gusto no tiene un puesto para lo que trabajó de ' + puestos + ' en Toast. Si sí trabajó ese '
                          'puesto, agrégaselo en Gusto con su tarifa por hora; si el puesto del turno está mal, corrígelo en '
                          'Toast. Luego pulsa Actualizar datos.')
    elif not partes:
        # Todo lo que trabajó ya tiene su puesto en Gusto: volver a guardar el mismo puesto
        # no lo resuelve (p. ej. propinas de un puesto de Toast borrado y vuelto a crear).
        partes.append('Lo que trabajó en Toast ya tiene su puesto en Gusto, así que no es de puesto: la app dejó fuera sus '
                      'horas o propinas por otra causa. ' + DESARROLLO)
    return ' '.join(partes)


def _elegibles(r, found):
    """Los candidatos que la tarjeta de propinas deja elegir (como
    payroll_exceptions_ui.tip_panel): vinculados y verificados, con perfil activo de Gusto y
    un puesto de la plantilla. None si no se puede saber."""
    try:
        d = found[r['company']][1]; e = d['effective']
        people = {gm.text(t.get('guid')) for t in d['people']}
        roster = {x['uuid']: x for x in d['roster']}
        links = e.get('identity_links', {})
        return [g for g in r.get('candidates') or [] if g in e['verified'] and links.get(g) in roster and g in people
                and guided.job_options(d, roster[links[g]])]
    except (KeyError, TypeError, AttributeError):
        return None


def accion_propina(r, found=None):
    """Qué hacer con una fila de Tips Manager que no entra al CSV. Con found se sabe si la
    tarjeta de abajo tiene a quién elegir."""
    reason = r.get('reason')
    if reason == 'cuenta_sistema':
        return ('El pool de Toast dejó ese dinero en una cuenta que no es persona. En Toast, asígnalo en Tips Manager a '
                'quien le corresponda; luego ' + REEMPLAZA_REPORTE + '. Mientras el pool siga dejando dinero ahí, va a '
                'bloquear cada nómina: revisa con quien administra Toast por qué le reparte a esa cuenta.')
    if reason == 'nombre_ambiguo':
        if found is not None and _elegibles(r, found) == []:
            return ('El nombre del reporte coincide con más de una persona de Toast y todavía no se puede elegir a ninguna: '
                    'les falta el vínculo o un perfil activo de Gusto con puesto. Primero vincula a la persona correcta en '
                    'Empleados (o termina su perfil en Gusto) y pulsa Actualizar datos; luego, abajo, en este pendiente, '
                    'confirma quién es con la evidencia de horas y puestos.')
        return ('El nombre del reporte coincide con más de una persona de Toast. Abajo, en este pendiente, confirma '
                'quién es con la evidencia de horas y puestos.')
    if reason == 'confirmacion_propina_no_vigente':
        # payroll_exceptions.choose_tip: la decisión es de esta misma fila del reporte (si el
        # reporte cambia, ni se encuentra), así que lo que cambió es la persona elegida: su
        # vínculo (a veces a propósito, al perfil correcto), su perfil o su nombre en Toast.
        return ('La persona que se confirmó para esta fila cambió desde entonces (su vínculo, su perfil de Gusto o su nombre '
                'en Toast) y la confirmación ya no vale. Abajo, en este pendiente, vuelve a elegir a quien le corresponde '
                '(aunque sea la misma persona) y pulsa Guardar destinatario de esta fila. Si no aparece para elegir, revisa '
                'su nombre en Toast, su vínculo en Empleados y su perfil en Gusto, corrige lo que esté mal y pulsa '
                'Actualizar datos.')
    if reason == 'nombre_no_encontrado':
        return ('Ese nombre del reporte no coincide con nadie de Toast en esta sucursal. En Toast, revisa el nombre de '
                'la persona (o su registro, si no está en esta sucursal); luego ' + REEMPLAZA_REPORTE + '.')
    if reason == 'registro_excluido':
        return ('La fila es de un registro marcado como excluido. Si es una persona, vincúlala en Empleados con su '
                'perfil de Gusto. Si no, corrige el reparto en Tips Manager; luego ' + REEMPLAZA_REPORTE + '.')
    if reason == 'vinculo_no_verificado':
        return 'Vincula a esta persona en Empleados con su perfil de Gusto.'
    if reason in ('puesto_sin_equivalencia', 'puesto_no_autorizado'):
        return ('Falta el puesto de Gusto para estas propinas. En Empleados, busca a la persona y elige el puesto de Gusto '
                'de su puesto de Toast. Si no aparece, pide apoyo a Desarrollo con el diagnóstico.')
    return ('Revisa la fila ' + str(r.get('row', '')) + ' del reporte en Tips Manager y corrígela si hace falta; luego ' +
            REEMPLAZA_REPORTE + '. Si la fila está bien, pide apoyo a Desarrollo con el diagnóstico.')


def _held_by_key(result):
    return {h.get('clave'): h for h in result.get('held_back', [])}


def fila_de_caso(key, case, found, result, labels, legacy=None):
    """Una fila de la tabla para un pendiente de action_cases."""
    c = case['company']; sucursal = labels.get(c, c)
    if case['kind'] == 'person':
        g = case['person']; _, d, _, _, _ = found[c]
        nombre = gm.toast_name(_persona(d, g)) or 'Empleado sin nombre en Toast'
        held = _held_by_key(result)
        casos = [held[k].get('caso') for k in case.get('held', []) if k in held]
        trace = {(r.get('company'), r.get('row')): r for r in result.get('tip_trace', [])}
        propinas = [trace[k] for k in case.get('tip_rows', []) if k in trace]
        accion = accion_persona(c, g, found, legacy=legacy, held_cases=casos, sucursal=sucursal,
                                jobs=case.get('jobs') or (), tip_rows=propinas)
        horas = case.get('hours', 0)
        if not horas:
            # Las horas de un registro excluido no son partida retenida: van en excluidos_con_horas.
            horas = float(sum((_n(x.get('horas')) for x in result.get('excluidos_con_horas') or [] if x.get('toast_guid') == g), Decimal(0)))
        return {'Caso': nombre, 'Sucursal': sucursal,
                'Qué está pendiente': pendiente(horas, case.get('tips', 0), case.get('premium', 0)),
                'Qué hacer': accion}
    if case['kind'] == 'time':
        return {'Caso': case['name'], 'Sucursal': sucursal, 'Qué está pendiente': 'Turno sin hora de salida del ' + str(case['date']),
                'Qué hacer': 'En Toast, ponle la hora de salida a ese turno y pulsa Actualizar datos. Mientras siga abierto, vale 0 h.'}
    r = case['row']
    nombre = r.get('employee') or 'Fila ' + str(r.get('row', ''))
    if r.get('reason') == 'cuenta_sistema': nombre = 'Cuenta ' + _cita(nombre)
    return {'Caso': nombre, 'Sucursal': sucursal, 'Qué está pendiente': pendiente(propinas=r.get('total', 0)),
            'Qué hacer': accion_propina(r, found)}


def sin_tarjeta(result, cases):
    """Partidas retenidas con horas o prima que ningún pendiente cubre: la app no pudo
    ligarlas a un registro de Toast (turnos sin empleado, o de alguien que Toast no lista)."""
    _, _, cubiertas, _ = _cobertura(cases)
    return [h for h in result.get('held_back', []) if (_n(h.get('horas')) or _n(h.get('prima'))) and h.get('clave') not in cubiertas]


def fila_sin_tarjeta(h, cortas):
    """cortas: nombre corto de la sucursal en Toast -> nombre que se muestra."""
    if str(h.get('clave', '')).startswith(('toast:', 'prima:')):
        hacer = ('La app no encuentra a esta persona entre los empleados de Toast de esa sucursal (turnos sin empleado, o '
                 'de un registro que Toast no lista). En Toast, revisa que esos turnos estén asignados a quien los trabajó '
                 '(o bórralos si son un error) y pulsa Actualizar datos. Si en Toast todo está bien, pide apoyo a '
                 'Desarrollo con el diagnóstico.')
    else:
        hacer = 'La app no pudo ligar estas horas a un solo registro de Toast. ' + DESARROLLO
    # Sin las propinas de la partida: son las mismas filas de Tips Manager que ya tienen su
    # propio caso (como payroll_delivery.pending_rows, para no contar dos veces el dinero).
    return {'Caso': gm.text(h.get('nombre')) or 'Horas sin persona', 'Sucursal': cortas.get(h.get('sucursal'), h.get('sucursal') or '—'),
            'Qué está pendiente': pendiente(h.get('horas'), 0, h.get('prima')), 'Qué hacer': hacer}


# --------------------------------------------------------------------------------------
# Mensajes técnicos del control de descarga que solo repiten los casos de la tabla.
# Cada comprobación copia la condición de payroll_delivery.policy_reasons.

M_HORAS = 'Quedan horas o primas sin destino válido. Resuelve el perfil o puesto antes de descargar.'
M_PROPINAS = 'Quedan propinas o cargos sin destino válido. Confirma el destinatario o corrige el reporte original.'
M_TOTAL = 'El total monetario de los CSV no coincide al centavo con Tips Manager.'
M_SIN_VINCULO = 'Hay horas o primas pendientes sin empleado vinculado.'
M_TIPS_SIN_VINCULO = 'Hay empleados identificados en el reporte de propinas que aún no están vinculados.'
M_TM_SIN_VINCULO = 'Hay empleados de Tips Manager sin vinculación confirmada.'
M_EXCLUIDOS = 'Hay registros excluidos con horas; confirma su identidad antes de exportar.'
M_INTEGRIDAD = 'El motor registró un aviso bloqueante de integridad.'


def _cobertura(cases):
    personas = {(k[1], k[2]) for k in cases if k[0] == 'person'}
    turnos = {(k[1], k[2]) for k in cases if k[0] == 'time'}
    held = {h for case in cases.values() for h in case.get('held', [])}
    tips = {(k[1], k[2]) for k in cases if k[0] == 'tip'}
    tips |= {t for case in cases.values() for t in case.get('tip_rows', [])}
    return personas, turnos, held, tips


def _turnos(result, c):
    """Lo mismo que mide policy_reasons por empresa; None si no se puede medir."""
    info = result.get('gusto_run_audit', {}).get(c, {})
    shifts = result.get('gusto_shift_snapshot', {}).get(c)
    rates = info.get('salary'); reports = info.get('reports')
    if (info.get('error') or not isinstance(shifts, list) or not isinstance(rates, list) or len(rates) != len(shifts)
            or not isinstance(reports, list) or c not in result.get('by_company', {})):
        return None
    identities = result.get('confirmed_identities') or {}
    key = lambda code, t: (str(code or '').strip(), title(t))
    live = Counter(key(r.get('Código'), r.get('Puesto')) for r in reports if r.get('Estado') == 'OK')
    destinations = {key(r.get('gusto_employee_id'), r.get('title')) for r in result['by_company'][c]}
    fallan, worked, written = [], defaultdict(Decimal), defaultdict(Decimal)
    for shift, rate in zip(shifts, rates):
        h = _n(shift.get('hours'))
        if h == 0: continue
        k = key(shift.get('code'), shift.get('gusto_title'))
        worked[k] += h
        if (k not in destinations or live[k] != 1 or shift.get('excluded') or shift.get('pending')
                or not shift.get('identity_verified') or rate.get('UUID empleado Gusto') != identities.get(shift.get('toast_guid'))):
            fallan.append((shift, k, h))
    for r in csv.DictReader(StringIO(ge.csv_de_gusto(result['by_company'][c]))):
        written[key(r.get('gusto_employee_id'), r.get('title'))] += sum(_n(r.get(f)) for f in ('regular_hours', 'overtime_hours', 'double_overtime_hours'))
    return shifts, fallan, worked, written, destinations


def _csv_tips(result):
    total = Decimal(0)
    for rows in result.get('by_company', {}).values():
        for r in csv.DictReader(StringIO(ge.csv_de_gusto(rows))):
            total += sum(_n(r.get(f)) for f in ('cash_tips', 'paycheck_tips', 'custom_earning_distributed_service_charges'))
    return total


def explicados(blockers, result, cases):
    """Mensajes de bloqueo que solo repiten los casos de la tabla (comprobado con los datos)."""
    if not cases: return set()
    personas, turnos, held_cubiertos, tips_cubiertas = _cobertura(cases)
    pend = delivery.pending_tips(result)
    tips_ok = all((r.get('company'), r.get('row')) in tips_cubiertas for r in pend)
    held = [h for h in result.get('held_back', []) if _n(h.get('horas')) or _n(h.get('prima'))]
    held_ok = all(h.get('clave') in held_cubiertos for h in held)
    identities = result.get('confirmed_identities') or {}
    out = set()
    # Los registros excluidos con horas no son partida retenida (van en excluidos_con_horas),
    # pero sí tienen su pendiente: se dan por explicados si todos lo tienen.
    excluidos = result.get('excluidos_con_horas') or []
    horas_excl = _n(result.get('hours_excluded'))
    excl_ok = (bool(excluidos) or not horas_excl) and all(
        x.get('toast_guid') and any((cc, x.get('toast_guid')) in personas for cc in result.get('by_company', {})) for x in excluidos)
    if (held or excluidos or horas_excl) and held_ok and excl_ok: out.add(M_HORAS)
    if pend and tips_ok and 'Propinas y cargos: diferencia sin explicar en el detalle por fila.' not in blockers:
        out.add(M_PROPINAS)
    pendientes = sum((sum(_n(r.get(k)) for k in delivery.TIP_FIELDS) for r in pend), Decimal(0))
    if pend and tips_ok and abs(_n(result.get('tips_reported')) - _csv_tips(result) - pendientes) < CENTAVO:
        out.add(M_TOTAL)
    sin_vinculo = [h for h in held if not identities.get(h.get('toast_guid'))]
    if sin_vinculo and all(h.get('clave') in held_cubiertos for h in sin_vinculo): out.add(M_SIN_VINCULO)
    if pend and tips_ok: out.update((M_TIPS_SIN_VINCULO, M_TM_SIN_VINCULO))
    if excluidos and excl_ok: out.add(M_EXCLUIDOS)
    # Cada aviso bloqueante del motor ya sale en blockers con su propio texto (y su fila):
    # el mensaje general que policy_reasons agrega además no dice nada nuevo.
    bloqueantes = [a for a in result.get('avisos') or [] if a.get('nivel') == 'bloquea']
    if bloqueantes and all(a.get('texto') in blockers or a.get('tipo') == 'cuadre_tips' for a in bloqueantes):
        out.add(M_INTEGRIDAD)
    # Un turno que falla solo lo explica el caso de alguien con horas retenidas (o
    # excluidas), y solo si ese turno no está en el CSV: el de alguien cuyo caso es solo de
    # propinas, o uno que sí se escribió, falla por otra cosa.
    con_partidas = {(k[1], k[2]) for k, case in cases.items() if k[0] == 'person' and case.get('held')}
    con_partidas |= {(cc, x.get('toast_guid')) for x in excluidos for cc in result.get('by_company', {})
                     if (cc, x.get('toast_guid')) in personas}
    for c in result.get('by_company', {}):
        medido = _turnos(result, c)
        if medido is None: continue
        shifts, fallan, worked, written, destinations = medido
        abiertos = [s for s in shifts if s.get('open')]
        if abiertos and all((c, s.get('toast_guid')) in turnos for s in abiertos): out.add(f'{c}: turnos abiertos.')
        activos = [s for s in shifts if _n(s.get('hours')) > 0 and not identities.get(s.get('toast_guid'))]
        if activos and all((c, s.get('toast_guid')) in personas for s in activos):
            out.add(f'{c}: hay empleados con actividad sin vincular.')
        de_un_caso = lambda s, k: (c, s.get('toast_guid')) in con_partidas and k not in destinations
        if fallan and all(de_un_caso(s, k) for s, k, _ in fallan):
            out.add(f'{c}: hay turnos sin destino laboral verificado en el CSV.')
        de_casos = defaultdict(Decimal)
        for s, k, h in fallan:
            if de_un_caso(s, k): de_casos[k] += h
        if (de_casos and any(abs(worked[k] - written[k]) > HORA for k in set(worked) | set(written))
                and all(abs(worked[k] - de_casos[k] - written[k]) <= HORA for k in set(worked) | set(written))):
            out.add(f'{c}: las horas de uno o más destinos no cuadran con sus turnos de origen.')
    return {b for b in blockers if b in out}


def _sucursal_de(b, labels):
    for c, label in labels.items():
        if b.startswith(c + ':'): return c, label
    return None, '—'


DOS_REPORTES = ('Pulsa Quitar reporte guardado en los dos reportes de propinas y vuelve a subir cada uno en su sucursal '
                '(Gaslamp Quarter es Gaslamp y National City es Plaza Bonita).')
# Mensaje exacto (o su principio) -> (Caso, Qué está pendiente, Qué hacer), sin sucursal.
FIJOS = {
    'Genera una vista previa.': ('Vista previa', 'No hay vista previa', 'Pulsa Calcular vista previa.'),
    'Vuelve a calcular con la política de CSV completo vigente.': ('Vista previa', 'Se calculó con una versión anterior', 'Pulsa Actualizar vista previa.'),
    'La corrida corresponde a otra versión del motor.': ('Vista previa', 'Se calculó con una versión anterior', 'Pulsa Actualizar vista previa.'),
    'La entrega exige ambos CSV completos, sin captura manual; vuelve a calcular.': ('Vista previa', 'Se calculó con una versión anterior', 'Pulsa Actualizar vista previa.'),
    'El detalle de Tips Manager no coincide fila por fila con los reportes cargados.': (
        'Reportes de propinas', 'No coinciden con el cálculo', DOS_REPORTES + ' Si sigue, ' + _minuscula(DESARROLLO)),
    'Trazabilidad de propinas: no cuadra el total del reporte.': (
        'Reportes de propinas', 'El total del reporte no cuadra con sus filas', DOS_REPORTES + ' Si sigue, ' + _minuscula(DESARROLLO)),
    'No se pudo verificar el detalle de partidas pendientes.': (
        'Reportes de propinas', 'Una fila del reporte o una partida pendiente no se pudo leer',
        'Revisa en Toast que el reporte de Tips Manager no traiga filas sin nombre de empleado; vuelve a bajarlo y, aquí, '
        'pulsa Quitar reporte guardado y sube el nuevo. Si no es eso, ' + _minuscula(DESARROLLO)),
    'Los dos reportes de tips quedaron AL REVES': ('Reportes de propinas', 'Los dos reportes están en la sucursal equivocada', DOS_REPORTES),
    'El reporte de tips que se subio como': ('Reportes de propinas', 'Un reporte está en la sucursal equivocada', DOS_REPORTES),
    'Hay descansos sin clasificar; revisa las reglas antes de exportar.': (
        'Descansos de Toast', 'Toast trae un tipo de descanso que la app no conoce',
        'Pide a Desarrollo que lo clasifique (comida o descanso pagado); después pulsa Actualizar vista previa.'),
    'Hay diferencias de reparto sin explicar.': (
        'Reparto de horas extra', 'El reparto regular/OT/doble no coincide con Toast',
        'No cambies esas horas a mano en Gusto. ' + DESARROLLO),
}


def filas_de_bloqueo(b, result, labels):
    """Filas para un mensaje de bloqueo que no sale de un caso de la tabla."""
    c, sucursal = _sucursal_de(b, labels)
    texto = b
    for cc, label in labels.items(): texto = texto.replace(cc, label)
    fijo = next((v for k, v in FIJOS.items() if b == k or (k.endswith(('REVES', 'como')) and b.startswith(k))), None)
    if fijo:
        return [{'Caso': fijo[0], 'Sucursal': sucursal, 'Qué está pendiente': fijo[1], 'Qué hacer': fijo[2]}]
    if b.startswith('Toast tiene una sucursal sin empresa de Gusto'):
        return [{'Caso': 'Sucursal sin empresa en Gusto', 'Sucursal': '—', 'Qué está pendiente': 'Turnos que no entran a ningún CSV',
                 'Qué hacer': 'Toast tiene turnos en una sucursal que no tiene empresa en Gusto. Avisa a Desarrollo para '
                              'configurarla; mientras, no se puede descargar. Si el mensaje dice que no se pudieron leer '
                              'sus turnos, pulsa Actualizar datos.'}]
    if c and b.endswith('Revisa el puesto en Gusto.'):
        horas = defaultdict(Decimal); estados = {}
        for r in result.get('gusto_run_audit', {}).get(c, {}).get('salary', []):
            if r.get('Estado') in TARIFA and not r.get('Salaried') and _n(r.get('Horas del turno')) > 0:
                k = (r.get('Empleado Toast') or 'Sin nombre', r.get('Puesto Gusto') or 'sin título')
                horas[k] += _n(r.get('Horas del turno')); estados[k] = r['Estado']
        filas = [{'Caso': nombre, 'Sucursal': sucursal, 'Qué está pendiente': pendiente(horas[(nombre, puesto)]),
                  'Qué hacer': 'En Gusto, ' + TARIFA[estados[(nombre, puesto)]].format(p=_cita(puesto)) + ', y pulsa Actualizar datos.'}
                 for nombre, puesto in sorted(horas)]
        if filas: return filas
        return [{'Caso': 'Puestos de Gusto', 'Sucursal': sucursal, 'Qué está pendiente': 'Turnos en un puesto que no es por hora',
                 'Qué hacer': 'En Gusto, revisa los puestos de esta sucursal: deben pagarse por hora, con una sola tarifa '
                              'vigente y fecha de inicio válida. Luego pulsa Actualizar datos.'}]
    if c and b.endswith('verificación final de Gusto no disponible o incompleta.'):
        return [{'Caso': 'Comprobación de Gusto', 'Sucursal': sucursal, 'Qué está pendiente': 'No se pudo comprobar el catálogo al calcular',
                 'Qué hacer': 'Pulsa Comprobar conexiones y luego Actualizar datos (la vista previa se recalcula sola). '
                              'Si sigue, ' + _minuscula(DESARROLLO)}]
    if c and b.endswith('el CSV contiene un destino no verificado en el catálogo vigente.'):
        return [{'Caso': 'Catálogo de Gusto', 'Sucursal': sucursal, 'Qué está pendiente': 'El catálogo cambió desde el cálculo',
                 'Qué hacer': 'Pulsa Actualizar datos. Si sigue, algún perfil de la plantilla cambió en Gusto (nombre, baja, '
                              'alta o puesto): ' + _minuscula(DESARROLLO)}]
    if c and b.endswith('turnos abiertos.'):
        return [{'Caso': 'Turnos abiertos', 'Sucursal': sucursal, 'Qué está pendiente': 'Turnos sin hora de salida',
                 'Qué hacer': 'En Toast, ponles la hora de salida a los turnos abiertos y pulsa Actualizar datos.'}]
    if c and b.endswith('hay empleados con actividad sin vincular.'):
        return [{'Caso': 'Turnos sin persona', 'Sucursal': sucursal, 'Qué está pendiente': 'Horas de un registro que la app no puede vincular',
                 'Qué hacer': 'Toast tiene turnos de un registro que no está en su lista de empleados. En Toast, asigna esos '
                              'turnos a quien los trabajó (o bórralos si son un error) y pulsa Actualizar datos. Si no los '
                              'encuentras, ' + _minuscula(DESARROLLO)}]
    return [{'Caso': 'Control de la app', 'Sucursal': sucursal, 'Qué está pendiente': texto, 'Qué hacer': DESARROLLO}]


# Mensajes que ya quedan dichos por las filas de partidas sin pendiente (sin_tarjeta).
DE_PARTIDAS = (M_HORAS, M_SIN_VINCULO, 'Horas o primas pendientes sin identificación de sucursal o persona.')


def _fila_generica(case, labels):
    c = case.get('company') if isinstance(case, dict) else None
    return {'Caso': (case.get('label') if isinstance(case, dict) else None) or 'Pendiente', 'Sucursal': labels.get(c, c or '—'),
            'Qué está pendiente': pendiente(case.get('hours', 0), case.get('tips', 0), case.get('premium', 0)) if isinstance(case, dict) else '—',
            'Qué hacer': DESARROLLO}


def _filas_de_bloqueo_seguras(b, result, labels):
    try:
        return filas_de_bloqueo(b, result, labels)
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
        return [{'Caso': 'Control de la app', 'Sucursal': '—', 'Qué está pendiente': str(b), 'Qué hacer': DESARROLLO}]


def tabla(found, result, cases, blockers, labels, legacy=None):
    """(filas, por_caso, explicados).

    filas: lo que falta para descargar, una fila por caso y por bloqueo que no sale de un
    caso. por_caso: la fila de cada llave de action_cases, para repetirla en su tarjeta.
    explicados: los mensajes técnicos que solo repiten los casos.

    Es solo presentación: si algo falla al armarla, cada caso y cada mensaje sale con su
    fila genérica (pedir apoyo a Desarrollo) en lugar de tumbar la pantalla. El bloqueo de
    la descarga no depende de esta tabla.
    """
    try:
        return _tabla(found, result, cases, blockers, labels, legacy)
    except Exception:
        por_caso = {k: _fila_generica(case, labels) for k, case in cases.items()}
        filas = list(por_caso.values()) + [{'Caso': 'Control de la app', 'Sucursal': '—', 'Qué está pendiente': str(b),
                                            'Qué hacer': DESARROLLO} for b in blockers]
        return filas, por_caso, set()


def _tabla(found, result, cases, blockers, labels, legacy):
    por_caso = {}
    for k, case in cases.items():
        try:
            por_caso[k] = fila_de_caso(k, case, found, result, labels, legacy)
        except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
            por_caso[k] = _fila_generica(case, labels)
    orden = {'person': 0, 'time': 1, 'tip': 2}
    filas = [por_caso[k] for k in sorted(cases, key=lambda k: (orden.get(k[0], 9), por_caso[k]['Sucursal'], por_caso[k]['Caso']))]
    # Dos filas del reporte con el mismo nombre y el mismo importe son dos casos (y el doble
    # de dinero): se distinguen por su fila del reporte en lugar de juntarse.
    vistas = Counter(tuple(f[x] for x in COLUMNAS) for f in filas)
    for k, case in cases.items():
        f = por_caso[k]
        if k[0] == 'tip' and vistas[tuple(f[x] for x in COLUMNAS)] > 1:
            f['Caso'] += ' (fila ' + str((case.get('row') or {}).get('row', '')) + ' del reporte)'
    try:
        cortas = {**labels, **{f[0].get('short'): labels.get(c, c) for c, f in found.items() if f and f[0]}}
        sueltas = [fila_sin_tarjeta(h, cortas) for h in sin_tarjeta(result, cases)]
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
        sueltas = []
    filas.extend(sueltas)
    try:
        explicado = explicados(blockers, result, cases)
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
        explicado = set()
    bloqueo = []
    for b in blockers:
        if b in explicado or (sueltas and b in DE_PARTIDAS): continue
        bloqueo.extend(_filas_de_bloqueo_seguras(b, result, labels))
    # Solo se juntan los mensajes que dicen lo mismo (p. ej. dos de "Vista previa"); los casos
    # y las partidas nunca, aunque se vean iguales.
    return filas + list({tuple(f[k] for k in COLUMNAS): f for f in bloqueo}.values()), por_caso, explicado


# En Desarrollo no hay tarjeta abajo ni reportes de propinas: lo mismo, dicho desde ahí.
EN_DESARROLLO = (('Abajo, en este pendiente,', 'En Preparar nómina, en su pendiente,'),
                 ('abajo, en este pendiente', 'en Preparar nómina, en su pendiente'),
                 ('aquí, pulsa Quitar reporte guardado', 'en Preparar nómina, pulsa Quitar reporte guardado'),
                 ('Pulsa Quitar reporte guardado', 'En Preparar nómina, pulsa Quitar reporte guardado'))


def para_desarrollo(texto):
    for viejo, nuevo in EN_DESARROLLO:
        texto = texto.replace(viejo, nuevo)
    return texto


# Motivo de una fila de propinas (tip_trace 'reason'), legible.
MOTIVO_PROPINA = {
    'nombre_exacto': 'Nombre exacto', 'nombre_legacy': 'Mapa anterior',
    'nombre_legal_y_horas_puesto': 'Nombre legal y horas de puesto coinciden', 'nombre_no_encontrado': 'Nombre no encontrado',
    'nombre_ambiguo': 'Más de un registro posible', 'registro_excluido': 'Registro excluido',
    'vinculo_no_verificado': 'Identidad pendiente', 'puesto_sin_equivalencia': 'Puesto sin equivalencia',
    'puesto_no_autorizado': 'Puesto no autorizado para empleado', 'cuenta_sistema': 'Cuenta sin persona',
    'captura_propina_puesto_unico': 'Propina: único puesto de captura verificado',
    'captura_puesto_unico_verificado': 'Único puesto horario válido del empleado',
    'confirmacion_propina_no_vigente': 'Confirmación guardada que ya no vale',
}
