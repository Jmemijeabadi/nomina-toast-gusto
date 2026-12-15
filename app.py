"""Nomina Tacos El Franc: de Toast a Gusto.

    streamlit run app.py

Tres pasos: elegir el periodo, subir un reporte de tips por sucursal con empresa
de Gusto, generar los CSV.

La herramienta MUESTRA lo que hay que revisar y deja que decida quien opera: el
objetivo es llegar al resultado que se hacia a mano, no ser mas estricto que eso.
Solo se detiene en un caso: cuando detecta que entraron horas o dolares que no
salen ni al CSV ni al listado de retenidos Y no puede atribuirlos a nadie. Ahi el
archivo saldria incompleto pareciendo completo, y el operador no tendria con que
actuar.

Al desplegarla, los archivos con nombres y sueldos NO van al repo: se suben por
el navegador y viven solo en la sesion. Y lleva contrasena propia, porque las
apps de Streamlit Community Cloud son publicas por URL salvo que se restrinjan
los viewers.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from datetime import date, timedelta

import pandas as pd
import streamlit as st

<<<<<<< HEAD
import gusto_export
import gusto_streamlit
import gusto_mapping_ui
import gusto_audit_v7
import gusto_dashboard
import toast_payroll
from toast_payroll import (ToastClient, previous_closed_pay_period,
                           resolve_locations)
=======
st.set_page_config(page_title='Nómina · Tacos El Franc',page_icon='💳',layout='wide',initial_sidebar_state='expanded')
S=st.session_state
C=w.COMPANIES
LABEL=w.LABEL
>>>>>>> 7feb7796825a413027b97d1cf438c824710f5625

# Como se llaman las empresas para quien opera. El id de la LLC no le dice nada
# a nadie que no haya visto el codigo.
NOMBRE_EMPRESA = {
    "tacos-franc-bonita-llc": "Plaza Bonita",
    "tacos-franc-gaslamp-llc": "Gaslamp",
}

<<<<<<< HEAD
# En que orden se muestran los grupos de "Antes de subir": primero lo que mueve
# dinero de alguien, al final la configuracion.
ORDEN_DE_GRUPOS = ("cuadre", "a_mano", "alta_en_gusto", "identidad", "tips", "jobs",
                   "turnos", "descansos", "sucursal", "config")
ICONO_GRUPO = {
    "cuadre": "🧮", "a_mano": "✍️", "alta_en_gusto": "👤", "identidad": "🔗", "tips": "💵",
    "jobs": "🏷️", "turnos": "⏱️", "descansos": "🍽️", "sucursal": "🏪",
    "config": "⚙️",
}
=======
def access():
    password=secret('APP_PASSWORD')
    if not password: st.error('Acceso no configurado. Contacta al administrador.'); st.stop()
    if S.get('expert_access'): return
    st.title('Nómina · Tacos El Franc')
    with st.form('expert_login'):
        value=st.text_input('Contraseña',type='password')
        if st.form_submit_button('Entrar',type='primary'):
            if hmac.compare_digest(value.encode(),password.encode()): S['expert_access']=True; st.rerun()
            else: st.error('Contraseña incorrecta.')
    st.stop()
access()
st.markdown('''<style>
.block-container{max-width:1440px;padding-top:2rem;padding-bottom:3rem} [data-testid="stSidebar"]{background:#f3f6fb} .navbrand{background:#172b4d;color:white;padding:18px;border-radius:12px;margin-bottom:12px} .navbrand strong{display:block;font-size:1.25rem} .navbrand small{color:#cbd5e1} .workspace-note{color:#475569;font-size:.9rem}
h1{font-size:2.15rem!important;letter-spacing:-.05em;margin-bottom:0!important}h2{font-size:1.4rem!important;letter-spacing:-.025em}h3{font-size:1.1rem!important}
[data-testid="stVerticalBlock"]{gap:.65rem}[data-testid="stMetric"]{border:1px solid #e2e8f0;padding:14px;border-radius:10px;background:white}
[data-testid="stSidebar"]{border-right:1px solid #e2e8f0}.eyebrow{font-size:.73rem;letter-spacing:.12em;text-transform:uppercase;color:#64748b;font-weight:700}
.state{font-size:.78rem;font-weight:700;padding:4px 9px;border-radius:5px;display:inline-block}.good{color:#166534;background:#dcfce7}.warn{color:#92400e;background:#fef3c7}.bad{color:#991b1b;background:#fee2e2}.neutral{color:#475569;background:#f1f5f9}
[data-testid="stVerticalBlockBorderWrapper"]{border-radius:12px!important} @media(max-width:700px){.block-container{padding-left:1rem;padding-right:1rem}}
</style>''',unsafe_allow_html=True)
>>>>>>> 7feb7796825a413027b97d1cf438c824710f5625

COLUMNAS_CON_DATO = (
    "regular_hours", "overtime_hours", "double_overtime_hours",
    "missed_break_hours", "paycheck_tips", "cash_tips",
    "custom_earning_distributed_service_charges",
)

<<<<<<< HEAD
st.set_page_config(page_title="Nómina | Toast ↔ Gusto", page_icon="📋", layout="wide", initial_sidebar_state="collapsed")

CENTAVO = 0.05          # tolerancia del cierre de cuentas
HORA_TOLERANCIA = 0.05

# Archivos de configuracion que la app necesita. En local estan en el directorio;
# desplegada se suben por el navegador, para que el repo no lleve ni un nombre ni
# un sueldo.
ARCHIVOS_CONFIG = {
    "employee_map.csv": "Mapeo de empleados (Toast -> Gusto)",
    "job_map.csv": "Mapeo de jobs (Toast -> title de Gusto)",
    "gusto_template_bonita.csv": "Template de Gusto de Bonita",
    "gusto_template_gaslamp.csv": "Template de Gusto de Gaslamp",
}


def exigir_acceso() -> None:
    """Candado de la app.

    Las apps de Streamlit Community Cloud son publicas por URL salvo que se
    restrinjan los viewers. Esta muestra horas, sueldos y tips de 72 personas,
    asi que ademas de restringirlos lleva su propia contrasena: si alguien da con
    la URL, no ve nomina.
    """
    try:
        esperada = st.secrets["APP_PASSWORD"]
    except Exception:
        esperada = os.environ.get("APP_PASSWORD", "")

    if not esperada:
        st.error("**Esta app no tiene contrasena y muestra datos de nomina.**")
        st.caption(
            "Agrega `APP_PASSWORD` en los secrets antes de desplegarla. En "
            "Streamlit Cloud: Settings > Secrets. Y en Settings > Sharing, "
            "restringi quien puede verla a tu correo y al de quien la opera."
        )
        st.stop()

    if st.session_state.get("acceso_ok"):
        return

    st.title("Nomina Toast a Gusto")
    with st.form("acceso"):
        clave = st.text_input("Contrasena", type="password")
        if st.form_submit_button("Entrar"):
            if clave == esperada:
                st.session_state["acceso_ok"] = True
                st.rerun()
            else:
                st.error("Contrasena incorrecta")
    st.stop()


exigir_acceso()
gusto_dashboard.style(st)


# Las columnas de la vista previa: como se llaman en pantalla, de que columna del
# CSV salen, y si son horas o dinero. El orden es el de Gusto.
# La prima y la gratuity se rotulan con el nombre que tienen EN GUSTO. Con
# "Prima meal" y "Gratuity" no habia como cruzar la vista previa con el archivo
# ni con la pantalla de Gusto, y en Bonita la gratuity se leyo como meal
# violations: es la unica columna con dolares junto a la de meal, que va vacia.
COLUMNAS_PREVIA = (
    ("Reg", "regular_hours", "h"),
    ("OT", "overtime_hours", "h"),
    ("DT", "double_overtime_hours", "h"),
    ("Break premium hrs", "missed_break_hours", "h"),
    ("Tips cheque", "paycheck_tips", "$"),
    ("Tips efectivo", "cash_tips", "$"),
    ("Distributed service charges", "custom_earning_distributed_service_charges", "$"),
)

# Lo que significa cada columna que se presta a confusion. Se muestra junto a
# la vista previa porque ahi es donde se confunde.
LEYENDA_DE_COLUMNAS = (
    "**Break premium hrs** son los meal violations: una hora por cada violacion, "
    "en horas y no en dolares; Gusto la paga a su tarifa regular. "
    "**Distributed service charges** es la gratuity automatica de Toast (mesas "
    "grandes), no son meal violations. La columna **Meal Break Violation** del "
    "archivo va vacia a proposito: si se llenara tambien, la prima se pagaria doble.")
_HORAS = [t for t, _, u in COLUMNAS_PREVIA if u == "h"]
_DINERO = [t for t, _, u in COLUMNAS_PREVIA if u == "$"]


def fecha_corta(dia, con_anio: bool = False) -> str:
    """'5 sep' o '5 sep 2026', con el mes en espanol.

    strftime da "Sep" y "Dec", y esos quedaban junto a "lunes 21 de sep" en la
    misma pantalla.
    """
    texto = f"{dia.day} {gusto_export.MESES[dia.month - 1]}"
    return f"{texto} {dia.year}" if con_anio else texto


def cuantos(numero: int, uno: str, varios: str) -> str:
    """'1 persona' o '3 personas': el numero con su palabra, y no 'persona(s)'."""
    return f"{numero} {uno if numero == 1 else varios}"


def _numero(valor):
    """El CSV trae texto; vacio es None, no cero, para que se vea distinto."""
    texto = (valor or "").strip()
    if not texto:
        return None
    try:
        return float(texto)
    except ValueError:
        return None


def puesto_limpio(fila: dict) -> str:
    return fila["title"].replace(" (Primary)", "").strip()


def _marcar_efectivo(valor):
    """Rojo para efectivo en un puesto que no lo recibe. Semitransparente para
    que se lea en tema claro y oscuro."""
    if valor is not None and valor == valor and valor > 0.005:
        return "background-color: rgba(220, 38, 38, 0.22); font-weight: 700"
    return ""


def tabla_previa(filas: list, marcar_efectivo: bool = False) -> None:
    """Pinta renglones tal como entran a Gusto, ordenados por persona."""
    if not filas:
        st.caption("— ninguno —")
        return
    ordenadas = sorted(filas, key=lambda f: (f["last_name"], f["first_name"],
                                             "(Primary)" not in f["title"]))
    marco = pd.DataFrame([{
        "Empleado": f"{f['last_name']}, {f['first_name']}",
        "Puesto": f["title"],
        **{titulo: _numero(f[col]) for titulo, col, _ in COLUMNAS_PREVIA},
    } for f in ordenadas])
    estilo = (marco.style
              .format("{:,.2f}", subset=_HORAS, na_rep="")
              .format("${:,.2f}", subset=_DINERO, na_rep=""))
    if marcar_efectivo:
        estilo = estilo.map(_marcar_efectivo, subset=["Tips efectivo"])
    st.dataframe(estilo, hide_index=True, width="stretch")


def tabla_totales(filas: list) -> None:
    """Una sola fila con el total de cada columna, alineada con la vista previa."""
    totales = {"": "TOTAL"}
    for titulo, col, _ in COLUMNAS_PREVIA:
        totales[titulo] = sum(_numero(f[col]) or 0.0 for f in filas)
    marco = pd.DataFrame([totales])
    estilo = (marco.style
              .format("{:,.2f}", subset=_HORAS)
              .format("${:,.2f}", subset=_DINERO))
    st.dataframe(estilo, hide_index=True, width="stretch")


# Las columnas de dinero de la lista de lo que se captura a mano. Las de tips
# llevan el nombre del campo de Gusto; la ultima es el total del renglon.
_DINERO_A_MANO = ["Paycheck tips", "Cash tips", "Gratuity", "Tips and gratuity"]


def marco_a_mano(a_mano: list) -> pd.DataFrame:
    """La lista de lo que se captura a mano, un renglon por persona y puesto.

    Es una funcion aparte para poder probarla sin correr la app: "Tips and
    gratuity" es el numero que copia quien captura, y una columna cruzada o un
    total sin la gratuity no los atrapaba ninguna prueba sin credenciales. Vacio
    y no $0.00 donde no hay nada.
    """
    return pd.DataFrame([{
        "Empresa": NOMBRE_EMPRESA.get(t["company"], t["company"]),
        "Empleado": t["nombre"],
        "Puesto": t["puesto"],
        "Paycheck tips": t["cheque"] or None,
        "Cash tips": t["efectivo"] or None,
        "Gratuity": t["gratuity"] or None,
        "Tips and gratuity": round(t["cheque"] + t["efectivo"] + t["gratuity"], 2),
    } for t in sorted(a_mano, key=lambda t: (
        t["company"], t["nombre"], "(Primary)" not in t["puesto"]))],
        columns=["Empresa", "Empleado", "Puesto", *_DINERO_A_MANO])


# Lo que se le dice a quien opera arriba de la lista de retenidos. Antes decia
# "hay que darlos de alta en Gusto y volver a generar". No servia: la
# herramienta no consulta Gusto, lee el mapeo y la plantilla que tiene, asi que
# darlos de alta alla no los mete al archivo. Y varios ya estaban en Gusto.
TEXTO_DE_RETENIDOS = (
    "Lo de esta lista **no va en el archivo**: hay que pagarlo a mano. Las horas "
    "ya vienen separadas en regulares, de overtime y dobles, y cada renglon dice "
    "por que no entro y que hacer. Si alguien tiene break premium, tambien se le "
    "debe: es la prima de sus meal violations. Quien sale porque su registro de "
    "Toast no esta ligado va a seguir saliendo aqui hasta que se ligue, aunque "
    "ya este en Gusto: la herramienta no consulta Gusto. Avisa a quien la "
    "administra.")

COLUMNAS_DE_RETENIDOS = ["Persona", "Sucursal", "Horas", "Regular", "Overtime",
                         "Doble", "Tips y service charges", "Break premium hrs",
                         "Por que", "Que hacer"]


def marco_retenidos(retenidos: list) -> pd.DataFrame:
    """La lista de quien no entra al CSV, tal como se pinta.

    A esta gente se le paga a mano, asi que ademas del total van las horas
    regulares, de overtime y dobles: con solo el total se le puede pagar de
    menos el overtime. Donde el reparto no se sabe la celda va vacia, no en
    cero. Es una funcion aparte para poder probarla sin correr la app.
    """
    def horas(valor):
        return "" if valor is None else f"{valor:,.2f}"

    def por_que(h):
        detalle = (h.get("detalle") or "").strip()
        if not detalle:
            return h["motivo"]
        return f"{h['motivo']}. {detalle[0].upper()}{detalle[1:]}"

    return pd.DataFrame([{
        "Persona": h["nombre"],
        "Sucursal": h.get("sucursal", ""),
        "Horas": f"{h['horas']:,.2f}",
        "Regular": horas(h.get("regular")),
        "Overtime": horas(h.get("overtime")),
        "Doble": horas(h.get("doble")),
        "Tips y service charges": f"${h['tips']:,.2f}",
        "Break premium hrs": (f"{h['prima']:,.2f}"
                              if h.get("prima", 0) > 0.005 else ""),
        "Por que": por_que(h),
        "Que hacer": h.get("que_hacer", ""),
    } for h in sorted(retenidos, key=lambda x: -x["horas"])],
        columns=COLUMNAS_DE_RETENIDOS)


def etiqueta_de_retenidos(retenidos: list) -> str:
    """'3 · 57.59 h · 1.00 h de prima': lo que dice el desplegable de la lista.

    Sin horas no dice "0.00 h": a quien solo se le deben tips o prima se le
    deben tips o prima, y eso es lo que se dice.
    """
    horas = sum(h["horas"] for h in retenidos)
    prima = sum(h.get("prima", 0) for h in retenidos)
    tips = sum(h.get("tips", 0) for h in retenidos)
    partes = [str(len(retenidos))]
    if horas > 0.005:
        partes.append(f"{horas:,.2f} h")
    elif tips > 0.005:
        partes.append(f"${tips:,.2f} de tips")
    if prima > 0.005:
        partes.append(f"{prima:,.2f} h de prima")
    return " · ".join(partes)


def fuera_del_archivo(retenidos: list) -> tuple:
    """(cuantas personas, cuantas horas) quedaron fuera del archivo.

    Por registro de Toast y no por nombre: dos personas pueden llamarse igual.
    """
    personas = {h.get("toast_guid") or (h["nombre"], h.get("sucursal", ""))
                for h in retenidos}
    return len(personas), sum(h["horas"] for h in retenidos)


def texto_de_lectura(leido_en, archivos: int = 2) -> str:
    """'Toast leido el lunes 30 de nov a las 15:12, hora de California...', o ''.

    El archivo es una foto de Toast. Sin la hora de la foto, si alguien corrige
    un turno en Toast despues de generar, nada dice que el archivo ya no
    corresponde. `archivos` es cuantos se generaron.
    """
    if not leido_en:
        return ""
    return (f"Toast leido el {gusto_export.hora_en_palabras(leido_en)}, hora de "
            f"California: lo que se corrija en Toast despues de esa hora no viene "
            f"en {'este archivo' if archivos == 1 else 'estos archivos'}.")


def texto_del_veredicto(periodo_txt: str, bloqueado: bool, cuadra: bool,
                        pendientes: int, retenidos: list,
                        lectura: str = "", archivos: int = 2,
                        horas_excluidas: float = 0.0) -> tuple:
    """(nivel, texto) del letrero de arriba: "error", "warning" o "success".

    Con gente fuera del archivo el letrero lo dice primero, con cuantas
    personas y cuantas horas. Antes decia "Listos" y "las cuentas cuadran", y
    la lista vivia en un desplegable cerrado: se podia subir el archivo sin
    enterarse de que a diez personas habia que pagarles a mano.

    `lectura` es la frase de cuando se leyo Toast (texto_de_lectura); va al
    final del letrero, en los tres casos. `archivos` es cuantos se generaron:
    con uno solo no se habla de "los archivos". `horas_excluidas` son las de
    registros marcados EXCLUIR: no van al archivo ni a la lista de pago a
    mano, asi que con ellas no se puede decir que todo lo demas si va.
    """
    pie = f"\n\n{lectura}" if lectura else ""
    uno = archivos == 1
    listos = "Listo" if uno else "Listos"
    las_descargas = "la descarga" if uno else "las descargas"
    cuadran = "Las cuentas cuadran" + (
        f", sin contar {horas_excluidas:,.2f} h de registros marcados EXCLUIR"
        if horas_excluidas > 0.005 else "")

    if bloqueado:
        if cuadra:
            # Un candado que no es de cuadre (un reporte de la sucursal
            # equivocada, alguien que necesita los dos reportes): decir "no se
            # pudieron explicar" mandaria a buscar un descuadre que no existe.
            motivo = "Hay algo que corregir antes:"
        else:
            motivo = ("Hay horas, tips o prima que no se pudieron explicar: el "
                      "archivo saldria incompleto y en Gusto se veria completo. "
                      "Abajo dice cuanto y donde.")
        return "error", (
            f"### ❌ No subas {'este archivo' if uno else 'estos archivos'}\n"
            f"Periodo {periodo_txt}. {motivo}{pie}")

    personas, horas = fuera_del_archivo(retenidos)
    if personas:
        gente = cuantos(personas, "persona", "personas")
        if horas > 0.005:
            # Las horas primero: quien tiene un solo puesto sin renglon no
            # quedo fuera entero, lo que quedo fuera son esas horas.
            cuanto = f"{horas:,.2f} h de {gente} quedaron FUERA del archivo"
            la_lista = "con sus horas regulares, de overtime y dobles"
        else:
            cuanto = (f"{gente} {'tiene' if personas == 1 else 'tienen'} tips o "
                      f"break premium FUERA del archivo")
            la_lista = "con lo que se le debe a cada quien"
        # El grupo de retenidos ya va contado en `pendientes`.
        otras = pendientes - 1
        demas = ("" if otras <= 0 else
                 " Ademas revisa otra cosa antes de subir." if otras == 1 else
                 f" Ademas revisa otras {otras} cosas antes de subir.")
        listo = "El archivo esta listo" if uno else "Los archivos estan listos"
        a_quien = ("a esa persona hay que pagarle" if personas == 1
                   else "a esas personas hay que pagarles")
        # "Lo demas si va" solo se puede decir cuando es cierto.
        lo_demas = (
            f" Ademas hay {horas_excluidas:,.2f} h de registros marcados EXCLUIR "
            f"que no van en {'el archivo' if uno else 'los archivos'} ni en esa "
            f"lista." if horas_excluidas > 0.005 else
            f" Las demas horas que se leyeron de Toast si van en "
            f"{'el archivo' if uno else 'los archivos'}.")
        return "warning", (
            f"### ⚠️ {cuanto}\n"
            f"Periodo {periodo_txt}. {listo}, pero {a_quien} a mano: revisa la "
            f"lista que esta justo abajo de {las_descargas}, "
            f"{la_lista}.{lo_demas}{demas}{pie}")
    if pendientes:
        return "warning", (
            f"### ⚠️ {listos} — revisa {cuantos(pendientes, 'cosa', 'cosas')} "
            f"antes de subir\n"
            f"Periodo {periodo_txt}. {cuadran}. Lo que hay que "
            f"mirar esta justo abajo de {las_descargas}.{pie}")
    return "success", (
        f"### ✅ {listos} para subir a Gusto\n"
        f"Periodo {periodo_txt}. {cuadran} y no hay nada "
        f"pendiente.{pie}")


def huecos_del_cierre(resultado: dict) -> tuple:
    """(horas, tips, prima) que entraron y no salieron a ningun lado.

    En un solo lugar para que la pantalla principal y el boton de los tests
    decidan igual si una corrida esta detenida.
    """
    horas = (resultado.get("hours_reported", 0.0) - resultado.get("hours_placed", 0.0)
             - resultado.get("hours_held", 0.0))
    # Tips: al CSV, retenidos, en cuentas que no son personas, o a mano.
    tips = (resultado.get("tips_reported", 0.0) - resultado.get("tips_placed", 0.0)
            - sum((resultado.get("tips_held") or {}).values())
            - sum((resultado.get("tips_no_persona") or {}).values())
            - resultado.get("tips_a_mano", 0.0))
    prima = (resultado.get("premium_reported", 0.0)
             - resultado.get("premium_placed", 0.0)
             - resultado.get("premium_held", 0.0))
    return horas, tips, prima


def cierre_cuadra(resultado: dict) -> bool:
    """Si los tres cierres (horas, tips y prima) quedan dentro de tolerancia.

    Los MISMOS umbrales que el exportador, para que la pantalla no diga que
    cuadra cuando el exportador cree que no.
    """
    horas, tips, prima = huecos_del_cierre(resultado)
    return (abs(horas) <= gusto_export.TOLERANCIA_HORAS
            and abs(tips) <= gusto_export.TOLERANCIA_TIPS
            and abs(prima) <= gusto_export.TOLERANCIA_HORAS)


def corrida_detenida(resultado: dict) -> bool:
    """Si la pantalla dice "No subas estos archivos" de ese resultado.

    El unico candado: un descuadre que la herramienta NO pudo atribuir.
    """
    return bool(resultado.get("problems")) or not cierre_cuadra(resultado) or bool(resultado.get("v7_export_blockers"))


# Avisos informativos que no se pueden quedar en el desplegable cerrado del
# final. No cambian el archivo, pero quien corre la nomina tiene que verlos
# antes de subirlo: un registro marcado EXCLUIR que trabajo (si es una persona,
# esas horas se le deben) y una explicacion que no se pudo armar (su seccion
# no sale, y eso no significa que no haya nada que explicar).
TIPOS_A_LA_VISTA = ("excluido_con_horas", "explicacion_incompleta")

# Avisos que abren expandido el grupo donde caen: piden una decision que mueve
# horas de columna, y cerrados se podian pasar por alto.
TIPOS_QUE_ABREN_SU_GRUPO = ("septimo_dia_por_checada",)


# Lo que se dice arriba de la lista de quien trae las horas en otra columna
# que en Toast. Quien corre la nomina compara columna por columna contra Toast,
# y sin esto lo lee como "horas mal calculadas".
TEXTO_DEL_REPARTO = (
    "El **total de horas de cada persona es el mismo que en Toast**. Lo que "
    "cambia es **en que columna caen**, casi siempre por dos reglas de "
    "California que Toast no aplica: el **septimo dia seguido** de trabajo en "
    "la semana (sabado a viernes) se paga completo con prima, las primeras 8 "
    "horas como overtime y el resto a doble; y lo que pasa de **12 horas en un "
    "dia** se paga a doble. Toast deja esas horas como regulares o como "
    "overtime. Abajo dice, persona por persona, cuantas horas cambiaron de "
    "columna y por que. **No iguales estas horas a las de Toast a mano en "
    "Gusto**: el archivo esta bien asi. Si el renglon de alguien dice que "
    "depende de una checada, eso se decide en \"Antes de subir\" y, si fue un "
    "error, se corrige en Toast.")

# Cuando la diferencia de alguien no la explica ninguna regla. No deberia
# pasar; si pasa, no puede quedar como un renglon mas de la tabla.
TEXTO_DEL_REPARTO_SIN_EXPLICAR = (
    "Reparto distinto al de Toast: {quienes} horas en otra columna que en Toast "
    "**sin que lo explique ninguna regla**. En la seccion de abajo su renglon "
    "dice SIN EXPLICAR. Revisalo contra Toast antes de subir y avisa a quien "
    "administra la herramienta.")

TEXTO_DEL_REPARTO_A_MANO = (
    "Estas personas **no van en el archivo**: se pagan a mano. Su reparto de la "
    "lista de pago a mano tampoco es el de Toast, por las mismas dos reglas:")

COLUMNAS_DEL_REPARTO = ["Persona", "Empresa", "Toast regular", "Toast overtime",
                        "{} regular", "{} overtime", "{} doble", "Por que"]


def marco_reparto(entradas: list, donde: str = "Archivo") -> pd.DataFrame:
    """Quien trae las horas en otra columna que en Toast, tal como se pinta.

    Las columnas "Archivo" son lo que suman sus renglones del CSV, que es lo
    que se ve en Gusto. Para quien se paga a mano se llaman "A mano" y traen
    el reparto de su lista. Es una funcion aparte para poder probarla sin
    correr la app.
    """
    columnas = [c.format(donde) for c in COLUMNAS_DEL_REPARTO]

    def fila(e):
        nuestro = e.get("archivo") or e["herramienta"]
        valores = (e["nombre"], NOMBRE_EMPRESA.get(e["empresa"], e["sucursal"]),
                   f"{e['toast']['regular']:,.2f}", f"{e['toast']['overtime']:,.2f}",
                   f"{nuestro['regular']:,.2f}", f"{nuestro['overtime']:,.2f}",
                   f"{nuestro['doble']:,.2f}", e["por_que"])
        return dict(zip(columnas, valores))

    return pd.DataFrame([fila(e) for e in entradas], columns=columnas)


COLUMNAS_DE_TOCADOS = ["Persona", "Sucursal", "Dia del turno", "Horas",
                       "Que paso", "Cuando"]


def marco_tocados(tocados: list) -> pd.DataFrame:
    """Los turnos creados o editados en Toast despues de cerrado el periodo."""
    return pd.DataFrame([{
        "Persona": t["nombre"],
        "Sucursal": t["sucursal"],
        "Dia del turno": gusto_export.dia_en_palabras(t["dia"]),
        "Horas": f"{t['horas']:,.2f}",
        "Que paso": ("Se creo despues del cierre" if t["que"] == "creado"
                     else "Se edito despues del cierre"),
        "Cuando": gusto_export.hora_en_palabras(t["tocado_en"]),
    } for t in tocados], columns=COLUMNAS_DE_TOCADOS)


def periodo_abierto(fin) -> bool:
    """Si el periodo que termina en `fin` todavia no cierra.

    Con el dia de negocio de California, no con la fecha del servidor: en la
    nube el reloj va en UTC y daba por cerrado el periodo desde el viernes a
    las 4 de la tarde, con gente todavia trabajando.
    """
    return fin >= toast_payroll.dia_de_negocio()


def texto_del_periodo_en_curso() -> str:
    """Cuando cierra el periodo que esta corriendo, para no buscarlo antes."""
    inicio, fin, _ = toast_payroll.pay_period_containing(toast_payroll.dia_de_negocio())
    cierre = toast_payroll.cierre_del_periodo(fin)
    return (f"El periodo en curso, del {gusto_export.dia_en_palabras(inicio)} al "
            f"{gusto_export.dia_en_palabras(fin)}, cierra el "
            f"{gusto_export.hora_en_palabras(cierre)}, hora de California. A "
            f"partir de esa hora aparece en esta lista.")


def letrero_de_tests(resumen, codigo_de_salida: int,
                     detenida: bool = False) -> dict:
    """Que decir despues de correr los tests, en palabras.

    `resumen` es lo que deja test_payroll.py al terminar (o None si no llego a
    dejarlo). Devuelve {"nivel", "titulo", "puntos", "nota"}; el nivel es
    "error", "warning" o "success". `detenida` dice si la corrida que esta en
    pantalla tiene el letrero rojo de "No subas": las pruebas revisan las horas
    y la forma del archivo, no los tips, asi que pueden pasar todas con la
    corrida detenida, y un "Todo bien" en verde junto a ese letrero eran dos
    veredictos opuestos en la misma pantalla.

    Antes el letrero era "Hay tests FALLANDO: no corras la nomina" y debajo la
    salida cruda, con la traza. Quien corre la nomina leyo ahi "horas sin
    explicar" y entendio que las horas se estaban calculando mal, cuando la
    diferencia era la gente que se paga a mano. Ahora arriba va que prueba
    fallo y que hacer, y lo tecnico queda aparte, cerrado.
    """
    if not isinstance(resumen, dict):
        return {"nivel": "error",
                "titulo": "No se pudieron correr las pruebas",
                "puntos": ["La revision no termino, asi que no se sabe si todo "
                           "esta bien. No corras la nomina todavia: abre el "
                           "detalle tecnico de abajo y mandalo a quien "
                           "administra la herramienta."],
                "nota": ""}

    fallas = resumen.get("fallas") or []
    saltadas = resumen.get("saltadas") or []

    def motivos(pruebas):
        return list(dict.fromkeys(
            (s.get("motivo") or "").strip() for s in pruebas if s.get("motivo")))

    sin_revisar = [s for s in saltadas if s.get("verifica_archivos")]
    ajenas = [s for s in saltadas if not s.get("verifica_archivos")]
    # Las pruebas de desarrollo se saltan siempre donde no estan los reportes
    # de referencia. Se dice, con su motivo, pero no como alarma.
    nota = (f"{len(ajenas)} prueba(s) de desarrollo no se corrieron "
            f"({'; '.join(motivos(ajenas))}). No tienen que ver con los archivos "
            f"que generaste." if ajenas else "")

    if fallas and all(f.get("tipo") == "sin_conexion" for f in fallas):
        # Toast no respondio: no se sabe nada malo de la nomina, solo falta
        # revisarla. Cada mensaje ya dice que hacer.
        return {"nivel": "warning",
                "titulo": "No se pudo hablar con Toast, asi que los archivos "
                          "todavia no se revisaron",
                "puntos": motivos([{"motivo": f.get("mensaje")} for f in fallas]),
                "nota": nota}

    if fallas or codigo_de_salida != 0:
        puntos = [f"**{f.get('titulo') or f.get('prueba') or 'Una prueba'}:** "
                  f"{f.get('mensaje') or 'fallo sin dar mas detalle.'}"
                  for f in fallas]
        if not puntos:
            puntos = ["Las pruebas terminaron con error pero no dijeron cual."]
        puntos.append(
            "**Que hacer:** no subas los archivos. Si arriba dice que Toast "
            "cambio, vuelve a generar y corre los tests otra vez. Si dice otra "
            "cosa, o vuelve a salir, abre el detalle tecnico de abajo y mandalo "
            "a quien administra la herramienta.")
        cuantas = ("1 prueba fallo" if len(fallas) == 1
                   else f"{len(fallas)} pruebas fallaron" if fallas
                   else "Las pruebas no terminaron bien")
        return {"nivel": "error",
                "titulo": f"{cuantas}: no subas los archivos todavia",
                "puntos": puntos, "nota": nota}

    if sin_revisar:
        # Cada motivo ya dice que hacer; lo escribe la prueba que se salto.
        return {"nivel": "warning",
                "titulo": "Las reglas de calculo pasaron, pero los archivos "
                          "todavia no se revisaron",
                "puntos": [m[0].upper() + m[1:] for m in motivos(sin_revisar)],
                "nota": nota}

    if detenida:
        return {"nivel": "warning",
                "titulo": f"Pasaron las {resumen.get('pasaron', 0)} pruebas, pero "
                          f"la corrida de la pantalla esta detenida",
                "puntos": ["La pantalla principal dice **No subas** y eso sigue "
                           "en pie: que las pruebas pasen no lo cambia. Corrige "
                           "lo que dice ese letrero rojo y vuelve a generar.",
                           *(resumen.get("notas") or [])],
                "nota": nota}

    return {"nivel": "success",
            "titulo": f"Todo bien: pasaron las {resumen.get('pasaron', 0)} "
                      f"pruebas",
            "puntos": list(resumen.get("notas") or []), "nota": nota}


def aplicar_configuracion_subida(ruta: str, contenido: bytes) -> bool:
    """Guarda un archivo de configuracion subido; True solo si cambio algo.

    La casilla conserva el archivo en cada recarga de la pantalla. Antes se
    volvia a escribir y a pedir otra recarga cada vez, sin fin: la pantalla se
    quedaba dando vueltas hasta que alguien quitaba el archivo de la casilla,
    y ese es justo el paso al que se manda a quien necesita una plantilla mas
    nueva. Comparar contra lo que ya esta guardado corta el ciclo: el mismo
    archivo otra vez no es un cambio.
    """
    try:
        with open(ruta, "rb") as actual:
            if actual.read() == contenido:
                return False
    except FileNotFoundError:
        pass
    with open(ruta, "wb") as archivo:
        archivo.write(contenido)
    return True


def huella_de_entradas(inicio, fin, subidos: dict) -> tuple:
    """Lo que determina un resultado: el periodo y QUE archivos se subieron."""
    archivos = tuple(sorted(
        (empresa, getattr(a, "name", ""), hashlib.sha256(a.getvalue()).hexdigest())
        for empresa, a in (subidos or {}).items()))
    return (inicio, fin, archivos)


def motivo_para_volver_a_generar(resultado: dict, huella_guardada, huella_actual,
                                 version_actual: str) -> str:
    """Por que un resultado guardado en la sesion ya no se muestra; vacio si si.

    La huella cubre el periodo y los reportes; la version, el codigo. La sesion
    sobrevive a una actualizacion de la app, y sin la version un resultado de
    antes se seguia mostrando, con sus descargas, debajo de las reglas nuevas.
    """
    if resultado.get("version") != version_actual:
        return ("La herramienta se actualizo desde que generaste estos archivos, "
                "asi que se armaron con las reglas de antes. Dale **Generar** "
                "otra vez.")
    if huella_guardada != huella_actual:
        return ("Cambiaste el periodo o los reportes desde la ultima vez. "
                "Dale **Generar** otra vez para ver los archivos que corresponden.")
    return ""


def money(value: float) -> str:
    return f"${value:,.2f}"


@st.cache_resource(show_spinner=False)
def get_client() -> ToastClient:
    return ToastClient.from_env()


@st.cache_data(ttl=600, show_spinner=False)
def get_locations(config_dir: str = "") -> list:
    return resolve_locations(get_client())


def periodos_recientes(cuantos: int = 8) -> list:
    """Los ultimos periodos cerrados, mas reciente primero."""
    inicio, fin, cheque = previous_closed_pay_period()
    salida = []
    for _ in range(cuantos):
        salida.append((inicio, fin, cheque))
        inicio -= timedelta(days=14)
        fin -= timedelta(days=14)
        cheque -= timedelta(days=14)
    return salida


@st.cache_data(ttl=600, show_spinner=False)
def plantillas_por_sucursal(config_dir: str = "") -> dict:
    """{sucursal: nombres de su gente}, para reconocer de quien es cada reporte."""
    cliente = get_client()
    plantillas = {}
    for location in get_locations(config_dir):
        if not location["configured"]:
            continue
        nombres = set()
        for empleado in cliente.get_employees(location["guid"]):
            for primero in {empleado.get("firstName") or "",
                            empleado.get("chosenName") or ""}:
                if primero.strip():
                    nombres.add(gusto_export.tokens_de_nombre(
                        f"{primero} {empleado.get('lastName', '')}"))
        plantillas[location["short"]] = nombres
    return plantillas


def fechas_del_nombre(nombre: str) -> tuple | None:
    """Saca el rango del nombre del archivo que exporta Toast.

    EmployeeTipTotals-2026_09_05-2026_09_18.csv -> (2026-09-05, 2026-09-18)
    """
    encontrados = re.findall(r"(\d{4})[_-](\d{2})[_-](\d{2})", nombre or "")
    if len(encontrados) < 2:
        return None
    try:
        return (date(*map(int, encontrados[0])), date(*map(int, encontrados[1])))
    except ValueError:
        return None


# ───────────────────────────── barra lateral ─────────────────────────────

startup_status = st.empty()
with st.sidebar:
    st.header("Configuración")
    st.caption("TEF · Herramientas de administración")
    gusto_streamlit.calendar_panel()

    tiene_credenciales = bool(os.environ.get("TOAST_CLIENT_ID")
                              and os.environ.get("TOAST_CLIENT_SECRET"))
    if not tiene_credenciales:
        try:
            os.environ.setdefault("TOAST_CLIENT_ID", st.secrets["TOAST_CLIENT_ID"])
            os.environ.setdefault("TOAST_CLIENT_SECRET", st.secrets["TOAST_CLIENT_SECRET"])
            tiene_credenciales = True
        except Exception:
            pass

    if tiene_credenciales:
        st.success("Credenciales de Toast cargadas")
    else:
        startup_status.error("Faltan credenciales de Toast. Abre Configuración para revisar la conexión.")
        st.error("Faltan credenciales de Toast")
        st.caption("Ponlas en `.streamlit/secrets.toml` como TOAST_CLIENT_ID y "
                   "TOAST_CLIENT_SECRET. Ver `secrets.toml.example`.")
        st.stop()

    # Configuracion: los mapeos y los templates vienen en el repo, asi que la app
    # no pide nada. El uploader existe solo para reemplazarlos sin tener que
    # commitear, por ejemplo cuando entra alguien nuevo y hay que actualizar el
    # mapeo a mitad de una quincena.
    propios = st.session_state.get("dir_config")
    toast_payroll.set_session_data_dir(propios)

    faltan_config = [n for n in ARCHIVOS_CONFIG
                     if not os.path.exists(toast_payroll.data_path(n))]

    st.divider()
    if faltan_config:
        st.error(f"Falta la configuracion: {', '.join(faltan_config)}")
        st.caption("Deberia venir en el repo. Subila aca para esta sesion.")
    else:
        st.caption("Configuracion cargada del repo.")

    with st.expander("Cambiar la configuracion de esta sesion", expanded=bool(faltan_config)):
        st.caption("Solo si hace falta un mapeo mas nuevo que el del repo. Lo que "
                   "subas vale para esta sesion; para que quede, hay que "
                   "commitearlo.")
        if not propios:
            propios = tempfile.mkdtemp(prefix="payroll_cfg_")
            for nombre in ARCHIVOS_CONFIG:
                origen = toast_payroll.data_path(nombre)
                if os.path.exists(origen):
                    shutil.copy(origen, os.path.join(propios, nombre))
            st.session_state["dir_config"] = propios
            toast_payroll.set_session_data_dir(propios)

        for nombre, etiqueta in ARCHIVOS_CONFIG.items():
            subido = st.file_uploader(etiqueta, type=["csv"], key=f"cfg_{nombre}")
            ruta = os.path.join(propios, nombre)
            if subido is not None and aplicar_configuracion_subida(ruta, subido.getvalue()):
                # Un mapeo o una plantilla nuevos: lo que la app guardo leyendo
                # los anteriores ya no sirve, y lo generado con ellos tampoco.
                # Dejarlo en pantalla seria ofrecer para bajar un archivo armado
                # con la configuracion que se acaba de reemplazar.
                get_locations.clear()
                plantillas_por_sucursal.clear()
                for llave in ("resultado", "huella", "dir_csv", "periodo_csv"):
                    st.session_state.pop(llave, None)
                st.rerun()
            if os.path.exists(ruta):
                st.caption(f"✅ {nombre}")

    if faltan_config:
        startup_status.error("Faltan archivos de configuración. Abre el menú lateral para revisarlos.")
        st.stop()
    st.divider()

    try:
        locations = get_locations(propios or "")
        for location in locations:
            marca = "✅" if location["configured"] else "⚠️"
            st.write(f"{marca} {location['short']}")
            if not location["configured"]:
                st.caption("sin empresa de Gusto mapeada")
            elif not os.path.exists(location["template"]):
                st.caption(f"falta {location['template']}")
    except Exception as error:
        startup_status.error("No se pudo conectar con Toast. Abre Configuración para revisar la conexión.")
        st.error("No se pudo hablar con Toast")
        st.caption("Revisa la conexión de Toast en configuración.")
        st.caption("Las credenciales van en Settings > Secrets de Streamlit, sin "
                   "comillas ni espacios. La app ya limpia esos dos casos; si "
                   "sigue fallando, compara las longitudes de arriba con las de "
                   "Toast Web.")
        st.stop()

    st.divider()
    st.caption("Antes de una nomina real conviene correr los tests.")
    if st.button("Correr los tests", width="stretch"):
        with st.spinner("Corriendo…"):
            entorno = dict(os.environ)
            if propios:
                entorno["PAYROLL_DATA_DIR"] = propios
            # Los tests del contrato del CSV leen PAYROLL_CSV_DIR. Si no se les
            # apunta a los CSV recien generados, se SALTAN, y unittest devuelve 0
            # cuando algo se salta: el boton decia "todos pasan" sin haber
            # verificado el archivo que se va a subir.
            # Solo los archivos que armo ESTA version: si la herramienta se
            # actualizo a media sesion, los de antes ya no se muestran ni se
            # bajan, asi que tampoco se dan por revisados.
            generados = st.session_state.get("dir_csv")
            guardado = st.session_state.get("resultado") or {}
            vigentes = guardado.get("version") == gusto_export.VERSION_DEL_RESULTADO
            if generados and vigentes:
                entorno["PAYROLL_CSV_DIR"] = generados
                # El periodo que se genero, que puede no ser el ultimo cerrado.
                entorno["PAYROLL_CSV_PERIODO"] = st.session_state.get("periodo_csv", "")
            # Los tests dejan aqui que paso, con el mensaje de cada falla. El
            # letrero sale de ahi y no de leer la salida cruda con trazas.
            ruta_resumen = os.path.join(tempfile.mkdtemp(prefix="payroll_tests_"),
                                        "resumen.json")
            entorno["PAYROLL_RESUMEN_TESTS"] = ruta_resumen
            entorno["PYTHONIOENCODING"] = "utf-8"
            proceso = subprocess.run([sys.executable, "test_payroll.py"],
                                     capture_output=True, text=True, env=entorno,
                                     encoding="utf-8", errors="replace")
        salida = (proceso.stderr or "") + (proceso.stdout or "")
        try:
            with open(ruta_resumen, encoding="utf-8") as lector:
                resumen = json.load(lector)
        except (OSError, ValueError):
            resumen = None
        shutil.rmtree(os.path.dirname(ruta_resumen), ignore_errors=True)

        letrero = letrero_de_tests(
            resumen, proceso.returncode,
            detenida=bool(generados and vigentes and corrida_detenida(guardado)))
        {"error": st.error, "warning": st.warning,
         "success": st.success}[letrero["nivel"]](letrero["titulo"])
        for punto in letrero["puntos"]:
            st.markdown(f"- {punto}")
        if letrero["nota"]:
            st.caption(letrero["nota"])
        # La salida cruda, con sus trazas, no se pone a la vista: asusta y no
        # dice que hacer. Queda aqui para quien tenga que reportar el problema.
        with st.expander("Detalle tecnico, para reportar un problema"):
            cola = salida.strip().splitlines()[-40:]
            st.code("\n".join(cola) or "(sin salida)")


# ───────────────────────────── paso 1: periodo ─────────────────────────────

st.title("Preparar nómina")
st.caption("Tacos El Franc · Plaza Bonita y Gaslamp")
locales = periodos_recientes()
oficiales = gusto_streamlit.official_options(lambda fin: not periodo_abierto(fin))
fuente_gusto = "Gusto (periodos cerrados comunes)"
fuente_local = "Calendario local (respaldo)"
fuente = fuente_gusto if oficiales else fuente_local
with st.sidebar:
    if oficiales or st.session_state.get("gusto_period_source") == fuente_gusto:
        fuente = st.radio("Fuente del calendario", [fuente_gusto, fuente_local], key="gusto_period_source")
    else:
        st.caption("Calendario local. Consulta Gusto para verificar las fechas oficiales.")
if fuente == fuente_gusto and not oficiales:
    st.warning("Calendario oficial vencido o no disponible. Consulta Gusto en Configuración o elige el respaldo local explícitamente.")
    st.stop()
opciones = oficiales if fuente == fuente_gusto else locales
period_col, action_col = st.columns([3, 1], vertical_alignment="bottom")
with period_col:
    inicio, fin, cheque = st.selectbox("Periodo de nómina", opciones,
                           format_func=lambda p: f"{fecha_corta(p[0])} al {fecha_corta(p[1], True)} · cheque {fecha_corta(p[2])}",
                           key="payroll_period_v3")
with action_col:
    analyze_slot = st.empty()
if periodo_abierto(fin):
    st.warning("El periodo aún no cierra. No se debe pagar una corrida provisional.")
st.caption("Calendario oficial Gusto" if fuente == fuente_gusto else "Calendario local · verifica fecha de pago en Gusto")
summary_slot = st.empty()
next_slot = st.empty()
review_tab, tips_tab, result_tab = st.tabs(["1  Revisar incidencias", "2  Cargar propinas", "3  Generar y exportar"])


# ───────────────────────────── paso 2: tips ─────────────────────────────

# Solo las locations con empresa de Gusto piden reporte de tips. Una sucursal
# que Toast reporta y Gusto no conoce no tiene company a la que atribuirlos, y
# contarla aqui dejaba el boton Generar deshabilitado PARA SIEMPRE: su company
# es "", nunca entra a `subidos`, asi que `faltantes` nunca se vaciaba. Ademas
# st.columns(2) con zip truncaba la lista, asi que con tres locations una real
# se quedaba sin casilla. Paso al aparecer Tacos El Franc - Fresno.
con_empresa = [l for l in locations if l["configured"]]

with review_tab:
    managed_mapping = gusto_mapping_ui.panel(get_client(), locations, (inicio, fin),
                                            summary_slot=summary_slot, analyze_slot=analyze_slot)
with st.sidebar:
    debug_slot = st.empty()

with tips_tab:
    st.markdown("### Reportes de propinas")
    st.caption(f"Sube los CSV EmployeeTipTotals de ambas sucursales · {inicio:%d/%m}–{fin:%d/%m}.")
    with st.expander("¿Dónde descargar los reportes?"):
        st.markdown("Toast → Reports → Labor → Tip management → By Day. Selecciona el mismo periodo y descarga un CSV por sucursal. La aplicación reconoce la sucursal por el contenido.")
    # UNA casilla para todos, y la sucursal se reconoce por el CONTENIDO.
    #
    # Antes habia una casilla por sucursal y habia que acertar cual archivo iba en
    # cual. Pero Toast baja el reporte con el MISMO nombre para las dos sucursales —
    # "EmployeeTipTotals-2026_10_03-2026_10_16.csv", y el navegador le agrega "(1)"
    # al segundo—, asi que no hay forma de saberlo por el nombre. En una corrida
    # real del 2026-10-03/16 se cruzaron. Cada reporte trae los nombres de la gente
    # de su sucursal, y eso si distingue: 100% de coincidencia con la propia contra
    # 9-31% con la otra.
    archivos = st.file_uploader("Reportes EmployeeTipTotals", type=["csv"],
                                accept_multiple_files=True, key="tips_reportes",
                                label_visibility="collapsed")

    compania_de = {l["short"]: l["company"] for l in con_empresa}
    subidos = {}
    # Archivos que se subieron pero no se pueden usar. Mientras haya uno, no se
    # genera: con un solo reporte ya se puede generar esa sucursal, y sin este
    # candado un archivo malo de la otra se quedaba fuera sin que nadie lo notara
    # —quien subio dos espera dos archivos de Gusto, no uno—.
    con_problema = []
    if archivos:
        plantillas = plantillas_por_sucursal(propios or "")
        for archivo in archivos:
            rango = fechas_del_nombre(archivo.name)
            if rango and rango != (inicio, fin):
                st.error(f"**{archivo.name}** es del {fecha_corta(rango[0])} al "
                         f"{fecha_corta(rango[1])}, no del periodo elegido. Bajalo de "
                         f"nuevo con el rango correcto.")
                con_problema.append(archivo.name)
                continue
            try:
                filas = gusto_export.load_tip_report(archivo)
            except Exception as error:
                st.error(f"**{archivo.name}** no parece un reporte EmployeeTipTotals de "
                         f"Toast: {error}")
                con_problema.append(archivo.name)
                continue
            finally:
                archivo.seek(0)        # se vuelve a leer al generar

            coincidencia = gusto_export.coincidencia_por_sucursal(filas, plantillas)
            sucursal = gusto_export.sucursal_mas_probable(coincidencia)
            if not sucursal or sucursal not in compania_de:
                # Sin un ganador claro no se adivina, pero tampoco se deja a la
                # persona atorada: se le pregunta. Si elige mal, el motor lo vuelve a
                # revisar y el cuadre lo detiene, asi que no pasa nada en silencio.
                # Con los datos reales no ocurre: 100% contra 9-31%.
                st.warning(f"**{archivo.name}**: no pude reconocer solo de que sucursal "
                           f"es. Dime cual:")
                opciones = ["—"] + [NOMBRE_EMPRESA.get(compania_de[s], s) for s in compania_de]
                eleccion = st.selectbox("Sucursal de este archivo", opciones,
                                        key=f"suc_{archivo.name}_{archivo.size}",
                                        label_visibility="collapsed")
                if eleccion == "—":
                    con_problema.append(archivo.name)
                    continue
                sucursal = next(s for s in compania_de
                                if NOMBRE_EMPRESA.get(compania_de[s], s) == eleccion)

            compania = compania_de[sucursal]
            nombre = NOMBRE_EMPRESA.get(compania, sucursal)
            if compania in subidos:
                # No se elige uno: pueden ser dos descargas distintas del mismo
                # reporte y no hay forma de saber cual es la buena.
                st.error(f"Subiste **dos** reportes de **{nombre}** "
                         f"({subidos[compania].name} y {archivo.name}). Quita uno. Si "
                         f"uno de los dos era el de la otra sucursal, bajalo otra vez "
                         f"de Toast.")
                con_problema.append(archivo.name)
                continue
            subidos[compania] = archivo
            st.success(f"**{nombre}** ← {archivo.name}")
            if not rango:
                st.caption("No pude leer las fechas del nombre; confirma que sea el "
                           "del periodo correcto.")

    # Solo se generan las sucursales con su reporte. La que no lo tiene NO sale con
    # los tips en blanco: ese archivo se veria completo, y si alguien lo sube a
    # Gusto esa gente cobra la quincena sin sus tips. Queda pendiente y se dice.
    faltantes = [NOMBRE_EMPRESA.get(l["company"], l["short"]) for l in con_empresa
                 if l["company"] not in subidos]
    if con_problema:
        st.warning("Quita o corrige los archivos marcados en rojo para poder generar.")
    elif subidos and faltantes:
        van = [NOMBRE_EMPRESA.get(c, c) for c in sorted(subidos)]
        st.info(f"Se va a generar solo **{', '.join(van)}**. "
                f"**{', '.join(faltantes)}** queda pendiente: cuando tengas su "
                f"reporte, subelo aqui y vuelve a generar.")



    cols = st.columns(max(1, len(con_empresa)))
    for col, loc in zip(cols, con_empresa):
        company = loc['company']
        with col:
            gusto_dashboard.flag(st, NOMBRE_EMPRESA.get(company, loc['short']) + (' · Recibido' if company in subidos else ' · Falta reporte'), 'green' if company in subidos else 'amber')

# ───────────────────────────── paso 3: generar ─────────────────────────────

with result_tab:
    st.markdown("### Generar nómina")
    preflight_ready = not managed_mapping or gusto_mapping_ui.ready_for_period(locations, (inicio, fin), subidos)
    if not subidos:
        st.info("Carga los reportes en la pestaña 2 para continuar.")
    elif con_problema:
        st.warning("Corrige los reportes de propinas en la pestaña 2.")
    elif not preflight_ready:
        st.info("Analiza el periodo antes de generar.")
    else:
        st.caption(f"{len(subidos)} de {len(con_empresa)} sucursales con reporte válido. Generar prepara una vista previa; sólo podrás descargar si supera los controles finales.")
    if st.button("Generar", type="primary", disabled=not subidos or bool(con_problema) or not preflight_ready,
                 width="stretch"):
        try:
            st.session_state.setdefault("debug_errors_v5", {}).pop("generate", None)
            reportes = {company: gusto_export.load_tip_report(archivo)
                        for company, archivo in subidos.items()}
            snapshot = None
            if managed_mapping:
                with st.spinner("Validando mapeos persistentes y plantillas actuales…"):
                    snapshot = gusto_mapping_ui.snapshot(get_client(), locations)
            with st.spinner("Leyendo Toast y calculando…"):
                resultado = gusto_export.build(get_client(), inicio, fin, reportes,
                                               companias=set(subidos), mapping_snapshot=snapshot)
            if snapshot is not None:
                if gusto_mapping_ui.current_revisions(locations) != snapshot['revisions']:
                    raise RuntimeError("Los mapeos cambiaron mientras se calculaba: genera de nuevo")
                resultado['mapping_v4'] = {k:snapshot[k] for k in ('revisions','templates','issues','cross','identity')}
                resultado['mapping_v4']['period'] = (str(inicio),str(fin))
                # An exclusion with actual work must never look like a safe payroll.
                if resultado.get('excluidos_con_horas'):
                    resultado['problems'].append('V4: hay registros excluidos con horas trabajadas. Revisa y regenera.')
            # Los archivos de la corrida se escriben a un temporal para que los
            # tests de la barra lateral revisen de verdad lo que se genero. Los
            # escribe la MISMA funcion que usa la linea de comandos. Antes la
            # pantalla escribia solo los CSV, por su cuenta: faltaba la lista de
            # retenidos, la prueba que compara contra Toast contaba 0 h retenidas, y
            # con gente retenida el boton decia en rojo "horas sin explicar".
            destino = tempfile.mkdtemp(prefix="payroll_")
            escritos = gusto_export.escribir_corrida(resultado, inicio, fin, destino)
            st.session_state["dir_csv"] = destino
            st.session_state["periodo_csv"] = escritos["marca"]
            st.session_state["resultado"] = resultado
            st.session_state["debug_run_period_v5"] = (str(inicio),str(fin))
            st.session_state['mapping_work_index_v5'] = gusto_mapping_ui.work_index(resultado, (inicio, fin))
            st.session_state["huella"] = huella_de_entradas(inicio, fin, subidos)
            # La auditoría Gusto es auxiliar: un fallo no destruye una corrida CSV válida.
            if gusto_streamlit.configured():
                st.session_state.setdefault("debug_errors_v5", {}).pop("run_audit",None)
                with st.spinner("Comparando tarifas y catálogo con Gusto…"):
                    try:
                        resultado["gusto_run_audit"] = gusto_streamlit.compare_run(resultado, locations)
                    except Exception as e:
                        gusto_mapping_ui.record_error("run_audit", e)
                        resultado["gusto_run_audit"] = {}
            resultado["v7_export_blockers"] = gusto_audit_v7.final_blockers(resultado, managed_mapping)
        except Exception as error:
            gusto_mapping_ui.record_error("generate", error)
            st.session_state.pop("resultado", None)
            # Los RuntimeError de la herramienta ya dicen que paso y que hacer; de
            # cualquier otro error el texto no le sirve a quien corre la nomina.
            que_paso = (f": {str(error).rstrip('.')}." if isinstance(error, RuntimeError)
                        else ".")
            st.error(f"No se pudieron generar los archivos{que_paso} Intentalo otra "
                     f"vez; si vuelve a pasar, abre el detalle tecnico en Configuracion y "
                     f"mandalo a quien administra la herramienta.")

            with st.sidebar:
                with st.expander("Detalle tecnico, para reportar un problema"):
                    st.code("".join(traceback.format_exception(error)), language="text")

    # El resultado se muestra solo si corresponde a lo que hay en pantalla AHORA.
    # Antes bastaba con que coincidiera el periodo: si se cambiaba un reporte de
    # tips y no se volvia a generar, la pantalla seguia mostrando el cuadre y los
    # archivos de la corrida vieja, y se podia bajar un CSV que no correspondia.
    resultado = st.session_state.get("resultado")
    motivo = (motivo_para_volver_a_generar(
                  resultado, st.session_state.get("huella"),
                  huella_de_entradas(inicio, fin, subidos),
                  gusto_export.VERSION_DEL_RESULTADO)
              if resultado else "")
    if resultado and not motivo:
        if bool(resultado.get('mapping_v4')) != managed_mapping:
            motivo = 'Cambiaste la fuente de mapeos. Genera de nuevo.'
        elif managed_mapping:
            try:
                if (gusto_streamlit.connection_identity() != resultado['mapping_v4'].get('identity')
                        or gusto_mapping_ui.current_revisions(locations) != resultado['mapping_v4']['revisions']):
                    motivo = 'Cambió una revisión persistente. Genera de nuevo.'
            except Exception:
                motivo = 'No se pudo verificar la revisión de Neon. No descargues una corrida anterior.'
    if resultado and con_problema:
        motivo = "Corrige los reportes de propinas y vuelve a generar. La corrida anterior no se puede descargar."
    vigente = not motivo
    if resultado and motivo:
        st.info(motivo)
    if resultado and vigente:
        resultado["v7_export_blockers"] = gusto_audit_v7.final_blockers(resultado, managed_mapping)

        # ════════════════════════════════════════════════════════════════════
        # El orden de esta seccion es el orden en que la persona necesita las
        # cosas. Antes la descarga estaba en el paso 6 de 7 y el veredicto hasta el
        # final, debajo de una tabla de cuadre, siete avisos en prosa, la lista de
        # retenidos, catorce avisos informativos y la salida tecnica. Lo que casi
        # siempre se necesita —"¿esta bien? dame los archivos"— quedaba enterrado.
        #
        #   1. veredicto     ¿se puede subir?
        #   2. descargas     los dos archivos, ahi mismo
        #   3. antes de subir  solo lo que pide una decision, agrupado
        #   4. resumen       una tabla, las dos empresas lado a lado
        #   5. detalle       todo lo demas, cerrado
        # ════════════════════════════════════════════════════════════════════

        filas_por_empresa = {c: f for c, f in sorted(resultado["by_company"].items()) if f}

        # ── el cuadre decide si se puede subir ──
        tips_rep = resultado.get("tips_reported", 0.0)
        tips_csv = resultado.get("tips_placed", 0.0)
        tips_ret = sum(resultado.get("tips_held", {}).values())
        # Tercer bucket: tips que el pool dejo en cuentas que no son personas. Si no
        # se resta, la pantalla reporta un hueco que no existe y asusta de gratis.
        tips_sin_dueno = sum(resultado.get("tips_no_persona", {}).values())
        # Cuarto: los tips y la gratuity de las empresas donde se capturan a mano
        # (TIPS_A_MANO). No van al archivo, pero tampoco faltan.
        tips_a_mano = resultado.get("tips_a_mano", 0.0)
        a_mano = resultado.get("tips_a_mano_por_renglon") or []
        horas_ent = resultado.get("hours_reported", 0.0)
        horas_csv = resultado.get("hours_placed", 0.0)
        horas_ret = resultado.get("hours_held", 0.0)
        # La prima tiene su propio cierre: no es parte de las horas trabajadas, y
        # sin cierre una prima perdida no la detenia nada.
        prima_ent = resultado.get("premium_reported", 0.0)
        prima_csv = resultado.get("premium_placed", 0.0)
        prima_ret = resultado.get("premium_held", 0.0)
        # Los huecos de la tabla de abajo son los mismos con los que se decide.
        hueco_horas, hueco_tips, hueco_prima = huecos_del_cierre(resultado)
        # Lo decide la misma funcion que usa el boton de los tests, para que ese
        # boton no diga "Todo bien" de una corrida que aqui esta detenida.
        cuadra = cierre_cuadra(resultado)
        bloqueado = corrida_detenida(resultado)

        # Lo que pide una decision, agrupado por tipo. Sale de los avisos
        # estructurados, no de leer frases.
        accion = [a for a in (resultado.get("avisos") or []) if a["nivel"] == "accion"]
        # El de los turnos tocados despues del cierre se dice arriba, junto al
        # veredicto, y no se repite en la lista de informativos.
        aviso_de_tocados = next(
            (a for a in (resultado.get("avisos") or [])
             if a["tipo"] == "turnos_tocados_despues_del_cierre"), None)
        # Los informativos que hay que ver antes de subir salen en "Antes de
        # subir", a la vista. Con la corrida detenida esa seccion no se pinta, asi
        # que entonces se quedan con los demas.
        a_la_vista = ([] if bloqueado else
                      [a for a in (resultado.get("avisos") or [])
                       if a["tipo"] in TIPOS_A_LA_VISTA])
        informativos = [a for a in (resultado.get("avisos") or [])
                        if a["nivel"] == "informativo" and a is not aviso_de_tocados
                        and not any(a is visto for visto in a_la_vista)]
        # Quien trae las horas en otra columna que en Toast, y de ellos, a quien
        # no se le pudo explicar la diferencia: eso tambien se revisa antes de subir.
        distintos = resultado.get("reparto_distinto") or []
        sin_explicar = [e for e in distintos if not e.get("explicado", True)]

        # El dinero en renglones de puesto NO primario: todavia no esta comprobado
        # que Gusto lo acepte ahi, asi que es algo a revisar antes de subir. Es la
        # misma funcion que usa el diagnostico, para que no vuelvan a contar distinto.
        secundarios = [
            (NOMBRE_EMPRESA.get(c, c), f) for c, filas in filas_por_empresa.items()
            for f in gusto_export.dinero_en_puestos_no_primarios(filas)
        ]
        total_secundarios = sum(gusto_export.dinero_del_renglon(f) for _, f in secundarios)

        # Quien no entra al CSV. Se arma aqui, y no dentro del grupo "alta_en_gusto",
        # porque tambien queda retenido quien SI tiene alta pero cuyas horas no tienen
        # renglon (aviso del grupo "jobs"). Los avisos remiten a "la lista de
        # retenidos", y antes esa lista solo salia si ademas habia alguien sin alta:
        # con una sola persona retenida por su job, su prima no salia junto a su
        # nombre en ningun lado. Solo PERSONAS: las cuentas de pedidos en linea no
        # son gente y ya salen en "Tips que no llegan a nadie".
        no_personas = set(resultado.get("tips_no_persona") or {})
        retenidos = [h for h in (resultado.get("held_back") or [])
                     if (h["horas"] > 0.005 or h["tips"] > 0.005
                         or h.get("prima", 0) > 0.005)
                     and h["nombre"].strip() not in no_personas]
        grupos_pendientes = {a["grupo"] for a in accion} | ({"alta_en_gusto"} if retenidos else set())
        pendientes = (len(grupos_pendientes) + (1 if secundarios else 0)
                      + len({a["tipo"] for a in a_la_vista})
                      + (1 if sin_explicar else 0))

        st.divider()

        # ── 1. veredicto ──
        periodo_txt = f"{fecha_corta(inicio)} – {fecha_corta(fin, True)}"
        leido_en = resultado.get(gusto_export.CLAVE_HORA_DE_LECTURA)
        nivel, texto = texto_del_veredicto(
            periodo_txt, bloqueado, cuadra, pendientes, retenidos,
            lectura=texto_de_lectura(leido_en, len(filas_por_empresa)),
            archivos=len(filas_por_empresa),
            horas_excluidas=resultado.get("hours_excluded", 0.0))
        {"error": st.error, "warning": st.warning, "success": st.success}[nivel](texto)
        if bloqueado:
            for problema in resultado["problems"]:
                st.markdown(f"- {problema}")
        # Si alguien toco turnos del periodo despues del cierre, un archivo bajado
        # antes ya no coincide con Toast: se dice aqui, junto a la hora de lectura.
        if aviso_de_tocados:
            st.info(aviso_de_tocados["texto"])

        # Una corrida de una sola sucursal no es la nomina completa, y el veredicto
        # de arriba no lo dice. Sin esto, "Listos" se lee como "ya acabe".
        sin_procesar = [NOMBRE_EMPRESA.get(c, c)
                        for c in resultado.get("companias_sin_procesar") or []]
        if sin_procesar:
            hechas = [NOMBRE_EMPRESA.get(c, c) for c in filas_por_empresa]
            st.info(f"Esta corrida es solo de **{', '.join(hechas) or '—'}**. "
                    f"**{', '.join(sin_procesar)}** no se genero porque no se subio su "
                    f"reporte de tips.")

        # Verificación auxiliar, antes de descargar. El CSV sigue siendo respaldo;
        # una discrepancia Gusto no cambia el resultado matemático del motor.
        if resultado.get('mapping_v4'):
            info = resultado['mapping_v4']
            st.caption('Mapeos persistentes · revisiones: '+', '.join(f'{NOMBRE_EMPRESA.get(c,c)}: {r}' for c,r in info['revisions'].items()))
            if info['issues']:
                st.warning('Catálogo Gusto incompleto: estos registros no se incorporaron a la plantilla activa. Verifica bajas y horas retenidas.')
                with st.expander('Ver registros incompletos en Gusto'):
                    st.dataframe(info['issues'], hide_index=True)
            if info['cross']:
                st.warning('Posibles identidades en ambas LLCs; verifica el criterio de joint employers y las confirmaciones del mapa base antes de pagar. No se fusionaron automáticamente.')
                with st.expander('Ver posibles identidades entre LLCs'):
                    st.dataframe([{'Posible vínculo': ' / '.join(x)} for x in info['cross']], hide_index=True)
        gusto_streamlit.run_audit_panel(resultado, locations)

        if resultado.get("v7_export_blockers"):
            st.error("Exportación definitiva bloqueada. Corrige las siguientes incidencias y vuelve a generar:")
            for reason in resultado["v7_export_blockers"]: st.write(reason)
        # ── 2. descargas ──
        if not bloqueado and filas_por_empresa:
            columnas = st.columns(len(filas_por_empresa))
            for columna, (company, filas) in zip(columnas, filas_por_empresa.items()):
                nombre = NOMBRE_EMPRESA.get(company, company)
                suma = lambda col, fs=filas: sum(float(f[col] or 0) for f in fs)
                personas = len({f["gusto_employee_id"] for f in filas
                                if any((f[c] or "") for c in COLUMNAS_CON_DATO)})
                horas = (suma("regular_hours") + suma("overtime_hours")
                         + suma("double_overtime_hours"))
                tips = suma("paycheck_tips") + suma("cash_tips")
                cargos = suma("custom_earning_distributed_service_charges")
                prima = suma("missed_break_hours")
                # "$0.00 en tips" se leeria como que nadie tuvo tips.
                de_tips = ("tips y gratuity a mano" if company in gusto_export.TIPS_A_MANO
                           else f"{money(tips)} en tips")
                resumen = f"{personas} personas · {horas:,.2f} h · {de_tips}"
                if cargos > 0.005:
                    resumen += f" · {money(cargos)} en service charges"
                if prima > 0.005:
                    resumen += f" · {prima:,.2f} h de break premium"

                # El texto del archivo sale de gusto_export, igual que el archivo
                # que revisan los tests: lo que se baja es letra por letra lo que
                # se reviso. El nombre con el que se baja lleva ademas cuando se
                # leyo Toast, para distinguir dos descargas del mismo periodo.
                with columna:
                    st.download_button(
                        f"⬇  {nombre}", data=gusto_export.csv_de_gusto(filas),
                        file_name=gusto_export.nombre_de_descarga(
                            company, gusto_export.marca_del_periodo(inicio, fin),
                            leido_en),
                        mime="text/csv", type="primary", width="stretch")
                    st.caption(resumen)
            st.caption("Se suben en **Gusto → Pay → Run payroll → Import payroll "
                       "data**, un archivo por empresa.")

        # ── 3. antes de subir ──
        if pendientes and (not bloqueado or resultado.get("v7_export_blockers")):
            st.markdown("#### Antes de subir")

            # Primero lo que no es de ningun grupo y no puede quedar plegado.
            for a in a_la_vista:
                st.warning(a["texto"])
            if sin_explicar:
                st.warning(TEXTO_DEL_REPARTO_SIN_EXPLICAR.format(quienes=(
                    "1 persona trae" if len(sin_explicar) == 1
                    else f"{len(sin_explicar)} personas traen")))

            por_grupo = {}
            for a in accion:
                por_grupo.setdefault(a["grupo"], []).append(a)

            for grupo in ORDEN_DE_GRUPOS:
                items = por_grupo.get(grupo)
                if not items and not (grupo == "alta_en_gusto" and retenidos):
                    continue
                icono = ICONO_GRUPO.get(grupo, "•")
                titulo = gusto_export.TITULOS_DE_GRUPO.get(grupo, grupo)

                if grupo == "alta_en_gusto":
                    # Abierto, no cerrado: es gente que no cobra si nadie lo ve.
                    with st.expander(f"{icono}  {titulo} — "
                                     f"{etiqueta_de_retenidos(retenidos)}",
                                     expanded=True):
                        st.caption(TEXTO_DE_RETENIDOS)
                        st.dataframe(marco_retenidos(retenidos), hide_index=True,
                                     width="stretch")
                    continue

                if grupo == "a_mano":
                    with st.expander(f"{icono}  {titulo} — {len(a_mano)} renglones · "
                                     f"{money(tips_a_mano)}"):
                        for a in items:
                            st.markdown(f"- {a['texto']}")
                        st.caption("Capturalos despues de importar el archivo. En el "
                                   "archivo esas columnas van vacias, asi que volver a "
                                   "importarlo no borra lo que captures. Los montos son "
                                   "los del reporte de tips, con el nombre y el puesto "
                                   "como estan en Gusto. La ultima columna es el total "
                                   "de cada renglon, su 'Tips and gratuity after "
                                   "pooling'.")
                        st.dataframe(marco_a_mano(a_mano).style.format(
                            "${:,.2f}", subset=_DINERO_A_MANO, na_rep=""),
                            hide_index=True, width="stretch")
                    continue

                with st.expander(f"{icono}  {titulo} — {len(items)}",
                                 expanded=any(a["tipo"] in TIPOS_QUE_ABREN_SU_GRUPO
                                              for a in items)):
                    for a in items:
                        st.markdown(f"- {a['texto']}")

            if secundarios:
                with st.expander(f"🧾  Dinero en un puesto que no es el principal — "
                                 f"{len(secundarios)} · {money(total_secundarios)}"):
                    st.caption("Todavia no esta comprobado que Gusto acepte tips ni "
                               "service charges en estos renglones. Al subir, revisa "
                               "en la pantalla de Gusto que cayeron donde dice aqui "
                               "ANTES de procesar.")
                    st.dataframe(pd.DataFrame([{
                        "Empresa": empresa,
                        "Persona": f"{f['last_name']}, {f['first_name']}",
                        "Puesto": f["title"],
                        "Tips cheque": f["paycheck_tips"] or "",
                        "Tips efectivo": f["cash_tips"] or "",
                        "Distributed service charges":
                            f["custom_earning_distributed_service_charges"] or "",
                    } for empresa, f in secundarios]), hide_index=True,
                        width="stretch")

        # ── 3b. reparto distinto al de Toast ──
        # Quien corre la nomina compara el archivo contra Toast columna por
        # columna. A unas pocas personas no les coincide, y no es un error: aqui
        # dice a quien, cuanto y por que, para no tener que adivinarlo.
        if distintos and not bloqueado:
            st.markdown("#### Reparto distinto al de Toast")
            st.markdown(("**1 persona** trae" if len(distintos) == 1
                         else f"**{len(distintos)} personas** traen")
                        + f" horas en otra columna que en Toast. {TEXTO_DEL_REPARTO}")
            en_el_archivo = [e for e in distintos if e["donde"] != "a_mano"]
            se_pagan_a_mano = [e for e in distintos if e["donde"] == "a_mano"]
            if en_el_archivo:
                st.dataframe(marco_reparto(en_el_archivo), hide_index=True,
                             width="stretch")
            if se_pagan_a_mano:
                st.caption(TEXTO_DEL_REPARTO_A_MANO)
                st.dataframe(marco_reparto(se_pagan_a_mano, "A mano"), hide_index=True,
                             width="stretch")
            # En la tabla el "por que" se corta a lo ancho de la celda. Aqui va
            # completo, en texto, que tambien sirve para copiarlo en un correo.
            with st.expander("La explicacion de cada persona, en texto",
                             expanded=True):
                for e in distintos:
                    nuestro = e.get("archivo") or e["herramienta"]
                    donde = ("en la lista de pago a mano" if e["donde"] == "a_mano"
                             else "en el archivo")
                    st.markdown(
                        f"- **{e['nombre']}** "
                        f"({NOMBRE_EMPRESA.get(e['empresa'], e['sucursal'])}): en Toast "
                        f"{e['toast']['regular']:,.2f} regulares y "
                        f"{e['toast']['overtime']:,.2f} de overtime; {donde} "
                        f"{nuestro['regular']:,.2f} regulares, "
                        f"{nuestro['overtime']:,.2f} de overtime y "
                        f"{nuestro['doble']:,.2f} dobles. {e['por_que']}")

        # ── 4. asi entra a Gusto ──
        # La vista previa es la seccion principal, no un detalle escondido: es lo
        # que la persona revisa antes de subir. Sale de los MISMOS renglones que se
        # escriben en el CSV, asi que lo que se ve es exactamente lo que entra.
        if filas_por_empresa:
            with st.expander("Vista previa de los CSV por sucursal"):
                st.caption("Un renglon por puesto, con las columnas del archivo que traen "
                           "datos. Las celdas vacias no tocan nada en Gusto: dejan el "
                           "valor que ya tenga.")
                st.caption(LEYENDA_DE_COLUMNAS)

                pestanas = st.tabs([NOMBRE_EMPRESA.get(c, c) for c in filas_por_empresa])
                for pestana, (company, filas) in zip(pestanas, filas_por_empresa.items()):
                    with pestana:
                        if company in gusto_export.TIPS_A_MANO:
                            st.caption("En esta empresa los tips y la gratuity no van en "
                                       "el archivo: Tips cheque, Tips efectivo y "
                                       "Distributed service charges salen vacios y se "
                                       "capturan a mano en Gusto. La lista esta en "
                                       "**Antes de subir**.")
                        con_dato = [f for f in filas
                                    if any((f[c] or "") for c in COLUMNAS_CON_DATO)]
                        vacios = len(filas) - len(con_dato)
                        puestos_efectivo = gusto_export.PUESTOS_CON_EFECTIVO.get(company, set())

                        if puestos_efectivo:
                            recibe = [f for f in con_dato
                                      if puesto_limpio(f).lower() in puestos_efectivo]
                            resto = [f for f in con_dato
                                     if puesto_limpio(f).lower() not in puestos_efectivo]

                            st.markdown(f"**💵 Reciben tips en efectivo** — "
                                        f"{', '.join(sorted(p.title() for p in puestos_efectivo))} "
                                        f"· {len(recibe)} renglones")
                            tabla_previa(recibe)

                            st.markdown(f"**Solo tips al cheque** — el resto de los puestos "
                                        f"· {len(resto)} renglones")
                            # La columna de efectivo se queda aunque normalmente venga
                            # vacia: quitarla haria INVISIBLE el efectivo que cayera en un
                            # puesto que no lo recibe, que es justo lo que hay que ver.
                            tabla_previa(resto, marcar_efectivo=True)
                        else:
                            st.caption("En esta empresa nadie recibe tips en efectivo.")
                            tabla_previa(con_dato, marcar_efectivo=True)

                        st.markdown("**Totales del archivo**")
                        tabla_totales(filas)
                        if vacios:
                            st.caption(f"{vacios} renglon(es) del roster de Gusto vienen "
                                       f"completamente vacios y no se muestran: no tocan "
                                       f"nada en Gusto.")

        # ── 5. detalle, todo cerrado ──
        st.markdown("#### Detalle")

        with st.expander("Como cuadran las cuentas"):
            st.caption("Todo lo que entra tiene que salir: al CSV, a retenidos, a lo "
                       "que se captura a mano, o a una cuenta que no es persona. "
                       "'Sin explicar' debe ser cero.")
            st.dataframe(pd.DataFrame([
                {"": "Horas", "Entro": f"{horas_ent:,.2f}", "Al CSV": f"{horas_csv:,.2f}",
                 "Retenido": f"{horas_ret:,.2f}", "A mano": "", "Sin dueño": "",
                 "Sin explicar": f"{hueco_horas:,.2f}"},
                {"": "Tips y service charges", "Entro": money(tips_rep), "Al CSV": money(tips_csv),
                 "Retenido": money(tips_ret), "A mano": money(tips_a_mano),
                 "Sin dueño": money(tips_sin_dueno), "Sin explicar": money(hueco_tips)},
                {"": "Break premium hrs", "Entro": f"{prima_ent:,.2f}",
                 "Al CSV": f"{prima_csv:,.2f}", "Retenido": f"{prima_ret:,.2f}",
                 "A mano": "", "Sin dueño": "", "Sin explicar": f"{hueco_prima:,.2f}"},
            ]), hide_index=True, width="stretch")

        tocados = resultado.get("turnos_tocados_despues_del_cierre") or []
        if tocados:
            with st.expander(f"Turnos tocados en Toast despues del cierre "
                             f"({len(tocados)})"):
                st.caption("Turnos de este periodo que se crearon o se editaron en "
                           "Toast despues de que el periodo cerro. Estos archivos ya "
                           "los traen; un archivo generado antes del cambio, no.")
                st.dataframe(marco_tocados(tocados), hide_index=True, width="stretch")

        if informativos:
            # Sin "no cambian nada de lo que se paga": el titulo lo afirmaba de
            # avisos que adentro decian lo contrario.
            with st.expander(f"Avisos informativos ({len(informativos)})"):
                for a in informativos:
                    st.markdown(f"- {a['texto']}")

        with st.sidebar:
            reporte = gusto_export.formatear_diagnostico(resultado, inicio, fin)
            with st.expander("Diagnostico tecnico — para reportar un problema"):
                st.caption("Si algo no cuadra, descarga esto y mandalo. Trae conteos y "
                           "totales y, al final, los avisos, que si llevan nombres de "
                           "empleados; no trae correos ni telefonos.")
                st.download_button(
                    "Descargar el diagnostico", data=reporte,
                    file_name=(f"diagnostico_{gusto_export.marca_del_periodo(inicio, fin)}"
                               f"{gusto_export.sufijo_de_lectura(leido_en)}.txt"),
                    mime="text/plain")
                st.code(reporte, language="text")



# Integración opcional: mantiene el flujo original de CSV.
if resultado and vigente and not con_problema:
    with st.sidebar:
        gusto_streamlit.render(resultado, inicio, fin, corrida_detenida(resultado),
                               periodo_abierto(fin), NOMBRE_EMPRESA)
=======
def error(stage,exc):
    ui.record_error(stage,exc); st.error('No se pudo completar la operación. Vuelve a consultar; si persiste, descarga el diagnóstico en Configuración.')

def toast():
    for key in ('TOAST_CLIENT_ID','TOAST_CLIENT_SECRET'):
        if not os.environ.get(key): os.environ[key]=secret(key)
    return tp.ToastClient.from_env()

def refresh_calendar():
    calendars={}; errors=[]; today=tp.dia_de_negocio()
    for c in C:
        try: calendars[c]=w.calendar_rows(gs.client(c),today-timedelta(days=120),today+timedelta(days=30))
        except Exception as e: ui.record_error('calendar:'+c,e); errors.append(LABEL[c])
    S['expert_calendars']=calendars; S['expert_calendar_at']=now(); S['expert_identity']=gs.connection_identity(); S['expert_calendar_errors']=errors
    return errors

def refresh_analysis(period):
    invalidate(); S['mapping_analysis_v6']={}; S['debug_catalogs_v5']={}; S['v8_verified_analysis']=[]
    for c in C: S.pop('mapping_snapshot_'+c,None)
    t=toast(); tp.set_session_data_dir(None)
    locations=tp.resolve_locations(t); configured=[l for l in locations if l['configured']]
    if sorted(l['company'] for l in configured)!=sorted(C): raise RuntimeError('La configuración de empresas no coincide.')
    S['expert_locations']=locations
    for l in configured:
        c=l['company']
        try:
            with st.spinner('Analizando '+LABEL[c]+'…'):
                S['mapping_snapshot_'+c]=ui.fetch(t,l)
                S['mapping_analysis_v6'][c]={**pf.read_period(t,l,period),'identity':gs.connection_identity()}
                S.setdefault('debug_errors_v5',{}).pop('period:'+c,None)
        except Exception as e: error('period:'+c,e)


def verified(period):
    found={}; S['v8_verified_analysis']=[]
    for l in S.get('expert_locations',[]):
        c=l['company']; d=S.get('mapping_snapshot_'+c)
        if c not in C or not d: continue
        try:
            store=ui.store(l); rev,_=store.read(); a=ui.current_analysis(l,period)
            if a is None or rev!=d['revision'] or store.scope!=d['scope'] or ui.config_hash(ui.base_config(l))!=d['config_hash'] or now()-d['time']>timedelta(minutes=15): continue
            found[c]=(l,d,a,store,dash.summarize(d,a)); S['v8_verified_analysis'].append(c)
        except Exception as e: ui.record_error('mapping_read:'+c,e)
    return found

def roster_names(found):
    return {c:{ge.tokens_de_nombre(f"{first} {p.get('lastName','')}") for p in d['people'] for first in (p.get('firstName'),p.get('chosenName')) if first} for c,(_,d,_,_,_) in found.items()}
>>>>>>> 7feb7796825a413027b97d1cf438c824710f5625

# Support download remains in the collapsed settings menu, including failed runs.
if gusto_streamlit.configured():
    with debug_slot.container():
        gusto_mapping_ui.debug_panel(resultado, (inicio, fin), managed_mapping, stale=not vigente, tips_loaded=set(subidos) if not con_problema else ())

with next_slot.container():
    if managed_mapping:
        analysis_ok = gusto_mapping_ui.ready_for_period(locations, (inicio, fin), {l['company'] for l in con_empresa})
    else:
<<<<<<< HEAD
        analysis_ok = True
    nivel, mensaje = gusto_dashboard.workflow_status(
        analyzed=analysis_ok, tips_count=len(subidos), missing_reports=bool(faltantes),
        invalid_reports=bool(con_problema), result_current=bool(resultado and vigente),
        blocked=bool(resultado and vigente and corrida_detenida(resultado)))
    getattr(st,nivel)(mensaje)
=======
        flag('Identidad vinculada','good'); st.caption('Gusto: '+gm.name(linked))
    # Keep each case in the same employee workspace, not a separate catalog screen.
    roles={gm.text(j.get('guid')):gm.text(j.get('title')) for j in d['jobs'] if not j.get('deleted')}
    for r in cases:
        j=r['job']; category=r['category']
        if category=='jobs':
            st.markdown('**Puesto pendiente · '+r['title']+' · '+fmt(r['hours'])+' h**')
            allowed={gm.title(x['title']) for x in e['template'] if x['gusto_employee_id']==code}
            opts={x['uuid']:x for x in linked['jobs'] if gm.title(x['title']) in allowed}
            dest=st.selectbox('Puesto Gusto',[None]+list(opts),format_func=lambda i:'Seleccionar puesto' if i is None else opts[i]['title']+' · '+str(opts[i].get('rate','?')),key=f'expert_job_{c}_{g}_{j}_{d["revision"]}')
            if st.button('Confirmar equivalencia',disabled=not dest or j not in roles or not actor.strip(),key=f'expert_job_save_{c}_{g}_{j}'):
                b=av.binding(g,j,linked['uuid'],dest,'Equivalencia individual revisada')
                save(l,d,store,b['kind'],b['source'],b['target'],actor)
        elif category=='wages':
            st.markdown('**Tarifa por revisar · '+r['title']+' · '+fmt(r['hours'])+' h**')
            x,y,z=st.columns(3); x.metric('Toast / h',str(r['toast_rate'] or '—')); y.metric('Gusto / h',str(r['gusto_rate'] or '—')); z.metric('Impacto base',usd(r['impact']) if 'Diferencia salarial' in r['flags'] else 'No calculable')
            st.caption('Corrige la fuente autorizada y analiza nuevamente. No se sustituye una tarifa ni se omite la alerta.')
        elif category in ('time','unchecked','salaried'):
            st.warning(dash.LABELS[category]+' · '+fmt(r['hours'])+' h. Verifica marcajes o compensación en el sistema original.')
    if not cases: st.success('Sin incidencias previas para este registro.')

if not gs.configured(): st.error('La conexión de Gusto no está configurada. Contacta al administrador.'); st.stop()
if S.get('expert_identity')!=gs.connection_identity():
    invalidate(); S.pop('expert_calendars',None); S.pop('expert_locations',None); S['mapping_analysis_v6']={}; S['expert_identity']=gs.connection_identity(); S.pop('expert_tip_inputs',None)
notice=S.pop('mapping_notice_v5',None)
if notice: st.success('Correspondencia guardada y verificada. Los pendientes se actualizaron.')
# One persistent navigation surface; only the selected screen is rendered.
NAV=w.NAVIGATION
if S.get('expert_nav') not in NAV: S['expert_nav']='Resumen'
def go(page): S['expert_nav']=page
with st.sidebar:
    st.markdown('<div class="navbrand"><small>TACOS EL FRANC</small><strong>Payroll</strong><small>Toast ↔ Gusto</small></div>',unsafe_allow_html=True)
    page=st.radio('Navegación',list(NAV),key='expert_nav',label_visibility='collapsed')
    st.divider()
    side_status=st.empty()
    st.caption('Gusto: solo lectura · Sin ejecución de pagos')
    if st.button('Cerrar sesión',key='expert_logout'):
        S.clear(); st.rerun()
st.markdown('<div class="eyebrow">Operaciones / Nómina</div>',unsafe_allow_html=True)
st.title(page)
st.caption(NAV[page])
if page=='Configuración':
    side_status.caption('Administración y soporte')
    st.subheader('Preferencias y soporte'); st.caption('Las conexiones se administran mediante los Secrets existentes.')
    S['expert_operator_saved']=st.text_input('Nombre del operador',value=S.get('expert_operator_saved',''),key='expert_config_operator')
    st.caption('El nombre es declarado, no sustituye autenticación individual. Las conexiones utilizan los Secrets existentes.')
    if st.button('Actualizar calendario Gusto'):
        failures=refresh_calendar()
        if failures: st.warning('Consulta parcial: '+', '.join(failures))
        else: st.success('Calendario consultado.')
    run=S.get('expert_run',{}); period=run.get('period') or S.get('expert_selected_period') or tp.previous_closed_pay_period()[:2]
    analysis={}
    for c,(_,d,a,_,summary) in verified(period).items():
        analysis[c]={**a,'fresh':True,'tips_manager_loaded':c in run.get('reports',{}),'dashboard':summary,'historical_count':len(d.get('historical',[])),'catalog_changes':d.get('catalog_changes'),'issues':pf.period_issues(d,a),'salary':av.salary_audit(d,a),'individual_jobs':d['effective'].get('individual_jobs',{}),'review':pf.reverse_queue(d,tp.load_employee_map(),a)}
    try:
        payload=debug_report(S.get('debug_catalogs_v5',{}),run.get('result'),period,S.get('debug_errors_v5',{}),'managed',stale=True,alias_key=ui.alias_key(),run_period=S.get('debug_run_period_v5'),analysis=analysis)
        payload['app_version']='Payroll Workspace candidate'; payload['workspace']={'companies_verified':list(analysis),'calendar_states':{c:v['state'] for c,v in w.period_state(S.get('expert_calendars',{}),period).items()},'approval_in_session':bool(S.get('expert_approval')),'result_in_session':bool(run)}
        st.download_button('Descargar diagnóstico técnico',json.dumps(payload,ensure_ascii=False,indent=2,allow_nan=False),f'diagnostico_workspace_{period[0]}_{period[1]}.json',mime='application/json')
    except Exception as e: error('debug_export',e)
    st.caption('Los mapas CSV del repositorio siguen disponibles en V9 para administración. Gusto permanece en solo lectura.')
    st.stop()
if not S.get('expert_calendars'):
    side_status.info('Calendario pendiente de consultar')
    if S.get('expert_calendar_errors'): st.warning('No se pudo consultar: '+', '.join(S['expert_calendar_errors']))
    st.write('Consulta el calendario para identificar el periodo pendiente de pago.')
    if st.button('Consultar periodos',type='primary'):
        with st.spinner('Consultando Gusto…'): failures=refresh_calendar()
        if failures: st.warning('No se pudo consultar: '+', '.join(failures))
        st.rerun()
    st.stop()
cal=S['expert_calendars']; options=w.period_options(cal,closed)
if S.get('expert_calendar_errors'): st.warning('Consulta parcial: '+', '.join(S['expert_calendar_errors']))
if page=='Historial':
    side_status.caption('Consulta de periodos anteriores')
    st.subheader('Periodos en Gusto'); st.caption('Estado consultado en Gusto. No es un registro de aprobaciones locales.')
    if st.button('Actualizar historial'): refresh_calendar(); st.rerun()
    st.dataframe([{'Periodo':f'{a:%d/%m/%Y} – {b:%d/%m/%Y}','Empresa':LABEL[c],'Estado':{'pending':'Pendiente','processed':'Procesada','unknown':'No identificado'}[v['state']],'Cheque':v['check']} for (a,b) in options for c,v in w.period_state(cal,(a,b)).items()],hide_index=True)
    st.stop()
if not options: st.warning('No hay periodos cerrados identificados. Actualiza el calendario en Configuración.'); st.stop()
pending=[p for p in options if w.pending_period(w.period_state(cal,p))]
preferred=(pending or options)[0]
if S.get('expert_period') not in options: S['expert_period']=preferred
pcol,acol=st.columns([3,1],vertical_alignment='bottom')
with pcol: period=st.selectbox('Periodo de pago',options,format_func=lambda p:f'{p[0]:%d/%m/%Y} – {p[1]:%d/%m/%Y}'+(' · pendiente' if p in pending else ' · histórico / verificar'),key='expert_period')
if S.get('expert_selected_period')!=period:
    invalidate(); S.pop('expert_tip_inputs',None)
    for k in list(S):
        if k.startswith('workspace_upload_') or k.startswith('workspace_verify_'): S.pop(k,None)
S['expert_selected_period']=period; states=w.period_state(cal,period)
with side_status.container():
    st.caption('PERIODO SELECCIONADO')
    st.write(f'{period[0]:%d/%m} – {period[1]:%d/%m/%Y}')
    if w.pending_period(states): flag('Pendiente de preparación','warn')
    else: flag('Histórico / verificar','neutral')
with acol:
    if st.button('Analizar periodo',type='primary',width='stretch'):
        try:
            refresh_calendar(); refresh_analysis(period)
        except Exception as e: error('analysis',e)
        st.rerun()
for col,c in zip(st.columns(2),C):
    with col:
        v=states[c]; flag(LABEL[c]+' · '+{'pending':'Pendiente','processed':'Procesada','unknown':'No identificado'}[v['state']],{'pending':'good','processed':'neutral','unknown':'warn'}[v['state']]); st.caption('Cheque: '+(v['check'].strftime('%d/%m/%Y') if v['check'] else 'Sin verificar'))
if not w.pending_period(states): st.info('Modo revisión histórica o calendario no confirmado. Puedes analizar y calcular una vista previa, pero no exportar para pago.')
found=verified(period)
if len(found)!=len(C):
    st.info('Pulsa Analizar periodo para consultar ambas empresas y habilitar esta sección. Los reportes guardados en esta sesión se conservan si no cambias el periodo.')
    if page!='Resumen': st.button('Ir al resumen',on_click=go,args=('Resumen',))
    st.stop()
if page=='Directorio':
    st.subheader('Directorio y correspondencias'); c=st.selectbox('Empresa',C,format_func=LABEL.get,key='expert_directory_company'); l,d,a,store,_=found[c]
    rows=gm.employee_queue(d,a['people'],False,include_archived=True)
    q=st.text_input('Buscar empleado por nombre').casefold().strip(); show_archived=st.checkbox('Incluir registros archivados',value=False); rows=[r for r in rows if q in r['Toast'].casefold() and (show_archived or not r['archived'] or r['GUID Toast'] in a['people'])]
    if not rows: st.info('Sin resultados.'); st.stop()
    by={r['GUID Toast']:r for r in rows}; g=st.selectbox('Empleado',list(by),format_func=lambda g:by[g]['Toast']+' · '+by[g]['Estado'])
    actor=st.text_input('Operador',value=S.get('expert_operator_saved',''),key='expert_directory_actor'); S['expert_operator_saved']=actor
    person_panel(c,g,found,actor,True)
    with st.expander('Historial de decisiones'):
        if st.button('Consultar cambios guardados'):
            try: st.dataframe(store.history(),hide_index=True)
            except Exception as e: error('history:'+c,e)
    st.stop()

summ=dash.combine([v[4] for v in found.values()]); queue=[(c,g,rs) for c in C for g,rs in w.case_people(found[c][4])]
identity_count=sum(any(r['category']=='identity' for r in rs) for _,_,rs in queue)
names=roster_names(found)
inputs=S.setdefault('expert_tip_inputs',{})
reports,report_errors=w.validate_saved_reports(inputs,period,names)
issues=list(report_errors)
revisions={c:v[1]['revision'] for c,v in found.items()}
identity=gs.connection_identity()
report_hash={c:r['digest'] for c,r in reports.items()}
ready=len(reports)==len(C) and not issues and closed(period[1])
run=S.get('expert_run'); current=bool(run and ready and run['period']==period and run['revisions']==revisions and run['identity']==identity and run['reports']==report_hash and now()-run['created']<timedelta(minutes=15))
if run and not current: invalidate(); run=None
if page=='Resumen':
    stats=st.columns(3)
    stats[0].metric('Horas trabajadas',fmt(summ['total']))
    stats[1].metric('Personas por revisar',len(queue))
    stats[2].metric('Reportes de propinas',f'{len(reports)}/2')
    st.caption(f'{summ["people"]} registros con actividad · {fmt(summ["flagged"])} h con alertas · {fmt(summ["unverified"])} h sin comparación horaria')
    st.subheader('Preparar esta nómina')
    for title,detail,status,tone,target,button in w.next_steps(queue,reports,issues,current,w.final_reasons(run['result']) if current else [],w.pending_period(states)):
        with st.container(border=True):
            a,b=st.columns([3,1],vertical_alignment='center')
            with a:
                flag(status,tone); st.markdown('**'+title+'**'); st.caption(detail)
            with b: st.button(button,on_click=go,args=(target,),key='go_'+target,width='stretch',type='primary' if tone in ('bad','warn') else 'secondary')
    with st.expander('Resumen por sucursal'):
        st.dataframe([{'Sucursal':LABEL[c],'Horas':fmt(v[4]['total']),'Horas con alertas':fmt(v[4]['flagged']),'Registros con actividad':v[4]['people']} for c,v in found.items()],hide_index=True,width='stretch')
    st.stop()
if page=='Propinas':
    st.subheader('Reportes del periodo')
    st.caption('Carga y guarda un EmployeeTipTotals CSV de cada sucursal. Los archivos guardados se conservan al navegar en esta sesión, pero no después de cerrarla o cambiar el periodo.')
    for c in C:
        with st.container(border=True):
            st.markdown('**'+LABEL[c]+'**')
            stored=inputs.get(c)
            if c in reports: flag('Guardado · '+usd(reports[c]['total']),'good')
            elif c in report_errors: st.error(report_errors[c])
            else: flag('Pendiente de guardar','warn')
            if stored:
                st.caption(stored['name'])
                if st.button('Quitar reporte guardado',key='remove_'+c):
                    inputs.pop(c,None); invalidate(); S['workspace_upload_generation_'+c]=S.get('workspace_upload_generation_'+c,0)+1; st.rerun()
            f=st.file_uploader('Seleccionar CSV · '+LABEL[c],type=['csv'],key=f'workspace_upload_{c}_{period[0]}_{S.get("workspace_upload_generation_"+c,0)}')
            if f:
                raw=f.getvalue(); digest=w.sha256(raw).hexdigest()
                # A new or invalid selection must never leave an older report eligible for release.
                if stored and (stored['digest']!=digest or stored['name']!=f.name):
                    inputs.pop(c,None); invalidate(); stored=None
                manual=False; candidate=None
                try: candidate=w.report(f.name,raw,period,c,names)
                except ValueError as e:
                    if 'No se pudo reconocer' in str(e):
                        manual=st.checkbox('Verifiqué la sucursal en Toast',key=f'workspace_verify_{c}_{digest}')
                        try: candidate=w.report(f.name,raw,period,c,names,manual)
                        except ValueError as e: st.warning(str(e))
                    else: st.error(str(e))
                except Exception: st.error('Reporte inválido. Descárgalo nuevamente.')
                if candidate and (not stored or c in report_errors):
                    st.caption('Total del reporte: '+usd(candidate['total']))
                    if st.button('Guardar reporte',key='store_'+c,type='primary'):
                        inputs[c]=w.saved_report(f.name,raw,period,c,manual); invalidate(); st.rerun()
    if issues and 'duplicate' in issues: st.error(report_errors['duplicate'])
    with st.expander('Dónde descargar el archivo'):
        st.write('Toast → Reports → Labor → Tip management → By Day. Selecciona las fechas del periodo y exporta EmployeeTipTotals por sucursal.')
    current_reports,current_errors=w.validate_saved_reports(inputs,period,names)
    st.button('Continuar a revisión final',on_click=go,args=('Revisar y exportar',),type='primary',disabled=len(current_reports)!=len(C) or bool(current_errors))
    st.stop()
if page=='Incidencias':
    if not queue:
        st.success('No se encontraron incidencias previas. Todavía falta el cuadre final de la nómina.')
        st.button('Continuar a propinas',on_click=go,args=('Propinas',),type='primary'); st.stop()
    filtercol,searchcol=st.columns(2)
    with filtercol: branch=st.selectbox('Sucursal',['all',*C],format_func=lambda x:'Ambas sucursales' if x=='all' else LABEL[x])
    with searchcol: query=st.text_input('Buscar empleado').strip().casefold()
    filtered=[(c,g,rs) for c,g,rs in queue if (branch=='all' or branch==c) and query in rs[0]['name'].casefold()]
    st.caption(f'{len(filtered)} de {len(queue)} registros por revisar. Las decisiones verificadas se guardan en Neon.')
    if not filtered: st.info('No hay coincidencias con esos filtros.'); st.stop()
    choices=[(c,g) for c,g,rs in filtered]; by={(c,g):rs for c,g,rs in filtered}
    if S.get('expert_case') not in choices: S['expert_case']=choices[0]
    c,g=st.selectbox('Seleccionar empleado',choices,format_func=lambda k:LABEL[k[0]]+' · '+by[k][0]['name']+' · '+', '.join(dict.fromkeys(dash.LABELS[r['category']] for r in by[k])),key='expert_case')
    actor=st.text_input('Nombre del operador (para guardar decisiones)',value=S.get('expert_operator_saved',''),key='expert_operator'); S['expert_operator_saved']=actor
    with st.container(border=True): person_panel(c,g,found,actor)
    with st.expander('Confirmar varias identidades recomendadas'):
        b=st.selectbox('Empresa',C,format_func=LABEL.get,key='expert_batch_company'); l,d,a,store,_=found[b]; ui.reverse_panel(store,d,l,a,actor,'mapping_snapshot_'+b)
    st.stop()
# Only the review screen renders computation and release controls.
with st.container(border=True):
    st.subheader('Calcular vista previa')
    revisions={c:v[1]['revision'] for c,v in found.items()}; identity=gs.connection_identity(); report_hash={c:r['digest'] for c,r in reports.items()}
    ready=len(reports)==len(C) and not issues and closed(period[1])
    if not ready:
        st.info('Carga y guarda los dos reportes válidos para calcular.')
        st.button('Ir a propinas',on_click=go,args=('Propinas',))
    if st.button('Calcular vista previa',type='primary',disabled=not ready,width='stretch'):
        invalidate()
        try:
            with st.spinner('Calculando y conciliando horas, primas y propinas…'):
                t=toast(); locations=S['expert_locations']; snapshot=ui.snapshot(t,locations)
                result=ge.build(t,*period,{c:v['rows'] for c,v in reports.items()},companias=set(C),mapping_snapshot=snapshot)
                if ui.current_revisions(locations)!=snapshot['revisions']: raise RuntimeError('Mapeos cambiaron.')
                result['mapping_v4']={k:snapshot[k] for k in ('revisions','templates','issues','cross','identity')}; result['mapping_v4']['period']=tuple(map(str,period))
                result['gusto_run_audit']=gs.compare_run(result,locations); result['v7_export_blockers']=av.final_blockers(result,True)
                sig=w.result_signature(period,reports,snapshot['revisions'],identity,result)
                S['expert_run']={'period':period,'result':result,'revisions':snapshot['revisions'],'identity':identity,'reports':report_hash,'created':now(),'sig':sig}
                S['debug_run_period_v5']=tuple(map(str,period))
        except Exception as e: error('generate',e)
    run=S.get('expert_run'); current=bool(run and ready and run['period']==period and run['revisions']==revisions and run['identity']==identity and run['reports']==report_hash and now()-run['created']<timedelta(minutes=15))
    if not current:
        if run: st.warning('La vista previa ya no corresponde a las entradas vigentes. Calcula nuevamente.')
        st.stop()
    result=run['result']; blockers=w.final_reasons(result)
    flag('Vista previa con bloqueos' if blockers else 'Cuadre completado · falta aprobación','bad' if blockers else 'good')
    if blockers:
        for reason in blockers: st.error(reason)
    rows=[]
    for c,fs in result.get('by_company',{}).items():
        def sumcol(k): return sum(float(f.get(k) or 0) for f in fs)
        rows.append({'Empresa':LABEL.get(c,c),'Regular':sumcol('regular_hours'),'OT':sumcol('overtime_hours'),'Doble OT':sumcol('double_overtime_hours'),'Primas (h)':sumcol('missed_break_hours'),'Tips cheque':sumcol('paycheck_tips'),'Tips efectivo':sumcol('cash_tips'),'Cargos':sumcol('custom_earning_distributed_service_charges')})
    st.dataframe(pd.DataFrame(rows),hide_index=True)
    with st.expander('Cuadre: origen, archivo, retenido y captura manual',expanded=bool(blockers)):
        st.dataframe([{'Concepto':k,'Origen':v[0],'CSV':v[1],'Retenido / sin destino':v[2],'Manual':v[3],'Diferencia':v[0]-sum(v[1:])} for k,v in w.balance(result).items()],hide_index=True)
        if result.get('held_back'): st.dataframe(result['held_back'],hide_index=True)
    with st.expander('Detalle de empleados y archivos'):
        for c,fs in result.get('by_company',{}).items(): st.write(LABEL.get(c,c)); st.dataframe(fs,hide_index=True)
    manual=result.get('tips_a_mano_por_renglon') or []; salaried=[s for ss in result.get('gusto_shift_snapshot',{}).values() for s in ss if s.get('salaried')]
    if manual: st.warning('Captura manual en Gusto pendiente. Estos importes no viajan en el CSV.'); st.dataframe(manual,hide_index=True)
    if salaried: st.warning('Hay turnos asalariados: valida clasificación, salario del periodo y posibles primas fuera de la comparación horaria.')
    if result.get('avisos') or result.get('warnings') or result.get('revisar') or result.get('mapping_v4',{}).get('cross'):
        with st.expander('Avisos y controles adicionales',expanded=True):
            for message in dict.fromkeys([a.get('texto','') for a in result.get('avisos',[])]+list(result.get('warnings') or [])+list(result.get('revisar') or [])):
                if message: st.write(message)
            if result.get('mapping_v4',{}).get('cross'): st.warning('Posibles relaciones entre LLCs. Valida jornada y reglas de empleador conjunto con el responsable de nómina.'); st.write(result['mapping_v4']['cross'])
    st.subheader('Aprobar y entregar a Gusto')
    signature=run['sig']; actor=st.text_input('Responsable de revisión',value=S.get('expert_operator_saved',''),key='expert_final_actor')
    checked=st.checkbox('Revisé horas, primas, propinas, tarifas, clasificación salarial, avisos y partidas manuales. Entiendo que todavía no se ha pagado.',key='expert_check_'+signature)
    if st.button('Validar estado en Gusto y aprobar',disabled=bool(blockers) or not checked or not actor.strip() or not w.pending_period(states),type='primary'):
        S.pop('expert_approval',None)
        try:
            with st.spinner('Verificando nuevamente los datos antes de liberar…'):
                failures=refresh_calendar(); latest=w.period_state(S['expert_calendars'],period)
                if failures or not w.pending_period(latest) or latest!=states: raise RuntimeError('Estado de nómina modificado.')
                t=toast(); locations=S['expert_locations']; snapshot=ui.snapshot(t,locations)
                if snapshot['revisions']!=revisions: raise RuntimeError('Revisión modificada.')
                fresh_result=ge.build(t,*period,{c:v['rows'] for c,v in reports.items()},companias=set(C),mapping_snapshot=snapshot)
                fresh_result['mapping_v4']={k:snapshot[k] for k in ('revisions','templates','issues','cross','identity')}
                fresh_result['gusto_run_audit']=gs.compare_run(fresh_result,locations)
                if w.final_reasons(fresh_result) or w.content_signature(fresh_result)!=w.content_signature(result) or ui.current_revisions(locations)!=revisions:
                    raise RuntimeError('Cambió el resultado o no pudo verificarse.')
                S['expert_approval']=(signature,actor.strip()); S['expert_approval_at']=now(); S['expert_release_states']=latest
                st.success('Aprobación de esta sesión registrada. No se ejecutó ningún pago.')
        except Exception as e:
            invalidate(); ui.record_error('approve',e); st.error('No se pudo confirmar que el resultado siga vigente. Vuelve a calcular antes de exportar.'); st.stop()
    approved=S.get('expert_approval')==(signature,actor.strip())
    fresh=bool(S.get('expert_approval_at') and now()-S['expert_approval_at']<timedelta(minutes=5) and S.get('expert_release_states')==w.period_state(S['expert_calendars'],period))
    reasons=w.release_reasons(states=w.period_state(S['expert_calendars'],period),reports=reports,current=current,result=result,approved=approved,checks=checked and bool(actor.strip()),closed=closed(period[1]),fresh=fresh)
    if not reasons:
        for col,c in zip(st.columns(2),C):
            with col: st.download_button('Descargar '+LABEL[c],ge.csv_de_gusto(result['by_company'][c]),ge.nombre_de_descarga(c,ge.marca_del_periodo(*period),result.get(ge.CLAVE_HORA_DE_LECTURA)),mime='text/csv',type='primary',width='stretch')
        if manual:
            st.download_button('Descargar guía de captura manual de propinas (no importar)',w.manual_csv(result),f'captura_manual_{period[0]}_{period[1]}.csv',mime='text/csv',width='stretch')
        st.caption('Importa los archivos en Gusto, registra las partidas manuales, verifica los resultados y aprueba el pago en Gusto. La aprobación local no equivale a pago.')
    else: st.caption('Exportación no disponible: '+ ' · '.join(reasons[:3]))
>>>>>>> 7feb7796825a413027b97d1cf438c824710f5625
