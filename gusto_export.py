"""Genera el CSV de Smart Import de Gusto, una empresa por archivo.

Uso:
    python gusto_export.py --start 2026-09-19 --end 2026-10-02 \\
        --tips-nc reference/tips_NC_2026-09-19_2026-10-02.csv \\
        --tips-gl reference/tips_GL_2026-09-19_2026-10-02.csv

Fuentes de cada columna:

  regular_hours / overtime_hours / double_overtime_hours
      Calculadas desde los punches de Toast con las reglas de California
      (ca_overtime.py). NO se copia el overtimeHours de Toast, que se calcula
      por restaurante y no trae double time.

  missed_break_hours
      Horas de prima de meal que detecta el motor: una hora por cada violacion
      (horas_de_prima en toast_payroll.py). En Gusto es "Break premium hours".
      Va en HORAS a proposito: Gusto la paga a su tarifa regular, en vez de
      que la herramienta adivine la tarifa. La columna
      custom_earning_meal_break_violation se deja VACIA; llenar las dos paga
      la prima dos veces porque Gusto no las deduplica.

  paycheck_tips / cash_tips / custom_earning_distributed_service_charges
      Del reporte EmployeeTipTotals de Toast (Reports > Labor > Tip
      management, vista By Day, exportable como CSV), columnas "after
      pooling". El nonCashTips de la API es PRE-pool y no sirve: en Gaslamp
      27 de 31 personas cobran algo distinto de lo que registraron, y en
      National City 32 personas de cocina cobran con cero en la API.
      El workspace usa complete_csv=True: las tres columnas se preparan en
      ambos archivos. El modo legacy conserva TIPS_A_MANO para consumidores
      anteriores, no para la entrega del workspace.

Reglas duras:
  - Una columna sin dato calculado va VACIA, nunca "0.0". En Smart Import los
    ceros sobrescriben y los blancos no tocan nada, asi que un 0.0 le afirma a
    Gusto un cero que nadie calculo.
  - El string de `title` se copia byte por byte del template, incluido el
    sufijo " (Primary)": es lo UNICO que le dice a Gusto a que job va el
    renglon.
  - La prima va una sola vez, en el renglon primario, imitando el patron de
    `reimbursement` del template. Los tips y los service charges van por
    puesto, como los trae el reporte.
  - custom_earning_distributed_service_charges es la gratuity del reporte
    (Cash + Non-cash gratuity after pooling): en Toast es el cargo obligatorio
    de mesas grandes, que es salario y no tip. NO son meal violations.
  - Ninguna fila cruza empresas: cada location es una LLC distinta.
  - Si algo queda sin mapear, no se escribe nada.

Archivos que deja una corrida (escribir_corrida, la misma funcion para la linea
de comandos y para la pantalla):

  gusto_import_<empresa>_<periodo>.csv   lo que se sube a Gusto
  retenidos_<periodo>.csv                quien no entra al CSV y se paga a mano,
                                         con sus horas regulares, de overtime y
                                         dobles
  corrida_<periodo>.json                 cuantas horas y cuantos turnos se
                                         leyeron de Toast por sucursal, y una
                                         huella de esos turnos; con eso
                                         cuadre_contra_toast distingue "Toast
                                         cambio despues de generar" de "faltan
                                         horas"
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
import statistics
import sys
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import build_maps
import ca_overtime
import toast_payroll
from toast_payroll import (FIRST_MEAL_WAIVER_CEILING_HOURS, GUSTO_COMPANIES,
                           MEAL_PREMIUM_HOURS_CAP_PER_DAY, horas_de_prima,
                           SECOND_MEAL_TRIGGER_HOURS,
                           NON_PERSON_MARKERS,
                           ToastClient, audit_time_entry, load_employee_map,
                           resolve_locations, write_csv)


# Que codigo armo un resultado. La app guarda el resultado en la sesion, y la
# sesion sobrevive a una actualizacion de la app: sin esto, un resultado de la
# version anterior se seguia mostrando y descargando debajo de las reglas
# nuevas. Con la gratuity de Bonita habria pasado: el CSV guardado la traia y la
# pantalla nueva decia que iba vacia. Sale del codigo mismo para que nadie
# tenga que acordarse de cambiarla. build_maps entra desde que la lista de
# retenidos usa su comparacion de nombres para decir a quien se parece alguien.
def _version_del_codigo() -> str:
    huella = hashlib.sha256()
    for fuente in (__file__, ca_overtime.__file__, toast_payroll.__file__,
                   build_maps.__file__, os.path.join(os.path.dirname(__file__), "payroll_exceptions.py")):
        with open(fuente, "rb") as h:
            huella.update(h.read())
    return huella.hexdigest()[:12]


VERSION_DEL_RESULTADO = _version_del_codigo()

# Columnas del template de Gusto, en orden. Se copian del archivo real.
GUSTO_COLUMNS = [
    "last_name", "first_name", "title", "gusto_employee_id",
    "regular_hours", "overtime_hours", "double_overtime_hours",
    "missed_break_hours", "bonus", "commission", "paycheck_tips", "cash_tips",
    "correction_payment", "custom_earning_distributed_service_charges",
    "custom_earning_meal_break_violation", "reimbursement", "personal_note",
]

# A donde va cada tipo de tip del reporte.
#
#   Cash tips after pooling     -> cash_tips      ya los cobro en efectivo,
#                                                 Gusto solo retiene impuesto
#   Non-cash tips after pooling -> paycheck_tips  se pagan en el cheque
#
# Esta cuenta trae nonCashTipsRoundingLoss en null en los 1,280 turnos
# revisados, campo que solo se puebla cuando los tips de tarjeta se pagan del
# cajon. Eso respalda que los de tarjeta van en el cheque. Si Toast Web dice
# "Pay out from the cash drawer" en Employees > Shift review > Payout options,
# cambiar esto a "cash_tips".
# Los avisos se emiten con tipo y datos, no solo como frase. La UI tiene que
# poder agrupar, contar y ofrecer un boton por caso, y para eso no puede leer de
# vuelta mis propias oraciones: ese es el camino por el que el texto y el dato se
# separan, que es exactamente como se perdieron 6.56 h de alguien (ver el aviso
# de RETENIDO que se emitia mientras la fila se borraba). El texto se sigue
# generando igual para quien lee la linea de comandos.
#
#   bloquea      el CSV saldria incorrecto; no se genera
#   accion       hay una decision humana que cambia dinero u horas
#   informativo  conviene saberlo, no cambia nada de lo que se paga
NIVELES = ("bloquea", "accion", "informativo")

# De cada tipo, en que seccion de la pantalla va y si pide una decision.
GRUPOS_DE_AVISO = {
    "semana_sin_confirmar":            "config",
    "falta_template":                  "config",
    "sucursal_sin_empresa_con_horas":  "sucursal",
    "sucursal_sin_empresa_sin_horas":  "sucursal",
    "retenido_sin_alta":               "alta_en_gusto",
    "retenido_tips_sin_identidad":     "alta_en_gusto",
    "registro_sin_ligar_sin_horas":    "alta_en_gusto",
    "excluido_con_horas":              "identidad",
    "confirmar_identidad":             "identidad",
    "retenido_homonimo":               "identidad",
    "persona_en_empresa_sin_procesar": "identidad",
    "tips_a_mano":                     "a_mano",
    "tips_sin_dueno":                  "tips",
    "tips_sin_ubicar":                 "tips",
    "propina_a_puesto_unico_revisar":  "tips",
    "sin_tips_del_pool":               "tips",
    "efectivo_en_puesto_inesperado":   "tips",
    "job_no_existe_en_gusto":          "jobs",
    "job_sin_title_en_gusto":          "jobs",
    "job_pagado_distinto":             "jobs",
    "horas_sin_renglon":               "jobs",
    "turnos_sin_job":                  "jobs",
    "turno_sin_clock_out":             "turnos",
    "turno_auto_cerrado":              "turnos",
    "turno_cerrado_en_cero":           "turnos",
    "turnos_repetidos":                "turnos",
    "septimo_dia_por_checada":         "turnos",
    "turnos_tocados_despues_del_cierre": "turnos",
    "descansos_no_tomados":            "descansos",
    "descanso_de_tipo_desconocido":    "descansos",
    "explicacion_incompleta":          "config",
    "cuadre_horas":                    "cuadre",
    "cuadre_tips":                     "cuadre",
    "cuadre_prima":                    "cuadre",
    "reporte_de_otra_sucursal":        "cuadre",
}

TITULOS_DE_GRUPO = {
    "cuadre":        "El cuadre no cierra",
    "a_mano":        "Tips y gratuity que se capturan a mano en Gusto",
    "alta_en_gusto": "Gente que no entra al CSV",
    "identidad":     "Identidades por confirmar",
    "tips":          "Tips que no llegan a nadie",
    "sucursal":      "Sucursales sin empresa de Gusto",
    "turnos":        "Turnos con problemas de marcaje",
    "jobs":          "Puestos que no coinciden entre Toast y Gusto",
    "descansos":     "Descansos no tomados",
    "config":        "Configuracion",
}

# Como llega a la herramienta una plantilla de Gusto mas nueva. Se dice igual en
# todos los avisos que mandan a actualizarla: la herramienta no consulta Gusto,
# asi que cambiar algo alla no cambia nada aqui hasta que se sube la plantilla.
COMO_ACTUALIZAR_LA_PLANTILLA = (
    "baja de Gusto la plantilla nueva, subela en 'Cambiar la configuracion de "
    "esta sesion' y vuelve a generar")
# Lo mismo para la columna "Que hacer" de la lista de retenidos, que va en
# infinitivo porque los avisos la citan despues de "Hay que".
ACTUALIZAR_LA_PLANTILLA = (
    "bajar de Gusto la plantilla nueva, subirla en 'Cambiar la configuracion de "
    "esta sesion' y volver a generar")

# Tolerancia del cierre de cuentas. Arriba de esto, el descuadre no se puede
# achacar a redondeo y bloquea: un CSV incompleto que parece completo es
# peor que no tener CSV.
TOLERANCIA_HORAS = 0.05
TOLERANCIA_TIPS = 0.50

NON_CASH_TIPS_COLUMN = "paycheck_tips"

# Que puestos reciben tips en EFECTIVO, por empresa. Es una regla del negocio,
# no del codigo: en Plaza Bonita solo Server, Bartender y Host; en Gaslamp
# ninguno. Se compara sin mayusculas porque el template de Gusto las escribe
# inconsistentes ('Server', 'Host', 'bartender').
#
# Esto NO mueve dinero. El reporte de tips sigue siendo la fuente y lo que diga
# va al CSV tal cual (o a la lista de lo que se captura a mano, en las empresas
# de TIPS_A_MANO); esta regla solo sirve para AVISAR cuando el efectivo cae
# en un puesto donde no se espera, que casi siempre significa que hay que
# mirar la politica en Tips Manager o el reporte. Medido en dos periodos: en
# Bonita solo Server trae efectivo ($79.55 y $73.00) y en Gaslamp nadie.
PUESTOS_CON_EFECTIVO = {
    "tacos-franc-bonita-llc": {"server", "bartender", "host"},
    "tacos-franc-gaslamp-llc": set(),
}

# Empresas cuyo dinero del reporte de tips NO va en el archivo: Tany lo captura
# a mano en Gusto. Pedido el 2026-11-09 para Plaza Bonita, primero los tips
# (Paycheck tips y Cash tips) y el mismo dia tambien la gratuity
# (custom_earning_distributed_service_charges). Tany captura el total, el
# "Tips and gratuity after pooling" del reporte, y con la gratuity en el
# archivo esa parte se pagaba dos veces.
#
# Las tres columnas van VACIAS, no en 0. Un cero sobrescribe: si el archivo se
# vuelve a importar despues de que ella capturo, le borra a todos lo capturado.
# Un blanco no toca nada.
#
# Lo que no va al archivo no se pierde: entra al cuadre como "a mano", y la
# pantalla lo lista por persona y puesto, con los nombres de Gusto, para
# capturarlo.
TIPS_A_MANO = {"tacos-franc-bonita-llc"}


def manual_tip_companies(result: dict) -> set:
    """Route according to the policy used for this particular result."""
    return set() if result.get("tip_delivery") == "csv_completo" else set(TIPS_A_MANO)

# La prima de meal nunca se escribe como monto: ver el docstring.
MEAL_PREMIUM_COLUMN = "missed_break_hours"

# Las columnas de dinero que van por puesto. La prima no: va en el primario.
COLUMNAS_DE_DINERO_POR_PUESTO = (
    "paycheck_tips", "cash_tips", "custom_earning_distributed_service_charges")


def dinero_del_renglon(fila: dict) -> float:
    """Tips y service charges de un renglon del CSV."""
    return sum(float(fila.get(c) or 0) for c in COLUMNAS_DE_DINERO_POR_PUESTO)


def dinero_en_puestos_no_primarios(filas: list) -> list:
    """Renglones de puesto NO primario que llevan dinero.

    Es la pregunta abierta mas cara: no esta comprobado que Gusto acepte dinero
    en esos renglones. La pantalla y el diagnostico lo calculaban cada uno por
    su lado y los dos contaban solo los tips: la gratuity, con la misma duda,
    quedaba fuera del aviso ($109.62 en Bonita del 3 al 16 de octubre).
    """
    return [f for f in filas
            if "(Primary)" not in f["title"] and dinero_del_renglon(f) > 0.005]


# Lo que cuenta como "si" en persona_confirmada. En un solo lugar para que la
# suma de horas entre empresas y el candado de una sola empresa lean la columna
# igual, y igual que confirmaciones.py, que acepta tambien "sí" con acento.
CONFIRMACIONES_AFIRMATIVAS = ("si", "sí", "s", "yes", "true", "1")


def es_confirmacion(valor: str) -> bool:
    return (valor or "").strip().lower() in CONFIRMACIONES_AFIRMATIVAS


def norm(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", (value or "").strip().lower())
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.split())


# ── a que sucursal pertenece cada reporte de tips ──
#
# Cada sucursal tiene su propia plantilla de personas, asi que los nombres de un
# reporte dicen de donde es. Medido en dos periodos: cada reporte coincide 100%
# con su sucursal y apenas 11-31% con la otra; ese traslape son las personas que
# trabajan en las dos. No hay ambiguedad posible.
#
# Existe porque en una corrida real del 2026-10-03/16 los dos reportes se
# subieron cruzados. La herramienta si lo detuvo — $26,696.21 sin explicar —
# pero en vez de decir lo obvio levanto 157 avisos de "no se pudieron ubicar
# los tips de X", uno por persona, que no ayudaban a nada.

def tip_identity(candidates, employees, verified, worked, role_hours, raw):
    """Exact-name matches only. A historical duplicate is resolved only with
    an existing verified link, exact legal name, matching positive period/job
    hours and no period shifts at all on every other archived record.
    No map is created and no historical Gusto amount is used.
    """
    candidates = sorted(candidates)
    if len(candidates) == 1:
        return candidates[0], "nombre_exacto"
    if not candidates:
        return None, "nombre_no_encontrado"
    hours = raw.get("hours", 0)
    if hours <= 0 or any(raw[k] < 0 for k in ("cash", "non_cash", "gratuity")):
        return None, "nombre_ambiguo"
    eligible = []
    for guid in candidates:
        e = employees[guid]
        legal = norm(f"{e.get('first_name_legal', '')} {e.get('last_name', '')}")
        if (guid in verified and e.get("gusto_employee_id") and not e.get("pendiente")
                and not e.get("excluir") and not e.get("deleted")
                and legal == norm(raw['employee'])
                and abs(role_hours.get((guid, norm(raw['job'])), 0) - hours) <= .02
                and all(employees[g].get("deleted") and g not in worked
                        for g in candidates if g != guid)):
            eligible.append(guid)
    return (eligible[0], "nombre_legal_y_horas_puesto") if len(eligible)==1 else (None, "nombre_ambiguo")


def single_tip_capture_title(titles, employee, guid, raw, role_hours, individual, jobs, location):
    """Pure tips only: an already verified employee has exactly one capture row.

    No changes to job or wage mapping. Preserve explicit individual overrides,
    including invalid/tombstoned ones. Require legal name and period/job hours
    to independently corroborate the source. Service charges and signed
    adjustments stay on the original review path.
    """
    if len(titles) != 1 or not titles[0] or employee.get('deleted') or employee.get('pendiente') or employee.get('excluir'):
        return ''
    if norm(titles[0]) == norm(raw['job']):
        return ''  # not a changed role; missing mapping still requires review
    if norm(f"{employee.get('first_name_legal', '')} {employee.get('last_name', '')}") != norm(raw['employee']):
        return ''
    if raw['gratuity'] != 0 or min(raw['cash'],raw['non_cash']) < 0 or raw['cash']+raw['non_cash'] <= .005:
        return ''
    hours = raw.get('hours',0)
    if hours <= 0 or abs(role_hours.get((guid,norm(raw['job'])),0)-hours) > .020000001:
        return ''
    matching = [j for (loc,j),(_,name) in jobs.items() if loc == location and norm(name)==norm(raw['job'])]
    if not matching or any((guid,j) in individual for j in matching):
        return ''
    return titles[0]


def tokens_de_nombre(nombre: str) -> frozenset:
    """Las palabras de un nombre, sin acentos ni mayusculas, para comparar."""
    texto = unicodedata.normalize("NFKD", nombre or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return frozenset(t for t in texto.replace(",", " ").lower().split() if len(t) > 2)


def coincidencia_por_sucursal(filas: list, plantillas: dict) -> dict:
    """{sucursal: que fraccion de las personas del reporte son de esa sucursal}.

    `plantillas` es {sucursal: conjunto de tokens_de_nombre}. Las cuentas de
    sistema (pedidos en linea) no cuentan: no son de ninguna plantilla.
    """
    gente = [tokens_de_nombre(f.get("employee", "")) for f in filas
             if not any(m in norm(f.get("employee", "")) for m in NON_PERSON_MARKERS)]
    gente = [g for g in gente if g]
    if not gente:
        return {}
    return {sucursal: sum(1 for g in gente if g in nombres) / len(gente)
            for sucursal, nombres in plantillas.items()}


# Cuanta ventaja tiene que tener otra sucursal para decir que el reporte es suyo.
# Con los datos reales la diferencia es de 69 a 89 puntos; 40 deja margen de
# sobra para una sucursal con mucha gente compartida sin dar falsos positivos.
MARGEN_DE_SUCURSAL = 0.40


def sucursal_mas_probable(coincidencia: dict) -> str:
    """De que sucursal es un reporte, solo si gana con claridad; si no, "".

    Para reconocer el archivo SIN que nadie diga a que casilla va: los dos se
    bajan de Toast con el mismo nombre, asi que el contenido es lo unico que
    los distingue.
    """
    if not coincidencia:
        return ""
    orden = sorted(coincidencia.items(), key=lambda kv: -kv[1])
    mejor, valor = orden[0]
    segundo = orden[1][1] if len(orden) > 1 else 0.0
    if valor - segundo >= MARGEN_DE_SUCURSAL:
        return mejor
    return ""


def sucursal_real_del_reporte(asignada: str, coincidencia: dict) -> str:
    """La sucursal a la que de verdad pertenece el reporte, o "" si esta bien."""
    if not coincidencia or asignada not in coincidencia:
        return ""
    mejor = max(coincidencia, key=coincidencia.get)
    if mejor != asignada and coincidencia[mejor] - coincidencia[asignada] >= MARGEN_DE_SUCURSAL:
        return mejor
    return ""


def money(value: str) -> float:
    import re
    cleaned = re.sub(r"[^0-9.\-]", "", (value or ""))
    try:
        return float(cleaned) if cleaned not in ("", "-", ".") else 0.0
    except ValueError:
        return 0.0


def slug(company: str) -> str:
    """Nombre corto de la empresa para el nombre del archivo."""
    return (company or "sin-empresa").replace("tacos-franc-", "").replace("-llc", "")


def parse_day(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(f"Fecha invalida: {value}. Usa YYYY-MM-DD.")


def load_template(path: str) -> list:
    """Lee el template de Gusto conservando el string exacto de title."""
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def load_tip_report(path: str) -> list:
    """Lee el EmployeeTipTotals de Toast y devuelve las filas crudas.

    La columna Employee viene como "Nombre Apellido" (el nombre LEGAL de Toast,
    no el preferido), y Job como el job de Toast. Resolver eso a
    (gusto_employee_id, title de Gusto) se hace en build(), con el employee_map
    y el job_map, que ya estan validados. Hacerlo con heuristicas de nombre aqui
    perdia el 54% de los tips: el reporte escribe el apellido
    compuesto separado y el template de Gusto lo escribe junto.
    """
    if not path:
        return []

    if hasattr(path, "read"):          # archivo subido desde Streamlit
        data = path.read()
        if isinstance(data, bytes):
            data = data.decode("utf-8-sig")
        handle = io.StringIO(data)
        close = False
    else:
        if not os.path.exists(path):
            raise RuntimeError(f"No existe el reporte de tips: {path}")
        handle = open(path, newline="", encoding="utf-8-sig")
        close = True

    COLUMNAS_NECESARIAS = (
        "Employee", "Job", "Hours worked",
        "Cash tips after pooling", "Non-cash tips after pooling",
        "Cash gratuity after pooling", "Non-cash gratuity after pooling",
        "Tips and gratuity after pooling",
    )

    rows = []
    try:
        lector = csv.DictReader(handle)
        # Sin esto, un archivo con otros encabezados devolvia puros ceros y el
        # cierre de tips daba 0.00 contra si mismo: la app decia "cuadra" con
        # los tips en blanco para las 72 personas.
        faltan = [c for c in COLUMNAS_NECESARIAS
                  if c not in (lector.fieldnames or [])]
        if faltan:
            raise RuntimeError(
                "El reporte de tips no tiene las columnas esperadas. Faltan: "
                + ", ".join(faltan)
                + ". Tiene que ser el EmployeeTipTotals de Toast Web "
                  "(Reports > Labor > Tip management, vista By Day).")
        for row in lector:
            rows.append({
                "employee": (row.get("Employee") or "").strip(),
                "job": (row.get("Job") or "").strip(),
                "hours": money(row.get("Hours worked")),
                "cash": money(row.get("Cash tips after pooling")),
                "non_cash": money(row.get("Non-cash tips after pooling")),
                "gratuity": (money(row.get("Cash gratuity after pooling"))
                             + money(row.get("Non-cash gratuity after pooling"))),
            })
    finally:
        if close:
            handle.close()
    return rows


def load_job_map(path: str = "") -> dict:
    """{(location, toast_job_normalizado): gusto_title}."""
    path = path or toast_payroll.data_path("job_map.csv")
    if not os.path.exists(path):
        return {}
    mapping = {}
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            title = (row.get("gusto_title") or "").strip()
            if title:
                mapping[(row.get("toast_location", "").strip(),
                         norm(row.get("toast_job")))] = title
    return mapping


def confirmed_job_map(path: str = "") -> dict:
    """Mapa estricto sólo para auditoría Gusto; no cambia el motor existente."""
    path = path or toast_payroll.data_path("job_map.csv")
    if not os.path.exists(path):
        return {}
    mapping, ambiguous = {}, set()
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            key = ((row.get("toast_location") or "").strip(), norm(row.get("toast_job")))
            dest = (row.get("gusto_title") or "").strip()
            action = (row.get("accion") or "").strip().upper()
            if key in mapping or action in ("CONFIRMAR", "EXCLUIR") or not dest:
                ambiguous.add(key)
            else:
                mapping[key] = dest
    return {k:v for k,v in mapping.items() if k not in ambiguous}


def blank_or(value: float, decimals: int = 2) -> str:
    """Vacio cuando no hay nada que afirmar. Nunca '0.0'."""
    return f"{value:.{decimals}f}" if value else ""


# ── piezas chicas que comparten build(), los archivos de la corrida y el cuadre ──

DIAS_DE_LA_SEMANA = ("lunes", "martes", "miercoles", "jueves", "viernes",
                     "sabado", "domingo")
MESES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct",
         "nov", "dic")

# Un turno CERRADO que vale 0 h pagables y duro mas que esto se avisa. Una
# checada de segundos es alguien que se equivoco de boton y no se le debe nada;
# media hora en cero es trabajo que Toast no esta contando, y sin aviso esa
# persona cobra de menos sin que nadie lo vea.
MINUTOS_DE_UN_TURNO_EN_CERO = 5


def dia_en_palabras(dia) -> str:
    """'20260907' -> 'lunes 7 de sep'.

    Toast entrega el dia como YYYYMMDD, y asi no lo lee quien corre la nomina.
    """
    fecha = ca_overtime.parse_business_date(dia)
    return (f"{DIAS_DE_LA_SEMANA[fecha.weekday()]} {fecha.day} de "
            f"{MESES[fecha.month - 1]}")


def instante_en_california(valor) -> datetime | None:
    """Un datetime o su texto ISO, en hora de California; None si no es fecha.

    Con zona se convierte a la del restaurante; sin zona se deja como viene.
    """
    if isinstance(valor, str):
        try:
            valor = datetime.fromisoformat(valor)
        except ValueError:
            return None
    if not isinstance(valor, datetime):
        return None
    if valor.tzinfo is not None:
        valor = valor.astimezone(ZoneInfo(toast_payroll.TOAST_TIMEZONE))
    return valor


def hora_en_palabras(valor) -> str:
    """Un instante como lo lee una persona: 'sabado 28 de nov a las 16:05'.

    Acepta un datetime o su texto ISO, y si trae zona lo pasa a hora de
    California, que es la del restaurante. Cualquier otro texto se devuelve
    tal cual: quien lo escribio ya lo dijo a su manera.
    """
    instante = instante_en_california(valor)
    if instante is None:
        return str(valor)
    return f"{dia_en_palabras(instante.date())} a las {instante:%H:%M}"


def duracion_en_palabras(minutos: float) -> str:
    """95.4 -> '1 h 35 min'; 12 -> '12 min'."""
    total = int(round(minutos))
    horas, resto = divmod(total, 60)
    if horas and resto:
        return f"{horas} h {resto} min"
    return f"{horas} h" if horas else f"{resto} min"


def instante_de_toast(texto) -> datetime | None:
    """Una fecha de Toast en hora de California; None si no viene o no se entiende.

    Es para createdDate y modifiedDate, que no deciden nada de lo que se paga:
    si un dia Toast los manda en otro formato se pierde el aviso que sale de
    ellos, no la nomina.
    """
    try:
        return toast_payroll.to_local_dt(texto)
    except (TypeError, ValueError, AttributeError):
        return None


def turnos_vivos_sin_repetir(entries: list) -> tuple:
    """(turnos sin los borrados y con cada guid una sola vez, los que sobraban).

    La consulta a Toast es un dia por llamada. Si Toast devolviera el mismo
    turno en dos dias, sin esto se contaria dos veces: horas pagadas doble y
    overtime de mas. Se queda el primero que llega, que es el del dia en que
    arranco el turno. Un turno sin guid no se puede comparar y se deja pasar.
    """
    vistos = set()
    vivos, repetidos = [], []
    for turno in entries:
        if turno.get("deleted"):
            continue
        guid = turno.get("guid")
        if guid:
            if guid in vistos:
                repetidos.append(turno)
                continue
            vistos.add(guid)
        vivos.append(turno)
    return vivos, repetidos


def reparto_que_suma(horas: float, partes: dict | None) -> dict:
    """Regular, overtime y doble a dos decimales que suman exactamente `horas`.

    Es para la lista de quien se paga a mano: tres numeros que no suman el
    total dejan a quien captura sin saber cual creer. Cada parte se redondea y
    el centesimo que sobre o falte va a la mas grande, que es donde menos pesa.

    Devuelve None en las tres cuando no hay reparto que afirmar (sin horas, o
    partes que no cuadran con el total): esa celda va VACIA y no en cero, porque
    un cero dice "no tuvo overtime" y eso no lo calculo nadie.
    """
    vacio = {"regular": None, "overtime": None, "doble": None}
    total = round(horas, 2)
    if not partes or total <= 0.005:
        return vacio
    crudas = {"regular": partes.get("regular", 0.0),
              "overtime": partes.get("overtime", 0.0),
              "doble": partes.get("double", 0.0)}
    if abs(sum(crudas.values()) - horas) > 0.02:
        return vacio
    centesimos = {k: int(round(v * 100)) for k, v in crudas.items()}
    mayor = max(crudas, key=crudas.get)
    centesimos[mayor] += int(round(total * 100)) - sum(centesimos.values())
    return {k: v / 100 for k, v in centesimos.items()}


def frase_del_reparto(fila: dict) -> str:
    """' (40.00 regulares, 3.59 de overtime)' para un aviso; '' si no se sabe."""
    if fila.get("regular") is None:
        return ""
    extra = [(fila["overtime"], "de overtime"), (fila["doble"], "dobles")]
    if not any(horas > 0.005 for horas, _ in extra):
        return " (todas regulares)"
    partes = [f"{fila['regular']:.2f} regulares"] if fila["regular"] > 0.005 else []
    partes += [f"{horas:.2f} {que}" for horas, que in extra if horas > 0.005]
    return " (" + ", ".join(partes) + ")"


def reparto_en_columnas(fila: dict) -> str:
    """'reg 40.00  OT 3.59  DT 0.00' para la linea de comandos y el diagnostico."""
    if fila.get("regular") is None:
        # Sin horas no hay nada que repartir; con horas, se dice que falta.
        return "" if fila.get("horas", 0) <= 0.005 else "reparto sin calcular"
    return (f"reg {fila['regular']:.2f}  OT {fila['overtime']:.2f}  "
            f"DT {fila['doble']:.2f}")


def tiene_algo_retenido(fila: dict) -> bool:
    """Si una fila de retenidos trae algo que pagar: horas, tips o prima."""
    return (fila["horas"] > 0.005 or fila["tips"] > 0.005
            or fila.get("prima", 0) > 0.005)


# ── por que el reparto de una persona no es el de Toast ──
#
# El total de horas de cada persona es el de Toast. Lo que cambia en unas pocas
# es en que columna caen, porque ca_overtime aplica dos reglas de California
# que Toast no aplica: el septimo dia seguido de la semana laboral (las primeras
# 8 h a 1.5x y el resto a 2x) y el doble arriba de 12 h en un dia. Quien corre
# la nomina compara columna por columna contra Toast, y sin esta explicacion lo
# lee como "horas mal calculadas". Paso con el periodo 2026-11-14/27.

# Cuanto tiene que diferir una columna para que valga la pena explicarlo.
TOLERANCIA_DEL_REPARTO = 0.02

# Un dia con menos de esto trabajado es una checada, no una jornada. El motor lo
# cuenta igual como dia trabajado, y esta bien que no adivine; pero si esa
# checada es la que completa los siete dias de la semana, de ella depende que
# todo el septimo dia se pague con prima. Medido: checadas de 36 a 108 segundos
# en el dia libre movieron de 5 a 14 horas de regular a overtime en dos
# personas. Eso se le pregunta a quien corre la nomina.
MINUTOS_DE_UNA_CHECADA_CORTA = 15

# La tercera razon por la que el reparto puede no ser el de Toast: Toast
# calcula cada registro de empleado por separado y la herramienta suma los de
# una misma persona. No es una regla del motor, asi que su nombre vive aqui.
REGLA_VARIOS_REGISTROS = "varios registros de Toast"

# Las tres columnas de horas, en el orden en que una hora "sube" de una a otra.
COLUMNAS_DE_HORAS = ("regular", "overtime", "doble")


def minutos_en_palabras(minutos: float) -> str:
    """Como duracion_en_palabras, pero una checada de segundos no dice '0 min'."""
    return "menos de 1 min" if minutos < 0.5 else duracion_en_palabras(minutos)


def frase_de_movimientos(movimientos: list) -> str:
    """'8.00 h pasan de regular a overtime y 3.86 h de overtime a doble'."""
    partes = [f"{m['horas']:.2f} h {'pasan ' if i == 0 else ''}de {m['de']} a {m['a']}"
              for i, m in enumerate(movimientos)]
    if len(partes) <= 1:
        return "".join(partes)
    return ", ".join(partes[:-1]) + " y " + partes[-1]


def frase_de_checadas(checadas: list) -> str:
    """'la checada de 1 min del jueves 19 de nov'; con varias, las dice todas."""
    dichas = [f"de {minutos_en_palabras(c['minutos'])} del {dia_en_palabras(c['dia'])}"
              for c in checadas]
    if len(dichas) == 1:
        return f"la checada {dichas[0]}"
    return "las checadas " + ", ".join(dichas[:-1]) + " y " + dichas[-1]


def septimos_dias(calculo: dict, horas_de_la_persona: dict, start: date,
                  end_inclusive: date) -> list:
    """Los septimos dias que el motor le aplico a una persona dentro del periodo.

    `calculo` es lo que devolvio compute_overtime para esa persona y
    `horas_de_la_persona` sus horas por dia, {date: horas}. De cada uno dice:

      a_overtime           horas que serian regulares sin la regla y con ella
                           son overtime. Sale de comparar el tiempo recto que
                           el motor dejo en la semana contra el que habria con
                           solo las 8 diarias y las 40 semanales.
      doble                horas dobles de ese dia
      doble_por_la_regla   de esas, las que sin la regla serian overtime (lo
                           demas ya seria doble por pasar de 12 h)
      checadas             los otros dias de esa semana con menos de
                           MINUTOS_DE_UNA_CHECADA_CORTA trabajados
    """
    salida = []
    for dia, partes in sorted((calculo.get("days") or {}).items()):
        if not (start <= dia <= end_inclusive):
            continue
        if not str(partes.get("rule", "")).startswith(ca_overtime.RULE_SEVENTH_DAY):
            continue
        semana = ca_overtime.workweek_start(dia)
        dias = [semana + timedelta(days=i) for i in range(7)]
        horas = {d: horas_de_la_persona.get(d, 0.0) for d in dias}
        rectas = sum(min(h, ca_overtime.DAILY_OT_THRESHOLD) for h in horas.values())
        sin_la_regla = min(rectas, ca_overtime.WEEKLY_OT_THRESHOLD)
        con_la_regla = ((calculo.get("weeks") or {}).get(semana) or {}).get(
            "regular", sin_la_regla)
        doble = partes.get("double", 0.0)
        doble_sin_la_regla = max(0.0, horas[dia] - ca_overtime.DAILY_DT_THRESHOLD)
        salida.append({
            "dia": dia,
            "horas": horas[dia],
            "a_overtime": max(0.0, sin_la_regla - con_la_regla),
            "doble": doble,
            "doble_por_la_regla": max(0.0, doble - doble_sin_la_regla),
            "checadas": [
                {"dia": d.strftime("%Y%m%d"), "minutos": round(horas[d] * 60, 1)}
                for d in dias
                if d != dia
                and 0 < horas[d] < MINUTOS_DE_UNA_CHECADA_CORTA / 60.0],
        })
    return salida


def reparto_contra_toast(dias_de_toast: dict, calculo: dict,
                         horas_de_la_persona: dict, septimos: list,
                         varios_registros: bool = False) -> dict | None:
    """Compara el reparto de alguien en una empresa con el de Toast, y lo explica.

    dias_de_toast         {date: {"regular", "overtime", "horas"}}: lo que
                          Toast dice de sus turnos del periodo en esa empresa
    calculo               lo que devolvio compute_overtime para la persona
    horas_de_la_persona   {date: horas} de TODA la persona; si trabaja en dos
                          empresas, a cada una le toca su proporcion del dia,
                          que es como se reparte en el CSV
    septimos              lo que devolvio septimos_dias para la persona

    Devuelve None si el reparto es el de Toast (ninguna columna difiere en mas
    de TOLERANCIA_DEL_REPARTO y no hay horas dobles). Si no, el reparto de
    cada lado, los motivos dia por dia y el residuo: lo que difiere SIN que lo
    explique ninguna regla. El residuo no se calla. Sale de comparar contra lo
    que Toast trae de verdad, no contra lo que deberia traer, asi que si un dia
    Toast calcula distinto, o la herramienta reparte mal, aqui se ve.
    """
    de_toast = {"regular": 0.0, "overtime": 0.0}
    nuestro = {"regular": 0.0, "overtime": 0.0, "doble": 0.0}
    proporcion = {}
    motivos = []
    # De cada septimo dia, cuanto de su doble es por la regla del septimo dia;
    # lo demas ya seria doble por pasar de 12 h.
    doble_del_septimo = {s["dia"]: s.get("doble_por_la_regla") for s in septimos}
    for dia, toast in sorted(dias_de_toast.items()):
        de_toast["regular"] += toast["regular"]
        de_toast["overtime"] += toast["overtime"]
        partes = (calculo.get("days") or {}).get(dia)
        del_dia = horas_de_la_persona.get(dia, 0.0)
        if not partes or del_dia <= 0:
            continue
        proporcion[dia] = toast["horas"] / del_dia
        nuestro["regular"] += partes["regular"] * proporcion[dia]
        nuestro["overtime"] += partes["overtime"] * proporcion[dia]
        doble = partes["double"] * proporcion[dia]
        nuestro["doble"] += doble
        if doble > 0.005:
            # Toast no tiene horas dobles: toda hora doble es una que Toast
            # cuenta como overtime. Solo dos reglas las producen, y en un
            # septimo dia de mas de 12 h las dos: lo que pasa de 12 seria doble
            # de todos modos. Se dicen aparte para que esta explicacion y el
            # aviso de la checada den el mismo numero: antes aqui salian 5.00 h
            # "por el septimo dia" y en el aviso 4.00, y en la misma pantalla
            # se leia como contradiccion.
            es_septimo = str(partes["rule"]).startswith(ca_overtime.RULE_SEVENTH_DAY)
            por_el_septimo = 0.0
            if es_septimo:
                suyo = doble_del_septimo.get(dia)
                por_el_septimo = (doble if suyo is None
                                  else min(doble, suyo * proporcion[dia]))
            for regla, horas in ((ca_overtime.RULE_SEVENTH_DAY, por_el_septimo),
                                 (ca_overtime.RULE_DAILY_DOUBLE,
                                  doble - por_el_septimo)):
                if horas > 0.005:
                    motivos.append({
                        "dia": dia.strftime("%Y%m%d"), "regla": regla,
                        "horas": horas, "de": "overtime", "a": "doble",
                        "checadas": []})

    checadas_de = {}
    for septimo in septimos:
        clave = septimo["dia"].strftime("%Y%m%d")
        checadas_de[clave] = list(septimo["checadas"])
        # Lo que el septimo dia saco del tiempo recto de la semana.
        suyo = septimo["a_overtime"] * proporcion.get(septimo["dia"], 0.0)
        if suyo > 0.005:
            motivos.append({
                "dia": clave, "regla": ca_overtime.RULE_SEVENTH_DAY,
                "horas": suyo, "de": "regular", "a": "overtime", "checadas": []})
    for motivo in motivos:
        if motivo["regla"] == ca_overtime.RULE_SEVENTH_DAY:
            motivo["checadas"] = list(checadas_de.get(motivo["dia"], []))

    diferencia = {"regular": nuestro["regular"] - de_toast["regular"],
                  "overtime": nuestro["overtime"] - de_toast["overtime"],
                  "doble": nuestro["doble"]}
    if (abs(diferencia["regular"]) <= TOLERANCIA_DEL_REPARTO + 1e-6
            and abs(diferencia["overtime"]) <= TOLERANCIA_DEL_REPARTO + 1e-6
            and nuestro["doble"] <= 0.005):
        return None

    def lo_que_falta_explicar() -> dict:
        suma = dict.fromkeys(COLUMNAS_DE_HORAS, 0.0)
        for motivo in motivos:
            suma[motivo["de"]] -= motivo["horas"]
            suma[motivo["a"]] += motivo["horas"]
        return {c: diferencia[c] - suma[c] for c in COLUMNAS_DE_HORAS}

    residuo = lo_que_falta_explicar()
    cruzado = (residuo["overtime"] - residuo["regular"]) / 2
    if (varios_registros and abs(cruzado) > TOLERANCIA_DEL_REPARTO
            and abs(residuo["regular"] + residuo["overtime"]) <= TOLERANCIA_DEL_REPARTO
            and abs(residuo["doble"]) <= TOLERANCIA_DEL_REPARTO):
        # Con mas de un registro de Toast, lo que queda entre regular y
        # overtime es que la herramienta mide las 8 diarias y las 40 semanales
        # sobre la suma de sus registros, y Toast sobre cada uno.
        motivos.append({
            "dia": "", "regla": REGLA_VARIOS_REGISTROS, "horas": abs(cruzado),
            "de": "regular" if cruzado > 0 else "overtime",
            "a": "overtime" if cruzado > 0 else "regular", "checadas": []})
        residuo = lo_que_falta_explicar()

    # Lo que explican los motivos, columna por columna y sin redondear: quien
    # compare contra otro reparto (el del archivo) lo necesita asi.
    movido = dict.fromkeys(COLUMNAS_DE_HORAS, 0.0)
    for motivo in motivos:
        movido[motivo["de"]] -= motivo["horas"]
        movido[motivo["a"]] += motivo["horas"]
    orden = {"regular": 0, "overtime": 1}
    motivos.sort(key=lambda m: (m["dia"] == "", m["dia"], orden.get(m["de"], 2)))
    for motivo in motivos:
        motivo["horas"] = round(motivo["horas"], 2)
    total = sum(nuestro.values())
    nuestro_a_centesimos = reparto_que_suma(total, {
        "regular": nuestro["regular"], "overtime": nuestro["overtime"],
        "double": nuestro["doble"]})
    if nuestro_a_centesimos["regular"] is None:
        nuestro_a_centesimos = {c: round(v, 2) for c, v in nuestro.items()}
    return {
        "horas": round(total, 2),
        "toast": {c: round(v, 2) for c, v in de_toast.items()},
        "herramienta": nuestro_a_centesimos,
        "motivos": motivos,
        "movido": {c: round(v, 4) for c, v in movido.items()},
        "residuo": {c: round(v, 2) + 0.0 for c, v in residuo.items()},
        "explicado": all(abs(v) <= TOLERANCIA_DEL_REPARTO + 1e-6
                         for v in residuo.values()),
    }


def frase_del_residuo(residuo: dict) -> str:
    """Lo que difiere de Toast sin que lo explique ninguna regla, en palabras."""
    regular, overtime = residuo.get("regular", 0.0), residuo.get("overtime", 0.0)
    doble = residuo.get("doble", 0.0)
    if (abs(regular + overtime + doble) > TOLERANCIA_DEL_REPARTO
            or abs(doble) > TOLERANCIA_DEL_REPARTO):
        # No es un cambio entre regular y overtime: se dice columna por columna.
        return (f"la diferencia con Toast que queda es de {regular:+.2f} h "
                f"regulares, {overtime:+.2f} h de overtime y {doble:+.2f} h dobles")
    cuantas = abs(overtime - regular) / 2
    if overtime > regular:
        return (f"{cuantas:.2f} h estan como overtime en la herramienta y como "
                f"regulares en Toast")
    return (f"{cuantas:.2f} h estan como regulares en la herramienta y como "
            f"overtime en Toast")


def por_que_del_reparto(entrada: dict) -> str:
    """El "por que" de una persona, dia por dia, para la tabla de la pantalla."""
    frases = []
    por_dia = defaultdict(list)
    for motivo in entrada.get("motivos") or []:
        por_dia[(motivo["dia"], motivo["regla"])].append(motivo)
    for (dia, regla), movimientos in por_dia.items():
        cambia = frase_de_movimientos(movimientos)
        if regla == REGLA_VARIOS_REGISTROS:
            frases.append(
                f"Tiene mas de un registro de Toast y la herramienta suma sus "
                f"horas para medir el dia y la semana (Toast calcula cada "
                f"registro aparte), asi que {cambia}.")
        elif regla == ca_overtime.RULE_SEVENTH_DAY:
            checadas = movimientos[0].get("checadas") or []
            contando = f", contando {frase_de_checadas(checadas)}" if checadas else ""
            # Presentado como hecho se lee "asi es y ya"; con una checada de
            # minutos de por medio hay una decision pendiente, y se dice donde.
            pendiente = (
                (" Eso depende de esas checadas: hay que decidir que fueron, en "
                 "\"Antes de subir\"." if len(checadas) > 1 else
                 " Eso depende de esa checada: hay que decidir que fue, en "
                 "\"Antes de subir\".")
                if checadas else "")
            frases.append(
                f"{dia_en_palabras(dia).capitalize()}: fue su septimo dia seguido "
                f"de trabajo en la semana{contando}, asi que {cambia}.{pendiente}")
        elif (dia, ca_overtime.RULE_SEVENTH_DAY) in por_dia:
            # El mismo dia ya se nombro por el septimo dia: esto es lo que
            # seguiria siendo doble aunque no lo fuera.
            frases.append(
                f"Ademas ese dia trabajo mas de 12 horas, asi que {cambia}; eso "
                f"no depende del septimo dia.")
        else:
            frases.append(
                f"{dia_en_palabras(dia).capitalize()}: trabajo mas de 12 horas "
                f"ese dia, asi que {cambia}.")
    if not entrada.get("explicado", True):
        frases.append(
            f"SIN EXPLICAR: {frase_del_residuo(entrada['residuo'])}, y no es por "
            f"el septimo dia ni por las 12 horas. Revisalo contra Toast y avisa "
            f"a quien administra la herramienta.")
    fuera = entrada.get("horas_fuera_del_archivo", 0.0)
    if entrada.get("donde") == "parte" and fuera > 0.005:
        frases.append(
            f"Ademas, {fuera:.2f} h de esta persona no van en el archivo: estan "
            f"en la lista de quien se paga a mano.")
    return " ".join(frases)


# ── los archivos de una corrida ──

# La hora en que se leyo Toast, en hora de California. build() la pone en el
# resultado con esta llave; escribir_corrida la copia al registro de la corrida,
# el cuadre contra Toast la menciona, la pantalla la muestra junto al veredicto
# y el nombre con el que se descarga cada archivo la lleva.
CLAVE_HORA_DE_LECTURA = "toast_leido_en"

# Las columnas del archivo de retenidos. Las que ya tenia (nombre, horas, tips,
# prima, motivo, que_hacer) siguen con su nombre. Las nuevas existen porque a
# esta gente se le paga a mano: sin regular, overtime y doble por separado se
# le puede pagar de menos el overtime.
COLUMNAS_DE_RETENIDOS = [
    "nombre", "sucursal", "horas", "regular", "overtime", "doble", "tips",
    "prima", "motivo", "detalle", "que_hacer", "toast_guid",
]


def marca_del_periodo(start: date, end_inclusive: date) -> str:
    """'20261114_20261127': lo que llevan en el nombre los archivos de una corrida."""
    return f"{start:%Y%m%d}_{end_inclusive:%Y%m%d}"


def nombre_del_csv(company: str, marca: str) -> str:
    return f"gusto_import_{slug(company)}_{marca}.csv"


def nombre_de_descarga(company: str, marca: str, leido_en=None) -> str:
    """El nombre con el que se BAJA el CSV: el de siempre mas cuando se leyo Toast.

        gusto_import_bonita_20261114_20261127_generado_20261130_1512.csv

    El archivo es una foto de Toast, y dos fotos del mismo periodo se llamaban
    igual: si Toast se corregia despues de bajar la primera, nada distinguia
    cual era la buena. La hora es la de California. El archivo temporal que
    revisan los tests conserva el nombre corto (nombre_del_csv), y dentro del
    CSV no se agrega nada: Gusto lo rechazaria.
    """
    base = nombre_del_csv(company, marca)
    return f"{base[:-len('.csv')]}{sufijo_de_lectura(leido_en)}.csv"


def sufijo_de_lectura(leido_en) -> str:
    """'_generado_20261130_1512', o '' si no se sabe cuando se leyo Toast.

    Lo llevan el nombre con que se baja cada CSV y el del diagnostico: los dos
    son fotos de Toast, y el diagnostico de una corrida no debe confundirse con
    el de otra del mismo periodo.
    """
    instante = instante_en_california(leido_en)
    return "" if instante is None else f"_generado_{instante:%Y%m%d_%H%M}"


def csv_de_gusto(filas: list) -> str:
    """El texto del CSV de Gusto de esos renglones, tal como se sube.

    Un solo lugar lo arma: de aqui sale el archivo de la corrida y lo que se
    descarga desde la pantalla, para que lo que revisan los tests sea letra por
    letra lo que se sube.
    """
    buffer = io.StringIO()
    escritor = csv.DictWriter(buffer, fieldnames=GUSTO_COLUMNS, extrasaction="ignore")
    escritor.writeheader()
    escritor.writerows(filas)
    return buffer.getvalue()


def escribir_corrida(resultado: dict, start: date, end_inclusive: date,
                     out_dir: str) -> dict:
    """Escribe TODOS los archivos de una corrida y dice cuales fueron.

    Un CSV por empresa, la lista de retenidos y el registro de la corrida. La
    usan la linea de comandos y la pantalla. Antes cada una escribia por su
    lado y divergieron: la pantalla no dejaba la lista de retenidos, la prueba
    que compara contra Toast la buscaba ahi, y con 10 personas retenidas el
    boton de los tests decia en rojo que habia horas sin explicar. Eran
    exactamente las retenidas.

    El registro (corrida_<periodo>.json) guarda cuantas horas y cuantos turnos
    se leyeron de Toast por sucursal, y una huella de esos turnos. Con eso el
    cuadre distingue "Toast cambio despues de generar" de "hay horas que no
    estan en ningun lado". No lleva nombres.

    Si el registro no se puede escribir, los CSV y la lista de retenidos ya
    estan escritos y se entregan igual, con "corrida" vacio: el registro es
    para comprobar, no para pagar, y el cuadre sabe trabajar sin el.
    """
    os.makedirs(out_dir, exist_ok=True)
    marca = marca_del_periodo(start, end_inclusive)

    archivos = {}
    for company, filas in sorted((resultado.get("by_company") or {}).items()):
        if not filas:
            continue
        ruta = os.path.join(out_dir, nombre_del_csv(company, marca))
        with open(ruta, "w", newline="", encoding="utf-8") as handle:
            handle.write(csv_de_gusto(filas))
        archivos[company] = ruta

    retenidos = resultado.get("held_back") or []
    ruta_retenidos = os.path.join(out_dir, f"retenidos_{marca}.csv")
    if retenidos:
        write_csv(ruta_retenidos, retenidos, COLUMNAS_DE_RETENIDOS)
    elif os.path.exists(ruta_retenidos):
        # La lista de una corrida anterior del mismo periodo. Si se queda, manda
        # pagar a mano a gente que esta corrida ya metio al CSV, y el cuadre
        # contaria sus horas dos veces.
        os.remove(ruta_retenidos)

    registro = {
        "periodo": {"inicio": start.isoformat(), "fin": end_inclusive.isoformat()},
        "version": resultado.get("version", ""),
        # Por sucursal: guid, empresa, turnos, horas leidas y, de esas, cuantas
        # son de registros marcados EXCLUIR.
        "toast": resultado.get("horas_de_toast") or {},
        "horas_al_csv": resultado.get("hours_placed", 0.0),
        "horas_retenidas": resultado.get("hours_held", 0.0),
        "archivos": {company: os.path.basename(ruta)
                     for company, ruta in archivos.items()},
        "retenidos": os.path.basename(ruta_retenidos) if retenidos else "",
    }
    leido_en = resultado.get(CLAVE_HORA_DE_LECTURA)
    if leido_en:
        registro[CLAVE_HORA_DE_LECTURA] = (
            leido_en.isoformat() if hasattr(leido_en, "isoformat") else str(leido_en))
    ruta_registro = os.path.join(out_dir, f"corrida_{marca}.json")
    try:
        with open(ruta_registro, "w", encoding="utf-8") as handle:
            json.dump(registro, handle, ensure_ascii=False, indent=2)
    except OSError:
        # Un registro de otra corrida, si quedo ahi, diria que Toast cambio
        # cuando no cambio: mejor ninguno que uno ajeno.
        with contextlib.suppress(OSError):
            os.remove(ruta_registro)
        ruta_registro = ""

    return {"marca": marca, "csv": archivos,
            "retenidos": ruta_retenidos if retenidos else "",
            "corrida": ruta_registro}


def leer_corrida(directorio: str, marca: str) -> dict | None:
    """El registro que dejo escribir_corrida; None si no esta o no se puede leer."""
    try:
        with open(os.path.join(directorio, f"corrida_{marca}.json"),
                  encoding="utf-8") as handle:
            registro = json.load(handle)
    except (OSError, ValueError):
        return None
    return registro if isinstance(registro, dict) else None


# ── el cuadre de los archivos contra Toast ──

# Cuanto pueden diferir dos lecturas de Toast del mismo periodo sin que eso
# signifique que Toast cambio: solo el redondeo a centesimos con que se guarda
# la primera. Es mas fina que TOLERANCIA_HORAS a proposito: dos minutos
# corregidos en un turno ya son otro archivo.
TOLERANCIA_DE_LECTURA = 0.011


def huella_de_turnos(turnos) -> str:
    """Una huella, sin nombres, de los turnos auditados de una sucursal.

    El total de horas no alcanza para saber si Toast cambio. Si un turno pasa
    de una persona a otra, o dos dias de 8 y 8 se corrigen a 13 y 3, el total
    es el mismo y el archivo ya no: le paga a quien no le toca, o sin el
    overtime y el doble. Y borrar una checada de segundos lo mueve un
    centesimo, que es lo que se pierde al guardar el total redondeado. La
    huella cambia con cualquiera de esas cosas: de cada turno entran su guid,
    el del empleado, el dia, el puesto, las horas regulares y de overtime y las
    violaciones de comida, que es todo lo que decide lo que se escribe.
    """
    firmas = sorted(
        "|".join((str(t.get("turno_guid") or ""), str(t.get("employee_guid") or ""),
                  str(t.get("business_date") or ""), str(t.get("job_guid") or ""),
                  f"{t.get('regular_hours') or 0.0:.4f}",
                  f"{t.get('overtime_hours') or 0.0:.4f}",
                  ",".join(t.get("violations") or [])))
        for t in turnos)
    return hashlib.sha256("\n".join(firmas).encode("utf-8")).hexdigest()[:16]


def leer_horas_de_toast(client, location_guid: str, start: date,
                        end_inclusive: date) -> dict:
    """Los turnos y las horas pagables que Toast tiene AHORA en una sucursal.

    La misma cuenta que hace build() con lo que lee: sin los borrados, cada
    turno una sola vez, y solo los dias del periodo.
    """
    turnos, _ = turnos_vivos_sin_repetir(
        client.get_time_entries_by_business_date(location_guid, start, end_inclusive))
    por_empleado = defaultdict(float)
    del_periodo = []
    for turno in turnos:
        fila = audit_time_entry(turno)
        if not (start <= ca_overtime.parse_business_date(fila["business_date"])
                <= end_inclusive):
            continue
        # Lo mismo que build() le anota a cada turno, para que la huella de
        # aqui y la de alla salgan de los mismos datos.
        fila["job_guid"] = (turno.get("jobReference") or {}).get("guid")
        fila["turno_guid"] = turno.get("guid")
        del_periodo.append(fila)
        por_empleado[fila["employee_guid"]] += fila["payable_hours"]
    return {"turnos": len(del_periodo), "horas": sum(por_empleado.values()),
            "por_empleado": dict(por_empleado),
            "huella": huella_de_turnos(del_periodo)}


def _filas_del_archivo(ruta: str) -> list:
    with open(ruta, newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def _horas_del_csv(ruta: str) -> float:
    return sum(toast_payroll.safe_float(fila.get(columna))
               for fila in _filas_del_archivo(ruta)
               for columna in ("regular_hours", "overtime_hours",
                               "double_overtime_hours"))


def cuadre_contra_toast(client, directorio: str, start: date,
                        end_inclusive: date) -> dict:
    """Compara las horas que Toast tiene HOY con los archivos de una corrida.

    Es la comprobacion del boton "Correr los tests", sacada aqui para poder
    probarla con un Toast de mentiras. Se compara solo contra las sucursales
    que la corrida genero: quien genera una sola a proposito no tiene por que
    ver un aviso por la otra.

    Devuelve un dict con "estado", "ok" y "mensaje" (en palabras, para quien
    corre la nomina), mas los numeros. Los estados:

      sin_archivos   no hay CSV de ese periodo en el directorio; no se compara
      cuadra         Toast = archivos + retenidos (+ lo de registros EXCLUIR)
      toast_cambio   Toast ya no tiene lo que se leyo al generar: otras horas,
                     otro numero de turnos, o los mismos totales con los
                     turnos cambiados (de persona, de dia, de puesto...)
      sin_explicar   lo que se leyo al generar no esta completo en los archivos
      falta_archivo  la corrida escribio un archivo que ya no esta
      no_coincide    no cuadra y los archivos no traen el registro de la
                     corrida, asi que no se sabe cual de las dos anteriores es
    """
    numero = toast_payroll.safe_float
    marca = marca_del_periodo(start, end_inclusive)
    periodo = f"{start:%Y-%m-%d} a {end_inclusive:%Y-%m-%d}"
    salida = {"estado": "", "ok": False, "mensaje": "", "marca": marca,
              "sucursales": [], "toast": 0.0, "toast_al_generar": None,
              "csv": 0.0, "retenidas": 0.0, "personas_retenidas": 0,
              "excluidas": 0.0, "diferencia": 0.0, "cambios": []}

    def terminar(estado: str, mensaje: str) -> dict:
        salida.update(estado=estado, mensaje=mensaje, ok=estado == "cuadra")
        return salida

    registro = leer_corrida(directorio, marca) or {}
    # Un registro que no tiene la forma esperada (editado a mano, a medio
    # escribir) se toma como si no estuviera: se compara sin el.
    de_toast = registro.get("toast")
    leido = {nombre: datos
             for nombre, datos in (de_toast.items()
                                   if isinstance(de_toast, dict) else [])
             if isinstance(datos, dict) and datos.get("guid")}
    archivos_de_la_corrida = registro.get("archivos")
    if not isinstance(archivos_de_la_corrida, dict):
        archivos_de_la_corrida = {}
    if leido:
        sucursales = [(nombre, datos["guid"], datos.get("company", ""))
                      for nombre, datos in sorted(leido.items())]
    else:
        sucursales = [(l["short"], l["guid"], l["company"])
                      for l in resolve_locations(client) if l["configured"]]

    presentes = {}
    for _nombre, _guid, company in sucursales:
        ruta = os.path.join(directorio, nombre_del_csv(company, marca))
        if company and os.path.exists(ruta):
            presentes[company] = ruta
    if not presentes:
        return terminar("sin_archivos",
                        f"Todavia no hay archivos generados del periodo {periodo} "
                        f"que comparar con Toast.")

    ruta_retenidos = os.path.join(directorio, f"retenidos_{marca}.csv")
    if leido:
        faltan = sorted(nombre for nombre, _guid, company in sucursales
                        if company in archivos_de_la_corrida
                        and company not in presentes)
        if registro.get("retenidos") and not os.path.exists(ruta_retenidos):
            faltan.append("la lista de quien no entra al CSV")
        if faltan:
            return terminar("falta_archivo",
                            f"Faltan archivos de la corrida del periodo {periodo}: "
                            f"{', '.join(faltan)}. Vuelve a generar.")
        comparadas = sucursales
    else:
        comparadas = [s for s in sucursales if s[2] in presentes]
    nombres = [nombre for nombre, _guid, _company in comparadas]

    # La lista de retenidos solo cuenta si es de ESTA corrida. Sin registro no
    # se sabe, asi que se toma la que haya, y de ella las sucursales comparadas.
    retenidos = []
    if os.path.exists(ruta_retenidos) and (registro.get("retenidos") or not leido):
        retenidos = _filas_del_archivo(ruta_retenidos)
    if not leido:
        retenidos = [f for f in retenidos
                     if not (f.get("sucursal") or "").strip()
                     or f["sucursal"].strip() in nombres]
    retenidas = sum(numero(f.get("horas")) for f in retenidos)
    en_csv = sum(_horas_del_csv(ruta) for company, ruta in presentes.items()
                 if company in {s[2] for s in comparadas})

    mapa = {} if leido else load_employee_map()
    toast_hoy = al_generar = excluidas = 0.0
    cambios = []
    for nombre, guid, _company in comparadas:
        lectura = leer_horas_de_toast(client, guid, start, end_inclusive)
        toast_hoy += lectura["horas"]
        if leido:
            antes = numero(leido[nombre].get("horas"))
            al_generar += antes
            excluidas += numero(leido[nombre].get("horas_excluidas"))
            cambio = {"sucursal": nombre, "al_generar": antes,
                      "ahora": round(lectura["horas"], 2),
                      "turnos_al_generar": leido[nombre].get("turnos"),
                      "turnos_ahora": lectura["turnos"]}
            huella_al_generar = leido[nombre].get("huella")
            if abs(lectura["horas"] - antes) > TOLERANCIA_DE_LECTURA:
                cambios.append({**cambio, "que": "horas"})
            elif (isinstance(cambio["turnos_al_generar"], int)
                  and cambio["turnos_al_generar"] != lectura["turnos"]):
                # El total casi no se mueve cuando se borra una checada de
                # segundos, y esa checada puede ser la que completaba los siete
                # dias de la semana: sin ella, horas de overtime vuelven a ser
                # regulares y el archivo que ya se bajo paga de mas.
                cambios.append({**cambio, "que": "turnos"})
            elif huella_al_generar and huella_al_generar != lectura["huella"]:
                cambios.append({**cambio, "que": "los_mismos_totales"})
        else:
            excluidas += sum(horas for empleado, horas in lectura["por_empleado"].items()
                             if (mapa.get(empleado) or {}).get("excluir"))

    base = al_generar if leido else toast_hoy
    diferencia = base - excluidas - en_csv - retenidas
    salida.update(
        sucursales=nombres, toast=round(toast_hoy, 2),
        toast_al_generar=round(al_generar, 2) if leido else None,
        csv=round(en_csv, 2), retenidas=round(retenidas, 2),
        personas_retenidas=sum(1 for f in retenidos if numero(f.get("horas")) > 0.005),
        excluidas=round(excluidas, 2), diferencia=round(diferencia, 2),
        cambios=cambios, leido_en=registro.get(CLAVE_HORA_DE_LECTURA, ""))
    return _veredicto_del_cuadre(salida, periodo, bool(leido), terminar)


def _veredicto_del_cuadre(salida: dict, periodo: str, con_registro: bool,
                          terminar) -> dict:
    """Pone en palabras lo que encontro cuadre_contra_toast.

    Lo lee quien corre la nomina, en el letrero del boton de los tests. Por eso
    cada caso dice que paso y que hacer, y "Toast cambio" no se confunde con
    "faltan horas": la primera se arregla volviendo a generar y la segunda no.
    """
    s = salida
    excluido = (f", de las que {s['excluidas']:,.2f} h son de registros marcados "
                f"EXCLUIR y no se pagan" if s["excluidas"] > 0.005 else "")

    if s["cambios"]:
        def dicho(c: dict) -> str:
            if c.get("que") == "turnos":
                return (f"en {c['sucursal']} habia {c['turnos_al_generar']} "
                        f"turno(s) al generar y ahora hay {c['turnos_ahora']}, "
                        f"aunque el total de horas es casi el mismo "
                        f"({c['al_generar']:,.2f} h y {c['ahora']:,.2f} h)")
            if c.get("que") == "los_mismos_totales":
                return (f"en {c['sucursal']} hay las mismas {c['ahora']:,.2f} h en "
                        f"{c['turnos_ahora']} turno(s), pero ya no son los mismos "
                        f"turnos: a alguno le cambiaron la persona, el dia, el "
                        f"puesto, las horas o los descansos")
            return (f"en {c['sucursal']} habia {c['al_generar']:,.2f} h al generar "
                    f"y ahora hay {c['ahora']:,.2f} h "
                    f"({c['ahora'] - c['al_generar']:+,.2f})")

        detalle = "; ".join(dicho(c) for c in s["cambios"])
        cuando = (f" El archivo se armo con lo que Toast tenia el "
                  f"{hora_en_palabras(s['leido_en'])}."
                  if s.get("leido_en") else "")
        # Con el total igual, "las horas cambiaron" no seria cierto y mandaria
        # a buscar una diferencia que no esta en los totales.
        que_paso = ("Las horas de Toast cambiaron desde que generaste el archivo"
                    if any(c.get("que", "horas") == "horas" for c in s["cambios"])
                    else "En Toast se corrigieron turnos desde que generaste el "
                         "archivo, aunque el total de horas es el mismo o casi el "
                         "mismo")
        return terminar(
            "toast_cambio",
            f"{que_paso}: vuelve a generar. Periodo {periodo}: {detalle}.{cuando}")

    if abs(s["diferencia"]) <= TOLERANCIA_HORAS:
        partes = f"{s['csv']:,.2f} h van en los archivos"
        if s["retenidas"] > 0.005:
            partes += (f" y {s['retenidas']:,.2f} h son de "
                       f"{s['personas_retenidas']} persona(s) que no entran al CSV "
                       f"y se pagan a mano")
        return terminar(
            "cuadra",
            f"Las horas coinciden con Toast (periodo {periodo}, "
            f"{', '.join(s['sucursales'])}): Toast tiene {s['toast']:,.2f} h"
            f"{excluido}; {partes}.")

    cuentas = (f"en los archivos van {s['csv']:,.2f} h y en la lista de quien se "
               f"paga a mano {s['retenidas']:,.2f} h; la diferencia es de "
               f"{s['diferencia']:+,.2f} h")
    if con_registro:
        return terminar(
            "sin_explicar",
            f"Las horas de los archivos no completan lo que se leyo de Toast "
            f"(periodo {periodo}): se leyeron {s['toast_al_generar']:,.2f} h"
            f"{excluido}; {cuentas}. No subas los archivos: descarga el "
            f"diagnostico tecnico y mandalo a quien administra la herramienta.")
    return terminar(
        "no_coincide",
        f"Las horas de Toast y las de los archivos no coinciden (periodo "
        f"{periodo}): Toast tiene hoy {s['toast']:,.2f} h{excluido}; {cuentas}. "
        f"Estos archivos no traen el registro de la corrida, asi que no se puede "
        f"saber si Toast cambio despues de generarlos: vuelve a generar y corre "
        f"la prueba otra vez. Si sigue saliendo, no subas los archivos.")


def build(client: ToastClient, start: date, end_inclusive: date,
          tip_reports: dict, companias: set | None = None, mapping_snapshot: dict | None = None, *, complete_csv: bool = False) -> dict:
    """Arma las filas del CSV de Gusto por empresa.

    `companias`: si se da, solo se procesan esas empresas — normalmente las que
    tienen su reporte de tips. Asi se puede generar el archivo de una sucursal
    sin esperar el reporte de la otra. Con None se procesan todas.

    Lo que NO se hace es generar el archivo de una empresa sin su reporte: saldria
    con las columnas de tips vacias, y si alguien lo sube a Gusto pensando que
    esta completo, esa gente cobra sin sus tips esa quincena y nadie se entera.
    complete_csv=True incorpora las propinas y cargos de ambas empresas en
    el CSV. False conserva el flujo anterior de captura manual de TIPS_A_MANO.
    """
    # El workspace de entrega solicita ambos CSV completos. El modo anterior
    # se conserva para los consumidores legacy, sin modificar su politica.
    manual_companies = set() if complete_csv else set(TIPS_A_MANO)
    # Cuando se leyo Toast, en hora de California. Se toma ANTES de leer: lo que
    # alguien corrija en Toast despues de este momento puede no venir en el
    # archivo, y lo de antes viene seguro.
    leido_en = toast_payroll.ahora_en_california().replace(microsecond=0)
    todas_las_locations = resolve_locations(client)
    # Las sucursales SIN empresa de Gusto se revisan siempre: el aviso de que
    # tienen horas que no van a ningun lado no depende de que reportes se subieron.
    locations = [l for l in todas_las_locations
                 if companias is None or not l["configured"] or l["company"] in companias]
    procesadas = {l["guid"] for l in locations}
    sin_procesar = [l for l in todas_las_locations if l["guid"] not in procesadas]
    if mapping_snapshot is not None:
        employee_map = mapping_snapshot['employees']
        job_map = strict_jobs = mapping_snapshot['jobs']
    else:
        employee_map = load_employee_map()
        job_map = load_job_map()
        try:
            strict_jobs = confirmed_job_map()
        except (OSError, csv.Error, UnicodeError):
            strict_jobs = {}  # no validar puestos si la auditoría no pudo leer el mapa

    def single_verified_hourly_title(person, location):
        """Use the only authorized hourly destination of a verified employee.
        Company-scoped; never select between multiple jobs or modify the map.
        Callers must respect any explicit individual override before using it.
        """
        if (mapping_snapshot is None or not mapping_snapshot.get('single_job_fallback')
                or person not in mapping_snapshot['verified']):
            return ''
        m = employee_map.get(person,{})
        company = next((l['company'] for l in locations if l['configured'] and l['short']==location),None)
        code = m.get('gusto_employee_id')
        if not company or not code or m.get('toast_location')!=location or m.get('pendiente') or m.get('excluir'):
            return ''
        titles = primary_titles.get((company,code),[])
        staff = [e for e in mapping_snapshot.get('rosters',{}).get(company,[]) if str(e.get('employee_code') or '').strip()==code]
        roles = staff[0].get('jobs',[]) if len(staff)==1 else []
        if (len(titles)==1 and len(roles)==1 and titles[0]
                and norm(roles[0].get('title'))==norm(titles[0])
                and str(roles[0].get('payment_unit','')).lower()=='hour'):
            return titles[0]
        return ''

    def resolve_job_destination(person, job, location, toast_title):
        if mapping_snapshot is not None:
            from gusto_audit_v7 import resolve
            individual = mapping_snapshot.get('individual_jobs',{})
            destination = resolve(individual,job_map,person,job,location,toast_title)
            # A global mapping may refer to a real job which this employee
            # doesn't hold. A unique verified employee-owned row is preferable.
            if (person,job) not in individual:
                unique = single_verified_hourly_title(person,location)
                if unique and destination != unique:
                    m=employee_map[person]; code=m['gusto_employee_id']
                    name=employees.get(person,{}).get('display') or m.get('toast_name') or person
                    if toast_title:
                        unmapped_routed[(location,toast_title,code)]=(name,unique)
                    else:
                        no_job_ref[(location,code)]=name
                    return unique
            return destination
        return job_map.get((location,norm(toast_title)), '')

    def template_for(location):
        if mapping_snapshot is not None:
            return mapping_snapshot['templates'][location['company']]
        return load_template(location['template'])

    # Tres niveles, no dos. La regla: si se puede nombrar que esta mal y cuanto,
    # es para REVISAR y decide quien opera. Solo para el programa cuando detecta
    # un descuadre que no puede atribuir, porque ahi el operador no tiene con que
    # actuar y el archivo pareceria completo.
    problems = []      # para el programa: descuadre sin atribuir
    revisar = []       # nombrado y cuantificado: lo decide la persona
    warnings = []      # informativo
    avisos = []        # lo mismo, con tipo y datos, para que la UI agrupe

    _listas = {"bloquea": problems, "accion": revisar, "informativo": warnings}

    def avisar(nivel: str, tipo: str, texto: str, **datos):
        """Registra un aviso una sola vez, como texto y como dato."""
        assert nivel in NIVELES, nivel
        assert tipo in GRUPOS_DE_AVISO, tipo
        _listas[nivel].append(texto)
        avisos.append({
            "nivel": nivel,
            "tipo": tipo,
            "grupo": GRUPOS_DE_AVISO[tipo],
            "texto": texto,
            **datos,
        })
    held_back = []
    if not ca_overtime.WORKWEEK_START_CONFIRMED:
        avisar("accion", "semana_sin_confirmar",
            "El inicio de la semana laboral no esta confirmado "
            f"(usando {('lun','mar','mie','jue','vie','sab','dom')[ca_overtime.WORKWEEK_START_WEEKDAY]}). "
            "Leelo en Gusto > Pay > Pay settings y ponlo en ca_overtime.py: "
            "de ese valor dependen las 40 horas semanales y el septimo dia."
        )

    # Con una sola empresa, quien esta confirmado como la misma persona en las
    # dos no se puede calcular: su overtime de California se mide con las horas
    # de las DOS, y las de la empresa que no se procesa no se leen. Con la mitad
    # de sus horas le saldria menos overtime y nada lo diria. Hoy nadie esta
    # confirmado; el dia que alguien lo este, se piden los dos reportes en lugar
    # de pagarle mal.
    if sin_procesar:
        empresa_de = {l["short"]: l["company"]
                      for l in todas_las_locations if l["configured"]}
        empresas_procesadas = {l["company"] for l in locations if l["configured"]}
        empresas_por_persona = defaultdict(set)
        nombre_de = {}
        for fila in employee_map.values():
            clave = fila.get("person_key") or ""
            empresa = empresa_de.get(fila.get("toast_location") or "")
            if clave and empresa and es_confirmacion(fila.get("persona_confirmada")):
                empresas_por_persona[clave].add(empresa)
                nombre_de.setdefault(clave, fila.get("toast_name") or clave)
        for clave, empresas in sorted(empresas_por_persona.items()):
            faltan = empresas - empresas_procesadas
            if faltan and empresas & empresas_procesadas:
                sucursales = ", ".join(sorted(
                    l["short"] for l in sin_procesar if l["company"] in faltan))
                avisar("bloquea", "persona_en_empresa_sin_procesar",
                    f"Los registros de {nombre_de[clave]} en las dos empresas estan "
                    f"confirmados como la misma persona, asi que su overtime se "
                    f"calcula con las horas de las dos. Sube tambien el reporte de "
                    f"tips de {sucursales} y vuelve a generar: con una sola, le "
                    f"saldria menos overtime.")

    # Paso 1: auditar los turnos del periodo, con 7 dias de contexto previo para
    # poder ver rachas de 7 dias consecutivos que arrancan antes del periodo.
    audited = []
    turnos_repetidos = {}
    for location in locations:
        if not location["configured"]:
            # Una location que Toast reporta y Gusto no conoce. Puede ser una
            # sucursal nueva que todavia no abre (cero turnos, solo se avisa) o
            # una que ya opera y cuyas horas se estarian perdiendo. Se mide para
            # no gritar igual en los dos casos.
            # Aislado a proposito. Antes de medir las horas, este GUID no se
            # consultaba nunca; si la consulta falla (permisos del credential,
            # una location a medio dar de alta, cualquier 4xx) NO puede tirar la
            # nomina de las empresas que si estan bien. Se degrada a aviso.
            try:
                huerfanas = client.get_time_entries_by_business_date(
                    location["guid"], start, end_inclusive)
                vivos, _ = turnos_vivos_sin_repetir(huerfanas)
                horas = sum(audit_time_entry(e)["payable_hours"] for e in vivos)
            except Exception as error:
                avisar("accion", "sucursal_sin_empresa_con_horas",
                    f"{location['toast_name']} no tiene empresa de Gusto y "
                    f"tampoco se pudieron leer sus turnos ({type(error).__name__}), "
                    f"asi que no se sabe si tiene horas sin pagar. Revisala a mano "
                    f"o agregala a GUSTO_COMPANIES.")
                continue
            # El disparador es que HAYA turnos, no que sumen horas. Un turno
            # abierto trae regularHours en 0 porque Toast aun no lo calcula, asi
            # que medir solo las horas clasificaba como "no opera" a una
            # sucursal con gente fichada en ese momento.
            if vivos:
                avisar("accion", "sucursal_sin_empresa_con_horas",
                    f"{location['toast_name']} no tiene empresa de Gusto y "
                    f"tiene {len(vivos)} turno(s) en este periodo, "
                    f"{horas:.2f} h pagables. Esas horas no entran a ningun "
                    f"CSV, y tampoco cuentan para el overtime semanal de quien "
                    f"ademas trabaje en otra sucursal. Agregala a "
                    f"GUSTO_COMPANIES con su template, o se quedan sin pagar.")
            else:
                avisar("informativo", "sucursal_sin_empresa_sin_horas",
                    f"{location['toast_name']} existe en Toast sin empresa de "
                    f"Gusto, pero no tuvo turnos en este periodo. Hay que "
                    f"mapearla antes de que empiece a operar.")
            continue
        entries = client.get_time_entries_by_business_date(
            location["guid"], start - timedelta(days=7), end_inclusive)
        # Cada turno una sola vez, por su guid. Con los datos de hoy Toast no
        # repite ninguno; si un dia lo hace, repetido se pagaria doble.
        vivos, de_mas = turnos_vivos_sin_repetir(entries)
        if de_mas:
            turnos_repetidos[location["short"]] = de_mas
        for time_entry in vivos:
            row = audit_time_entry(time_entry)
            row["location"] = location["short"]
            row["company"] = location["company"]
            row["job_guid"] = (time_entry.get("jobReference") or {}).get("guid")
            row["turno_guid"] = time_entry.get("guid")
            # Para saber que turnos se tocaron despues de cerrado el periodo.
            row["creado"] = time_entry.get("createdDate")
            row["modificado"] = time_entry.get("modifiedDate")
            audited.append(row)

    for nombre_loc, de_mas in sorted(turnos_repetidos.items()):
        horas_de_mas = sum(audit_time_entry(t)["payable_hours"] for t in de_mas)
        avisar("informativo", "turnos_repetidos",
            f"{nombre_loc}: Toast devolvio {len(de_mas)} turno(s) repetido(s), el "
            f"mismo turno mas de una vez ({horas_de_mas:.2f} h). Se contaron una "
            f"sola vez, asi que no se pagan doble.",
            sucursal=nombre_loc, turnos=len(de_mas), horas=round(horas_de_mas, 2))

    # Paso 2: identidad y jobs de Toast.
    employees = {}
    jobs = {}
    for location in locations:
        if not location["configured"]:
            continue
        for job in client.get_jobs(location["guid"]):
            job_key = (location["short"], job["guid"]) if mapping_snapshot is not None else job["guid"]
            if mapping_snapshot is not None and job_key in jobs:
                raise RuntimeError("GUID de puesto Toast repetido dentro de una sucursal. Revisa y regenera.")
            jobs[job_key] = (location["short"], job.get("title") or "")
        for employee in client.get_employees(location["guid"]):
            guid = employee.get("guid")
            override = employee_map.get(guid) or {}
            if mapping_snapshot is not None and (guid in employees or (override and override.get("toast_location") != location["short"])):
                raise RuntimeError("GUID de empleado Toast ambiguo entre sucursales. Revisa y regenera.")
            employees[guid] = {
                "gusto_employee_id": override.get("gusto_employee_id", ""),
                "person_key": override.get("person_key", ""),
                "persona_confirmada": override.get("persona_confirmada", ""),
                "excluir": bool(override.get("excluir")),
                "pendiente": bool(override.get("pendiente", True)),
                # Si el registro tiene fila en el mapeo y, cuando la fila dice
                # CONFIRMAR, a quien propone. De eso sale el motivo que se le
                # da a quien paga a mano: no es lo mismo un registro nuevo que
                # uno con una propuesta que nadie confirmo.
                "en_el_mapeo": guid in employee_map,
                "gusto_employee_id_propuesto":
                    override.get("gusto_employee_id_propuesto", ""),
                "display": f"{employee.get('lastName','')}, "
                           f"{employee.get('chosenName') or employee.get('firstName') or ''}",
                "last_name": (employee.get("lastName") or "").strip(),
                "first_name_legal": (employee.get("firstName") or "").strip(),
                "chosen_name_only": (employee.get("chosenName") or "").strip(),
                "location_guid": location["guid"],
                "location": location["short"],
                "deleted": bool(employee.get("deleted")),
            }

    # Paso 3: horas por PERSONA y jornada, para el overtime de California.
    #
    # La identidad del motor es el ser humano, NO el gusto_employee_id: Gusto
    # asigna un id distinto por empresa, asi que quien ficha en las dos LLCs
    # entraria como dos personas y los umbrales de 8 h/dia, 12 h/dia, 40 h/semana
    # y septimo dia se medirian sobre la mitad de sus dias. Verificado en esta
    # cuenta: la misma persona con un id distinto por empresa sumaba ~82 h en
    # misma persona con un id distinto por empresa sumaba ~82 h en dos semanas
    # laborales y solo 2.89 h de OT, porque cada mitad quedaba bajo las 40.
    #
    # Agregar horas entre dos LLCs solo corresponde si son joint employers. Esa
    # es una decision legal, no tecnica, asi que si un humano no la confirmo en
    # employee_map.csv el export se detiene en vez de elegir en silencio.
    sin_confirmar = {}

    def person_of(guid: str) -> str:
        employee = employees.get(guid) or {}
        clave = employee.get("person_key") or ""
        confirmada = (employee.get("persona_confirmada") or "").strip().lower()
        if clave and es_confirmacion(confirmada):
            return f"PERSONA::{clave}"
        if clave and confirmada:
            sin_confirmar[clave] = employee.get("display", guid)
        return (employee.get("gusto_employee_id")
                or f"SIN-MAPEO::{guid}")

    person_days = defaultdict(lambda: defaultdict(float))
    for row in audited:
        employee = employees.get(row["employee_guid"]) or {}
        if employee.get("excluir"):
            continue
        person_days[person_of(row["employee_guid"])][row["business_date"]] +=             row["payable_hours"]

    overtime = ca_overtime.compute_overtime(dict(person_days))

    # Paso 4: reparto del dia entre los jobs trabajados ese dia, en proporcion a
    # las horas. Gusto necesita el split reg/OT/DT por renglon de job.
    unmapped_jobs = defaultdict(set)
    no_job_ref = {}
    unmapped_routed = {}
    # Titles de Gusto por empleado, para resolver los turnos sin jobReference.
    primary_titles = {}
    for location in locations:
        if not location["configured"]:
            continue
        for template_row in template_for(location):
            key = (location["company"], template_row["gusto_employee_id"])
            primary_titles.setdefault(key, []).append(
                template_row["title"].replace(" (Primary)", "").strip())
    hours_by_cell = defaultdict(lambda: {"regular": 0.0, "overtime": 0.0, "double": 0.0})
    premium_by_identity = defaultdict(float)
    day_jobs = defaultdict(lambda: defaultdict(float))
    horas_sin_destino = defaultdict(float)
    horas_descartadas = defaultdict(float)
    # Las mismas horas sin destino, por registro de Toast y por dia: hace falta
    # para decirle a quien las paga a mano cuantas son regulares, de overtime y
    # dobles. No entra a ninguna cuenta del CSV.
    descartadas_por_registro = defaultdict(float)
    motivo_sin_destino = {}
    for row in audited:
        if not (start <= ca_overtime.parse_business_date(row["business_date"]) <= end_inclusive):
            continue
        employee = employees.get(row["employee_guid"]) or {}
        if employee.get("excluir"):
            continue
        identity = person_of(row["employee_guid"])
        pago = (employee.get("gusto_employee_id")
                or f"SIN-MAPEO::{row['employee_guid']}")
        location, toast_job = jobs.get((row["location"], row["job_guid"]) if mapping_snapshot is not None else row["job_guid"], (row["location"], ""))
        gusto_title = resolve_job_destination(row["employee_guid"],row["job_guid"],location,toast_job)
        if not gusto_title and not toast_job:
            # Turno sin jobReference: la persona ficho sin elegir job. Si en
            # Gusto tiene UN solo job, sus horas no tienen otro destino posible,
            # asi que van ahi. Si tiene varios, no se adivina.
            titles = primary_titles.get((row["company"], pago), [])
            if len(titles) == 1 and mapping_snapshot is None:
                gusto_title = titles[0]
                no_job_ref[(location, pago)] = employee.get("display", "?")
            else:
                unmapped_jobs[(location, "(sin jobReference)")].add(
                    employee.get("display", "?"))
                # Las horas NO se tiran: se anotan para que lleguen al cuadre y
                # a retenidos. Antes este continue las dejaba fuera de toda
                # cuenta — ni al CSV, ni a retenidos, ni al hueco — y el aviso
                # de la persona salia diciendo "con 0.00 h".
                horas_sin_destino[row["employee_guid"]] += row["payable_hours"]
                horas_descartadas[(identity, row["business_date"])] += row["payable_hours"]
                descartadas_por_registro[
                    (row["employee_guid"], identity, row["business_date"])
                ] += row["payable_hours"]
                motivo_sin_destino[row["employee_guid"]] = (
                    f"checo sin elegir puesto en Toast y tiene {len(titles)} "
                    f"puestos en la plantilla de Gusto, asi que no se sabe a cual "
                    f"van")
                continue
        if not gusto_title:
            # Job sin mapeo: mismo criterio que arriba. Si en Gusto tiene un
            # solo job, sus horas no tienen otro destino posible.
            titles = primary_titles.get((row["company"], pago), [])
            if len(titles) == 1 and mapping_snapshot is None:
                gusto_title = titles[0]
                unmapped_routed[(location, toast_job, pago)] = (
                    employee.get("display", "?"), titles[0])
            else:
                unmapped_jobs[(location, toast_job)].add(employee.get("display", "?"))
                horas_sin_destino[row["employee_guid"]] += row["payable_hours"]
                horas_descartadas[(identity, row["business_date"])] += row["payable_hours"]
                descartadas_por_registro[
                    (row["employee_guid"], identity, row["business_date"])
                ] += row["payable_hours"]
                motivo_sin_destino[row["employee_guid"]] = (
                    f"trabajo '{toast_job}' en {location}, ese puesto no esta en "
                    f"el mapeo de puestos de la herramienta y su id de Gusto "
                    f"({pago}) tiene {len(titles)} puestos en la plantilla")
                continue
        # La llave del dia lleva la PERSONA (para medir su jornada completa) y
        # la celda lleva el id de PAGO (para que ninguna fila cruce empresas).
        day_jobs[(identity, row["business_date"])][
            (pago, row["company"], gusto_title)] += row["payable_hours"]

    for (identity, business_date), cells in day_jobs.items():
        day = ca_overtime.parse_business_date(business_date)
        split = (overtime.get(identity, {}).get("days", {}) or {}).get(day)
        if not split:
            continue
        total = sum(cells.values())
        if total <= 0:
            continue
        # El split (regular/OT/DT) es el de la jornada COMPLETA, asi que la
        # proporcion tiene que medirse contra la jornada completa — no contra
        # las celdas que sobrevivieron. Prorratear sobre los sobrevivientes
        # metia el OT de las horas descartadas en las celdas que si quedaron:
        # 12 h de jornada acababan como 12 h en una celda de 4, y las 8
        # descartadas ademas iban a retenidos. De ahi salia un cuadre NEGATIVO,
        # que es lo que delato el bug en el periodo 2026-07-25/08-07 (-3.92 h).
        total_jornada = total + horas_descartadas.get((identity, business_date), 0.0)
        if total_jornada <= 0:
            continue
        for cell, hours in cells.items():
            share = hours / total_jornada
            target = hours_by_cell[cell]      # (id_de_pago, empresa, title)
            target["regular"] += split["regular"] * share
            target["overtime"] += split["overtime"] * share
            target["double"] += split["double"] * share

    # El reparto de las horas que NO llegaron a ninguna celda, con la misma
    # regla de arriba: el split es el de la jornada completa de la persona y a
    # cada pedazo le toca su proporcion. Asi quien paga a mano usa los mismos
    # numeros que habria escrito el CSV.
    reparto_sin_destino = defaultdict(
        lambda: {"regular": 0.0, "overtime": 0.0, "double": 0.0})
    for (guid, identity, business_date), horas in descartadas_por_registro.items():
        split = (overtime.get(identity, {}).get("days", {}) or {}).get(
            ca_overtime.parse_business_date(business_date))
        total_jornada = (sum((day_jobs.get((identity, business_date)) or {}).values())
                         + horas_descartadas.get((identity, business_date), 0.0))
        if not split or total_jornada <= 0:
            continue
        for bucket in ("regular", "overtime", "double"):
            reparto_sin_destino[guid][bucket] += split[bucket] * horas / total_jornada
    # Y el de las que si llegaron a una celda y despues se sacaron del CSV por
    # no tener renglon: la celda ya traia su reparto, solo hay que guardarlo.
    reparto_sin_titulo = defaultdict(
        lambda: {"regular": 0.0, "overtime": 0.0, "double": 0.0})

    # Paso 5: prima de meal por persona y jornada (horas_de_prima: hoy una hora
    # por cada violacion, sin tope diario).
    day_violations = defaultdict(int)
    for row in audited:
        if not (start <= ca_overtime.parse_business_date(row["business_date"]) <= end_inclusive):
            continue
        employee = employees.get(row["employee_guid"]) or {}
        if employee.get("excluir"):
            continue
        day_violations[(person_of(row["employee_guid"]), row["business_date"])] +=             len(row["violations"])
    # Los descansos de comida no tomados, por sucursal. Vale decirlo aparte de
    # la prima porque la asimetria entre sucursales es el dato que importa: si
    # una concentra casi todos, no es mala suerte, es como se esta operando.
    # Medido el 2026-10-02 en 09-05/18: Gaslamp 36 turnos, National City 0.
    perdidos = defaultdict(lambda: {"turnos": 0, "personas": set()})
    for row in audited:
        if not (start <= ca_overtime.parse_business_date(row["business_date"]) <= end_inclusive):
            continue
        if (employees.get(row["employee_guid"]) or {}).get("excluir"):
            continue        # sin prima: no es una persona que se pague
        if "Missed Meal Break" in row["violations"]:
            acumulado = perdidos[row["location"]]
            acumulado["turnos"] += 1
            acumulado["personas"].add(row["employee_guid"])
    for nombre_loc, datos in sorted(perdidos.items()):
        avisar("accion", "descansos_no_tomados",
            f"{nombre_loc}: {datos['turnos']} turno(s) de "
            f"{len(datos['personas'])} persona(s) arriba de 6 h donde Toast "
            f"reporta el descanso de comida como NO tomado. La prima ya esta "
            f"calculada: va en el CSV, o en la lista de retenidos si la persona no "
            f"entra al CSV. Lo que conviene mirar es por que pasa, sobre todo si "
            f"una sucursal concentra casi todos.")

    premium_por_persona = defaultdict(float)
    for (persona, _day), count in day_violations.items():
        if count > 0:
            premium_por_persona[persona] += horas_de_prima(count)
    # Se baja de persona a id de pago: si la persona tiene dos empresas, su
    # prima se paga UNA vez, en la empresa donde tiene mas horas. Se decide una
    # vez por PERSONA, no por registro de Toast: decidido por registro, una
    # persona con dos empresas y sin horas colocadas en ninguna recibia la
    # prima en LAS DOS, porque cada registro se elegia a si mismo por defecto.
    # Quien no tiene id de Gusto no tiene destino: su prima va a retenidos.
    horas_por_pago = defaultdict(float)
    for (pago, _company, _title), cell in hours_by_cell.items():
        horas_por_pago[pago] += cell["regular"] + cell["overtime"] + cell["double"]
    # Para desempatar: horas trabajadas por id (tambien las que no tienen
    # destino, que no llegan a ninguna celda) y que ids tienen renglon.
    horas_trabajadas_por_pago = defaultdict(float)
    for row in audited:
        if not (start <= ca_overtime.parse_business_date(row["business_date"]) <= end_inclusive):
            continue
        employee = employees.get(row["employee_guid"]) or {}
        if employee.get("gusto_employee_id") and not employee.get("excluir"):
            horas_trabajadas_por_pago[employee["gusto_employee_id"]] += row["payable_hours"]
    pagos_con_renglon = {pago for (_company, pago) in primary_titles}
    pagos_de_persona = defaultdict(set)
    for guid, employee in employees.items():
        if employee.get("gusto_employee_id") and not employee.get("excluir"):
            pagos_de_persona[person_of(guid)].add(employee["gusto_employee_id"])
    destino_de_prima = {}
    for persona, horas_prima in premium_por_persona.items():
        pagos = pagos_de_persona.get(persona)
        if not pagos:
            continue
        # Primero un id con renglon en el template, despues la empresa con mas
        # horas colocadas, despues la de mas horas trabajadas. Sin lo primero, un
        # id viejo fuera del template podia ganar el empate y sacar la prima del
        # CSV aunque el otro id si tuviera renglon; sin lo ultimo, con todo en
        # cero decidia el orden alfabetico del id.
        destino = max(sorted(pagos), key=lambda p: (p in pagos_con_renglon,
                                                    horas_por_pago.get(p, 0.0),
                                                    horas_trabajadas_por_pago.get(p, 0.0)))
        destino_de_prima[persona] = destino
        premium_by_identity[destino] += horas_prima

    for (location, toast_job, identity), (name, title) in sorted(unmapped_routed.items()):
        avisar("informativo", "job_no_existe_en_gusto",
            f"{name}: su puesto '{toast_job}' de {location} no esta en el mapeo de "
            f"puestos de la herramienta, asi que sus horas se pagaron como "
            f"'{title}', el unico puesto que tiene en la plantilla de Gusto.")

    for (location, identity), name in sorted(no_job_ref.items()):
        avisar("informativo", "turnos_sin_job",
            f"{name} ({location}) tiene turnos sin jobReference en Toast. Sus "
            f"horas se mandaron a su unico job de Gusto, pero conviene "
            f"arreglarlo en Toast para que fiche con job.")

    for (location, toast_job), people in sorted(unmapped_jobs.items()):
        quienes = (f"{len(people)} persona(s): {', '.join(sorted(people)[:3])}"
                   f"{'...' if len(people) > 3 else ''}")
        if toast_job == "(sin jobReference)":
            texto = (
                f"En {location} hay turnos sin puesto en Toast (checaron sin "
                f"elegir puesto) y no se sabe a que puesto de la plantilla de "
                f"Gusto van ({quienes}). Esas horas no van en el archivo: estan "
                f"en la lista de quien se paga a mano. Corrige el puesto de esos "
                f"turnos en Toast y vuelve a generar.")
        else:
            texto = (
                f"El puesto '{toast_job}' de {location} no esta en el mapeo de "
                f"puestos de la herramienta ({quienes}). Las horas de ese puesto "
                f"no van en el archivo: estan en la lista de quien se paga a "
                f"mano. Si el puesto del turno esta mal, corrigelo en Toast y "
                f"vuelve a generar; si esta bien, avisa a quien administra la "
                f"herramienta para que lo agregue al mapeo de puestos.")
        avisar("accion", "job_sin_title_en_gusto", texto)

    # Reconciliacion: horas cuyo title no existe para esa persona en Gusto.
    #
    # Pasa porque Toast y Gusto no coinciden en el job de varias personas. El
    # proceso manual lo tapa poniendo las horas en el renglon que exista, asi
    # que aca se hace lo mismo PERO reportandolo: si la persona tiene un solo
    # job en Gusto, sus horas van ahi (es la unica tarifa que existe para ella);
    # si tiene varios, no se adivina y se bloquea.
    #
    # Medido en un periodo real: ~568 h en esta situacion, el caso mas grande
    # 77 h fichadas con un job que en Gusto no existe para esa persona.
    unmapped_hours = {}
    horas_sin_renglon = []
    name_by_identity = {}
    for guid, employee in employees.items():
        if employee.get("gusto_employee_id"):
            name_by_identity[employee["gusto_employee_id"]] = employee["display"]

    for key in sorted(list(hours_by_cell)):
        identity, company, title = key
        cell = hours_by_cell[key]
        total = cell["regular"] + cell["overtime"] + cell["double"]
        titles = primary_titles.get((company, identity), [])
        if title in titles:
            continue
        who = name_by_identity.get(identity, identity)
        if total <= 0.005:
            del hours_by_cell[key]
            continue
        if not titles:
            # Sin identidad en Gusto: ya se reporta por nombre mas abajo, aqui
            # solo se acumulan las horas para decir cuanto esta en juego.
            unmapped_hours[identity] = unmapped_hours.get(identity, 0.0) + total
            for bucket in ("regular", "overtime", "double"):
                reparto_sin_titulo[identity][bucket] += cell[bucket]
            del hours_by_cell[key]
            continue
        if len(titles) == 1:
            target = (identity, company, titles[0])
            target_cell = hours_by_cell[target]
            for bucket in ("regular", "overtime", "double"):
                target_cell[bucket] += cell[bucket]
            del hours_by_cell[key]
            avisar("informativo", "job_pagado_distinto",
                f"{who}: {total:.2f} h que Toast marca como '{title}' se pagaron "
                f"como '{titles[0]}', que es su unico job en Gusto. Si la tarifa "
                f"deberia ser distinta, hay que alinear el job en los dos sistemas.")
        else:
            # Esta rama era la UNICA de las cuatro que no borraba la celda. La
            # celda huerfana sobrevivia, pero el CSV se escribe recorriendo los
            # renglones del TEMPLATE, y un title que no esta ahi nunca se lee:
            # las horas no salian. Y como hours_placed se suma de hours_by_cell
            # y no de los renglones escritos, el cuadre daba +0.00 y el
            # guardarraíl que deberia atrapar esto se quedaba callado. Medido:
            # 80 h ($1,600) desaparecidas con la pantalla jurando que cuadra.
            #
            # Ahora se borra y las horas van a retenidos, como en las otras
            # ramas: asi el cuadre dice la verdad y quien opera tiene con que
            # pagarlas a mano. No bloquea: lo decide la persona.
            del hours_by_cell[key]
            horas_sin_renglon.append({
                "nombre": who,
                "horas": total,
                "title": title,
                "titles": list(titles),
                "company": company,
                "gusto_employee_id": identity,
                "reparto": {bucket: cell[bucket]
                            for bucket in ("regular", "overtime", "double")},
            })
            avisar("accion", "horas_sin_renglon",
                f"{who}: {total:.2f} h de '{title}' no tienen renglon en la "
                f"plantilla de Gusto que tiene la herramienta, y tiene varios "
                f"puestos ({', '.join(titles)}) asi que no se adivina a cual van. "
                f"Esas horas NO salen en el CSV: quedan en la lista de retenidos "
                f"para pagarlas aparte. Si el puesto del turno esta mal, "
                f"corrigelo en Toast y vuelve a generar; si ese puesto ya existe "
                f"en Gusto para esta persona, {COMO_ACTUALIZAR_LA_PLANTILLA}.",
                retenido=f"renglon:{identity}:{company}:{title}")

    # Solo cuenta como pendiente quien tiene turnos DENTRO del periodo. Antes se
    # miraba todo `audited`, que incluye los 7 dias de contexto previo, asi que
    # un registro viejo de alguien que si cobra salia en retenidos pidiendo
    # pagarle a mano: pago doble si el operador obedece.
    guids_en_periodo = {
        r["employee_guid"] for r in audited
        if start <= ca_overtime.parse_business_date(r["business_date"]) <= end_inclusive
    }
    # Por GUID, no por nombre de pantalla: una persona puede tener un registro
    # de Toast por sucursal, y los dos se llaman igual. Siendo un set de
    # nombres, los dos colapsaban en una sola entrada y las horas del segundo
    # desaparecian del cuadre y de la lista con la que se paga a mano.
    # El guid va al final de la llave para que dos registros con el mismo
    # nombre en la misma sucursal salgan siempre en el mismo orden: vienen de
    # un set, y sin eso el orden cambiaba de una corrida a otra.
    pending_guids = sorted(
        (g for g in guids_en_periodo
         if g in employees and employees[g]["pendiente"] and not employees[g]["excluir"]),
        key=lambda g: (employees[g]["display"], employees[g]["location"], str(g)))
    # Antes de resolver los tips: cada reporte, ¿es de la sucursal en la que se
    # subio? El reporte de Toast se baja con el MISMO nombre de archivo para las
    # dos sucursales —el navegador solo le agrega "(1)" al segundo—, asi que no
    # hay forma de distinguirlos por el nombre y cruzarlos es facil. Cruzados,
    # el motor intentaba ubicar a cada persona en la sucursal equivocada y
    # levantaba un aviso por cada una: 157 en una corrida real, sin decir nunca
    # la causa. Ahora se detecta primero, se dice en UNA linea, y el reporte
    # equivocado no se procesa para no enterrar el mensaje en ruido.
    plantillas = defaultdict(set)
    for empleado in employees.values():
        for primero in (empleado.get("first_name_legal"), empleado.get("chosen_name_only")):
            if primero:
                plantillas[empleado["location"]].add(
                    tokens_de_nombre(f"{primero} {empleado['last_name']}"))
    # Las sucursales que no se procesan tambien cuentan. Con una sola plantilla
    # la propia siempre "gana", y un reporte de la otra sucursal pasaria como
    # bueno: sus tips se intentarian ubicar en la gente equivocada.
    for location in sin_procesar:
        if not location["configured"]:
            continue
        for empleado in client.get_employees(location["guid"]):
            apellido = (empleado.get("lastName") or "").strip()
            for primero in (empleado.get("firstName"), empleado.get("chosenName")):
                primero = (primero or "").strip()
                if primero:
                    plantillas[location["short"]].add(
                        tokens_de_nombre(f"{primero} {apellido}"))
    reportes_ajenos = {}
    for location in locations:
        if not location["configured"]:
            continue
        filas_reporte = tip_reports.get(location["company"]) or []
        if not filas_reporte:
            continue
        coincidencia = coincidencia_por_sucursal(filas_reporte, plantillas)
        real = sucursal_real_del_reporte(location["short"], coincidencia)
        if real:
            reportes_ajenos[location["short"]] = (real, coincidencia)

    if reportes_ajenos:
        cruzados = (len(reportes_ajenos) == 2 and all(
            reportes_ajenos.get(real, ("",))[0] == asignada
            for asignada, (real, _) in reportes_ajenos.items()))
        if cruzados:
            avisar("bloquea", "reporte_de_otra_sucursal",
                "Los dos reportes de tips quedaron AL REVES: el de cada sucursal "
                "se asigno a la otra. Toast los baja con el mismo nombre de "
                "archivo, asi que es facil cruzarlos. Vuelve a elegir la sucursal "
                "de cada uno y genera otra vez.")
        else:
            for asignada, (real, coincidencia) in sorted(reportes_ajenos.items()):
                avisar("bloquea", "reporte_de_otra_sucursal",
                    f"El reporte de tips que se subio como {asignada} es de {real}: "
                    f"{coincidencia[real]:.0%} de sus personas son de {real} y solo "
                    f"{coincidencia[asignada]:.0%} de {asignada}. Elige bien la "
                    f"sucursal de ese archivo, o sube el de {asignada}, y vuelve "
                    f"a generar.")
        # No se procesan: si se procesaran, cada persona saldria como un aviso
        # aparte y el mensaje de arriba quedaria enterrado.
        companias_ajenas = {loc["company"] for loc in locations
                            if loc["short"] in reportes_ajenos}
        tip_reports = {c: f for c, f in tip_reports.items() if c not in companias_ajenas}

    # Paso 5b: resolver los tips del reporte a (empresa, empleado, title).
    #
    # El reporte trae el nombre LEGAL de Toast (con el apellido compuesto escrito
    # separado, no como lo escribe el template de Gusto) y el job de Toast. Se
    # resuelve por el indice de empleados de Toast, que tiene las dos variantes
    # de nombre, y de ahi al gusto_employee_id del mapeo.
    tips_by_cell = defaultdict(lambda: {"cash": 0.0, "non_cash": 0.0, "gratuity": 0.0})
    tips_unresolved = []
    tips_held = {}
    # Los mismos tips retenidos, por registro de Toast. tips_held se llavea por
    # nombre de pantalla y asi se queda (la pantalla y el cuadre suman sus
    # valores), pero para decir a quien se le pagan a mano el nombre no sirve:
    # con tres registros llamados igual, dos en una sucursal y uno en la otra,
    # los tips de las dos empresas caian juntos en una sola fila, y en cual
    # dependia del arranque de Python.
    tips_por_registro = defaultdict(float)
    tips_no_persona = {}
    tips_reported_total = 0.0
    tip_trace = []
    worked = set(guids_en_periodo)
    role_hours = defaultdict(float)
    if mapping_snapshot is not None:
        for shift in audited:
            if start <= ca_overtime.parse_business_date(shift["business_date"]) <= end_inclusive:
                loc, role = jobs.get((shift['location'], shift['job_guid']), (shift['location'], ''))
                if not shift.get('is_open_shift') and not shift.get('is_salaried_shift') and role:
                    role_hours[(shift['employee_guid'], norm(role))] += shift['payable_hours']

    for location in locations:
        if not location["configured"]:
            continue
        company = location["company"]
        rows_raw = tip_reports.get(company) or []
        if not rows_raw:
            continue

        # norm("nombre apellido") -> guid, con firstName y chosenName
        by_name = {}
        name_guids = defaultdict(set)
        for prefer_active in (True, False):
            for guid, employee in employees.items():
                if employee.get("location_guid") != location["guid"]:
                    continue
                if employee.get("deleted") == prefer_active:
                    continue   # primera pasada solo activos, segunda los de baja
                last = employee.get("last_name", "")
                for first in (employee.get("first_name_legal"),
                              employee.get("chosen_name_only")):
                    if first:
                        normalized_name = norm(f"{first} {last}")
                        by_name.setdefault(normalized_name, guid)
                        name_guids[normalized_name].add(guid)

        for index, raw in enumerate(rows_raw, 2):
            total = raw["cash"] + raw["non_cash"] + raw["gratuity"]
            tips_reported_total += total
            candidates = sorted(name_guids[norm(raw["employee"])])
            trace = dict(company=company, row=index, employee=raw["employee"], job=raw["job"],
                         hours=raw.get("hours", 0), cash=raw["cash"], non_cash=raw["non_cash"],
                         gratuity=raw["gratuity"], total=round(total, 2), candidates=candidates,
                         toast_guid=None, code=None, title=None, status="", reason="")
            tip_trace.append(trace)
            has_money = any(abs(raw[k]) > .005 for k in ("cash", "non_cash", "gratuity"))
            if any(marker in norm(raw["employee"]) for marker in NON_PERSON_MARKERS):
                trace.update(status="cuenta_no_persona", reason="cuenta_sistema")
                if abs(total) > 0.005:
                    tips_no_persona[raw["employee"].strip()] = (
                        tips_no_persona.get(raw["employee"].strip(), 0.0) + total)
                continue
            guid = by_name.get(norm(raw["employee"]))
            method = "nombre_legacy"
            if mapping_snapshot is not None:
                guid, method = tip_identity(candidates, employees, mapping_snapshot['verified'], worked, role_hours, raw)
                from payroll_exceptions import choose_tip
                guid, method = choose_tip(mapping_snapshot, company, (start,end_inclusive), index, raw, candidates, employees, guid, method)
            trace.update(toast_guid=guid, reason=method)
            if not guid:
                trace['status'] = 'sin_destino'
                if has_money:
                    tips_unresolved.append((location["short"], raw["employee"], raw["job"], total))
                continue
            employee = employees.get(guid) or {}
            if employee.get("excluir"):
                trace.update(status="sin_destino", reason="registro_excluido")
                if has_money and mapping_snapshot is not None:
                    tips_unresolved.append((location["short"], raw["employee"], raw["job"], total))
                continue
            identity = employee.get("gusto_employee_id")
            if not identity or (mapping_snapshot is not None and guid not in mapping_snapshot['verified']):
                trace.update(status="identidad_pendiente", reason="vinculo_no_verificado")
                if abs(total) > 0.005:
                    tips_held[employee.get("display", raw["employee"])] = (
                        tips_held.get(employee.get("display", raw["employee"]), 0.0) + total)
                    tips_por_registro[guid] += total
                continue
            trace['code'] = identity
            titles = primary_titles.get((company, identity), [])
            if mapping_snapshot is not None:
                from gusto_audit_v7 import tip_destination
                title = tip_destination(mapping_snapshot.get("individual_jobs",{}),job_map,jobs,guid,location["short"],raw["job"])
            else:
                title = job_map.get((location["short"], norm(raw["job"])), "")
            if title not in titles:
                trace['reason'] = 'puesto_no_autorizado' if title else 'puesto_sin_equivalencia'
                title = titles[0] if len(titles) == 1 and mapping_snapshot is None else ""
                if mapping_snapshot is not None:
                    individual = mapping_snapshot.get('individual_jobs',{})
                    # The report identity has already been resolved and verified.
                    # If the employee has exactly one real hourly row, use that
                    # same destination for all original money components, even
                    # a tip-only row. Never override a saved per-role decision.
                    matching = [j for (loc,j),(_,name) in jobs.items()
                                if loc==location['short'] and norm(name)==norm(raw['job'])]
                    unique = (single_verified_hourly_title(guid,location['short'])
                              if not any((guid,j) in individual for j in matching) else '')
                    if unique and unique in titles:
                        title = unique
                        if method != 'nombre_confirmado_por_operador':
                            method = 'captura_puesto_unico_verificado'
                        # Esta ruta no aplica las salvaguardas de single_tip_capture_title.
                        # Va bien (la persona solo tiene ese puesto por hora), pero un
                        # ajuste negativo, una fila sin horas o un puesto que Toast no
                        # tiene se dicen, para que nomina lo vea.
                        rarezas = [texto for cond, texto in (
                            (min(raw['cash'], raw['non_cash'], raw['gratuity']) < 0, 'trae un ajuste negativo'),
                            (raw.get('hours', 0) <= 0, 'no trae horas en el reporte'),
                            (not matching, 'su puesto no existe en Toast')) if cond]
                        if rarezas and has_money:
                            avisar("accion", "propina_a_puesto_unico_revisar",
                                f"${total:,.2f} de tips de '{raw['employee']}' ({raw['job']}, "
                                f"{location['short']}) {' y '.join(rarezas)}; se pusieron en su "
                                f"unico puesto por hora de Gusto, '{unique}'. Revisalo en Tips "
                                f"Manager si no corresponde.")
                    else:
                        title = single_tip_capture_title(titles, employee, guid, raw, role_hours,
                            individual, jobs, location['short'])
                        if title and method != 'nombre_confirmado_por_operador':
                            method = 'captura_propina_puesto_unico'
            if not title:
                trace['status'] = 'sin_destino'
                if has_money:
                    tips_unresolved.append((location["short"], raw["employee"], raw["job"], total))
                continue
            trace.update(title=title, status="captura_manual" if company in manual_companies else "csv", reason=method)
            cell = tips_by_cell[(company, identity, title)]
            cell["cash"] += raw["cash"]
            cell["non_cash"] += raw["non_cash"]
            cell["gratuity"] += raw["gratuity"]

    for loc, who, job, amount in sorted(tips_unresolved, key=lambda x: -x[3]):
        avisar("accion", "tips_sin_ubicar",
            f"${amount:,.2f} de tips de '{who}' ({job}, {loc}) no se pudieron "
            f"ubicar en el template de Gusto. Sin resolverlo esos tips no se pagan.")

    # Quien trabajo y no recibio NADA del pool, en una sucursal donde el pool si
    # repartio. No lo decide la herramienta: el reporte de tips es la fuente. Pero
    # si alguien tiene horas y el reporte no lo menciona, lo mas probable es que
    # sus turnos no traigan job en Toast y el pool no haya podido acreditarlo.
    # Eso es dinero que quiza le toca, y a simple vista no se ve: su renglon del
    # CSV sale con horas y la columna de tips vacia, igual que un puesto que
    # legitimamente no recibe del pool.
    for location in locations:
        if not location["configured"]:
            continue
        company = location["company"]
        if not (tip_reports.get(company) or []):
            continue
        pagados = {
            pago for (comp, pago, _t), celda in tips_by_cell.items()
            if comp == company and (celda.get("non_cash", 0.0)
                                    or celda.get("cash", 0.0)
                                    or celda.get("gratuity", 0.0))
        }
        if not pagados:
            continue
        for (pago, comp, titulo), celda in sorted(hours_by_cell.items()):
            if comp != company or pago in pagados:
                continue
            horas = (celda.get("regular", 0.0) + celda.get("overtime", 0.0)
                     + celda.get("double", 0.0))
            if horas <= 0.005:
                continue
            avisar("accion", "sin_tips_del_pool",
                f"{location['short']}: alguien con {horas:.2f} h en '{titulo}' "
                f"(id de Gusto {pago}) no recibio NADA del pool, mientras el "
                f"resto de la sucursal si. Hay dos explicaciones y conviene "
                f"saber cual es: que ese puesto no reciba del pool segun la "
                f"politica de Tips Manager, y entonces esta bien; o que sus "
                f"turnos no traigan job en Toast, y entonces el pool no pudo "
                f"acreditarlo y son tips que no le llegaron.")

    # Los tips en efectivo caen donde el reporte dice. Si caen en un puesto que
    # no los recibe, se dice con nombre y monto y lo decide quien opera.
    for (company, pago, titulo), celda in sorted(tips_by_cell.items()):
        efectivo = celda.get("cash", 0.0)
        if efectivo <= 0.005:
            continue
        esperados = PUESTOS_CON_EFECTIVO.get(company)
        if esperados is None:
            continue                      # empresa sin regla definida
        if titulo.strip().lower() in esperados:
            continue
        quien = name_by_identity.get(pago, pago)
        if esperados:
            detalle = ("en esa empresa el efectivo solo va a "
                       + ", ".join(sorted(esperados)))
        else:
            detalle = "en esa empresa no se reparte efectivo a ningun puesto"
        if company in manual_companies:
            que_pasa = ("Esos tips se capturan a mano, asi que el monto no va en "
                        "el archivo; antes de capturarlo conviene revisar")
        else:
            que_pasa = ("El monto va al CSV tal como lo trae el reporte; lo que "
                        "conviene revisar es")
        avisar("accion", "efectivo_en_puesto_inesperado",
            f"{quien} tiene ${efectivo:,.2f} de tips en EFECTIVO en el puesto "
            f"'{titulo}', y {detalle}. {que_pasa} la politica en Tips Manager o "
            f"si el reporte esta bien.",
            company=company, titulo=titulo, monto=round(efectivo, 2))

    # Paso 6: llenar el template de cada empresa.
    output = {}
    tips_a_mano_por_renglon = []
    for location in locations:
        if not location["configured"]:
            continue
        company = location["company"]
        template = template_for(location)
        if not template:
            avisar("accion", "falta_template",
                f"Falta el template de Gusto {location['template']}, asi que no "
                f"se genera el CSV de esa empresa. El de la otra si sale.")
            continue

        by_employee = defaultdict(list)
        for row in template:
            by_employee[row["gusto_employee_id"]].append(row)

        rows = []
        for employee_id, template_rows in by_employee.items():
            primary = next((r for r in template_rows if "(Primary)" in r["title"]),
                           template_rows[0])
            for template_row in template_rows:
                title = template_row["title"]                      # byte por byte
                clean_title = title.replace(" (Primary)", "").strip()
                cell = hours_by_cell.get((employee_id, company, clean_title), {})

                is_primary = template_row is primary
                tip = tips_by_cell.get((company, employee_id, clean_title), {})

                record = {c: "" for c in GUSTO_COLUMNS}
                record["last_name"] = template_row["last_name"]
                record["first_name"] = template_row["first_name"]
                record["title"] = title
                record["gusto_employee_id"] = employee_id
                record["regular_hours"] = blank_or(cell.get("regular", 0.0))
                record["overtime_hours"] = blank_or(cell.get("overtime", 0.0))
                record["double_overtime_hours"] = blank_or(cell.get("double", 0.0))

                # Los tips y la gratuity se pagan por job: el reporte ya los
                # trae asi. En las empresas de TIPS_A_MANO no se escriben: van a
                # la lista de lo que se captura a mano, con el nombre y el title
                # de Gusto.
                if company in manual_companies:
                    cheque = tip.get("non_cash", 0.0)
                    efectivo = tip.get("cash", 0.0)
                    gratuity = tip.get("gratuity", 0.0)
                    if any(abs(x) > 0.005 for x in (cheque, efectivo, gratuity)):
                        tips_a_mano_por_renglon.append({
                            "company": company,
                            "gusto_employee_id": employee_id,
                            "nombre": f"{template_row['last_name']}, "
                                      f"{template_row['first_name']}",
                            "puesto": title,
                            "cheque": round(cheque, 2),
                            "efectivo": round(efectivo, 2),
                            "gratuity": round(gratuity, 2),
                        })
                else:
                    record[NON_CASH_TIPS_COLUMN] = blank_or(tip.get("non_cash", 0.0))
                    if NON_CASH_TIPS_COLUMN != "cash_tips":
                        record["cash_tips"] = blank_or(tip.get("cash", 0.0))
                    record["custom_earning_distributed_service_charges"] = \
                        blank_or(tip.get("gratuity", 0.0))

                # La prima es a nivel empleado: va solo en el renglon primario.
                if is_primary:
                    record[MEAL_PREMIUM_COLUMN] = blank_or(
                        premium_by_identity.get(employee_id, 0.0))
                rows.append(record)

        output[company] = rows

        # Un archivo sin tips se ve completo. Sin este aviso, subido a Gusto,
        # esa gente cobraria la quincena sin sus tips y nadie se enteraria.
        suyos = [t for t in tips_a_mano_por_renglon if t["company"] == company]
        if suyos:
            cheque = sum(t["cheque"] for t in suyos)
            efectivo = sum(t["efectivo"] for t in suyos)
            gratuity = sum(t["gratuity"] for t in suyos)
            avisar("accion", "tips_a_mano",
                f"{location['short']}: los tips y la gratuity no van en el "
                f"archivo; se capturan a mano en Gusto despues de importarlo: "
                f"${cheque + efectivo + gratuity:,.2f} en {len(suyos)} "
                f"renglon(es); por persona y puesto es el 'Tips and gratuity "
                f"after pooling' del reporte. De eso, ${cheque:,.2f} son tips al "
                f"cheque, ${efectivo:,.2f} tips en efectivo y ${gratuity:,.2f} "
                f"gratuity.",
                company=company, cheque=round(cheque, 2), efectivo=round(efectivo, 2),
                gratuity=round(gratuity, 2))

    # La prima que NO llega a ningun renglon. Antes se calculaba y se tiraba en
    # silencio: a quien no tiene alta en Gusto, o cuyo id no esta en el
    # template, se le detectaba la violacion, no entraba al CSV, la lista de
    # retenidos solo decia horas y tips, y el aviso de descansos aseguraba que
    # "la prima ya va en el CSV". Quien le pagaba a mano no tenia de donde saber
    # que tambien se le debia la prima. Se guarda con la llave con la que se va
    # a encontrar su renglon de retenidos: su id de Gusto si lo tiene, si no la
    # persona (SIN-MAPEO::guid o PERSONA::clave).
    pagos_escritos = {f["gusto_employee_id"] for filas in output.values() for f in filas}
    prima_retenida = defaultdict(float)
    for persona, horas_prima in premium_por_persona.items():
        destino = destino_de_prima.get(persona)
        if horas_prima <= 0 or (destino and destino in pagos_escritos):
            continue
        prima_retenida[destino or persona] += horas_prima

    # unmapped_hours viene con DOS formas de llave y antes solo se leia una:
    #   SIN-MAPEO::{guid}   la persona no tiene identidad en Gusto
    #   {gusto_employee_id} la tiene, pero ese id no aparece en el template
    # Las del segundo tipo no las leia nadie: se borraban del CSV, no entraban a
    # retenidos y NINGUN aviso las nombraba. Pasa con quien sigue fichando en
    # Toast despues de salir de Gusto, o con un template desactualizado.
    horas_por_guid = defaultdict(float)
    horas_sin_template = defaultdict(float)
    for identity, horas in unmapped_hours.items():
        if identity.startswith("SIN-MAPEO::"):
            horas_por_guid[identity.split("::", 1)[1]] += horas
        else:
            horas_sin_template[identity] += horas
    # Y las que nunca llegaron a una celda porque su job no tenia destino.
    for guid, horas in horas_sin_destino.items():
        horas_por_guid[guid] += horas

    # ── por que no entra al CSV quien esta pendiente, y que hacer ──
    #
    # Antes a todos se les decia "no tiene alta en Gusto: dalo de alta y
    # repite". Era falso para varios, que si estan en Gusto, y la instruccion
    # no servia: la herramienta nunca consulta Gusto, lee el mapeo y la
    # plantilla que tiene, asi que darlos de alta alla no cambia nada aqui. Lo
    # que SI sabe es que dice su mapeo de ese registro de Toast, y eso es lo
    # que se dice. Mientras el registro no se ligue, se le paga a mano.
    plantillas_de_gusto = {
        location["short"]: build_maps.load_gusto_template(location["template"])
        for location in locations if location["configured"]}
    ids_con_horas = {pago for pago, horas in horas_trabajadas_por_pago.items()
                     if horas > 0.005}
    registros_de_pago = defaultdict(list)
    for guid_de_toast, empleado in employees.items():
        if empleado.get("gusto_employee_id"):
            registros_de_pago[empleado["gusto_employee_id"]].append(guid_de_toast)
    sucursal_de_empresa = {location["company"]: location["short"]
                           for location in locations if location["configured"]}

    def parecido_en_la_plantilla(empleado: dict) -> dict | None:
        """Alguien de la plantilla de su empresa que parece ser la misma persona.

        Con la comparacion de nombres de build_maps, la misma con la que se
        propone el mapeo, y solo cuando es inequivoca (exacto o seguro). Quien
        ya esta ligado a otro registro con horas en el periodo no cuenta: esa
        persona ya cobra por su lado, asi que el parecido es de nombre y nada
        mas.
        """
        candidatos = {
            gusto_id: datos for gusto_id, datos in
            (plantillas_de_gusto.get(empleado["location"]) or {}).items()
            if gusto_id not in ids_con_horas}
        if not candidatos:
            return None
        # Aislado a proposito: esto es una pista para quien liga el registro,
        # no un numero. Si la comparacion de nombres tropieza con un dato raro,
        # la nomina sale igual, sin la pista.
        try:
            ids, confianza, _nota = build_maps.propose_employee(
                empleado["last_name"],
                [empleado["chosen_name_only"], empleado["first_name_legal"]],
                candidatos)
        except Exception:
            return None
        if len(ids) != 1 or confianza not in ("exacto", "seguro"):
            return None
        return {"gusto_employee_id": ids[0],
                "nombre": candidatos[ids[0]]["display"], "confianza": confianza}

    def por_que_esta_pendiente(empleado: dict,
                               lo_que_se_le_paga: str = "con estas horas") -> dict:
        """El caso de un registro pendiente: motivo, detalle, que hacer y sugerido.

        `motivo` no lleva nombres, porque va al diagnostico que se pega en un
        chat; el nombre de la plantilla va aparte, en `detalle`.
        `lo_que_se_le_paga` es "con estas horas" para casi todos; a quien no
        trae horas y solo se le deben tips o prima se le dice eso.
        """
        que_hacer = (f"pagarle a mano {lo_que_se_le_paga} y avisar a quien "
                     f"administra la herramienta para que ligue su registro")
        propuesto = empleado.get("gusto_employee_id_propuesto")
        if propuesto:
            en_plantilla = (plantillas_de_gusto.get(empleado["location"])
                            or {}).get(propuesto)
            if en_plantilla:
                detalle = (f"el propuesto es {en_plantilla['display']} "
                           f"(id de Gusto {propuesto})")
            else:
                detalle = (f"el propuesto es el id de Gusto {propuesto}, que no "
                           f"aparece en la plantilla de {empleado['location']}")
            return {
                "caso": "propuesto_sin_confirmar",
                "motivo": ("su registro de Toast tiene un empleado de Gusto "
                           "propuesto que nadie ha confirmado"),
                "detalle": detalle,
                "sugerido": {"gusto_employee_id": propuesto,
                             "nombre": en_plantilla["display"] if en_plantilla else "",
                             "confianza": "propuesto"},
                "que_hacer": (f"pagarle a mano {lo_que_se_le_paga} y avisar a "
                              f"quien administra la herramienta para que confirme "
                              f"si es esa persona y ligue su registro"),
            }
        sugerido = parecido_en_la_plantilla(empleado)
        detalle = (f"en la plantilla de Gusto hay alguien que parece ser la misma "
                   f"persona: {sugerido['nombre']}" if sugerido else "")
        if not empleado.get("en_el_mapeo"):
            return {"caso": "registro_nuevo",
                    "motivo": ("su registro de Toast todavia no esta ligado a un "
                               "empleado de Gusto porque es nuevo para la "
                               "herramienta"),
                    "detalle": detalle, "sugerido": sugerido, "que_hacer": que_hacer}
        return {"caso": "sin_empleado_asignado",
                "motivo": ("su registro de Toast esta en el mapeo de empleados sin "
                           "un empleado de Gusto asignado"),
                "detalle": detalle, "sugerido": sugerido, "que_hacer": que_hacer}

    def partes_de(*repartos) -> dict:
        """Suma de varios repartos {regular, overtime, double}; None se ignora."""
        return {bucket: sum((r or {}).get(bucket, 0.0) for r in repartos)
                for bucket in ("regular", "overtime", "double")}

    def fila_retenida(clave: str, nombre: str, **campos) -> dict:
        """Una fila de la lista de retenidos, siempre con las mismas llaves.

        `clave` identifica la fila: el aviso que anuncia a ese retenido la lleva
        en `retenido`, y asi se puede comprobar que nadie avisado se cae de la
        lista sin leer de vuelta las frases. `toast_guid` y `sucursal` son lo
        que hace falta para ligar el registro desde la pantalla. El reparto va
        en None, no en cero, donde no hay horas que repartir.
        """
        fila = {"nombre": nombre, "sucursal": "", "toast_guid": "", "clave": clave,
                "horas": 0.0, "regular": None, "overtime": None, "doble": None,
                "tips": 0.0, "prima": 0.0, "caso": "", "motivo": "", "detalle": "",
                "sugerido": None, "que_hacer": ""}
        fila.update(campos)
        return fila

    # Una fila por REGISTRO de Toast, no por nombre: antes dos registros de la
    # misma persona (uno por sucursal) colapsaban y las horas de uno se
    # perdian, porque hours_by_name ASIGNABA en vez de acumular.
    # Si una persona confirmada tiene varios registros retenidos, su prima va
    # en el de mas horas, como la que si entra al CSV va a la empresa donde
    # tiene mas horas. Antes iba al primero por orden alfabetico, y eso decidia
    # que LLC se la paga a mano.
    registro_de_prima = {}
    for guid in pending_guids:
        clave = person_of(guid)
        actual = registro_de_prima.get(clave)
        if actual is None or horas_por_guid.get(guid, 0.0) > horas_por_guid.get(actual, 0.0):
            registro_de_prima[clave] = guid

    for guid in pending_guids:
        empleado = employees[guid]
        display = empleado["display"]
        horas = horas_por_guid.get(guid, 0.0)
        prima = (prima_retenida.pop(person_of(guid), 0.0)
                 if registro_de_prima.get(person_of(guid)) == guid else 0.0)
        # Los tips de ESTE registro, no los de su nombre.
        tips = round(tips_por_registro.pop(guid, 0.0), 2)
        # Sin horas, "pagarle a mano con estas horas" manda a pagar 0.00 h a
        # alguien a quien lo que se le debe son tips o prima.
        sin_horas = round(horas, 2) <= 0.005
        lo_suyo = [texto for texto, hay in (
            (f"${tips:,.2f} de tips", tips > 0.005),
            (f"{prima:.2f} h de prima de meal", prima > 0.005)) if hay]
        porque = por_que_esta_pendiente(
            empleado,
            " y ".join(que for que, hay in (("sus tips", tips > 0.005),
                                            ("su prima de meal", prima > 0.005))
                       if hay)
            if sin_horas and lo_suyo else "con estas horas")
        fila = fila_retenida(
            f"toast:{guid}", display.strip(),
            sucursal=empleado["location"], toast_guid=guid,
            horas=round(horas, 2),
            **reparto_que_suma(horas, partes_de(
                reparto_sin_titulo.get(f"SIN-MAPEO::{guid}"),
                reparto_sin_destino.get(guid))),
            tips=tips,
            prima=round(prima, 2),
            **porque)
        held_back.append(fila)
        explicacion = porque["motivo"] + (
            f"; {porque['detalle']}" if porque["detalle"] else "")
        if not tiene_algo_retenido(fila):
            # Checo en el periodo pero sus checadas suman cero. La limpieza de
            # abajo saca su fila de la lista, asi que el aviso no puede decir
            # RETENIDO ni mandar a pagarle: antes lo decia, "con 0.00 h", y su
            # nombre salia en pantalla sin fila que lo respaldara. Solo se dice
            # lo que se sabe (suman cero); si es por un turno abierto o uno
            # cerrado en cero, eso lo dice su propio aviso.
            avisar("informativo", "registro_sin_ligar_sin_horas",
                f"{fila['nombre']} ({fila['sucursal']}) checo en este periodo, "
                f"pero sus checadas suman 0 horas y no trae tips ni prima, asi "
                f"que no esta en la lista de quien se paga a mano. Aun asi, "
                f"{explicacion}. Conviene avisar a quien administra la "
                f"herramienta para que quede ligado antes de que trabaje.",
                nombre=fila["nombre"], sucursal=fila["sucursal"], toast_guid=guid)
            continue
        if sin_horas:
            con_que = (f"no trae horas en este periodo, pero tiene "
                       f"{' y '.join(lo_suyo)} que no entran al CSV")
        else:
            con_que = (f"con {horas:.2f} h{frase_del_reparto(fila)}"
                       f"{f' y {prima:.2f} h de prima de meal' if prima > 0.005 else ''} "
                       f"no entra al CSV")
        avisar("accion", "retenido_sin_alta",
            f"RETENIDO: {fila['nombre']} ({fila['sucursal']}) {con_que}: "
            f"{explicacion}. Hay que {porque['que_hacer']}.",
            retenido=fila["clave"], nombre=fila["nombre"],
            sucursal=fila["sucursal"], toast_guid=guid, horas=fila["horas"])

    # Quien SI esta mapeado pero tiene horas sin destino no aparece en
    # pending_guids (no esta pendiente de confirmar), asi que necesita su propia
    # fila: si no, sus horas quedan contadas en horas_por_guid y sin recoger.
    ya_listados = set(pending_guids)
    for guid, horas in sorted(horas_sin_destino.items()):
        if guid in ya_listados or horas <= 0.005:
            continue
        empleado = employees.get(guid) or {}
        prima = prima_retenida.pop(empleado.get("gusto_employee_id") or person_of(guid), 0.0)
        fila = fila_retenida(
            f"toast:{guid}", (empleado.get("display") or guid).strip(),
            sucursal=empleado.get("location", ""), toast_guid=guid,
            horas=round(horas, 2),
            **reparto_que_suma(horas, reparto_sin_destino.get(guid)),
            prima=round(prima, 2),
            caso="horas_sin_destino",
            motivo=motivo_sin_destino.get(guid, "sus horas no tienen destino"),
            que_hacer=("pagarle esas horas a mano. Si el puesto del turno esta "
                       "mal, corregirlo en Toast y volver a generar; si esta "
                       "bien, avisar a quien administra la herramienta para que "
                       "lo agregue al mapeo de puestos"))
        held_back.append(fila)
        avisar("accion", "horas_sin_renglon",
            f"RETENIDO: {fila['nombre']} con "
            f"{horas:.2f} h{frase_del_reparto(fila)}"
            f"{f' y {prima:.2f} h de prima de meal' if prima > 0.005 else ''} "
            f"no entra al CSV porque "
            f"{motivo_sin_destino.get(guid, 'sus horas no tienen destino')}. "
            f"Eso queda para pagarlo aparte.",
            retenido=fila["clave"], nombre=fila["nombre"],
            sucursal=fila["sucursal"], toast_guid=guid, horas=fila["horas"])

    # El caso que no tenia aviso: tiene id de Gusto y ese id no esta en ningun
    # template.
    for employee_id, horas in sorted(horas_sin_template.items()):
        if horas <= 0.005:
            continue
        quien = name_by_identity.get(employee_id, employee_id)
        prima = prima_retenida.pop(employee_id, 0.0)
        # La sucursal y el registro solo se dicen si ese id es de UN registro
        # de Toast: con varios no se sabe de cual son las horas.
        suyos = registros_de_pago.get(employee_id) or []
        unico = employees[suyos[0]] if len(suyos) == 1 else {}
        fila = fila_retenida(
            f"gusto:{employee_id}", quien.strip(),
            sucursal=unico.get("location", ""),
            toast_guid=suyos[0] if len(suyos) == 1 else "",
            horas=round(horas, 2),
            **reparto_que_suma(horas, reparto_sin_titulo.get(employee_id)),
            prima=round(prima, 2),
            caso="id_fuera_de_la_plantilla",
            motivo=(f"su id de Gusto ({employee_id}) no aparece en la plantilla "
                    f"de Gusto que tiene la herramienta"),
            que_hacer=(f"pagarle a mano con estas horas. Si la persona sigue en "
                       f"Gusto, {ACTUALIZAR_LA_PLANTILLA}; si ya no esta en "
                       f"Gusto y sigue checando en Toast, hay que decidir si se "
                       f"le paga y como"))
        held_back.append(fila)
        avisar("accion", "retenido_sin_alta",
            f"RETENIDO: {quien.strip()} con {horas:.2f} h{frase_del_reparto(fila)}"
            f"{f' y {prima:.2f} h de prima de meal' if prima > 0.005 else ''} tiene id de Gusto "
            f"({employee_id}) pero ese id no esta en la plantilla de Gusto que "
            f"tiene la herramienta, asi que sus horas no tienen renglon donde "
            f"caer. Hay que pagarle a mano; si la persona sigue en Gusto, "
            f"{COMO_ACTUALIZAR_LA_PLANTILLA}.",
            retenido=fila["clave"], nombre=fila["nombre"],
            sucursal=fila["sucursal"], toast_guid=fila["toast_guid"],
            horas=fila["horas"])

    # Las horas de alguien que SI esta en Gusto pero cuyo job no tiene renglon
    # en el template. No es "sin alta en Gusto": la persona existe y cobra, lo
    # que falta es el renglon de ese puesto. Se dice distinto porque la accion
    # es distinta.
    pago_de_la_fila = {}
    for item in horas_sin_renglon:
        suyos = [g for g in registros_de_pago.get(item["gusto_employee_id"]) or []
                 if employees[g]["location"] == sucursal_de_empresa.get(item["company"])]
        pago_de_la_fila[
            f"renglon:{item['gusto_employee_id']}:{item['company']}:{item['title']}"
        ] = item["gusto_employee_id"]
        held_back.append(fila_retenida(
            f"renglon:{item['gusto_employee_id']}:{item['company']}:{item['title']}",
            item["nombre"],
            sucursal=sucursal_de_empresa.get(item["company"], ""),
            toast_guid=suyos[0] if len(suyos) == 1 else "",
            horas=round(item["horas"], 2),
            **reparto_que_suma(item["horas"], item["reparto"]),
            caso="puesto_sin_renglon",
            motivo=(f"trabajo '{item['title']}' y ese puesto no tiene renglon "
                    f"en la plantilla de Gusto que tiene la herramienta (tiene "
                    f"{', '.join(item['titles'])})"),
            que_hacer=(f"pagarle esas horas a mano con la tarifa que "
                       f"corresponda. Si el puesto del turno esta mal, "
                       f"corregirlo en Toast y volver a generar; si ese puesto "
                       f"ya existe en Gusto para esta persona, "
                       f"{ACTUALIZAR_LA_PLANTILLA}")))

    # Los tips de los registros que no tuvieron fila arriba: gente sin ligar
    # que sale en el reporte de tips y no tiene turnos en el periodo. Cada
    # registro con su fila, aunque comparta nombre con otro que ya la tiene:
    # antes, con el mismo nombre, sus tips se sumaban a la fila del otro.
    for de_quien, amount in sorted(tips_por_registro.items(),
                                   key=lambda x: (-x[1], str(x[0]))):
        if amount <= 0.005:
            continue
        empleado = employees.get(de_quien) or {}
        who = (empleado.get("display") or str(de_quien)).strip()
        fila = fila_retenida(
            f"tips:{de_quien}", who,
            sucursal=empleado.get("location", ""), toast_guid=de_quien or "",
            tips=round(amount, 2),
            caso="tips_sin_identidad",
            motivo="tiene tips en el reporte pero no se pudo resolver su identidad en Gusto",
            que_hacer="revisar si es un registro duplicado o de baja en Toast")
        held_back.append(fila)
        avisar("accion", "retenido_tips_sin_identidad",
            f"RETENIDO: ${amount:,.2f} de tips de {who} no entran al CSV "
            f"porque no se resolvio su identidad en Gusto.",
            retenido=fila["clave"], nombre=fila["nombre"])

    # Prima que no encontro renglon de retenidos: se lista sola. Hoy no deberia
    # pasar —quien tiene prima tiene horas, y sus horas ya tienen renglon—, pero
    # si pasa, la prima tiene que verse y no perderse.
    def nombre_de_clave(clave: str) -> str:
        if clave.startswith("SIN-MAPEO::"):
            return (employees.get(clave.split("::", 1)[1]) or {}).get("display", clave)
        if clave.startswith("PERSONA::"):
            clave_persona = clave.split("::", 1)[1]
            return next((e["display"] for e in employees.values()
                         if e.get("person_key") == clave_persona), clave)
        return name_by_identity.get(clave, clave)

    for clave, horas_prima in sorted(prima_retenida.items()):
        if horas_prima <= 0.005:
            continue
        quien = nombre_de_clave(clave).strip()
        registro = clave.split("::", 1)[1] if clave.startswith("SIN-MAPEO::") else ""
        fila = fila_retenida(
            f"prima:{clave}", quien,
            sucursal=(employees.get(registro) or {}).get("location", ""),
            toast_guid=registro,
            prima=round(horas_prima, 2),
            caso="prima_sin_renglon",
            motivo="tiene prima de meal y no hay renglon del CSV donde cobrarla",
            que_hacer=("pagarle la prima a mano y avisar a quien administra la "
                       "herramienta"))
        held_back.append(fila)
        avisar("accion", "retenido_sin_alta",
            f"RETENIDO: {quien} tiene {horas_prima:.2f} h de prima de meal que no "
            f"entran al CSV porque no hay renglon donde cobrarlas. Hay que pagarla "
            f"a mano.",
            retenido=fila["clave"], nombre=fila["nombre"])

    # Turnos abiertos y auto-cerrados. audit_time_entry ya calcula las dos
    # banderas y _collect_exceptions las reporta, pero eso vive en la ruta de
    # staging: build(), que es la que genera el CSV que mueve dinero, nunca las
    # leia. Un turno sin clock-out entra con payable_hours = 0 y la jornada
    # completa de esa persona se paga en $0.00 sin un solo aviso.
    def quien_ficho(guid_de_toast) -> str:
        """De quien es un turno, para un aviso: siempre un texto que se pueda leer.

        Toast puede mandar un turno sin empleado, o de un empleado que no viene
        en su lista. Con None el aviso de turno en cero tronaba y no habia
        nomina; con el guid suelto, quien corre la nomina no tiene como saber de
        quien se habla.
        """
        nombre = ((employees.get(guid_de_toast) or {}).get("display") or "").strip()
        if nombre:
            return nombre
        if guid_de_toast:
            return (f"Un registro de Toast que no viene en la lista de empleados "
                    f"({guid_de_toast})")
        return "Un turno que Toast manda sin empleado"

    abiertos = []
    auto_cerrados = []
    cerrados_en_cero = []
    for row in audited:
        dia = ca_overtime.parse_business_date(row["business_date"])
        if not (start <= dia <= end_inclusive):
            continue
        employee = employees.get(row["employee_guid"]) or {}
        if employee.get("excluir"):
            continue
        quien = quien_ficho(row["employee_guid"])
        if row["is_open_shift"]:
            abiertos.append((quien, row["business_date"], row["location"]))
        elif row["auto_clocked_out"]:
            auto_cerrados.append((quien, row["business_date"], row["location"]))
        # Un turno CON salida que Toast deja en 0 h pagables (regularHours y
        # overtimeHours en cero o sin dato). Vale 0 en la nomina y nada lo
        # decia. En los datos reales solo son checadas de segundos; por eso el
        # aviso arranca arriba de unos minutos de reloj, entre entrada y salida.
        if (row["start"] and row["end"] and row["payable_hours"] <= 0.005):
            minutos = toast_payroll.elapsed_hours(row["start"], row["end"]) * 60
            if minutos > MINUTOS_DE_UN_TURNO_EN_CERO:
                cerrados_en_cero.append(
                    (quien, row["business_date"], row["location"], minutos,
                     row["employee_guid"], row.get("turno_guid")))

    for quien, dia, loc in sorted(abiertos):
        avisar("accion", "turno_sin_clock_out",
            f"{quien} tiene un turno SIN clock-out el {dia} en {loc}. Sus horas "
            f"de ese dia valen 0 y no cuentan para las 40 semanales. Hay que "
            f"cerrarlo en Toast antes de generar el CSV.")
    for quien, dia, loc in sorted(auto_cerrados):
        avisar("informativo", "turno_auto_cerrado",
            f"{quien}: el turno del {dia} en {loc} lo cerro Toast automaticamente, "
            f"no la persona. Las horas pueden no reflejar lo que trabajo.")
    for quien, dia, loc, minutos, guid_de_toast, turno in sorted(
            cerrados_en_cero, key=lambda c: (c[0], str(c[1]), str(c[2]), c[3])):
        avisar("accion", "turno_cerrado_en_cero",
            f"{quien} tiene un turno cerrado el {dia_en_palabras(dia)} en {loc} "
            f"que duro {duracion_en_palabras(minutos)} y en Toast vale 0 horas, "
            f"asi que por ese turno no se le paga nada. Revisa en Toast las "
            f"horas de ese turno; si las corrigen, vuelve a generar.",
            nombre=quien, dia=str(dia), sucursal=loc,
            minutos=round(minutos, 1), toast_guid=guid_de_toast or "",
            turno_guid=turno)

    # ── explicaciones: datos y avisos que no deciden nada de lo que se paga ──
    #
    # Todo lo de este bloque se arma con el CSV ya decidido: no cambia ni una
    # hora ni un dolar. Por eso va aislado. Si una explicacion tropieza con un
    # dato raro de Toast, la nomina sale igual y se dice que esa parte no se
    # pudo armar: el dia de pago, una nomina sin explicacion es mejor que
    # ninguna nomina.
    #
    # Cual no se pudo armar queda en `explicaciones_incompletas`, para que la
    # pantalla y el diagnostico no digan "nadie difiere de Toast" cuando lo
    # cierto es "no se pudo calcular". El nombre del error va en el dato del
    # aviso y en el diagnostico, no en la frase que lee quien corre la nomina.
    explicaciones_incompletas = []

    def sin_detener_la_nomina(clave: str, que: str, armar, si_falla, ademas: str = ""):
        try:
            return armar()
        except Exception as error:
            explicaciones_incompletas.append(clave)
            avisar("informativo", "explicacion_incompleta",
                f"No se pudo armar {que}. Los archivos no cambian por esto: las "
                f"horas, los tips y la prima son los de siempre. {ademas}Avisa a "
                f"quien administra la herramienta.",
                explicacion=clave, error=type(error).__name__)
            return si_falla

    del_periodo = [
        row for row in audited
        if start <= ca_overtime.parse_business_date(row["business_date"]) <= end_inclusive
        and not (employees.get(row["employee_guid"]) or {}).get("excluir")]

    def nombre_de_registro(guid_de_toast: str) -> str:
        return ((employees.get(guid_de_toast) or {}).get("display")
                or guid_de_toast or "").strip()

    def explicar_el_reparto() -> list:
        """Quien trae las horas en otra columna que en Toast, y por que.

        Una entrada por persona y empresa, que es como se compara: su renglon
        del archivo contra su renglon de Toast. Y un aviso por persona cuando
        su septimo dia depende de una checada de minutos.
        """
        # Las horas de cada persona, leidas igual que las lee el motor.
        horas_de_persona = {
            persona: {ca_overtime.parse_business_date(d): float(h or 0.0)
                      for d, h in dias.items()}
            for persona, dias in person_days.items()}
        registros_de_persona = defaultdict(set)
        for row in audited:
            if (employees.get(row["employee_guid"]) or {}).get("excluir"):
                continue
            if row["payable_hours"] > 0:
                registros_de_persona[person_of(row["employee_guid"])].add(
                    row["employee_guid"])
        septimos_de = {
            persona: septimos_dias(calculo, horas_de_persona.get(persona, {}),
                                   start, end_inclusive)
            for persona, calculo in overtime.items()}

        # Lo que Toast dice de cada quien, por dia. La llave es la empresa y
        # el id de pago: el renglon con el que se le paga.
        unidades = {}
        for row in del_periodo:
            guid_de_toast = row["employee_guid"]
            pago = ((employees.get(guid_de_toast) or {}).get("gusto_employee_id")
                    or f"SIN-MAPEO::{guid_de_toast}")
            unidad = unidades.setdefault((row["company"], pago), {
                "persona": person_of(guid_de_toast), "sucursal": row["location"],
                "registros": set(),
                "dias": defaultdict(
                    lambda: {"regular": 0.0, "overtime": 0.0, "horas": 0.0})})
            unidad["registros"].add(guid_de_toast)
            del_dia = unidad["dias"][ca_overtime.parse_business_date(row["business_date"])]
            del_dia["regular"] += row["regular_hours"]
            del_dia["overtime"] += row["overtime_hours"]
            del_dia["horas"] += row["payable_hours"]

        entradas = []
        for (company, pago), unidad in sorted(unidades.items()):
            persona = unidad["persona"]
            entrada = reparto_contra_toast(
                dict(unidad["dias"]), overtime.get(persona) or {},
                horas_de_persona.get(persona, {}), septimos_de.get(persona, []),
                varios_registros=len(registros_de_persona[persona]) > 1)
            if entrada is None:
                continue
            # Lo que de verdad quedo escrito en su(s) renglon(es) del CSV.
            renglones = [f for f in output.get(company, [])
                         if f["gusto_employee_id"] == pago]
            archivo = {
                columna: round(sum(float(f[campo] or 0) for f in renglones), 2)
                for columna, campo in (("regular", "regular_hours"),
                                       ("overtime", "overtime_hours"),
                                       ("doble", "double_overtime_hours"))}
            con_horas = sum(1 for f in renglones if any(
                (f[campo] or "") for campo in ("regular_hours", "overtime_hours",
                                               "double_overtime_hours")))
            en_el_archivo = sum(archivo.values())
            # Cada celda del CSV se redondea a centesimos por su cuenta.
            holgura = TOLERANCIA_DEL_REPARTO + 0.005 * max(0, con_horas - 1)
            if en_el_archivo <= 0.005:
                donde = "a_mano"
            elif abs(entrada["horas"] - en_el_archivo) <= holgura:
                donde = "archivo"
            else:
                donde = "parte"
            if donde == "archivo":
                # Para quien va completo en el archivo, lo que se explica es el
                # ARCHIVO: Toast mas lo movido tiene que dar lo que se escribio.
                # Asi, si un dia el CSV saliera distinto de lo que calculo el
                # motor, esta entrada lo dice en vez de darlo por bueno.
                residuo = {
                    columna: archivo[columna] - entrada["toast"].get(columna, 0.0)
                    - entrada["movido"][columna]
                    for columna in COLUMNAS_DE_HORAS}
                entrada["residuo"] = {c: round(v, 2) + 0.0 for c, v in residuo.items()}
                entrada["explicado"] = all(
                    abs(v) <= holgura + 1e-6 for v in residuo.values())
            registros = sorted(unidad["registros"], key=nombre_de_registro)
            en_toast = nombre_de_registro(registros[0])
            entrada.update({
                # Como aparece en el archivo, que es donde se busca; quien no
                # va en el archivo, como esta en Toast.
                "nombre": (f"{renglones[0]['last_name']}, "
                           f"{renglones[0]['first_name']}".strip()
                           if renglones and donde != "a_mano" else en_toast),
                "nombre_en_toast": en_toast,
                "empresa": company,
                "sucursal": unidad["sucursal"],
                "gusto_employee_id": "" if pago.startswith("SIN-MAPEO::") else pago,
                "toast_guid": registros[0] if len(registros) == 1 else "",
                # "archivo": todas sus horas van en el CSV; "a_mano": ninguna,
                # se le paga a mano; "parte": unas si y otras no.
                "donde": donde,
                "archivo": archivo if donde != "a_mano" else None,
                "horas_fuera_del_archivo": round(
                    max(0.0, entrada["horas"] - en_el_archivo), 2),
            })
            entrada["por_que"] = por_que_del_reparto(entrada)
            entradas.append(entrada)
        entradas.sort(key=lambda e: (e["empresa"], norm(e["nombre"]),
                                     e["gusto_employee_id"], e["toast_guid"]))

        # El septimo dia que existe por una checada de minutos. El motor la
        # cuenta como dia trabajado y asi se queda: aqui solo se pregunta.
        for persona, septimos in sorted(septimos_de.items()):
            casos = []
            for septimo in septimos:
                movimientos = [
                    m for m in (
                        {"horas": round(septimo["a_overtime"], 2),
                         "de": "regular", "a": "overtime"},
                        {"horas": round(septimo["doble_por_la_regla"], 2),
                         "de": "overtime", "a": "doble"})
                    if m["horas"] > 0.005]
                if (not septimo["checadas"]
                        or sum(m["horas"] for m in movimientos) <= TOLERANCIA_DEL_REPARTO):
                    continue
                casos.append({"septimo_dia": septimo["dia"].strftime("%Y%m%d"),
                              "checadas": list(septimo["checadas"]),
                              "movimientos": movimientos})
            if not casos:
                continue
            registros = sorted(registros_de_persona[persona], key=nombre_de_registro)
            sucursales = sorted({(employees.get(g) or {}).get("location", "")
                                 for g in registros} - {""})
            varias = sum(len(caso["checadas"]) for caso in casos) > 1
            dicho = ". Ademas, ".join(
                f"con {frase_de_checadas(caso['checadas'])} completa los siete "
                f"dias de la semana, asi que el "
                f"{dia_en_palabras(caso['septimo_dia'])} cuenta como su septimo "
                f"dia seguido: {frase_de_movimientos(caso['movimientos'])}"
                for caso in casos)
            # Quien compara contra Toast ve otra cosa en estas columnas, y lo
            # primero que se le ocurre es igualarlas a mano en Gusto. Eso es
            # justo lo que no hay que hacer: o la checada se borra en Toast, o
            # el archivo ya esta bien.
            que_hacer = (
                "No cambies estas horas a mano en Gusto para igualarlas a "
                "Toast. Lo que hay que decidir es que fueron esas checadas: si "
                "fueron un error de marcaje, borralas en Toast y vuelve a "
                "generar (esas horas regresan a su columna); si de verdad "
                "trabajo esos dias, el archivo esta bien asi."
                if varias else
                "No cambies estas horas a mano en Gusto para igualarlas a "
                "Toast. Lo que hay que decidir es que fue esa checada: si fue "
                "un error de marcaje, borrala en Toast y vuelve a generar (esas "
                "horas regresan a su columna); si de verdad trabajo ese dia, el "
                "archivo esta bien asi.")
            avisar("accion", "septimo_dia_por_checada",
                f"{nombre_de_registro(registros[0]) if registros else persona}"
                f"{' (' + ', '.join(sucursales) + ')' if sucursales else ''}: "
                f"{dicho}. {que_hacer}",
                nombre=nombre_de_registro(registros[0]) if registros else persona,
                sucursal=", ".join(sucursales),
                toast_guid=registros[0] if len(registros) == 1 else "",
                casos=casos,
                horas=round(sum(m["horas"] for caso in casos
                                for m in caso["movimientos"]), 2))
        return entradas

    reparto_distinto = sin_detener_la_nomina(
        "reparto",
        "la explicacion de por que el reparto de horas no es el de Toast",
        explicar_el_reparto, [],
        ademas="Si las horas de alguna persona no coinciden con Toast columna "
               "por columna, no las cambies a mano en Gusto. ")

    # Los turnos del periodo que alguien creo o edito en Toast DESPUES de que
    # el periodo cerro. Este archivo los trae; uno generado antes, no. Paso de
    # verdad: el periodo cerro un viernes y el sabado, entre las 12:00 y las
    # 18:59, se crearon o editaron 24 turnos de 12 personas, y el archivo que
    # ya se habia bajado dejo de coincidir con Toast sin que nada lo dijera.
    # El clock-out de madrugada de un turno del viernes no cuenta: es anterior
    # al cierre, que es el sabado a las 4 a.m.
    cierre = toast_payroll.cierre_del_periodo(end_inclusive)

    def turnos_tocados_despues_del_cierre() -> list:
        tocados = []
        for row in del_periodo:
            creado = instante_de_toast(row.get("creado"))
            modificado = instante_de_toast(row.get("modificado"))
            despues = [t for t in (creado, modificado) if t is not None and t > cierre]
            if not despues:
                continue
            tocados.append((max(despues), {
                "nombre": nombre_de_registro(row["employee_guid"]),
                "sucursal": row["location"],
                "dia": str(row["business_date"]),
                "horas": round(row["payable_hours"], 2),
                "tocado_en": max(despues).isoformat(),
                # Creado despues del cierre (capturado a mano, casi siempre) o
                # creado a tiempo y editado despues.
                "que": ("creado" if creado is not None and creado > cierre
                        else "editado"),
                "toast_guid": row["employee_guid"],
                "turno_guid": row.get("turno_guid"),
            }))
        tocados.sort(key=lambda t: (t[0], t[1]["nombre"]), reverse=True)
        lista = [turno for _cuando, turno in tocados]
        if lista:
            ultimo = tocados[0][0]
            creados = sum(1 for t in lista if t["que"] == "creado")
            personas = len({t["toast_guid"] for t in lista})
            avisar("informativo", "turnos_tocados_despues_del_cierre",
                f"Despues del cierre del periodo ({hora_en_palabras(cierre)}, "
                f"hora de California) en Toast se crearon o editaron "
                f"{len(lista)} turno(s) de {personas} persona(s) de este "
                f"periodo ({creados} creado(s) y {len(lista) - creados} "
                f"editado(s)); el ultimo cambio fue el "
                f"{hora_en_palabras(ultimo)}. Este archivo YA trae esos "
                f"cambios: usa este. Un archivo de este periodo generado antes "
                f"de esa hora ya no coincide con Toast y habria que volver a "
                f"generarlo: si tienes uno asi, descartalo.",
                turnos=len(lista), personas=personas, creados=creados,
                editados=len(lista) - creados, ultimo_cambio=ultimo.isoformat(),
                cierre=cierre.isoformat())
        return lista

    tocados_despues = sin_detener_la_nomina(
        "tocados",
        "la lista de turnos tocados en Toast despues del cierre",
        turnos_tocados_despues_del_cierre, [])

    # Un tipo de descanso que no esta en ninguna de las dos listas se toma como
    # descanso NO pagado y no cuenta como comida, sin decir nada. Asi estuvo
    # meses el descanso pagado de 10 minutos de una sucursal. Aqui no se cambia
    # como se decide ninguna violacion: solo se dice que aparecio.
    def descansos_de_tipo_desconocido() -> list:
        conocidos = (toast_payroll.MEAL_BREAK_TYPE_GUIDS
                     | toast_payroll.PAID_REST_BREAK_TYPE_GUIDS)
        # Tambien los de registros EXCLUIR, a proposito: lo que se avisa no es
        # de una persona sino un tipo de descanso que falta clasificar, y eso
        # es de toda la sucursal.
        vistos = defaultdict(list)
        for row in audited:
            if not (start <= ca_overtime.parse_business_date(row["business_date"])
                    <= end_inclusive):
                continue
            for descanso in row["breaks"]:
                tipo = str(descanso.get("break_type_guid") or "")
                if tipo not in conocidos:
                    vistos[(row["location"], tipo)].append(
                        descanso.get("duration_minutes"))
        lista = []
        for (sucursal, tipo), duraciones in sorted(vistos.items()):
            medidas = [d for d in duraciones if d is not None]
            mediana = round(statistics.median(medidas), 1) if medidas else None
            lista.append({"sucursal": sucursal, "tipo": tipo,
                          "descansos": len(duraciones), "minutos_mediana": mediana})
            avisar("informativo", "descanso_de_tipo_desconocido",
                f"{sucursal}: {len(duraciones)} descanso(s) de un tipo que la "
                f"herramienta no conoce "
                f"({'tipo ' + tipo if tipo else 'sin tipo'}), "
                + (f"con duracion mediana de {minutos_en_palabras(mediana)}"
                   if mediana is not None else "sin duracion registrada")
                + ". No esta en la lista de descansos de comida ni en la de "
                  "descansos pagados, asi que se toma como descanso NO pagado y "
                  "no cuenta como comida. Avisa a quien administra la "
                  "herramienta para que lo clasifique.",
                # "tipo" ya es el tipo del aviso: el del descanso va con su nombre.
                sucursal=sucursal, tipo_de_descanso=tipo,
                descansos=len(duraciones), minutos_mediana=mediana)
        return lista

    descansos_sin_clasificar = sin_detener_la_nomina(
        "descansos",
        "la revision de los tipos de descanso", descansos_de_tipo_desconocido, [])

    for clave, nombre in sorted(sin_confirmar.items()):
        avisar("accion", "confirmar_identidad",
            f"{nombre} tiene registros en las DOS empresas de Gusto. Sus horas NO "
            f"se estan sumando para el overtime de California, que es lo que pasa "
            f"hoy sin la herramienta. Si deben sumarse (joint employer), pon 'si' "
            f"en persona_confirmada de sus dos filas en employee_map.csv y vuelve a "
            f"generar.")

    # B) CIERRE DE HORAS. No existia: hours_placed y hours_held se calculaban y
    # nunca se comparaban contra lo que entro, asi que una nomina completa podia
    # perderse y el programa devolvia exito. Es el guardian que habria atrapado
    # los bugs ya conocidos.
    hours_reported = 0.0
    horas_excluidas = defaultdict(float)
    for row in audited:
        dia = ca_overtime.parse_business_date(row["business_date"])
        if not (start <= dia <= end_inclusive):
            continue
        employee = employees.get(row["employee_guid"]) or {}
        if employee.get("excluir"):
            horas_excluidas[row["employee_guid"]] += row["payable_hours"]
            continue
        hours_reported += row["payable_hours"]

    # Los registros marcados EXCLUIR no entran a ninguna cuenta: ni al CSV, ni
    # a retenidos, ni al cuadre. Para una cuenta de dispositivo esta bien. Pero
    # la marca la pone build_maps por un pedazo del nombre ("training", "login",
    # "kds"), y si quien quedo excluido es una persona que trabajo, sus horas
    # desaparecian sin fila y sin aviso. Esto NO cambia nada de lo que se paga:
    # solo lo dice, con nombre y horas, para que alguien lo revise.
    excluidos_con_horas = []
    for guid_de_toast, horas in sorted(horas_excluidas.items()):
        if horas <= 0.005:
            continue
        empleado = employees.get(guid_de_toast) or {}
        excluidos_con_horas.append({
            "nombre": (empleado.get("display") or guid_de_toast).strip(),
            "sucursal": empleado.get("location", ""),
            "toast_guid": guid_de_toast,
            "horas": round(horas, 2),
        })
    for excluido in sorted(excluidos_con_horas, key=lambda e: -e["horas"]):
        avisar("informativo", "excluido_con_horas",
            f"{excluido['nombre']} ({excluido['sucursal']}) esta marcado EXCLUIR "
            f"en el mapeo de empleados y tiene {excluido['horas']:.2f} h en este "
            f"periodo. Esas horas no van al CSV ni a la lista de quien se paga a "
            f"mano. Revisa si debe seguir excluido: si es una persona y no una "
            f"cuenta de dispositivo, esas horas se le deben.",
            **excluido)

    # Al CSV va lo que se ESCRIBE, y se mide de los renglones, como las horas.
    # Medirlo de las celdas era comparar el reporte contra si mismo: si Bonita
    # volviera a escribir su gratuity, o Gaslamp dejara de escribir la suya, el
    # cierre seguia dando 0.00. De las empresas de TIPS_A_MANO no se escribe
    # nada: sus tips y su gratuity son otro bucket, el de lo que se captura a
    # mano, y se cuentan de la lista que ve quien captura.
    placed = sum(dinero_del_renglon(fila)
                 for filas in output.values() for fila in filas)
    tips_a_mano = sum(t["cheque"] + t["efectivo"] + t["gratuity"]
                      for t in tips_a_mano_por_renglon)
    for quien, monto in sorted(tips_no_persona.items(), key=lambda x: -x[1]):
        fila = fila_retenida(
            f"cuenta:{quien}", quien,
            tips=round(monto, 2),
            caso="cuenta_que_no_es_persona",
            motivo="tips que el pool de Toast dejo en una cuenta que no es persona",
            que_hacer="revisar en Tips Manager a quien le corresponden; en "
                      "California los tips son propiedad de los empleados")
        held_back.append(fila)
        avisar("accion", "tips_sin_dueno",
            f"${monto:,.2f} de tips quedaron en la cuenta '{quien}', que no es una "
            f"persona, asi que no llegan a nadie. Decidir en Tips Manager a quien "
            f"corresponden; en California los tips son propiedad de los empleados.",
            retenido=fila["clave"], nombre=fila["nombre"])

    gap = (tips_reported_total - placed - tips_a_mano
           - sum(tips_held.values()) - sum(tips_no_persona.values()))
    if abs(gap) > TOLERANCIA_TIPS:
        avisar("bloquea", "cuadre_tips",
            f"Cierre de tips: el reporte trae ${tips_reported_total:,.2f}, se "
            f"ubicaron ${placed:,.2f} en el CSV, ${tips_a_mano:,.2f} van a mano y "
            f"${sum(tips_held.values()):,.2f} quedaron retenidos. Faltan "
            f"${gap:,.2f} sin explicar; no subir hasta cuadrarlo.")

    # Se mide de los RENGLONES QUE SE ESCRIBEN, no del diccionario de celdas.
    # Medirlo de las celdas permitia que una celda sobreviviera sin tener
    # renglon en el template: el CSV salia sin esas horas, el cuadre las contaba
    # como colocadas, daba +0.00 y el guardarraíl se quedaba callado. Medido en
    # un caso reproducido: 80 h ($1,600) con la pantalla jurando que cuadra.
    # Contando lo escrito, cualquier hora que no llegue al archivo aparece sola
    # como hueco, venga de donde venga.
    hours_placed = sum(
        float(fila[columna] or 0)
        for filas in output.values() for fila in filas
        for columna in ("regular_hours", "overtime_hours", "double_overtime_hours"))
    # Limpieza de la lista de retenidos: fuera quien no tiene ni horas ni tips,
    # que es ruido y devalua la lista. Y NADA MAS.
    #
    # Aqui habia un segundo filtro que sacaba a quien "ya aparecia pagado en el
    # CSV", comparando nombres: si 2 palabras de mas de 2 letras coincidian con
    # alguien ya pagado, se borraba. Con nombres españoles eso es demasiado
    # flojo. Medido en el periodo 2026-09-19/10-02: "Madriles, Abraham Isaac"
    # comparte {madriles, abraham} con "Madriles Gonzalez, Abraham", que es OTRA
    # persona y en OTRA empresa, y por eso sus 6.56 h desaparecieron del cuadre
    # — dejando un hueco sin explicar que bloqueo la nomina, con su aviso ya
    # emitido unas lineas antes. El guardarraíl lo atrapo; el filtro lo causo.
    #
    # Y el filtro estaba mal en los dos casos posibles, no solo en el de los
    # homonimos: si de verdad fuera la misma persona con dos registros en Toast,
    # las horas del registro SIN mapear siguen sin pagarse, asi que borrarlas
    # tambien seria perder dinero. Nunca es correcto borrar.
    #
    # Si hay riesgo de pago doble, se dice y lo decide quien opera. La identidad
    # se resuelve con gusto_employee_id y person_key, no adivinando con nombres.
    # De cada nombre pagado, con que id(s) de Gusto se le paga.
    pagados = defaultdict(set)
    for filas in output.values():
        for f in filas:
            if any(float(f[c] or 0) for c in ("regular_hours", "overtime_hours",
                                              "double_overtime_hours")):
                pagados[(f["last_name"] + " " + f["first_name"]).strip().lower()].add(
                    f["gusto_employee_id"])

    def id_de_gusto_de(fila: dict) -> str:
        """El id de Gusto de quien quedo retenido solo en parte; '' si no tiene."""
        if fila["clave"].startswith("renglon:"):
            return pago_de_la_fila.get(fila["clave"], "")
        return (employees.get(fila.get("toast_guid")) or {}).get(
            "gusto_employee_id", "")

    def se_parece_a_alguien_pagado(nombre: str, propio: str = "") -> str:
        """Nombre de OTRO renglon ya pagado que comparte 2+ palabras, si lo hay.

        `propio` es el id de Gusto de la misma fila retenida. A quien tiene un
        puesto sin renglon el resto de sus horas si le va en el CSV, con su
        propio nombre: avisarle que "se parece" a si mismo mandaba a confirmar
        una identidad que no esta en duda.
        """
        partes = {t for t in norm(nombre).replace(",", " ").split() if len(t) > 2}
        for pagado in sorted(pagados):
            if propio and pagados[pagado] <= {propio}:
                continue
            if len(partes & {t for t in norm(pagado).split() if len(t) > 2}) >= 2:
                return pagado
        return ""

    held_back[:] = [h for h in held_back if tiene_algo_retenido(h)]
    for h in held_back:
        parecido = se_parece_a_alguien_pagado(h["nombre"], id_de_gusto_de(h))
        if parecido:
            h["que_hacer"] = (
                f"{h['que_hacer']}. OJO: el nombre se parece a '{parecido}', que "
                f"SI va en el CSV. Si son la misma persona con dos registros en "
                f"Toast, estas horas son ADICIONALES y tambien se le deben; si "
                f"son dos personas distintas, no hay relacion. Confirmalo antes "
                f"de pagar para no pagar de mas ni de menos.")
            avisar("accion", "retenido_homonimo",
                f"{h['nombre']} queda retenido con {h['horas']:.2f} h y "
                f"${h['tips']:,.2f}, y su nombre se parece a '{parecido}', que si "
                f"entra al CSV. Revisa si es la misma persona con dos registros "
                f"en Toast o si son dos personas: de eso depende cuanto se le "
                f"paga a cada una.",
                retenido=h["clave"], nombre=h["nombre"])

    hours_held = sum(h["horas"] for h in held_back)
    hueco_horas = hours_reported - hours_placed - hours_held
    if abs(hueco_horas) > TOLERANCIA_HORAS:
        avisar("bloquea", "cuadre_horas",
            f"Cierre de HORAS: entraron {hours_reported:.2f} h, salieron "
            f"{hours_placed:.2f} h al CSV y {hours_held:.2f} h a retenidos. "
            f"Faltan {hueco_horas:.2f} h sin explicar; no subir hasta cuadrarlo.")

    # C) CIERRE DE LA PRIMA. Lo mismo que las horas: toda la prima detectada
    # tiene que llegar a un renglon del CSV o a retenidos. Sin este cierre, una
    # prima que se pierde no la detiene nada, porque no es parte de las horas.
    premium_reported = sum(premium_por_persona.values())
    premium_placed = sum(float(fila[MEAL_PREMIUM_COLUMN] or 0)
                         for filas in output.values() for fila in filas)
    premium_held = sum(h["prima"] for h in held_back)
    hueco_prima = premium_reported - premium_placed - premium_held
    if abs(hueco_prima) > TOLERANCIA_HORAS:
        avisar("bloquea", "cuadre_prima",
            f"Cierre de la PRIMA de meal: se detectaron {premium_reported:.2f} h, "
            f"salieron {premium_placed:.2f} h al CSV y {premium_held:.2f} h a "
            f"retenidos. Faltan {hueco_prima:.2f} h sin explicar; no subir hasta "
            f"cuadrarlo.")
    # Diagnostico: lo que hace falta para revisar una corrida sin tener acceso a
    # la cuenta. Es agregado a proposito — conteos, totales y desgloses, sin
    # nombres ni correos — porque se pensó para pegarse en un chat o un correo.
    # Los nombres que si importan ya salen en problems/revisar/warnings.
    diag_loc = {}
    # Lo que se leyo de Toast en el periodo, por sucursal con empresa de Gusto:
    # TODO lo leido, tambien lo de registros EXCLUIR, que va contado aparte. Se
    # guarda junto a los archivos para que el cuadre pueda decir si Toast cambio
    # despues de generar. La huella es de los turnos, sin nombres: el total
    # solo no delata un turno que cambio de persona o de dia.
    horas_de_toast = {}
    for location in locations:
        nombre_loc = location["short"]
        # Solo el periodo. `audited` arranca 7 dias antes para poder ver
        # rachas de 7 dias consecutivos que empiezan afuera, pero reportar esos
        # dias aqui contaba 21 dias como si fueran 14: las horas por sucursal
        # sumaban 5,805 mientras el cierre decia 3,789, y la tabla mostraba 47
        # "Missed Meal Break" mientras el aviso de la misma corrida decia 32.
        # Dos numeros distintos para lo mismo, en la misma pantalla.
        del_loc = [r for r in audited
                   if r["location"] == nombre_loc
                   and start <= ca_overtime.parse_business_date(r["business_date"])
                   <= end_inclusive]
        viol = defaultdict(int)
        for r in del_loc:
            for v in r["violations"]:
                viol[v] += 1
        meals = [b for r in del_loc for b in r["breaks"] if b["is_meal_type"]]
        if location["configured"]:
            horas_de_toast[nombre_loc] = {
                "guid": location["guid"],
                "company": location["company"],
                "turnos": len(del_loc),
                "huella": huella_de_turnos(del_loc),
                "horas": round(sum((r["payable_hours"] for r in del_loc), 0.0), 2),
                "horas_excluidas": round(sum(
                    (r["payable_hours"] for r in del_loc
                     if (employees.get(r["employee_guid"]) or {}).get("excluir")),
                    0.0), 2),
            }
        diag_loc[nombre_loc] = {
            "mapeada": location["configured"],
            "template": (location["template"] if location["configured"] else ""),
            "turnos": len(del_loc),
            "turnos_arriba_de_6h": sum(
                1 for r in del_loc if r["work_period_hours"] > FIRST_MEAL_WAIVER_CEILING_HOURS),
            "turnos_abiertos": sum(1 for r in del_loc if r["is_open_shift"]),
            "turnos_asalariados": sum(1 for r in del_loc if r["is_salaried_shift"]),
            "horas_pagables": round(sum(r["payable_hours"] for r in del_loc), 2),
            "breaks_de_comida": len(meals),
            "breaks_no_tomados": sum(1 for b in meals if b["missed"]),
            "breaks_renunciados": sum(1 for b in meals if b["waived"]),
            "violaciones": dict(sorted(viol.items())),
        }

    diagnostico = {
        "semana_laboral_arranca": ca_overtime.WORKWEEK_START_WEEKDAY,
        "semana_laboral_confirmada": ca_overtime.WORKWEEK_START_CONFIRMED,
        "tope_prima_por_dia": MEAL_PREMIUM_HOURS_CAP_PER_DAY,
        "prima_por": ("violacion" if MEAL_PREMIUM_HOURS_CAP_PER_DAY is None
                      else f"dia (tope {MEAL_PREMIUM_HOURS_CAP_PER_DAY} h)"),
        "primer_meal_si_pasa_de": FIRST_MEAL_WAIVER_CEILING_HOURS,
        "segundo_meal_si_pasa_de": SECOND_MEAL_TRIGGER_HOURS,
        "columna_de_tips": NON_CASH_TIPS_COLUMN,
        "columna_de_prima": MEAL_PREMIUM_COLUMN,
        "columna_de_gratuity": "custom_earning_distributed_service_charges",
        "tips_a_mano_en": sorted(manual_companies),
        "tolerancia_horas": TOLERANCIA_HORAS,
        "tolerancia_tips": TOLERANCIA_TIPS,
        "reportes_de_tips_recibidos": {
            comp: len(filas or []) for comp, filas in sorted((tip_reports or {}).items())},
        "por_sucursal": diag_loc,
        "companias_sin_procesar": [l["company"] for l in sin_procesar],
        "turnos_repetidos": {loc: len(de_mas)
                             for loc, de_mas in sorted(turnos_repetidos.items())},
        # Sin nombres: cuantas horas tiene cada registro excluido, y donde.
        "excluidos_con_horas": [{"sucursal": e["sucursal"], "horas": e["horas"]}
                                for e in excluidos_con_horas],
        "toast_leido_en": leido_en.isoformat(),
        "cierre_del_periodo": cierre.isoformat(),
        "turnos_tocados_despues_del_cierre": {
            "turnos": len(tocados_despues),
            "personas": len({t["toast_guid"] for t in tocados_despues}),
            "creados": sum(1 for t in tocados_despues if t["que"] == "creado"),
            "editados": sum(1 for t in tocados_despues if t["que"] == "editado"),
            "ultimo_cambio": tocados_despues[0]["tocado_en"] if tocados_despues else "",
        },
        "descansos_sin_clasificar": descansos_sin_clasificar,
        # Que explicacion no se pudo armar y con que error, para quien revisa.
        "explicaciones_incompletas": {
            a["explicacion"]: a["error"] for a in avisos
            if a["tipo"] == "explicacion_incompleta"},
    }

    # Auditoría de salarios: copia mínima de los turnos ya leídos (sin otra llamada
    # a Toast). No cambia cálculos, reglas, archivos CSV ni el diagnóstico.
    gusto_shift_snapshot = defaultdict(list)
    for row in audited:
        day = ca_overtime.parse_business_date(row["business_date"])
        if not start <= day <= end_inclusive or not row.get("company"):
            continue
        employee = employees.get(row["employee_guid"], {})
        location, toast_job = jobs.get((row["location"], row.get("job_guid")) if mapping_snapshot is not None else row.get("job_guid"), (row["location"], ""))
        gusto_shift_snapshot[row["company"]].append({
            "date": day.isoformat(), "employee": employee.get("display", "Sin registro Toast"),
            "toast_guid": row.get("employee_guid"), "job_guid": row.get("job_guid"),
            "code": employee.get("gusto_employee_id", ""),
            "toast_title": toast_job,
            "gusto_title": (resolve_job_destination(row["employee_guid"],row.get("job_guid"),location,toast_job) if mapping_snapshot is not None else strict_jobs.get((location, norm(toast_job)), "")
                            if location == row["location"] and strict_jobs.get((location, norm(toast_job))) == job_map.get((location, norm(toast_job))) else ""),
            "rate": row.get("hourly_wage"), "hours": row.get("payable_hours"),
            "first_name": employee.get("first_name_legal", ""), "last_name": employee.get("last_name", ""),
            "excluded": bool(employee.get("excluir")),
            "pending": (bool(employee.get("pendiente", True)) or
                        (employee_map.get(row["employee_guid"]) or {}).get("toast_location") != row["location"]),
            "open": bool(row.get("is_open_shift")),
            "salaried": bool(row.get("is_salaried_shift")),
            "identity_verified": bool(mapping_snapshot is not None and row["employee_guid"] in mapping_snapshot["verified"]),
        })

    return {"tip_delivery": "csv_completo" if complete_csv else "legacy",
            "by_company": output, "problems": sorted(set(problems)),
            "gusto_shift_snapshot": dict(gusto_shift_snapshot),

            "revisar": sorted(set(revisar)),
            "hours_reported": round(hours_reported, 2),
            "hours_placed": round(hours_placed, 2),
            "hours_held": round(hours_held, 2),
            "premium_reported": round(premium_reported, 2),
            "premium_placed": round(premium_placed, 2),
            "premium_held": round(premium_held, 2),
            "tips_reported": round(tips_reported_total, 2),
            "tips_placed": round(placed, 2), "tips_held": tips_held,
            "tip_trace": tip_trace,
            # Los tips y la gratuity que no van al archivo porque se capturan a
            # mano en Gusto (TIPS_A_MANO), uno por renglon del template y con
            # sus nombres.
            "tips_a_mano": round(tips_a_mano, 2),
            "tips_a_mano_por_renglon": tips_a_mano_por_renglon,
            # Tips que el pool dejo en una cuenta que no es una persona. Es un
            # tercer bucket, no cero: sin exponerlo, quien reconcilia ve un
            # hueco fantasma del tamano de esas cuentas.
            "tips_no_persona": tips_no_persona,
            "warnings": sorted(set(warnings)), "held_back": held_back,
            "avisos": avisos,
            # Horas de registros marcados EXCLUIR. No entran al cuadre de
            # arriba; se exponen para que nadie tenga que adivinar por que Toast
            # trae mas horas que "entro".
            "hours_excluded": round(sum(e["horas"] for e in excluidos_con_horas), 2),
            "excluidos_con_horas": excluidos_con_horas,
            # Lo leido de Toast por sucursal: va al registro de la corrida.
            "horas_de_toast": horas_de_toast,
            # Cuando se leyo Toast (hora de California) y cuando cerro el
            # periodo: el sabado a las 4 a.m.
            CLAVE_HORA_DE_LECTURA: leido_en,
            "cierre_del_periodo": cierre.isoformat(),
            # Quien trae las horas en otra columna que en Toast, y por que. El
            # total de horas de cada persona es el mismo.
            "reparto_distinto": reparto_distinto,
            # Turnos del periodo creados o editados en Toast despues del cierre.
            "turnos_tocados_despues_del_cierre": tocados_despues,
            # Tipos de descanso que no estan en ninguna de las dos listas.
            "descansos_sin_clasificar": descansos_sin_clasificar,
            # Las explicaciones de arriba que NO se pudieron armar ("reparto",
            # "tocados", "descansos"). Su lista vacia no significa "no hay".
            "explicaciones_incompletas": explicaciones_incompletas,
            # Empresas que esta corrida NO genero porque no se subio su reporte
            # de tips. La pantalla lo dice para que nadie crea que ya acabo.
            "companias_sin_procesar": [l["company"] for l in sin_procesar],
            # Con que codigo se armo: la pantalla no muestra uno de otra version.
            "version": VERSION_DEL_RESULTADO,
            "diagnostico": diagnostico}


def retenidos_avisados_sin_fila(resultado: dict) -> list:
    """Avisos que anuncian a alguien retenido sin que este en la lista. Debe ser [].

    Es la invariante que se rompio cuando un filtro borraba filas de la lista
    despues de emitido el aviso: el nombre salia en pantalla y sus horas no
    estaban en ningun lado. Cada aviso de ese tipo lleva en `retenido` la clave
    de su fila, asi que se comprueba con datos y no leyendo las frases: la
    prueba anterior buscaba el texto "RETENIDO" en una lista donde esos avisos
    nunca estuvieron, y pasaba siempre.
    """
    claves = {fila.get("clave") for fila in resultado.get("held_back") or []}
    return [aviso["texto"] for aviso in resultado.get("avisos") or []
            if aviso.get("retenido") and aviso["retenido"] not in claves]


def formatear_diagnostico(resultado: dict, start: date, end_inclusive: date) -> str:
    """Arma el reporte tecnico de una corrida, en texto, para pegar o adjuntar.

    Existe porque revisar una corrida desde afuera requiere los numeros, no la
    pantalla: cuantos turnos, cuantas violaciones de cada tipo, como cerro el
    cuadre, que avisos salieron. Es agregado y sin nombres ni correos porque se
    va a pegar en un chat; lo que lleva nombre ya viene en los avisos.
    """
    d = resultado.get("diagnostico") or {}
    L = []
    w = L.append

    w("=" * 72)
    w(f"  DIAGNOSTICO DE LA CORRIDA   {start} a {end_inclusive}")
    leido_en = resultado.get(CLAVE_HORA_DE_LECTURA) or d.get("toast_leido_en")
    if leido_en:
        w(f"  Toast leido el {hora_en_palabras(leido_en)}, hora de California")
    w("=" * 72)

    w("")
    w("CONFIGURACION")
    dias = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")
    arranque = d.get("semana_laboral_arranca")
    w(f"  semana laboral arranca      {dias[arranque] if isinstance(arranque, int) else '?'}"
      f"  (confirmada={d.get('semana_laboral_confirmada')})")
    w(f"  prima de meal               una hora por {d.get('prima_por')}")
    w(f"  1er meal requerido si pasa de  {d.get('primer_meal_si_pasa_de')} h")
    w(f"  2do meal requerido si pasa de  {d.get('segundo_meal_si_pasa_de')} h")
    w(f"  tips no-efectivo a la columna '{d.get('columna_de_tips')}'")
    w(f"  prima a la columna          '{d.get('columna_de_prima')}' (en Gusto: Break premium hours)")
    w(f"  gratuity a la columna       '{d.get('columna_de_gratuity')}' (Distributed service charges)")
    w(f"  tips y gratuity a mano      {', '.join(d.get('tips_a_mano_en') or []) or 'ninguna empresa'}"
      "  (no van al CSV)")
    w("  custom_earning_meal_break_violation va siempre vacia (la prima va en horas)")
    w(f"  tolerancia del cuadre       {d.get('tolerancia_horas')} h / "
      f"${d.get('tolerancia_tips')}")
    recibidos = d.get("reportes_de_tips_recibidos") or {}
    if recibidos:
        for comp, n in recibidos.items():
            w(f"  reporte de tips             {comp}: {n} renglones")
    else:
        w("  reporte de tips             NINGUNO (las columnas de tips van vacias)")
    for comp in d.get("companias_sin_procesar") or []:
        w(f"  NO SE PROCESO               {comp} (no se subio su reporte de tips)")

    w("")
    w("POR SUCURSAL")
    for nombre, s in (d.get("por_sucursal") or {}).items():
        w(f"  {nombre}   {'mapeada' if s['mapeada'] else 'SIN EMPRESA DE GUSTO'}")
        w(f"     turnos {s['turnos']}  (arriba de 6 h: {s['turnos_arriba_de_6h']}, "
          f"abiertos: {s['turnos_abiertos']}, asalariados: {s['turnos_asalariados']})")
        w(f"     horas pagables {s['horas_pagables']:,.2f}")
        w(f"     breaks de comida {s['breaks_de_comida']}  "
          f"(no tomados: {s['breaks_no_tomados']}, "
          f"renunciados: {s['breaks_renunciados']})")
        if s["violaciones"]:
            for tipo, n in s["violaciones"].items():
                w(f"        {tipo:24} {n}")
        else:
            w("        sin violaciones")

    w("")
    w("CIERRE DE CUENTAS")
    hr, hc, hh = (resultado.get("hours_reported", 0.0),
                  resultado.get("hours_placed", 0.0),
                  resultado.get("hours_held", 0.0))
    tr, tc = resultado.get("tips_reported", 0.0), resultado.get("tips_placed", 0.0)
    th = sum((resultado.get("tips_held") or {}).values())
    tn = sum((resultado.get("tips_no_persona") or {}).values())
    tm = resultado.get("tips_a_mano", 0.0)
    w(f"  horas  entro {hr:>10,.2f}  al CSV {hc:>10,.2f}  retenido {hh:>9,.2f}"
      f"  SIN EXPLICAR {hr - hc - hh:>+9,.2f}")
    w(f"  tips   entro {tr:>10,.2f}  al CSV {tc:>10,.2f}  retenido {th:>9,.2f}"
      f"  sin dueno {tn:>8,.2f}  a mano {tm:>9,.2f}"
      f"  SIN EXPLICAR {tr - tc - th - tn - tm:>+9,.2f}   (tips + service charges)")
    pr, pc, ph = (resultado.get("premium_reported", 0.0),
                  resultado.get("premium_placed", 0.0),
                  resultado.get("premium_held", 0.0))
    w(f"  prima  entro {pr:>10,.2f}  al CSV {pc:>10,.2f}  retenido {ph:>9,.2f}"
      f"  SIN EXPLICAR {pr - pc - ph:>+9,.2f}   (horas de break premium)")
    # Lo que queda FUERA del cierre de horas. Sin esta linea, quien compara
    # contra Toast ve mas horas alla que en "entro" y no tiene de donde saber
    # por que. Los nombres van abajo, en los avisos.
    excluidos = d.get("excluidos_con_horas") or []
    if excluidos:
        w(f"  horas de registros EXCLUIR {sum(e['horas'] for e in excluidos):>8,.2f}"
          f"  en {len(excluidos)} registro(s): no entran al cierre ni se pagan; "
          f"revisar si deben seguir excluidos")
        for e in excluidos:
            w(f"     {e['horas']:>8,.2f} h  {e['sucursal']}")
    for loc, cuantos in (d.get("turnos_repetidos") or {}).items():
        w(f"  turnos repetidos quitados  {cuantos:>8}  en {loc} "
          f"(Toast devolvio el mismo turno mas de una vez)")

    w("")
    w("LOS CSV")
    for company, filas in sorted((resultado.get("by_company") or {}).items()):
        def suma(col):
            return sum(float(f[col] or 0) for f in filas)
        con_algo = sum(1 for f in filas if any(
            (f[c] or "") for c in ("regular_hours", "overtime_hours",
                                   "double_overtime_hours", "missed_break_hours",
                                   NON_CASH_TIPS_COLUMN, "cash_tips",
                                   "custom_earning_distributed_service_charges")))
        w(f"  {company}")
        w(f"     renglones {len(filas)}  (con algun dato: {con_algo}, "
          f"en blanco: {len(filas) - con_algo})")
        w(f"     regular {suma('regular_hours'):>10,.2f}   "
          f"OT {suma('overtime_hours'):>8,.2f}   "
          f"DT {suma('double_overtime_hours'):>7,.2f}")
        w(f"     break premium (meal) {suma('missed_break_hours'):>7,.2f} h")
        nota_a_mano = ("   (van vacios: se capturan a mano)"
                       if company in TIPS_A_MANO else "")
        w(f"     tips: paycheck {suma(NON_CASH_TIPS_COLUMN):>10,.2f}  "
          f"efectivo {suma('cash_tips'):>8,.2f}" + nota_a_mano)
        w(f"     service charges (gratuity) "
          f"{suma('custom_earning_distributed_service_charges'):>9,.2f}" + nota_a_mano)
        # El dinero en renglones de puesto NO primario es la pregunta abierta
        # mas cara: no esta comprobado que Gusto lo acepte ahi. La pantalla ya
        # lo muestra, pero si alguien manda solo este diagnostico no se veia.
        secundarios = dinero_en_puestos_no_primarios(filas)
        if secundarios:
            de_tips = sum(float(f[NON_CASH_TIPS_COLUMN] or 0) + float(f["cash_tips"] or 0)
                          for f in secundarios)
            de_cargos = sum(float(f["custom_earning_distributed_service_charges"] or 0)
                            for f in secundarios)
            w(f"     dinero en puesto NO primario: {len(secundarios)} renglones, "
              f"${de_tips + de_cargos:,.2f} (tips ${de_tips:,.2f}, service charges "
              f"${de_cargos:,.2f})  (sin comprobar que Gusto lo acepte ahi)")

    retenidos = [h for h in (resultado.get("held_back") or [])
                 if h["horas"] > 0 or h["tips"] > 0 or h.get("prima", 0) > 0]
    if retenidos:
        w("")
        w(f"NO ENTRARON AL CSV ({len(retenidos)})   se pagan a mano con estas horas")
        for h in retenidos:
            w(f"  {h['horas']:>8,.2f} h  {reparto_en_columnas(h):<34}"
              f"  ${h['tips']:>9,.2f}  prima {h.get('prima', 0):>5,.2f} h"
              f"   {h['motivo']}")

    # Quien trae las horas en otra columna que en Toast. Sin nombres, como el
    # resto de este reporte: los nombres van en la pantalla y, cuando hay algo
    # que decidir, en los avisos de abajo.
    incompletas = d.get("explicaciones_incompletas") or {}
    distintos = resultado.get("reparto_distinto")
    if "reparto" in incompletas:
        # Su lista viene vacia, pero no porque nadie difiera de Toast.
        w("")
        w(f"REPARTO DISTINTO AL DE TOAST   NO SE PUDO CALCULAR "
          f"({incompletas['reparto']}): puede haber personas con horas en otra "
          f"columna que en Toast y aqui no salen")
    elif distintos is not None:
        w("")
        w(f"REPARTO DISTINTO AL DE TOAST ({len(distintos)})   el total de horas de "
          f"cada persona es el de Toast; cambia en que columna caen")
        va_en = {"archivo": "va en el archivo", "a_mano": "se paga a mano",
                 "parte": "parte en el archivo y parte a mano"}
        for e in distintos:
            nuestro = e.get("archivo") or e["herramienta"]
            w(f"  {e['sucursal']:<16} Toast reg {e['toast']['regular']:>7,.2f}"
              f"  OT {e['toast']['overtime']:>6,.2f}   ->   reg {nuestro['regular']:>7,.2f}"
              f"  OT {nuestro['overtime']:>6,.2f}  DT {nuestro['doble']:>5,.2f}"
              f"   {va_en.get(e.get('donde'), '')}")
            for m in e["motivos"]:
                cuando = dia_en_palabras(m["dia"]) if m["dia"] else "todo el periodo"
                checadas = (f"   ({frase_de_checadas(m['checadas'])})"
                            if m.get("checadas") else "")
                w(f"       {cuando:<20} {m['regla']:<26} {m['horas']:>6,.2f} h de "
                  f"{m['de']} a {m['a']}{checadas}")
            if not e.get("explicado", True):
                w(f"       SIN EXPLICAR: {frase_del_residuo(e['residuo'])}")

    tocados = resultado.get("turnos_tocados_despues_del_cierre") or []
    if "tocados" in incompletas:
        w("")
        w(f"TURNOS TOCADOS EN TOAST DESPUES DEL CIERRE   NO SE PUDO REVISAR "
          f"({incompletas['tocados']})")
    if tocados:
        resumen = d.get("turnos_tocados_despues_del_cierre") or {}
        w("")
        w(f"TURNOS TOCADOS EN TOAST DESPUES DEL CIERRE ({len(tocados)})")
        w(f"  cierre del periodo   {hora_en_palabras(d.get('cierre_del_periodo', ''))}"
          f", hora de California")
        w(f"  {len(tocados)} turno(s) de {resumen.get('personas', '?')} persona(s): "
          f"{resumen.get('creados', '?')} creado(s) y {resumen.get('editados', '?')} "
          f"editado(s) despues del cierre")
        w(f"  ultimo cambio        {hora_en_palabras(tocados[0]['tocado_en'])}")
        w("  este archivo ya los trae; uno generado antes de esa hora ya no "
          "coincide con Toast")
        for t in tocados:
            w(f"     {dia_en_palabras(t['dia']):<20} {t['horas']:>6,.2f} h  "
              f"{t['que']:<8} {hora_en_palabras(t['tocado_en'])}   {t['sucursal']}")

    sin_clasificar = d.get("descansos_sin_clasificar") or []
    if "descansos" in incompletas:
        w("")
        w(f"TIPOS DE DESCANSO SIN CLASIFICAR   NO SE PUDO REVISAR "
          f"({incompletas['descansos']})")
    if sin_clasificar:
        w("")
        w(f"TIPOS DE DESCANSO SIN CLASIFICAR ({len(sin_clasificar)})   se toman como "
          f"descanso no pagado y no cuentan como comida")
        for s in sin_clasificar:
            mediana = ("sin duracion" if s["minutos_mediana"] is None
                       else f"mediana {s['minutos_mediana']:.1f} min")
            w(f"  {s['sucursal']:<16} {s['descansos']:>4} descanso(s)  {mediana:<20} "
              f"tipo {s['tipo'] or '(sin tipo)'}")

    for etiqueta, clave in (("BLOQUEA", "problems"), ("PARA REVISAR", "revisar"),
                            ("AVISOS", "warnings")):
        items = resultado.get(clave) or []
        w("")
        w(f"{etiqueta} ({len(items)})")
        for item in items:
            w(f"  - {item}")

    w("")
    w("=" * 72)
    return "\n".join(L)


def main() -> int:
    parser = argparse.ArgumentParser(description="Genera el CSV de Gusto Smart Import.")
    parser.add_argument("--start", required=True, type=parse_day)
    parser.add_argument("--end", required=True, type=parse_day, help="Ultimo dia, inclusive")
    parser.add_argument("--tips-nc", default="", help="EmployeeTipTotals de National City")
    parser.add_argument("--tips-gl", default="", help="EmployeeTipTotals de Gaslamp")
    parser.add_argument("--out-dir", default=".")
    parser.add_argument("--force", action="store_true",
                        help="Escribe el CSV aunque haya problemas (no recomendado)")
    args = parser.parse_args()

    span = (args.end - args.start).days + 1
    if span != 14 and not args.force:
        print(f"El rango mide {span} dias y el periodo son 14 (cada dos viernes).",
              file=sys.stderr)
        return 2
    # El dia de negocio de California, no la fecha del servidor: en la nube el
    # reloj va en UTC y daba el periodo por cerrado desde el viernes a las 4 de
    # la tarde.
    hoy = toast_payroll.dia_de_negocio()
    if args.end >= hoy and not args.force:
        print(f"El periodo termina el {args.end} y el dia de negocio de hoy en "
              f"California es {hoy}: todavia hay gente checando. El periodo cierra "
              f"el {hora_en_palabras(toast_payroll.cierre_del_periodo(args.end))}, "
              f"hora de California; corre el export despues de esa hora.",
              file=sys.stderr)
        return 2

    try:
        client = ToastClient.from_env()
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1

    tip_reports = {}
    for guid, config in GUSTO_COMPANIES.items():
        path = args.tips_nc if config["short"] == "National City" else args.tips_gl
        try:
            tip_reports[config["company"]] = load_tip_report(path)
        except RuntimeError as error:
            print(error, file=sys.stderr)
            return 1
        if not path:
            print(f"  aviso: sin reporte de tips para {config['short']}; "
                  f"las columnas de tips saldran vacias", file=sys.stderr)

    print(f"Generando: {args.start} -> {args.end} ({span} dias)")
    result = build(client, args.start, args.end, tip_reports)
    print(f"  Toast leido el {hora_en_palabras(result[CLAVE_HORA_DE_LECTURA])}, "
          f"hora de California")

    if result.get("revisar"):
        print()
        print(f"  {len(result['revisar'])} cosa(s) PARA REVISAR. No impiden generar el")
        print("  CSV, pero conviene mirarlas antes de subirlo:")
        for item in result["revisar"]:
            print(f"    - {item}")

    if result.get("warnings"):
        print()
        print(f"  Avisos ({len(result['warnings'])}):")
        for warning in result["warnings"][:12]:
            print(f"    - {warning}")
        if len(result["warnings"]) > 12:
            print(f"    ... y {len(result['warnings']) - 12} mas")

    if result["problems"]:
        print()
        print("  " + "=" * 60)
        print("  NO SE PUEDE GENERAR: hay un descuadre que no se pudo atribuir.")
        print("  Esto no es una cosa para revisar: el archivo saldria incompleto")
        print("  y pareceria completo.")
        for problema in result["problems"]:
            print(f"    - {problema}")
        print("  " + "=" * 60)
        return 3

    # Los archivos los escribe la misma funcion que usa la pantalla: los CSV,
    # la lista de retenidos y el registro de la corrida.
    escritos = escribir_corrida(result, args.start, args.end, args.out_dir)

    for company, path in sorted(escritos["csv"].items()):
        rows = result["by_company"][company]
        suma = lambda col: sum(float(r[col] or 0) for r in rows)
        print()
        print(f"  {company}: {len(rows)} renglones -> {path}")
        print(f"    regular {suma('regular_hours'):,.2f} h | "
              f"OT {suma('overtime_hours'):,.2f} h | "
              f"DT {suma('double_overtime_hours'):,.2f} h")
        dinero_del_archivo = (
            "tips y gratuity a mano" if company in TIPS_A_MANO
            else f"tips ${suma('paycheck_tips') + suma('cash_tips'):,.2f} | "
                 f"service charges "
                 f"${suma('custom_earning_distributed_service_charges'):,.2f}")
        print(f"    break premium (meal) {suma('missed_break_hours'):,.2f} h | "
              f"{dinero_del_archivo}")

    held = result.get("held_back") or []
    if held:
        print()
        print("  " + "!" * 60)
        print(f"  {len(held)} persona(s) NO entraron al CSV, con "
              f"{sum(h['horas'] for h in held):.2f} h que hay que pagar a mano:")
        for item in held:
            print(f"    {item['nombre']:<28} {item['horas']:>8.2f} h  "
                  f"{reparto_en_columnas(item):<34}  "
                  f"${item.get('tips', 0):>9,.2f} de tips y service charges  "
                  f"{item.get('prima', 0):>5.2f} h de prima")
        print(f"  Por que no entro cada una y que hacer: {escritos['retenidos']}")
        print("  " + "!" * 60)

    distintos = result.get("reparto_distinto") or []
    if distintos:
        print()
        print(f"  {len(distintos)} persona(s) traen horas en otra columna que en "
              f"Toast. El total de horas")
        print("  de cada una es el mismo; cambia por el septimo dia seguido o por "
              "pasar de 12 h:")
        for item in distintos:
            nuestro = item.get("archivo") or item["herramienta"]
            print(f"    {item['nombre']:<28} Toast reg {item['toast']['regular']:>7.2f} "
                  f"OT {item['toast']['overtime']:>6.2f}  ->  "
                  f"reg {nuestro['regular']:>7.2f} OT {nuestro['overtime']:>6.2f} "
                  f"DT {nuestro['doble']:>5.2f}"
                  + ("" if item.get("explicado", True) else "   SIN EXPLICAR, revisar"))
        print("  El porque de cada una, dia por dia, esta en la pantalla.")

    print()
    print("  Revisa el CSV antes de subirlo. Se sube en:")
    print("    Gusto > Pay > Run payroll > Import payroll data > Upload")
    return 5 if held else 0


if __name__ == "__main__":
    sys.exit(main())
