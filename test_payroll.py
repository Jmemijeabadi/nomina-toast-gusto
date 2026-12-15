"""Tests del pipeline de nomina. Correr ANTES de cada nomina.

    python test_payroll.py

Los tests de la clase TestOvertime y TestCalendario son puros: no tocan la red y
corren en milisegundos. Los de TestReconciliacion llaman a Toast y necesitan
TOAST_CLIENT_ID y TOAST_CLIENT_SECRET; si no estan, se saltan.

Lo que se prueba es lo que cuesta dinero si se rompe:
  - las reglas de overtime y double time de California, con casos conocidos
  - que el calendario de nomina coincida con los pay periods reales de Gusto
  - que el CSV respete el contrato del Smart Import (vacio nunca 0.0, la columna
    del custom earning siempre vacia, los titles byte por byte del template)
  - que TODA hora y TODO dolar que entra salga: al CSV o a los retenidos
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import build_maps
import ca_overtime
import gusto_export
import toast_falso
import toast_payroll
from ca_overtime import compute_overtime, workweek_start
from toast_payroll import pay_period_containing

SABADO = 5


class TestOvertime(unittest.TestCase):
    """Reglas de California sobre casos armados a mano."""

    def split(self, horas_por_dia: dict) -> dict:
        resultado = compute_overtime({"X": horas_por_dia}, SABADO)["X"]
        return resultado["totals"]

    def test_jornada_de_8_horas_es_toda_recta(self):
        self.assertEqual(self.split({"20260907": 8.0}),
                         {"regular": 8.0, "overtime": 0.0, "double": 0.0})

    def test_mas_de_8_en_el_dia_paga_1_5x(self):
        self.assertEqual(self.split({"20260907": 10.0}),
                         {"regular": 8.0, "overtime": 2.0, "double": 0.0})

    def test_mas_de_12_en_el_dia_paga_2x(self):
        self.assertEqual(self.split({"20260907": 14.0}),
                         {"regular": 8.0, "overtime": 4.0, "double": 2.0})

    def test_no_piramida_la_regla_diaria_con_la_semanal(self):
        """5 dias de 10 h son 50 h: 40 rectas y 10 a 1.5x, no 40 y 10 contadas dos veces."""
        dias = {d: 10.0 for d in ("20260905", "20260906", "20260907",
                                  "20260908", "20260909")}
        self.assertEqual(self.split(dias),
                         {"regular": 40.0, "overtime": 10.0, "double": 0.0})

    def test_mas_de_40_rectas_en_la_semana_paga_1_5x(self):
        """6 dias de 8 h son 48 h rectas: 40 quedan rectas y 8 pasan a 1.5x."""
        dias = {d: 8.0 for d in ("20260905", "20260906", "20260907",
                                 "20260908", "20260909", "20260910")}
        self.assertEqual(self.split(dias),
                         {"regular": 40.0, "overtime": 8.0, "double": 0.0})

    def test_septimo_dia_consecutivo_no_tiene_tiempo_recto(self):
        """7 dias de 8 h: el septimo va completo a 1.5x, y las 40 semanales
        empujan otras 8 h. Quedan 40 rectas y 16 a 1.5x."""
        dias = {d: 8.0 for d in ("20260905", "20260906", "20260907", "20260908",
                                 "20260909", "20260910", "20260911")}
        self.assertEqual(self.split(dias),
                         {"regular": 40.0, "overtime": 16.0, "double": 0.0})

    def test_septimo_dia_arriba_de_8_horas_paga_2x(self):
        dias = {d: 4.0 for d in ("20260905", "20260906", "20260907", "20260908",
                                 "20260909", "20260910")}
        dias["20260911"] = 10.0
        totales = self.split(dias)
        self.assertEqual(totales["double"], 2.0, "las horas 9 y 10 del 7mo dia van a 2x")

    def test_el_horario_de_verano_no_se_come_una_hora(self):
        """La noche en que termina el horario de verano, un turno de 22:00 a
        03:00 duro 6 h reales. Restar reloj de pared da 5 h y se pierde una
        hora de trabajo mas la prima de meal de ese turno."""
        from zoneinfo import ZoneInfo
        from datetime import datetime
        from toast_payroll import add_work_hours, elapsed_hours
        tz = ZoneInfo("America/Los_Angeles")
        entra = datetime(2026, 10, 31, 22, 0, tzinfo=tz)
        sale = datetime(2026, 11, 1, 3, 0, tzinfo=tz)
        self.assertAlmostEqual(elapsed_hours(entra, sale), 6.0, places=2)
        self.assertNotAlmostEqual((sale - entra).total_seconds() / 3600, 6.0, places=2,
                                  msg="la resta directa deberia dar 5 h: es el bug")
        # El deadline del meal se cuenta sobre horas trabajadas, no de reloj
        self.assertAlmostEqual(
            elapsed_hours(entra, add_work_hours(entra, 5.0)), 5.0, places=2)

    def test_la_semana_laboral_arranca_sabado(self):
        self.assertEqual(ca_overtime.WORKWEEK_START_WEEKDAY, SABADO)
        self.assertTrue(ca_overtime.WORKWEEK_START_CONFIRMED,
                        "el inicio de semana debe estar confirmado contra Gusto")
        # Un sabado abre su propia semana; el viernes siguiente la cierra.
        self.assertEqual(workweek_start(date(2026, 9, 5), SABADO), date(2026, 9, 5))
        self.assertEqual(workweek_start(date(2026, 9, 11), SABADO), date(2026, 9, 5))
        self.assertEqual(workweek_start(date(2026, 9, 12), SABADO), date(2026, 9, 12))

    def test_las_horas_nunca_se_crean_ni_se_destruyen(self):
        dias = {"20260905": 13.5, "20260906": 7.25, "20260910": 9.0, "20260911": 11.0}
        totales = self.split(dias)
        self.assertAlmostEqual(sum(totales.values()), sum(dias.values()), places=2)


class TestCalendario(unittest.TestCase):
    """El calendario debe coincidir con los pay periods reales de Gusto."""

    # Leidos del MCP de Gusto: (un dia dentro, inicio, fin, fecha de cheque)
    PERIODOS_REALES = [
        (date(2026, 8, 1), "2026-07-25", "2026-08-07", "2026-08-14"),
        (date(2026, 8, 15), "2026-08-08", "2026-08-21", "2026-08-28"),
        (date(2026, 8, 30), "2026-08-22", "2026-09-04", "2026-09-11"),
        (date(2026, 9, 10), "2026-09-05", "2026-09-18", "2026-09-25"),
        (date(2026, 9, 25), "2026-09-19", "2026-10-02", "2026-10-09"),
        (date(2026, 10, 10), "2026-10-03", "2026-10-16", "2026-10-23"),
        (date(2026, 11, 5), "2026-10-31", "2026-11-13", "2026-11-20"),
    ]

    def test_coincide_con_los_pay_periods_de_gusto(self):
        for dentro, inicio, fin, cheque in self.PERIODOS_REALES:
            with self.subTest(dia=dentro):
                s, e, c = pay_period_containing(dentro)
                self.assertEqual((str(s), str(e), str(c)), (inicio, fin, cheque))

    def test_todo_periodo_mide_14_dias_y_corre_sabado_a_viernes(self):
        for dentro, _, _, _ in self.PERIODOS_REALES:
            s, e, _ = pay_period_containing(dentro)
            with self.subTest(dia=dentro):
                self.assertEqual((e - s).days + 1, 14)
                self.assertEqual(s.weekday(), SABADO, "el periodo arranca sabado")
                self.assertEqual(e.weekday(), 4, "el periodo cierra viernes")

    def test_el_periodo_son_exactamente_dos_semanas_laborales(self):
        """Si no lo fueran, Gusto repartiria mal el Regular Rate of Pay."""
        for dentro, _, _, _ in self.PERIODOS_REALES:
            s, e, _ = pay_period_containing(dentro)
            semanas = {workweek_start(s, SABADO), workweek_start(e, SABADO)}
            with self.subTest(dia=dentro):
                self.assertEqual(len(semanas), 2, "ni una semana partida")


class TestContratoDelCSV(unittest.TestCase):
    """El CSV debe respetar el contrato del Smart Import de Gusto."""

    # Revisa los archivos que se generaron: si se salta, la pantalla no puede
    # decir "todo bien", porque no se reviso lo que se va a subir.
    VERIFICA_LA_CORRIDA = True

    # Como se llama cada prueba en el letrero del boton si falla. El nombre de
    # la prueba vuelto frase se lee como afirmacion: "Las filas son exactamente
    # las del template: ..." decia en negritas lo contrario de lo que seguia.
    TITULOS = {
        "test_ninguna_celda_dice_cero_punto_cero":
            "Celdas con 0.0 en el archivo",
        "test_el_custom_earning_de_la_prima_queda_vacio":
            "Columna Meal Break Violation del archivo",
        "test_las_filas_son_exactamente_las_del_template":
            "Renglones del archivo contra la plantilla de Gusto",
        "test_la_prima_nunca_pasa_de_28_horas_por_periodo":
            "Tope de la prima de meal por persona",
        "test_ninguna_fila_viene_sin_identidad":
            "Renglones del archivo sin id de Gusto",
    }

    @classmethod
    def setUpClass(cls):
        cls.csvs = []
        for nombre in os.listdir(CSV_DIR) if os.path.isdir(CSV_DIR) else []:
            if nombre.startswith("gusto_import_") and nombre.endswith(".csv"):
                with open(os.path.join(CSV_DIR, nombre), newline="",
                          encoding="utf-8") as handle:
                    cls.csvs.append((nombre, list(csv.DictReader(handle))))
        if not cls.csvs:
            # Este motivo lo lee quien corre la nomina, en el letrero del boton.
            raise unittest.SkipTest(MOTIVO_SIN_ARCHIVOS)

    def test_ninguna_celda_dice_cero_punto_cero(self):
        """En Smart Import los ceros SOBRESCRIBEN. Un 0.0 afirma un cero que
        nadie calculo, asi que una columna sin dato va vacia."""
        for nombre, filas in self.csvs:
            malas = [(i, k) for i, r in enumerate(filas, 2)
                     for k, v in r.items() if v == "0.0"]
            with self.subTest(csv=nombre):
                self.assertEqual(malas, [], f"celdas con 0.0 en {nombre}: {malas[:5]}")

    def test_el_custom_earning_de_la_prima_queda_vacio(self):
        """La prima va en missed_break_hours. Llenar las dos columnas la paga
        dos veces porque Gusto no las deduplica."""
        for nombre, filas in self.csvs:
            llenas = [r["last_name"] for r in filas
                      if r.get("custom_earning_meal_break_violation")]
            with self.subTest(csv=nombre):
                self.assertEqual(llenas, [], f"prima duplicada en {nombre}: {llenas}")

    def test_las_filas_son_exactamente_las_del_template(self):
        """Mismo numero, mismo orden y el title byte por byte: es lo unico que
        le dice a Gusto a que job va cada renglon."""
        for nombre, filas in self.csvs:
            # El template con el que se genero el archivo: el de la
            # configuracion de la sesion, no por fuerza el de esta carpeta. La
            # pantalla trabaja con una copia que se puede reemplazar, y comparar
            # contra otro template daria una falla que no es del archivo.
            plantilla = toast_payroll.data_path(
                "gusto_template_bonita.csv" if "bonita" in nombre
                else "gusto_template_gaslamp.csv")
            if not os.path.exists(plantilla):
                continue
            with open(plantilla, newline="", encoding="utf-8-sig") as handle:
                esperadas = list(csv.DictReader(handle))
            with self.subTest(csv=nombre):
                self.assertEqual(len(filas), len(esperadas))
                for salida, esperada in zip(filas, esperadas):
                    self.assertEqual(salida["title"], esperada["title"])
                    self.assertEqual(salida["gusto_employee_id"],
                                     esperada["gusto_employee_id"])

    def test_la_prima_nunca_pasa_de_28_horas_por_periodo(self):
        """La prima tiene un techo fisico, aunque ya no haya tope por dia.

        Se paga una hora por violacion (decision del 2026-10-20). En un turno caben
        a lo mas dos: una del primer meal y una del segundo. En 14 dias son 28 h.
        Mas que eso es un error de conteo, no una persona que trabajo de mas.
        Antes este test afirmaba 14 h por el tope de 1 h por dia; seguia pasando
        solo porque nadie habia llegado a 14 en los datos reales.
        """
        for nombre, filas in self.csvs:
            for fila in filas:
                horas = float(fila.get("missed_break_hours") or 0)
                with self.subTest(csv=nombre, quien=fila["last_name"]):
                    self.assertLessEqual(horas, 28.0)

    def test_ninguna_fila_viene_sin_identidad(self):
        for nombre, filas in self.csvs:
            sin_id = [r["last_name"] for r in filas if not r["gusto_employee_id"]]
            with self.subTest(csv=nombre):
                self.assertEqual(sin_id, [])


class TestReconciliacion(unittest.TestCase):
    """Toda hora y todo dolar que entra debe salir: al CSV o a los retenidos."""

    # Compara contra Toast de verdad: si se salta, tampoco hay "todo bien".
    VERIFICA_LA_CORRIDA = True

    # Como se llama cada prueba en el letrero del boton si falla (ver
    # TestContratoDelCSV.TITULOS).
    TITULOS = {
        "test_toda_location_que_trabajo_esta_mapeada":
            "Sucursales de Toast con horas y sin empresa de Gusto",
        "test_nadie_se_cae_de_la_lista_de_retenidos":
            "Lista de quien se paga a mano",
        "test_el_cuadre_de_horas_cierra_sin_hueco":
            "Cierre de horas del periodo",
        "test_las_horas_de_un_periodo_cerrado_cuadran_con_el_csv":
            "Comparacion de los archivos contra Toast",
    }

    # Si ni siquiera se pudo empezar (Toast no respondio), eso no es una falla
    # de la nomina y no se le pone el nombre de esta clase a quien la corre.
    SI_NO_ARRANCA = {
        "tipo": "sin_conexion",
        "titulo": "Conexion con Toast",
        "mensaje": ("No se pudo hablar con Toast para revisar los archivos. No es "
                    "una falla de la nomina: intenta de nuevo en unos minutos y, "
                    "si sigue igual, avisa a quien administra la herramienta."),
    }

    @classmethod
    def setUpClass(cls):
        if not (os.environ.get("TOAST_CLIENT_ID")
                and os.environ.get("TOAST_CLIENT_SECRET")):
            raise unittest.SkipTest(MOTIVO_SIN_CREDENCIALES)
        cls.client = toast_payroll.ToastClient.from_env()
        cls.locations = toast_payroll.resolve_locations(cls.client)

    def test_toda_location_que_trabajo_esta_mapeada(self):
        """Fijar el numero de locations en 2 hacia fallar este test cada vez que
        abriera una sucursal. Lo que importa no es cuantas hay sino que ninguna
        con horas se quede fuera de Gusto: una sucursal dada de alta pero sin
        turnos todavia no le debe dinero a nadie."""
        # El periodo que genero la pantalla: si falla, el mensaje cita el
        # periodo que la persona tiene enfrente y no otro.
        inicio, fin = periodo_a_verificar()
        self.assertGreaterEqual(len(self.locations), 2)
        medidas = 0
        for location in self.locations:
            with self.subTest(location=location["toast_name"]):
                turnos = self.client.get_time_entries_by_business_date(
                    location["guid"], inicio, fin)
                horas = sum(
                    toast_payroll.audit_time_entry(t)["payable_hours"]
                    for t in turnos if not t.get("deleted"))
                if horas <= 0.005:
                    continue
                medidas += 1
                self.assertTrue(
                    location["configured"],
                    f"{location['toast_name']} trabajo {horas:.2f} h y no tiene "
                    f"empresa de Gusto: esas horas se caerian")
                self.assertTrue(os.path.exists(location["template"]),
                                f"falta el template {location['template']}")

        # Sin esto el test pasaba vacio: si ninguna location reporta horas, todo
        # el ciclo hace continue y no se afirma nada. Un periodo cerrado del
        # negocio operando SIEMPRE tiene horas en algun lado.
        self.assertGreater(medidas, 0,
                           f"ninguna location reporto horas en {inicio} a {fin}: "
                           f"el test no probo nada, revisa credenciales o periodo")

    def test_nadie_se_cae_de_la_lista_de_retenidos(self):
        """Si se avisa que alguien queda retenido, tiene que estar en la lista.

        Un filtro comparaba nombres y borraba de `held_back` a quien "ya parecia
        pagado": dos personas distintas que compartian dos palabras del nombre,
        y las horas de una se evaporaron del cuadre. El aviso ya estaba emitido,
        asi que el nombre se veia en pantalla mientras sus horas no estaban en
        ningun lado. Esta es la invariante que eso rompia.

        Esta prueba pasaba SIEMPRE, probara lo que probara: buscaba el texto
        "RETENIDO" en resultado["warnings"], y esos avisos son de nivel accion,
        que viven en resultado["avisos"]. Ahora cada aviso lleva la clave de su
        fila y se compara con datos. La misma comprobacion corre con un Toast de
        mentiras en TestNadieAvisadoSeCaeDeLaLista, donde si se ve fallar.
        """
        inicio, fin = periodo_a_verificar()
        resultado = gusto_export.build(self.client, inicio, fin, {})
        sin_fila = gusto_export.retenidos_avisados_sin_fila(resultado)
        self.assertEqual(
            sin_fila, [],
            "se aviso que alguien quedaba retenido pero no esta en la lista, asi "
            "que sus horas no cuentan en el cuadre ni las ve quien paga a mano. "
            "Los avisos sin fila: " + " | ".join(sin_fila))

    def test_el_cuadre_de_horas_cierra_sin_hueco(self):
        """entro == al CSV + retenido. Si no, hay horas que no estan en ningun lado."""
        inicio, fin = periodo_a_verificar()
        resultado = gusto_export.build(self.client, inicio, fin, {})
        hueco = (resultado["hours_reported"] - resultado["hours_placed"]
                 - resultado["hours_held"])
        self.assertLessEqual(
            abs(hueco), gusto_export.TOLERANCIA_HORAS,
            f"{hueco:+.2f} h sin explicar en {inicio} a {fin}: entraron "
            f"{resultado['hours_reported']:.2f}, al CSV {resultado['hours_placed']:.2f}, "
            f"retenidas {resultado['hours_held']:.2f}")

    def test_las_horas_de_un_periodo_cerrado_cuadran_con_el_csv(self):
        """Las horas que Toast tiene hoy son las de los archivos generados.

        La cuenta la hace gusto_export.cuadre_contra_toast, la misma que se
        prueba con un Toast de mentiras en TestElCuadreContraToast. Antes vivia
        aqui, solo corria con credenciales, y tenia dos huecos: se saltaba si
        se habia generado una sola sucursal, y sumaba los retenidos de un
        archivo que la pantalla no escribia, asi que con gente retenida fallaba
        diciendo "horas sin explicar" por exactamente las horas de esa gente.
        """
        inicio, fin = periodo_a_verificar()
        cuadre = gusto_export.cuadre_contra_toast(self.client, CSV_DIR, inicio, fin)
        if cuadre["estado"] == "sin_archivos":
            self.skipTest(MOTIVO_SIN_ARCHIVOS)
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        # Cuando cuadra, la pantalla lo dice con estos numeros.
        NOTAS_DEL_RESUMEN.append(cuadre["mensaje"])


class TestIdentidad(unittest.TestCase):
    """Pagarle a la persona equivocada es el error mas caro posible."""

    def test_apellidos_compuestos_que_solo_comparten_uno_no_son_la_misma_persona(self):
        """Con apellidos compuestos, aceptar UN token coincidente hacia que dos
        apellidos que solo comparten el primero se tomaran por la misma persona,
        y de ahi salia un match "seguro" apuntando a otra."""
        from build_maps import _last_name_matches, norm
        casos = [
            # (apellido en Toast, apellido en Gusto, misma persona?)
            # Apellidos inventados: el repo es publico y el padron real no va ahi.
            ("Olmeda", "Olmedas Quintero", True),      # truncado + falta de dedo
            ("Montero", "Vega Montero", True),         # compuesto truncado
            ("Olmedo Fernandes", "Olmedo Fernandez", True),
            ("Belmote Zarate", "Belmonte Zarate", True),
            ("Nava", "Nava Quiroz", True),
            ("Elias Verano", "Verano", True),            # subconjunto
            ("Aguirre Pardo", "Aguirre Solis", False),   # dos personas
            ("Aguirre Pardo", "Aguirre Mendez", False),  # dos personas
            ("Nava", "Navarro", False),   # corto contenido en otro mas largo
        ]
        for toast, gusto, esperado in casos:
            with self.subTest(toast=toast, gusto=gusto):
                self.assertEqual(_last_name_matches(norm(toast), gusto), esperado)


class TestReporteDeTips(unittest.TestCase):
    """Un reporte mal parseado daba ceros, y el cierre de tips daba 0.00 contra
    si mismo: la app decia 'cuadra' con los tips en blanco para 72 personas."""

    def test_rechaza_un_archivo_que_no_es_el_reporte(self):
        import io as _io
        import gusto_export
        cualquiera = "\n".join(["a,b,c", "1,2,3"]).encode()
        el_staging = "\n".join(["email,last_name,regular_hours",
                                "x@y.z,Perez,40"]).encode()
        for contenido in (cualquiera, el_staging):
            with self.subTest(contenido=contenido[:20]):
                with self.assertRaises(RuntimeError) as capturado:
                    gusto_export.load_tip_report(_io.BytesIO(contenido))
                self.assertIn("columnas", str(capturado.exception))

    def test_acepta_el_reporte_de_verdad(self):
        import gusto_export
        ruta = "reference/tips_GL_2026-09-05_2026-09-18.csv"
        if not os.path.exists(ruta):
            self.skipTest("sin reporte de referencia")
        filas = gusto_export.load_tip_report(ruta)
        self.assertGreater(len(filas), 0)
        self.assertTrue(all("non_cash" in f for f in filas))


CSV_DIR = os.environ.get("PAYROLL_CSV_DIR", ".")

# Por que se salta una prueba que revisa los archivos generados cuando todavia
# no hay ninguno. Lo lee quien corre la nomina, asi que dice que hacer.
MOTIVO_SIN_ARCHIVOS = ("todavia no hay archivos generados que revisar: genera los "
                       "archivos del periodo y corre los tests otra vez")

# Lo mismo cuando faltan las credenciales de Toast: quien corre la nomina no
# las pone, asi que el motivo dice a quien avisar.
MOTIVO_SIN_CREDENCIALES = ("no hay credenciales de Toast, asi que los archivos no se "
                           "pudieron comparar contra Toast: avisa a quien administra "
                           "la herramienta")

# Lo que una prueba quiere que se vea cuando TODO sale bien. Va al resumen que
# lee la pantalla: asi el letrero verde dice cuantas horas tiene Toast y a donde
# fue cada una, en vez de un "todos pasan" que no explica nada.
NOTAS_DEL_RESUMEN = []


def periodo_a_verificar() -> tuple:
    """(inicio, fin) del periodo cuyos archivos se comparan contra Toast.

    La pantalla dice cual genero, en PAYROLL_CSV_PERIODO: puede ser un periodo
    anterior, y entonces buscar los archivos del ultimo cerrado no encontraba
    nada y la prueba se saltaba. Desde la linea de comandos es el ultimo
    periodo cerrado, como siempre.
    """
    marca = re.fullmatch(r"(\d{8})_(\d{8})",
                         os.environ.get("PAYROLL_CSV_PERIODO", "").strip())
    if marca:
        return tuple(datetime.strptime(parte, "%Y%m%d").date()
                     for parte in marca.groups())
    inicio, fin, _ = toast_payroll.previous_closed_pay_period()
    return inicio, fin


class TestReintento(unittest.TestCase):
    """El reintento ante 429 tiene que reintentar de verdad.

    Se agrego sin test y no servia: `import time` quedaba pisado por el `time`
    de datetime, asi que `time.sleep` lanzaba AttributeError y la corrida moria
    en el PRIMER 429, mas opaca que antes del cambio. Una nomina de 14 dias son
    cientos de llamadas; un 429 es cuestion de tiempo.
    """

    def setUp(self):
        self.client = toast_payroll.ToastClient("x" * 32, "y" * 64)
        self.esperas = []
        self._sleep_real = toast_payroll.sleep
        toast_payroll.sleep = self.esperas.append
        self._urlopen_real = toast_payroll.urllib.request.urlopen

    def tearDown(self):
        toast_payroll.sleep = self._sleep_real
        toast_payroll.urllib.request.urlopen = self._urlopen_real

    def _falsear(self, respuestas):
        """respuestas: lista de codigos HTTP, o None para una respuesta buena."""
        self.llamadas = []

        class Buena:
            def read(self_inner):
                return b'{"ok": true}'
            def __enter__(self_inner):
                return self_inner
            def __exit__(self_inner, *a):
                return False

        def falso(request, timeout=None):
            codigo = respuestas[len(self.llamadas)] if len(self.llamadas) < len(respuestas) else None
            self.llamadas.append(request.full_url)
            if codigo is None:
                return Buena()
            raise urllib.error.HTTPError(
                request.full_url, codigo, "forzado", {}, None)

        toast_payroll.urllib.request.urlopen = falso

    def test_un_429_se_reintenta_y_la_segunda_pasa(self):
        self._falsear([429])
        request = urllib.request.Request("https://ejemplo/x")
        self.assertEqual(self.client._abrir_con_reintento(request), {"ok": True})
        self.assertEqual(len(self.llamadas), 2, "no reintento despues del 429")
        self.assertEqual(self.esperas, [2.0], "no esperó antes de reintentar")

    def test_un_500_tambien_se_reintenta(self):
        self._falsear([503])
        request = urllib.request.Request("https://ejemplo/x")
        self.assertEqual(self.client._abrir_con_reintento(request), {"ok": True})
        self.assertEqual(len(self.llamadas), 2)

    def test_un_404_no_se_reintenta(self):
        self._falsear([404])
        request = urllib.request.Request("https://ejemplo/x")
        with self.assertRaises(urllib.error.HTTPError):
            self.client._abrir_con_reintento(request)
        self.assertEqual(len(self.llamadas), 1, "reintento algo que no debia")

    def test_la_espera_se_duplica_y_al_final_explica(self):
        intentos = toast_payroll.ToastClient.RATE_LIMIT_INTENTOS
        self._falsear([429] * intentos)
        request = urllib.request.Request("https://ejemplo/x")
        with self.assertRaises(RuntimeError) as ctx:
            self.client._abrir_con_reintento(request)
        self.assertIn("429", str(ctx.exception))
        self.assertEqual(len(self.llamadas), intentos)
        cliente = toast_payroll.ToastClient
        esperado = [min(cliente.RATE_LIMIT_ESPERA_BASE * (2 ** i),
                        cliente.RATE_LIMIT_ESPERA_MAXIMA)
                    for i in range(intentos - 1)]
        self.assertEqual(self.esperas, esperado)
        self.assertLessEqual(max(self.esperas), cliente.RATE_LIMIT_ESPERA_MAXIMA,
                             "una espera se paso del tope: congela la app")

    def test_un_retry_after_absurdo_se_topa(self):
        """Un encabezado del servidor no debe decidir cuanto se congela la app."""
        llamadas = []

        class Buena:
            def read(self_inner):
                return b'{"ok": true}'
            def __enter__(self_inner):
                return self_inner
            def __exit__(self_inner, *a):
                return False

        def falso(request, timeout=None):
            llamadas.append(1)
            if len(llamadas) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "espera una hora",
                    {"Retry-After": "3600"}, None)
            return Buena()

        toast_payroll.urllib.request.urlopen = falso
        request = urllib.request.Request("https://ejemplo/x")
        self.client._abrir_con_reintento(request)
        self.assertEqual(
            self.esperas, [toast_payroll.ToastClient.RATE_LIMIT_ESPERA_MAXIMA],
            "se respeto un Retry-After de una hora en vez de topalo")

    def test_una_caida_de_red_tambien_se_reintenta(self):
        """El reintento solo atrapaba HTTPError. Una conexion cortada a la mitad
        tiraba la corrida entera: paso de verdad el 2026-10-20 con
        "SSL: UNEXPECTED_EOF_WHILE_READING" a media verificacion."""
        import ssl
        llamadas = []

        class Buena:
            def read(self_inner):
                return b'{"ok": true}'
            def __enter__(self_inner):
                return self_inner
            def __exit__(self_inner, *a):
                return False

        def falso(request, timeout=None):
            llamadas.append(1)
            if len(llamadas) == 1:
                raise urllib.error.URLError(ssl.SSLError("UNEXPECTED_EOF_WHILE_READING"))
            if len(llamadas) == 2:
                raise ConnectionResetError("la conexion se corto")
            return Buena()

        toast_payroll.urllib.request.urlopen = falso
        request = urllib.request.Request("https://ejemplo/x")
        self.assertEqual(self.client._abrir_con_reintento(request), {"ok": True})
        self.assertEqual(len(llamadas), 3, "no reintento las fallas de red")

    def test_una_caida_de_red_persistente_explica_que_paso(self):
        intentos = toast_payroll.ToastClient.RATE_LIMIT_INTENTOS
        def siempre_cae(request, timeout=None):
            raise urllib.error.URLError("sin conexion")
        toast_payroll.urllib.request.urlopen = siempre_cae
        with self.assertRaises(RuntimeError) as ctx:
            self.client._abrir_con_reintento(urllib.request.Request("https://ejemplo/x"))
        self.assertIn("No se pudo hablar con Toast", str(ctx.exception))
        self.assertEqual(len(self.esperas), intentos - 1)



class TestNombresDefinidos(unittest.TestCase):
    """Ningun modulo puede usar un nombre que no existe.

    La app desplegada se cayo con `NameError: cuadra` en app.py: la variable se
    usaba y nunca se asignaba. Los tests no lo vieron porque app.py es codigo de
    Streamlit a nivel de modulo, que ningun test importa, y la rama solo se
    alcanza despues de generar una nomina completa. pyflakes lo encuentra en un
    segundo, asi que ahora es parte de la suite.
    """

    def test_ningun_nombre_sin_definir(self):
        try:
            from pyflakes import api, messages, reporter
        except ImportError:
            self.skipTest("falta pyflakes; esta en requirements.txt")

        encontrados = []

        class Colector(reporter.Reporter):
            def __init__(self):
                super().__init__(io.StringIO(), io.StringIO())

            def flake(self, mensaje):
                if isinstance(mensaje, (messages.UndefinedName,
                                        messages.UndefinedLocal,
                                        messages.UndefinedExport)):
                    encontrados.append(
                        f"{os.path.basename(mensaje.filename)}:"
                        f"{mensaje.lineno} {mensaje.message % mensaje.message_args}")

            def unexpectedError(self, filename, msg):
                encontrados.append(f"{filename}: {msg}")

        raiz = os.path.dirname(os.path.abspath(__file__))
        colector = Colector()
        for nombre in sorted(os.listdir(raiz)):
            if nombre.endswith(".py"):
                api.checkPath(os.path.join(raiz, nombre), colector)

        self.assertEqual(encontrados, [], "nombres sin definir:\n  " +
                         "\n  ".join(encontrados))


class TestMapeoNoSePierde(unittest.TestCase):
    """Una confirmacion humana no puede ser perecedera.

    build_maps genera filas solo para quien TRABAJO en la ventana consultada, y
    al reescribir el archivo se perdia la fila de quien no aparecia. Medido:
    'Lopez, Eduardo' estaba activo en Toast con 13.54 h un periodo y 0.00 el
    siguiente, y su gusto_employee_id confirmado se borro solo. Al volver a
    trabajar sus horas se habrian ido a retenidos.
    """

    def _archivo(self, filas):
        import tempfile
        fd, ruta = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        with open(ruta, "w", newline="", encoding="utf-8") as h:
            w = csv.DictWriter(h, fieldnames=build_maps.EMPLOYEE_MAP_COLUMNS,
                               extrasaction="ignore")
            w.writeheader()
            for f in filas:
                w.writerow({c: f.get(c, "") for c in build_maps.EMPLOYEE_MAP_COLUMNS})
        self.addCleanup(lambda: os.path.exists(ruta) and os.unlink(ruta))
        return ruta

    def test_conserva_a_quien_no_trabajo_en_la_ventana(self):
        ruta = self._archivo([
            {"toast_guid": "g-trabajo", "toast_name": "Ejemplo, Uno",
             "gusto_employee_id": "aaa111"},
            {"toast_guid": "g-descanso", "toast_name": "Ejemplo, Dos",
             "gusto_employee_id": "bbb222"},
        ])
        # esta corrida solo propone al que trabajo
        filas = [{"toast_guid": "g-trabajo", "toast_name": "Ejemplo, Uno",
                  "gusto_employee_id": "", "accion": "CONFIRMAR"}]

        build_maps.merge_existing(ruta, filas, "toast_guid",
                                  ("gusto_employee_id", "gusto_name", "accion"),
                                  compare_field="toast_name")

        por_guid = {f["toast_guid"]: f for f in filas}
        self.assertIn("g-descanso", por_guid,
                      "se perdio la fila de quien no trabajo: su mapeo confirmado "
                      "desaparece y sus horas se iran a retenidos")
        self.assertEqual(por_guid["g-descanso"]["gusto_employee_id"], "bbb222")
        self.assertEqual(por_guid["g-trabajo"]["gusto_employee_id"], "aaa111")

    def test_no_revive_una_fila_sin_resolver(self):
        """Lo que nunca se confirmo no se arrastra: seria ruido permanente."""
        ruta = self._archivo([
            {"toast_guid": "g-pendiente", "toast_name": "Ejemplo, Tres",
             "gusto_employee_id": "", "accion": "CONFIRMAR"},
        ])
        filas = []
        build_maps.merge_existing(ruta, filas, "toast_guid",
                                  ("gusto_employee_id", "gusto_name", "accion"))
        self.assertEqual(filas, [], "arrastro una fila que nadie confirmo")

    def test_conserva_un_excluir(self):
        """Marcar algo como no-persona tambien es una decision humana."""
        ruta = self._archivo([
            {"toast_guid": "g-kds", "toast_name": "Sistema, Cuenta",
             "gusto_employee_id": "", "accion": "EXCLUIR"},
        ])
        filas = []
        build_maps.merge_existing(ruta, filas, "toast_guid",
                                  ("gusto_employee_id", "gusto_name", "accion"))
        self.assertEqual(len(filas), 1, "se perdio un EXCLUIR y la cuenta de "
                                        "sistema volveria a aparecer cada corrida")


class TestDisparadorDelMeal(unittest.TestCase):
    """El primer meal se dispara arriba de 6 h, como la app de auditoria.

    La app de auditoria de meal breaks es la fuente de registro: su
    waiver_limit_hours es 6.0 y su logica es `worked_hours > 6.0`. No hay
    concepto de waiver: es solo el umbral. Una version anterior de este archivo
    agregaba banderas de waiver que la app no tiene y pedia confirmarlas en cada
    corrida; esos tests se fueron con ellas.
    """

    @staticmethod
    def _turno(horas, con_meal=False):
        """Un turno de N horas, con o sin un meal de 32 min bien tomado."""
        inicio = "2026-09-10T16:00:00.000+0000"
        fin_h = 16 + int(horas)
        fin_m = int(round((horas % 1) * 60))
        fin = f"2026-09-10T{fin_h:02d}:{fin_m:02d}:00.000+0000"
        breaks = []
        if con_meal:
            breaks = [{
                "guid": "b1",
                "breakType": {"guid": sorted(toast_payroll.MEAL_BREAK_TYPE_GUIDS)[0]},
                # arranca a las 4 h, antes del fin de la quinta hora
                "inDate": "2026-09-10T20:00:00.000+0000",
                "outDate": "2026-09-10T20:32:00.000+0000",
                "paid": False, "missed": False, "waived": False, "deleted": False,
            }]
        return {
            "guid": "t1", "businessDate": 20260910, "deleted": False,
            "inDate": inicio, "outDate": fin,
            "regularHours": horas, "overtimeHours": 0.0,
            "hourlyWage": 18.0, "breaks": breaks,
            "employeeReference": {"guid": "e1"},
            "jobReference": {"guid": "j1"},
        }

    def test_cinco_horas_y_media_sin_descanso_no_es_violacion(self):
        """La app usa 6 h: la banda de 5 a 6 h no genera violacion."""
        a = toast_payroll.audit_time_entry(self._turno(5.5))
        self.assertEqual(a["violations"], [])

    def test_exactamente_seis_horas_no_es_violacion(self):
        """'> 6.0': a las 6 justas todavia no se debe, igual que la app."""
        a = toast_payroll.audit_time_entry(self._turno(6.0))
        self.assertEqual(a["violations"], [])

    def test_exactamente_cinco_horas_no_es_violacion(self):
        """'More than five hours': a las 5 justas todavia no se debe."""
        a = toast_payroll.audit_time_entry(self._turno(5.0))
        self.assertEqual(a["violations"], [])

    def test_seis_horas_y_media_sin_descanso_sigue_siendo_violacion(self):
        a = toast_payroll.audit_time_entry(self._turno(6.5))
        self.assertIn("Missed Meal Break", a["violations"])

    def test_con_descanso_a_tiempo_no_hay_violacion(self):
        a = toast_payroll.audit_time_entry(self._turno(5.5, con_meal=True))
        self.assertEqual(a["violations"], [])


class TestNoHayPagoDoble(unittest.TestCase):
    """Nadie puede estar en el CSV y en la lista de 'pagale aparte' a la vez.

    Una fila con accion=CONFIRMAR que SI traia gusto_employee_id se pagaba en el
    CSV y al mismo tiempo generaba el aviso 'RETENIDO ... no entra al CSV, hay
    que pagarle aparte'. Quien obedece el aviso paga dos veces. Y pagar con un
    mapeo que nadie confirmo es como el salario de una persona acaba en la
    cuenta de otra. Se llega a ese estado por la rama de merge_existing que
    detecta un cambio de nombre en Toast: pone CONFIRMAR sin limpiar el id.
    """

    def _mapa(self, filas):
        import tempfile
        fd, ruta = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        columnas = ["toast_guid", "toast_location", "toast_name",
                    "gusto_employee_id", "accion"]
        with open(ruta, "w", newline="", encoding="utf-8") as h:
            w = csv.DictWriter(h, fieldnames=columnas, extrasaction="ignore")
            w.writeheader()
            for f in filas:
                w.writerow({c: f.get(c, "") for c in columnas})
        self.addCleanup(lambda: os.path.exists(ruta) and os.unlink(ruta))
        return ruta

    def test_un_id_sin_confirmar_no_se_usa_para_pagar(self):
        ruta = self._mapa([{
            "toast_guid": "g1", "toast_location": "X", "toast_name": "Ejemplo, Uno",
            "gusto_employee_id": "aaa111", "accion": "CONFIRMAR"}])
        mapa = toast_payroll.load_employee_map(ruta)
        self.assertEqual(
            mapa["g1"]["gusto_employee_id"], "",
            "un id con accion=CONFIRMAR no debe servir para pagar: sus horas "
            "entrarian al CSV y a la vez se avisaria que se le pague aparte")
        self.assertTrue(mapa["g1"]["pendiente"])
        self.assertEqual(mapa["g1"]["gusto_employee_id_propuesto"], "aaa111",
                         "la propuesta se conserva para poder ofrecerla con un boton")

    def test_un_id_confirmado_si_se_usa(self):
        ruta = self._mapa([{
            "toast_guid": "g2", "toast_location": "X", "toast_name": "Ejemplo, Dos",
            "gusto_employee_id": "bbb222", "accion": ""}])
        mapa = toast_payroll.load_employee_map(ruta)
        self.assertEqual(mapa["g2"]["gusto_employee_id"], "bbb222")
        self.assertFalse(mapa["g2"]["pendiente"])

    def test_un_excluir_no_queda_pendiente(self):
        ruta = self._mapa([{
            "toast_guid": "g3", "toast_location": "X", "toast_name": "Sistema, Cuenta",
            "gusto_employee_id": "", "accion": "EXCLUIR"}])
        mapa = toast_payroll.load_employee_map(ruta)
        self.assertTrue(mapa["g3"]["excluir"])
        self.assertFalse(mapa["g3"]["pendiente"],
                         "un EXCLUIR no debe salir como pendiente de confirmar")


class TestNadaSePierdeEnRetenidos(unittest.TestCase):
    """Toda hora que entra sale al CSV o a retenidos, en los casos raros.

    Estos escenarios no existen en la cuenta como esta hoy, asi que los tests
    contra datos reales pasaban aunque los bugs estuvieran ahi. Se fabrican con
    toast_falso para no esperar a que le paguen mal a alguien.
    """

    INICIO, FIN = date(2026, 9, 5), date(2026, 9, 18)
    DIAS = ("2026-09-07", "2026-09-08", "2026-09-09")

    def setUp(self):
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)

    def test_una_persona_con_un_registro_por_sucursal_sin_mapear(self):
        """hours_by_name ASIGNABA en vez de acumular, y pending era un set de
        nombres: los dos registros se llaman igual, colapsaban en uno y las
        horas del segundo desaparecian del cuadre."""
        tel = "6195550101"
        a = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Dalia", telefono=tel)
        b = self.esc.empleado("National City", "Ejemplo", "Dalia", telefono=tel)
        for dia in self.DIAS:
            self.esc.turno(a, dia, horas=8.0, con_meal=True)
            self.esc.turno(b, dia, horas=6.0, con_meal=True)

        r = self.esc.correr(self.INICIO, self.FIN)

        self.assertAlmostEqual(toast_falso.hueco_de_horas(r), 0.0, places=2,
                               msg="horas sin explicar: alguna se perdio entre "
                                   "los dos registros de la misma persona")
        self.assertAlmostEqual(r["hours_held"], 42.0, places=2,
                               msg="deben quedar retenidas las 24 h de una "
                                   "sucursal MAS las 18 h de la otra")
        sucursales = {h.get("sucursal") for h in r["held_back"] if h["horas"] > 0}
        self.assertEqual(sucursales, {"Gaslamp Quarter", "National City"},
                         "cada registro necesita su propia fila: si no, quien "
                         "paga a mano no sabe que son dos sucursales")

    def test_un_id_de_gusto_que_no_esta_en_ningun_template(self):
        """Caso que NINGUN aviso nombraba: la persona tiene id de Gusto, el id
        no aparece en el template, sus horas se borraban del CSV y no entraban
        a retenidos. Pasa con quien sigue fichando despues de salir de Gusto."""
        quien = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Eliseo",
                                  gusto_id="zzz999", en_template=False)
        for dia in self.DIAS:
            self.esc.turno(quien, dia, horas=8.0, con_meal=True)

        r = self.esc.correr(self.INICIO, self.FIN)

        self.assertAlmostEqual(toast_falso.hueco_de_horas(r), 0.0, places=2,
                               msg="24 h desaparecieron: ni al CSV ni a retenidos")
        self.assertAlmostEqual(r["hours_held"], 24.0, places=2)
        self.assertTrue(
            any("zzz999" in a["texto"] for a in r["avisos"]),
            "ningun aviso nombra el id que no esta en el template, asi que "
            "quien opera no tiene con que actuar")

    def test_el_cuadre_mide_lo_que_se_escribe_no_las_celdas(self):
        """Un job cuyo title no esta entre los de la persona: la celda
        sobrevivia, el CSV salia sin esas horas y el cuadre decia +0.00."""
        quien = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Fabiola",
                                  gusto_id="yyy888")
        # un segundo renglon para que tenga DOS titles y caiga en el `else`
        self.esc.renglon_de_gusto("Gaslamp Quarter", "Ejemplo", "Fabiola",
                                  "yyy888", job="Lead")
        for dia in self.DIAS:
            self.esc.turno(quien, dia, horas=8.0, job="Dishwasher", con_meal=True)

        r = self.esc.correr(self.INICIO, self.FIN)

        self.assertAlmostEqual(
            r["hours_placed"], toast_falso.horas_escritas(r), places=2,
            msg="'al CSV' no coincide con lo escrito: el cuadre esta mintiendo")
        self.assertAlmostEqual(toast_falso.hueco_de_horas(r), 0.0, places=2)
        self.assertAlmostEqual(r["hours_held"], 24.0, places=2,
                               msg="esas 24 h no salen en el CSV, asi que tienen "
                                   "que quedar en retenidos para pagarlas aparte")
    def test_un_job_sin_mapear_no_tira_las_horas(self):
        """Dos `continue` tiraban las horas al vacio: ni al CSV, ni a retenidos,
        ni al hueco. El aviso de la persona salia diciendo 'con 0.00 h', que es
        lo que delataba el bug. Pasa con un job nuevo en Toast sin mapear."""
        self.esc.mapear_jobs = False
        quien = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Gael",
                                  gusto_id="xxx777")
        self.esc.renglon_de_gusto("Gaslamp Quarter", "Ejemplo", "Gael",
                                  "xxx777", job="Lead")
        for dia in self.DIAS:
            self.esc.turno(quien, dia, horas=8.0, job="PuestoNuevo", con_meal=True)

        r = self.esc.correr(self.INICIO, self.FIN)

        self.assertAlmostEqual(toast_falso.hueco_de_horas(r), 0.0, places=2,
                               msg="24 h tiradas al vacio por un job sin mapear")
        self.assertAlmostEqual(r["hours_held"], 24.0, places=2)
        avisos_con_horas = [a for a in r["avisos"]
                            if "RETENIDO" in a["texto"] and "0.00 h" in a["texto"]]
        self.assertEqual(avisos_con_horas, [],
                         "un aviso de RETENIDO con 0.00 h significa que las "
                         "horas se perdieron antes de contarse")
    def test_el_overtime_no_se_mete_en_las_celdas_que_sobreviven(self):
        """El split de regular/OT/DT es de la jornada COMPLETA. Prorratearlo
        sobre las celdas que sobreviven metia el OT de las horas descartadas en
        las que si quedaron: una jornada de 12 h salia como 12 h en una celda de
        4, y las 8 descartadas ademas iban a retenidos. Daba cuadre NEGATIVO,
        que es como se delato en el periodo 2026-07-25/08-07 (-3.92 h)."""
        # Taquero SI esta mapeado; PuestoNuevo no.
        self.esc.jobs_sin_mapear = {"PuestoNuevo"}
        quien = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Hilda",
                                  gusto_id="www666")
        # dos puestos en Gusto, para que el job sin mapear no se pueda adivinar
        self.esc.renglon_de_gusto("Gaslamp Quarter", "Ejemplo", "Hilda",
                                  "www666", job="Lead")
        # el mismo dia: 4 h en un puesto que SI tiene renglon y 8 en uno que no
        self.esc.turno(quien, "2026-09-07", horas=4.0, job="Taquero")
        self.esc.turno(quien, "2026-09-07", horas=8.0, job="PuestoNuevo")

        r = self.esc.correr(self.INICIO, self.FIN)

        self.assertAlmostEqual(
            toast_falso.hueco_de_horas(r), 0.0, places=2,
            msg="cuadre negativo: el OT de las horas descartadas se metio en "
                "las celdas que sobrevivieron")
        self.assertLessEqual(
            toast_falso.horas_escritas(r), 4.01,
            msg="el CSV no puede llevar mas de las 4 h cuyo puesto si tiene "
                "renglon; lo demas va a retenidos")
        self.assertAlmostEqual(r["hours_held"], 8.0, places=2)




class TestAlineadoConLaAppDeAuditoria(unittest.TestCase):
    """Los meal violations salen de la app de auditoria, no de mi lectura.

    Esa app es la fuente con la que se capturan hoy. Fijar sus parametros aqui
    evita que alguien los "mejore" y la nomina deje de reproducir lo que ya se
    revisa. Verificado contra el periodo que Tany hizo a mano
    (2026-07-25/08-07): National City da 17 de 17, 11 de 11 personas iguales.
    """

    def test_los_parametros_son_los_de_la_app(self):
        self.assertEqual(toast_payroll.FIRST_MEAL_WAIVER_CEILING_HOURS, 6.0,
                         "waiver_limit_hours de la app")
        self.assertEqual(toast_payroll.MEAL_DEADLINE_HOURS, 5.0,
                         "meal_deadline_hours de la app")
        self.assertEqual(toast_payroll.SECOND_MEAL_TRIGGER_HOURS, 12.0,
                         "second_meal_limit_hours de la app; la ley pide 10, "
                         "asi que este valor es mas permisivo a proposito")
        self.assertEqual(toast_payroll.SECOND_MEAL_DEADLINE_HOURS, 10.0,
                         "second_meal_deadline_hours de la app")
        self.assertEqual(toast_payroll.MIN_BREAK_MINUTES, 30)

    def test_dispara_con_las_horas_pagables(self):
        """La app usa worked_hours = regularHours + overtimeHours."""
        turno = {
            "guid": "t", "businessDate": 20260910, "deleted": False,
            "inDate": "2026-09-10T16:00:00.000+0000",
            "outDate": "2026-09-10T23:00:00.000+0000",   # 7 h en el local
            "regularHours": 6.5, "overtimeHours": 0.0,   # 6.5 h pagables
            "hourlyWage": 18.0, "breaks": [],
            "employeeReference": {"guid": "e"}, "jobReference": {"guid": "j"},
        }
        a = toast_payroll.audit_time_entry(turno)
        self.assertAlmostEqual(a["payable_hours"], 6.5, places=2)
        self.assertIn("Missed Meal Break", a["violations"],
                      "6.5 h pagables pasan el techo de 6 h: debe violacion")

    def test_el_segundo_meal_no_dispara_entre_10_y_12(self):
        """Con el parametro de la app, la banda de 10 a 12 h no pide 2do meal."""
        turno = {
            "guid": "t", "businessDate": 20260910, "deleted": False,
            "inDate": "2026-09-10T14:00:00.000+0000",
            "outDate": "2026-09-10T01:00:00.000+0000",
            "regularHours": 11.0, "overtimeHours": 0.0,
            "hourlyWage": 18.0,
            "breaks": [{
                "guid": "b", "breakType": {"guid": sorted(toast_payroll.MEAL_BREAK_TYPE_GUIDS)[0]},
                "inDate": "2026-09-10T18:00:00.000+0000",
                "outDate": "2026-09-10T18:32:00.000+0000",
                "paid": False, "missed": False, "waived": False, "deleted": False,
            }],
            "employeeReference": {"guid": "e"}, "jobReference": {"guid": "j"},
        }
        a = toast_payroll.audit_time_entry(turno)
        self.assertAlmostEqual(a["payable_hours"], 11.0, places=2)
        self.assertNotIn("Missing 2nd Meal", a["violations"],
                         "11 h no pasan el umbral de 12 h de la app. La ley "
                         "pide el 2do meal arriba de 10 h: si eso se corrige, "
                         "hay que cambiar SECOND_MEAL_TRIGGER_HOURS a proposito")


class TestEfectivoPorPuesto(unittest.TestCase):
    """El efectivo solo va a ciertos puestos, y si cae en otro se dice.

    En Plaza Bonita lo reciben Server, Bartender y Host; en Gaslamp ninguno.
    Medido en dos periodos: en Bonita solo Server trae efectivo ($79.55 y
    $73.00) y en Gaslamp nadie. La herramienta NO mueve el dinero — el reporte
    manda — pero avisa cuando el efectivo aparece donde no se espera.
    """

    INICIO, FIN = date(2026, 9, 5), date(2026, 9, 18)
    def setUp(self):
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)

    @staticmethod
    def _reporte(nombre, job, efectivo, cheque=0.0):
        """Como lo deja load_tip_report, que normaliza el CSV del reporte."""
        return [{"employee": nombre, "job": job, "hours": 24.0,
                 "cash": efectivo, "non_cash": cheque, "gratuity": 0.0}]

    def test_la_regla_esta_escrita_y_es_la_del_negocio(self):
        regla = gusto_export.PUESTOS_CON_EFECTIVO
        self.assertEqual(regla["tacos-franc-bonita-llc"],
                         {"server", "bartender", "host"})
        self.assertEqual(regla["tacos-franc-gaslamp-llc"], set())

    def _taquero_de_bonita_con_efectivo(self):
        quien = self.esc.empleado("National City", "Ejemplo", "Ignacio",
                                  gusto_id="t00001")
        for dia in ("2026-09-07", "2026-09-08", "2026-09-09"):
            self.esc.turno(quien, dia, horas=8.0, job="Taquero", con_meal=True)

        r = self.esc.correr(self.INICIO, self.FIN, tip_reports={
            "tacos-franc-bonita-llc": self._reporte("Ignacio Ejemplo", "Taquero", 45.00)})

        avisos = [a for a in r["avisos"]
                  if a["tipo"] == "efectivo_en_puesto_inesperado"]
        self.assertEqual(len(avisos), 1,
                         "un Taquero de Bonita con efectivo tiene que avisar")
        self.assertIn("45.00", avisos[0]["texto"])
        self.assertIn("Taquero", avisos[0]["texto"])
        return r, avisos[0]

    def test_avisa_si_el_efectivo_cae_en_un_taquero_de_bonita(self):
        r, aviso = self._taquero_de_bonita_con_efectivo()
        # y el monto NO se mueve: se queda en el Taquero, tal como lo trae el
        # reporte. En Bonita va a la lista de lo que se captura a mano.
        self.assertEqual(
            [(t["puesto"], t["efectivo"]) for t in r["tips_a_mano_por_renglon"]],
            [("Taquero (Primary)", 45.00)],
            "la herramienta no debe reasignar el efectivo: el reporte es la fuente")
        self.assertIn("se capturan a mano", aviso["texto"])

    def test_donde_los_tips_van_al_archivo_el_efectivo_va_tal_cual(self):
        """Si Bonita dejara de capturarlos a mano, el efectivo va al CSV sin moverse."""
        self.addCleanup(setattr, gusto_export, "TIPS_A_MANO", gusto_export.TIPS_A_MANO)
        gusto_export.TIPS_A_MANO = set()
        r, aviso = self._taquero_de_bonita_con_efectivo()
        filas = r["by_company"]["tacos-franc-bonita-llc"]
        efectivo = sum(float(f["cash_tips"] or 0) for f in filas)
        self.assertAlmostEqual(efectivo, 45.00, places=2,
                               msg="la herramienta no debe reasignar el efectivo: "
                                   "el reporte es la fuente")
        self.assertIn("va al CSV tal como lo trae el reporte", aviso["texto"])
        self.assertEqual(r["tips_a_mano_por_renglon"], [])

    def test_no_avisa_si_el_efectivo_cae_en_un_server_de_bonita(self):
        quien = self.esc.empleado("National City", "Ejemplo", "Julia",
                                  gusto_id="t00002", job="Server")
        for dia in ("2026-09-07", "2026-09-08"):
            self.esc.turno(quien, dia, horas=8.0, job="Server", con_meal=True)

        r = self.esc.correr(self.INICIO, self.FIN, tip_reports={
            "tacos-franc-bonita-llc": self._reporte("Julia Ejemplo", "Server", 73.00)})

        self.assertEqual(
            [a for a in r["avisos"] if a["tipo"] == "efectivo_en_puesto_inesperado"],
            [], "Server SI recibe efectivo en Bonita: no debe avisar")


class TestElDiagnosticoMideElPeriodo(unittest.TestCase):
    """Los numeros por sucursal tienen que ser del PERIODO, no de 21 dias.

    `audited` arranca 7 dias antes del periodo para poder ver rachas de 7 dias
    consecutivos que empiezan afuera. El diagnostico reportaba todo eso como si
    fuera del periodo: en una corrida real del 2026-10-03/16 las horas por
    sucursal sumaban 5,805 mientras el cierre decia 3,789, y la tabla mostraba
    47 "Missed Meal Break" mientras el aviso de la MISMA corrida decia 32. Dos
    numeros distintos para lo mismo, en la misma pantalla, es como se pierde la
    confianza en una herramienta que nadie puede verificar a mano.
    """

    INICIO, FIN = date(2026, 9, 5), date(2026, 9, 18)

    def setUp(self):
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)

    def test_las_horas_por_sucursal_suman_lo_que_entro(self):
        quien = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Karla",
                                  gusto_id="d00001")
        # un turno DENTRO del periodo y otro en los 7 dias de contexto previo
        self.esc.turno(quien, "2026-09-07", horas=8.0, con_meal=True)
        self.esc.turno(quien, "2026-09-02", horas=8.0, con_meal=True)

        r = self.esc.correr(self.INICIO, self.FIN)

        suma = sum(s["horas_pagables"]
                   for s in r["diagnostico"]["por_sucursal"].values())
        self.assertAlmostEqual(
            suma, r["hours_reported"], places=2,
            msg="las horas por sucursal no suman lo que el cierre dice que "
                "entro: el diagnostico esta midiendo otra ventana")
        self.assertAlmostEqual(suma, 8.0, places=2,
                               msg="el turno del 2 de septiembre es contexto "
                                   "previo; no debe contarse en el periodo")

    def test_los_turnos_contados_son_los_del_periodo(self):
        quien = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Lucia",
                                  gusto_id="d00002")
        for dia in ("2026-09-07", "2026-09-08"):
            self.esc.turno(quien, dia, horas=8.0, con_meal=True)
        for dia in ("2026-09-01", "2026-09-02", "2026-09-03"):
            self.esc.turno(quien, dia, horas=8.0, con_meal=True)

        r = self.esc.correr(self.INICIO, self.FIN)
        gaslamp = r["diagnostico"]["por_sucursal"]["Gaslamp Quarter"]
        self.assertEqual(gaslamp["turnos"], 2,
                         "solo 2 de los 5 turnos caen en el periodo")













class TestReporteDeLaSucursalCorrecta(unittest.TestCase):
    """Cada reporte de tips tiene que ser de la sucursal donde se usa.

    Toast baja el reporte con el MISMO nombre de archivo para las dos
    sucursales —el navegador solo le agrega "(1)" al segundo—, asi que no se
    distinguen por el nombre. En una corrida real del 2026-10-03/16 se subieron
    cruzados. La herramienta lo detuvo ($26,696.21 sin explicar) pero levanto 157
    avisos sin decir nunca la causa. Cada reporte trae la gente de su sucursal:
    100% de coincidencia con la propia contra 9-31% con la otra.
    """

    PLANTILLAS = {
        "National City": {frozenset({"ana", "ejemplo"}), frozenset({"beto", "ejemplo"}),
                          frozenset({"ciro", "ejemplo"}), frozenset({"dora", "ejemplo"})},
        "Gaslamp Quarter": {frozenset({"elsa", "prueba"}), frozenset({"fito", "prueba"}),
                            frozenset({"gema", "prueba"}), frozenset({"dora", "ejemplo"})},
    }

    @staticmethod
    def _filas(*nombres):
        return [{"employee": n} for n in nombres]

    def test_reconoce_de_que_sucursal_es_cada_reporte(self):
        nc = self._filas("Ana Ejemplo", "Beto Ejemplo", "Ciro Ejemplo")
        gl = self._filas("Elsa Prueba", "Fito Prueba", "Gema Prueba")
        self.assertEqual(gusto_export.sucursal_mas_probable(
            gusto_export.coincidencia_por_sucursal(nc, self.PLANTILLAS)), "National City")
        self.assertEqual(gusto_export.sucursal_mas_probable(
            gusto_export.coincidencia_por_sucursal(gl, self.PLANTILLAS)), "Gaslamp Quarter")

    def test_quien_trabaja_en_las_dos_no_confunde(self):
        """Dora esta en las dos plantillas, como Alexa o Benjamin en la realidad."""
        nc = self._filas("Ana Ejemplo", "Beto Ejemplo", "Dora Ejemplo")
        coin = gusto_export.coincidencia_por_sucursal(nc, self.PLANTILLAS)
        self.assertEqual(gusto_export.sucursal_mas_probable(coin), "National City")

    def test_no_adivina_si_no_hay_ganador_claro(self):
        mezcla = self._filas("Ana Ejemplo", "Elsa Prueba")
        coin = gusto_export.coincidencia_por_sucursal(mezcla, self.PLANTILLAS)
        self.assertEqual(gusto_export.sucursal_mas_probable(coin), "",
                         "con 50/50 no debe elegir: mejor pedir que lo revisen")

    def test_ignora_las_cuentas_de_sistema(self):
        nc = self._filas("Ana Ejemplo", "Beto Ejemplo", "Online Ordering")
        coin = gusto_export.coincidencia_por_sucursal(nc, self.PLANTILLAS)
        self.assertAlmostEqual(coin["National City"], 1.0,
                               msg="Online Ordering no es de ninguna plantilla y no "
                                   "debe bajar la coincidencia")

    def test_detecta_un_reporte_subido_en_la_casilla_equivocada(self):
        nc = self._filas("Ana Ejemplo", "Beto Ejemplo", "Ciro Ejemplo")
        coin = gusto_export.coincidencia_por_sucursal(nc, self.PLANTILLAS)
        self.assertEqual(gusto_export.sucursal_real_del_reporte("Gaslamp Quarter", coin),
                         "National City")
        self.assertEqual(gusto_export.sucursal_real_del_reporte("National City", coin), "")


class TestReportesCruzadosEnElMotor(unittest.TestCase):
    """Con el motor completo: cruzados, una linea; no 157 avisos."""

    INICIO, FIN = date(2026, 9, 5), date(2026, 9, 18)

    def setUp(self):
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)
        self.nc = [self.esc.empleado("National City", "Ejemplo", n, gusto_id=f"n{i:05d}")
                   for i, n in enumerate(("Ana", "Beto", "Ciro", "Dora"))]
        self.gl = [self.esc.empleado("Gaslamp Quarter", "Prueba", n, gusto_id=f"g{i:05d}")
                   for i, n in enumerate(("Elsa", "Fito", "Gema", "Hugo"))]
        for g in self.nc + self.gl:
            self.esc.turno(g, "2026-09-07", horas=8.0, con_meal=True)

    @staticmethod
    def _reporte(apellido, nombres):
        return [{"employee": f"{n} {apellido}", "job": "Taquero", "hours": 8.0,
                 "cash": 0.0, "non_cash": 100.0, "gratuity": 0.0} for n in nombres]

    def test_bien_puestos_no_bloquea(self):
        r = self.esc.correr(self.INICIO, self.FIN, tip_reports={
            "tacos-franc-bonita-llc": self._reporte("Ejemplo", ("Ana", "Beto", "Ciro", "Dora")),
            "tacos-franc-gaslamp-llc": self._reporte("Prueba", ("Elsa", "Fito", "Gema", "Hugo"))})
        self.assertEqual([a for a in r["avisos"] if a["tipo"] == "reporte_de_otra_sucursal"], [])

    def test_cruzados_dice_al_reves_en_una_linea(self):
        r = self.esc.correr(self.INICIO, self.FIN, tip_reports={
            "tacos-franc-bonita-llc": self._reporte("Prueba", ("Elsa", "Fito", "Gema", "Hugo")),
            "tacos-franc-gaslamp-llc": self._reporte("Ejemplo", ("Ana", "Beto", "Ciro", "Dora"))})
        cruce = [a for a in r["avisos"] if a["tipo"] == "reporte_de_otra_sucursal"]
        self.assertEqual(len(cruce), 1, "dos reportes cruzados son UN mensaje, no dos")
        self.assertIn("AL REVES", cruce[0]["texto"])
        self.assertEqual(cruce[0]["nivel"], "bloquea")
        # y sin la avalancha de avisos persona por persona
        ruido = [a for a in r["avisos"] if a["tipo"] == "tips_sin_ubicar"]
        self.assertEqual(ruido, [], "los reportes equivocados no deben procesarse")



class TestUnaSolaSucursal(unittest.TestCase):
    """Con el reporte de una sola sucursal se genera esa, y nada mas esa.

    Esperar los dos reportes para generar cualquiera atoraba la nomina. Pero la
    otra sucursal NO sale con los tips en blanco: ese archivo se veria completo
    y, subido a Gusto, esa gente cobraria la quincena sin sus tips.
    """

    INICIO, FIN = date(2026, 9, 5), date(2026, 9, 18)
    BONITA, GASLAMP = "tacos-franc-bonita-llc", "tacos-franc-gaslamp-llc"

    def setUp(self):
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)
        nc = [self.esc.empleado("National City", "Ejemplo", n, gusto_id=f"n{i:05d}")
              for i, n in enumerate(("Ana", "Beto", "Ciro"))]
        gl = [self.esc.empleado("Gaslamp Quarter", "Prueba", n, gusto_id=f"g{i:05d}")
              for i, n in enumerate(("Elsa", "Fito", "Gema"))]
        for g in nc:
            self.esc.turno(g, "2026-09-07", horas=8.0, con_meal=True)
        for g in gl:
            self.esc.turno(g, "2026-09-08", horas=6.0, con_meal=True)

    @staticmethod
    def _reporte(apellido, nombres):
        return [{"employee": f"{n} {apellido}", "job": "Taquero", "hours": 8.0,
                 "cash": 0.0, "non_cash": 100.0, "gratuity": 0.0} for n in nombres]

    @staticmethod
    def _bloqueos(r, tipo):
        return [a for a in r["avisos"] if a["tipo"] == tipo and a["nivel"] == "bloquea"]

    def test_con_un_reporte_sale_solo_esa_empresa(self):
        r = self.esc.correr(self.INICIO, self.FIN, companias={self.BONITA}, tip_reports={
            self.BONITA: self._reporte("Ejemplo", ("Ana", "Beto", "Ciro"))})
        self.assertEqual(set(r["by_company"]), {self.BONITA},
                         "Gaslamp no tiene reporte: no debe salir su archivo")
        self.assertEqual(r["companias_sin_procesar"], [self.GASLAMP])
        self.assertAlmostEqual(r["hours_reported"], 24.0, places=2,
                               msg="el cuadre debe medir solo las horas de Bonita")
        self.assertAlmostEqual(toast_falso.hueco_de_horas(r), 0.0, places=2)
        # Los tips de Bonita se capturan a mano: no van al CSV, pero cuentan.
        self.assertAlmostEqual(r["tips_placed"] + r["tips_a_mano"], 300.0, places=2)
        self.assertEqual(r["problems"], [])

    def test_esa_empresa_sale_igual_que_generando_las_dos(self):
        """Generar una sola no cambia ni un renglon de esa empresa."""
        reportes = {self.BONITA: self._reporte("Ejemplo", ("Ana", "Beto", "Ciro")),
                    self.GASLAMP: self._reporte("Prueba", ("Elsa", "Fito", "Gema"))}
        ambas = self.esc.correr(self.INICIO, self.FIN, tip_reports=reportes)
        sola = self.esc.correr(self.INICIO, self.FIN, companias={self.GASLAMP},
                               tip_reports={self.GASLAMP: reportes[self.GASLAMP]})
        self.assertEqual(ambas["companias_sin_procesar"], [])
        self.assertEqual(set(ambas["by_company"]), {self.BONITA, self.GASLAMP})
        self.assertEqual(sola["by_company"][self.GASLAMP], ambas["by_company"][self.GASLAMP])

    def _doble(self, confirmada):
        """La misma persona con un registro en cada sucursal."""
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        a = esc.empleado("National City", "Doble", "Irma", gusto_id="n00009",
                         person_key="p-irma", confirmada=confirmada)
        b = esc.empleado("Gaslamp Quarter", "Doble", "Irma", gusto_id="g00009",
                         person_key="p-irma", confirmada=confirmada)
        esc.turno(a, "2026-09-07", horas=8.0, con_meal=True)
        esc.turno(b, "2026-09-08", horas=8.0, con_meal=True)
        return esc

    def test_quien_esta_confirmado_en_las_dos_pide_los_dos_reportes(self):
        """Su overtime se mide con las horas de las dos; con una le saldria menos."""
        esc = self._doble("si")
        r = esc.correr(self.INICIO, self.FIN, companias={self.BONITA}, tip_reports={
            self.BONITA: self._reporte("Doble", ("Irma",))})
        candado = self._bloqueos(r, "persona_en_empresa_sin_procesar")
        self.assertEqual(len(candado), 1)
        self.assertIn("Gaslamp Quarter", candado[0]["texto"])

        r = esc.correr(self.INICIO, self.FIN, tip_reports={
            self.BONITA: self._reporte("Doble", ("Irma",)),
            self.GASLAMP: self._reporte("Doble", ("Irma",))})
        self.assertEqual(self._bloqueos(r, "persona_en_empresa_sin_procesar"), [],
                         "con los dos reportes ya no hay nada que pedir")

    def test_sin_confirmar_no_hay_candado(self):
        """Sin confirmar, sus horas no se suman entre empresas: una sola sirve."""
        esc = self._doble("CONFIRMAR")
        r = esc.correr(self.INICIO, self.FIN, companias={self.BONITA}, tip_reports={
            self.BONITA: self._reporte("Doble", ("Irma",))})
        self.assertEqual(self._bloqueos(r, "persona_en_empresa_sin_procesar"), [])

    def test_un_reporte_de_la_otra_sucursal_se_detecta_aunque_sea_el_unico(self):
        """Con una sola plantilla la propia siempre gana: hay que comparar con las dos."""
        r = self.esc.correr(self.INICIO, self.FIN, companias={self.BONITA}, tip_reports={
            self.BONITA: self._reporte("Prueba", ("Elsa", "Fito", "Gema"))})
        ajeno = self._bloqueos(r, "reporte_de_otra_sucursal")
        self.assertEqual(len(ajeno), 1)
        self.assertIn("Gaslamp Quarter", ajeno[0]["texto"])

    def test_la_sucursal_sin_empresa_se_sigue_revisando(self):
        """Una sucursal sin empresa de Gusto se revisa aunque se genere solo una."""
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        esc.sucursal_sin_empresa("Sucursal Nueva")
        ana = esc.empleado("National City", "Ejemplo", "Ana", gusto_id="n00001")
        esc.turno(ana, "2026-09-07", horas=8.0, con_meal=True)
        nuevo = esc.empleado("Sucursal Nueva", "Nuevo", "Remo")
        esc.turno(nuevo, "2026-09-07", horas=5.0)
        r = esc.correr(self.INICIO, self.FIN, companias={self.BONITA}, tip_reports={
            self.BONITA: self._reporte("Ejemplo", ("Ana",))})
        self.assertIn("sucursal_sin_empresa_con_horas", {a["tipo"] for a in r["avisos"]})


class TestLaPrimaNoSePierde(unittest.TestCase):
    """Toda la prima detectada sale al CSV o a retenidos, igual que las horas.

    Antes, la de quien no entra al CSV se calculaba y se tiraba: la lista de
    retenidos solo decia horas y tips, el aviso de descansos aseguraba que "la
    prima ya va en el CSV", y como la prima no es parte de las horas, el cuadre
    no la veia. Quien le pagaba a mano no tenia de donde saber que se le debia.
    """

    INICIO, FIN = date(2026, 9, 5), date(2026, 9, 18)

    def setUp(self):
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)
        # Alguien que si entra al CSV, con una violacion (7 h sin meal).
        ana = self.esc.empleado("National City", "Ejemplo", "Ana", gusto_id="n00001")
        self.esc.turno(ana, "2026-09-07", horas=7.0)

    @staticmethod
    def _hueco(r):
        return r["premium_reported"] - r["premium_placed"] - r["premium_held"]

    def _sin_candado(self, r):
        self.assertEqual([a for a in r["avisos"] if a["tipo"] == "cuadre_prima"], [])

    def test_la_de_quien_si_entra_va_en_el_csv(self):
        r = self.esc.correr(self.INICIO, self.FIN)
        self.assertAlmostEqual(r["premium_reported"], 1.0, places=2)
        self.assertAlmostEqual(r["premium_placed"], 1.0, places=2)
        self.assertAlmostEqual(r["premium_held"], 0.0, places=2)
        self._sin_candado(r)

    def test_la_de_quien_no_tiene_alta_sale_en_retenidos(self):
        rita = self.esc.empleado("National City", "Sinalta", "Rita")
        self.esc.turno(rita, "2026-09-08", horas=7.0)     # 1er meal
        self.esc.turno(rita, "2026-09-09", horas=13.0)    # 1er y 2do meal
        r = self.esc.correr(self.INICIO, self.FIN)
        suya = [h for h in r["held_back"] if h["nombre"].startswith("Sinalta")]
        self.assertEqual(len(suya), 1)
        self.assertAlmostEqual(suya[0]["prima"], 3.0, places=2,
                               msg="la prima de quien no tiene alta se perdio")
        self.assertAlmostEqual(r["premium_placed"], 1.0, places=2, msg="solo la de Ana")
        self.assertAlmostEqual(self._hueco(r), 0.0, places=2)
        self._sin_candado(r)
        self.assertRegex(gusto_export.formatear_diagnostico(r, self.INICIO, self.FIN),
                         r"prima\s+3\.00 h", "el diagnostico no dice la prima retenida")
        self.assertTrue(any("3.00 h de prima" in a["texto"] for a in r["avisos"]
                            if a["tipo"] == "retenido_sin_alta"),
                        "el aviso de retenido no dice la prima")

    def test_la_de_un_id_que_no_esta_en_el_template_sale_en_retenidos(self):
        quien = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Eliseo",
                                  gusto_id="zzz999", en_template=False)
        self.esc.turno(quien, "2026-09-08", horas=7.0)
        r = self.esc.correr(self.INICIO, self.FIN)
        suya = [h for h in r["held_back"] if "zzz999" in h["motivo"]]
        self.assertEqual(len(suya), 1)
        self.assertAlmostEqual(suya[0]["prima"], 1.0, places=2)
        self.assertAlmostEqual(self._hueco(r), 0.0, places=2)
        self._sin_candado(r)

    def test_quien_esta_en_dos_empresas_la_cobra_una_sola_vez(self):
        """Decidida por registro de Toast, una persona confirmada en las dos
        empresas y sin horas colocadas en ninguna cobraba la prima en LAS DOS:
        cada registro se elegia a si mismo por defecto."""
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        esc.jobs_sin_mapear = {"Raro"}
        a = esc.empleado("National City", "Doble", "Irma", gusto_id="n00009",
                         person_key="p-irma", confirmada="si")
        b = esc.empleado("Gaslamp Quarter", "Doble", "Irma", gusto_id="g00009",
                         person_key="p-irma", confirmada="si")
        # Dos puestos en cada empresa: un job sin mapeo no tiene a donde ir.
        esc.renglon_de_gusto("National City", "Doble", "Irma", "n00009", job="Prep")
        esc.renglon_de_gusto("Gaslamp Quarter", "Doble", "Irma", "g00009", job="Prep")
        esc.turno(a, "2026-09-07", horas=7.0, job="Raro")
        esc.turno(b, "2026-09-08", horas=7.0, job="Raro")
        r = esc.correr(self.INICIO, self.FIN)
        self.assertAlmostEqual(r["premium_reported"], 2.0, places=2)
        por_empresa = {c: sum(float(f["missed_break_hours"] or 0) for f in filas)
                       for c, filas in r["by_company"].items()}
        self.assertAlmostEqual(sum(por_empresa.values()), 2.0, places=2,
                               msg=f"la prima se pago mas de una vez: {por_empresa}")
        self.assertEqual(sum(1 for v in por_empresa.values() if v > 0), 1,
                         "la prima de una persona va en UNA empresa")
        self.assertAlmostEqual(self._hueco(r), 0.0, places=2)

    def test_si_la_prima_no_cierra_bloquea(self):
        """El mismo id en el template de las dos empresas: la prima se escribe en
        los dos renglones primarios. Ningun otro cuadre lo ve; este lo detiene."""
        self.esc.renglon_de_gusto("Gaslamp Quarter", "Ejemplo", "Ana", "n00001",
                                  primario=True)
        r = self.esc.correr(self.INICIO, self.FIN)
        self.assertAlmostEqual(r["premium_reported"], 1.0, places=2)
        self.assertAlmostEqual(r["premium_placed"], 2.0, places=2)
        candado = [a for a in r["avisos"] if a["tipo"] == "cuadre_prima"]
        self.assertEqual([a["nivel"] for a in candado], ["bloquea"])
        self.assertEqual(candado[0]["grupo"], "cuadre")
        self.assertIn(candado[0]["texto"], r["problems"])

    def test_un_retenido_con_prima_y_sin_horas_no_se_borra(self):
        """Un turno cerrado con regularHours en 0 dispara la violacion por el
        tiempo trabajado: la persona queda con 0 h y con prima. La limpieza de
        retenidos tira a quien no tiene horas ni tips, y no debe tirar su prima."""
        rita = self.esc.empleado("National City", "Sinalta", "Rita")
        self.esc.turno(rita, "2026-09-08", horas=7.0)["regularHours"] = 0.0
        r = self.esc.correr(self.INICIO, self.FIN)
        suya = [h for h in r["held_back"] if h["nombre"].startswith("Sinalta")]
        self.assertEqual(len(suya), 1)
        self.assertAlmostEqual(suya[0]["horas"], 0.0, places=2)
        self.assertAlmostEqual(suya[0]["prima"], 1.0, places=2)
        self.assertAlmostEqual(self._hueco(r), 0.0, places=2)
        self._sin_candado(r)

    def test_la_prima_de_horas_sin_destino_sale_en_su_aviso(self):
        """Id fuera del template y job sin mapeo: queda retenido por su job (aviso
        del grupo de jobs, no de alta), y ese aviso no decia la prima."""
        self.esc.jobs_sin_mapear = {"Raro"}
        quien = self.esc.empleado("Gaslamp Quarter", "Fuera", "Eliseo",
                                  gusto_id="zzz999", en_template=False)
        self.esc.turno(quien, "2026-09-08", horas=7.0, job="Raro")
        r = self.esc.correr(self.INICIO, self.FIN)
        suya = [h for h in r["held_back"] if h["nombre"].startswith("Fuera")]
        self.assertEqual(len(suya), 1)
        self.assertAlmostEqual(suya[0]["prima"], 1.0, places=2)
        avisos = [a["texto"] for a in r["avisos"]
                  if a["tipo"] == "horas_sin_renglon" and "Fuera" in a["texto"]]
        self.assertTrue(any("1.00 h de prima" in t for t in avisos), avisos)
        self.assertAlmostEqual(self._hueco(r), 0.0, places=2)

    def _doble(self, **registro_gaslamp):
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        a = esc.empleado("National City", "Doble", "Irma", gusto_id="n00009",
                         person_key="p-irma", confirmada="si")
        b = esc.empleado("Gaslamp Quarter", "Doble", "Irma",
                         **{"gusto_id": "g00009", "person_key": "p-irma",
                            "confirmada": "si", **registro_gaslamp})
        return esc, a, b

    @staticmethod
    def _prima_por_empresa(r):
        return {c: sum(float(f["missed_break_hours"] or 0) for f in filas)
                for c, filas in r["by_company"].items()}

    def test_va_a_la_empresa_donde_tiene_mas_horas(self):
        """La regla documentada: la prima de quien esta en dos empresas se paga
        una vez, en la empresa donde tiene mas horas, aunque la violacion haya
        sido en la otra."""
        esc, a, b = self._doble()
        esc.turno(a, "2026-09-07", horas=8.0, con_meal=True)
        esc.turno(a, "2026-09-08", horas=8.0, con_meal=True)
        esc.turno(b, "2026-09-09", horas=7.0)          # la violacion, en Gaslamp
        r = esc.correr(self.INICIO, self.FIN)
        self.assertEqual(self._prima_por_empresa(r),
                         {"tacos-franc-bonita-llc": 1.0, "tacos-franc-gaslamp-llc": 0.0})

    def test_prefiere_el_id_que_tiene_renglon(self):
        """Un id viejo fuera del template, aunque tenga mas horas, no se lleva la
        prima: saldria del CSV aunque el otro id si tiene renglon."""
        esc, a, b = self._doble(gusto_id="a-viejo", en_template=False)
        esc.turno(a, "2026-09-07", horas=7.0)
        esc.turno(b, "2026-09-08", horas=9.0, con_meal=True)
        r = esc.correr(self.INICIO, self.FIN)
        self.assertAlmostEqual(r["premium_placed"], 1.0, places=2)
        self.assertAlmostEqual(r["premium_held"], 0.0, places=2)
        self.assertAlmostEqual(self._prima_por_empresa(r)["tacos-franc-bonita-llc"], 1.0,
                               places=2)

    def test_con_dos_registros_retenidos_va_al_de_mas_horas(self):
        """Dos registros sin alta de la misma persona confirmada: la prima va en el
        de mas horas, no en el primero por orden alfabetico. De eso depende que
        LLC se la paga a mano."""
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        nc = esc.empleado("National City", "Nueva", "Lola", person_key="p-lola",
                          confirmada="si")
        gl = esc.empleado("Gaslamp Quarter", "Nueva", "Lola", person_key="p-lola",
                          confirmada="si")
        esc.turno(nc, "2026-09-07", horas=7.0)                  # la violacion
        esc.turno(nc, "2026-09-08", horas=9.0, con_meal=True)
        esc.turno(gl, "2026-09-09", horas=4.0)
        r = esc.correr(self.INICIO, self.FIN)
        por_sucursal = {h["sucursal"]: h["prima"] for h in r["held_back"]
                        if h["nombre"].startswith("Nueva")}
        self.assertEqual(por_sucursal, {"National City": 1.0, "Gaslamp Quarter": 0.0})
        self.assertAlmostEqual(self._hueco(r), 0.0, places=2)


class TestDineroEnPuestosNoPrimarios(unittest.TestCase):
    """El aviso de dinero en puestos no primarios cuenta tambien la gratuity.

    La pantalla y el diagnostico lo calculaban cada uno por su lado y los dos
    sumaban solo tips: $109.62 de gratuity en Bonita (3-16 oct) quedaban fuera,
    con la misma duda de si Gusto acepta dinero en ese renglon.
    """

    @staticmethod
    def _fila(titulo, cheque="", efectivo="", cargos=""):
        fila = {c: "" for c in gusto_export.GUSTO_COLUMNS}
        fila.update({"last_name": "Ejemplo", "first_name": "Ana", "title": titulo,
                     "gusto_employee_id": "n00001", "paycheck_tips": cheque,
                     "cash_tips": efectivo,
                     "custom_earning_distributed_service_charges": cargos})
        return fila

    def test_un_renglon_secundario_con_solo_gratuity_cuenta(self):
        filas = [self._fila("Server (Primary)", cheque="100.00", cargos="50.00"),
                 self._fila("bartender", cargos="80.60"),
                 self._fila("Lead")]
        secundarios = gusto_export.dinero_en_puestos_no_primarios(filas)
        self.assertEqual([f["title"] for f in secundarios], ["bartender"])
        self.assertAlmostEqual(gusto_export.dinero_del_renglon(secundarios[0]), 80.60,
                               places=2)

    def test_el_diagnostico_lo_dice(self):
        resultado = {"by_company": {"tacos-franc-bonita-llc": [
            self._fila("Server (Primary)", cheque="100.00"),
            self._fila("Lead", cheque="619.90", cargos="29.02")]},
            "held_back": [], "problems": [], "revisar": [], "warnings": []}
        texto = gusto_export.formatear_diagnostico(
            resultado, date(2026, 10, 3), date(2026, 10, 16))
        self.assertIn("dinero en puesto NO primario: 1 renglones, $648.92", texto)
        self.assertIn("service charges $29.02", texto)


class TestPrimaPorViolacion(unittest.TestCase):
    """Se paga una hora por cada violacion, no una por dia.

    El Labor Code 226.7 pide una hora por dia de trabajo; la nomina manual
    pagaba una por violacion y se decidio mantenerlo para que nadie vea bajar
    su prima. Medido en julio: con tope por dia, Dustin Delgado cobraba 4 h en
    vez de las 6 que le pago Tany, y National City daba 15 h contra 17.
    """

    def test_dos_violaciones_el_mismo_dia_son_dos_horas(self):
        self.assertIsNone(toast_payroll.MEAL_PREMIUM_HOURS_CAP_PER_DAY,
                          "la regla vigente es una hora por violacion, sin tope")
        self.assertEqual(toast_payroll.horas_de_prima(2), 2.0)
        self.assertEqual(toast_payroll.horas_de_prima(1), 1.0)
        self.assertEqual(toast_payroll.horas_de_prima(0), 0.0)

    def test_el_tope_legal_sigue_disponible(self):
        """Si un dia se decide volver al tope por dia, basta con cambiar el valor."""
        original = toast_payroll.MEAL_PREMIUM_HOURS_CAP_PER_DAY
        self.addCleanup(setattr, toast_payroll, "MEAL_PREMIUM_HOURS_CAP_PER_DAY", original)
        toast_payroll.MEAL_PREMIUM_HOURS_CAP_PER_DAY = 1.0
        self.assertEqual(toast_payroll.horas_de_prima(2), 1.0)
        self.assertEqual(toast_payroll.horas_de_prima(1), 1.0)

    def test_un_turno_largo_sin_descansos_paga_dos_horas_en_el_csv(self):
        """Con el motor completo: 14 h sin primer ni segundo meal son 2 h de prima."""
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        quien = esc.empleado("Gaslamp Quarter", "Ejemplo", "Mara", gusto_id="p00001")
        esc.turno(quien, "2026-09-07", horas=14.0, con_meal=False)
        r = esc.correr(date(2026, 9, 5), date(2026, 9, 18))
        fila = next(f for f in r["by_company"]["tacos-franc-gaslamp-llc"]
                    if f["gusto_employee_id"] == "p00001")
        self.assertEqual(float(fila["missed_break_hours"] or 0), 2.0,
                         "un turno de 14 h sin descansos tiene dos violaciones y "
                         "se pagan dos horas")


class TestTipsAManoEnBonita(unittest.TestCase):
    """En Plaza Bonita ni los tips ni la gratuity van en el archivo: los captura
    Tany a mano.

    Pedido el 2026-11-09, primero los tips y el mismo dia la gratuity: Tany
    captura el total ('Tips and gratuity after pooling'), y con la gratuity en
    el archivo esa parte se pagaba dos veces. Las columnas van VACIAS, no en 0:
    un cero sobrescribe, y volver a importar el archivo le borraria a todos lo
    que ella ya capturo. Y lo que no va al archivo no puede salirse del cuadre
    ni dejar de verse: un archivo sin tips parece completo.
    """

    INICIO, FIN = date(2026, 9, 5), date(2026, 9, 18)
    BONITA, GASLAMP = "tacos-franc-bonita-llc", "tacos-franc-gaslamp-llc"

    def setUp(self):
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        # Ana tiene dos puestos: los tips van por renglon, como en el reporte.
        ana = esc.empleado("National City", "Ejemplo", "Ana", gusto_id="n00001",
                           job="Server")
        esc.renglon_de_gusto("National City", "Ejemplo", "Ana", "n00001",
                             job="bartender")
        beto = esc.empleado("National City", "Ejemplo", "Beto", gusto_id="n00002")
        elsa = esc.empleado("Gaslamp Quarter", "Prueba", "Elsa", gusto_id="g00001")
        esc.turno(ana, "2026-09-07", horas=8.0, job="Server", con_meal=True)
        esc.turno(ana, "2026-09-08", horas=6.0, job="bartender")
        esc.turno(beto, "2026-09-07", horas=6.0)
        esc.turno(elsa, "2026-09-07", horas=6.0)
        self.r = esc.correr(self.INICIO, self.FIN, tip_reports={
            self.BONITA: [self._fila("Ana Ejemplo", "Server", 100.00, 20.00, 30.00),
                          self._fila("Ana Ejemplo", "bartender", 55.50),
                          self._fila("Beto Ejemplo", "Taquero", 40.00)],
            self.GASLAMP: [self._fila("Elsa Prueba", "Taquero", 80.00, gratuity=12.00)]})

    @staticmethod
    def _fila(nombre, job, cheque, efectivo=0.0, gratuity=0.0):
        """Como lo deja load_tip_report, que normaliza el CSV del reporte."""
        return {"employee": nombre, "job": job, "hours": 6.0,
                "cash": efectivo, "non_cash": cheque, "gratuity": gratuity}

    def _renglon(self, company, gusto_id, titulo):
        return next(f for f in self.r["by_company"][company]
                    if f["gusto_employee_id"] == gusto_id and f["title"] == titulo)

    def test_bonita_sale_sin_tips_ni_gratuity(self):
        for fila in self.r["by_company"][self.BONITA]:
            with self.subTest(quien=fila["first_name"], puesto=fila["title"]):
                self.assertEqual(fila["paycheck_tips"], "",
                                 "vacio y no 0: un cero borra lo que Tany capturo")
                self.assertEqual(fila["cash_tips"], "")
                self.assertEqual(fila["custom_earning_distributed_service_charges"], "",
                                 "Tany captura el total: con la gratuity tambien "
                                 "en el archivo, se paga dos veces")
        server = self._renglon(self.BONITA, "n00001", "Server (Primary)")
        self.assertEqual(server["regular_hours"], "8.00")

    def test_gaslamp_sigue_igual(self):
        elsa = self._renglon(self.GASLAMP, "g00001", "Taquero (Primary)")
        self.assertEqual(elsa["paycheck_tips"], "80.00")
        self.assertEqual(elsa["custom_earning_distributed_service_charges"], "12.00",
                         "fuera de Bonita la gratuity sigue yendo en el archivo")

    def test_la_lista_dice_quien_en_que_puesto_y_cuanto(self):
        """Con el nombre y el title de Gusto, que es lo que ve quien captura."""
        self.assertEqual(
            [(t["nombre"], t["puesto"], t["cheque"], t["efectivo"], t["gratuity"])
             for t in self.r["tips_a_mano_por_renglon"]],
            [("Ejemplo, Ana", "Server (Primary)", 100.00, 20.00, 30.00),
             ("Ejemplo, Ana", "bartender", 55.50, 0.0, 0.0),
             ("Ejemplo, Beto", "Taquero (Primary)", 40.00, 0.0, 0.0)])

    def test_lo_que_va_a_mano_cierra_el_cuadre(self):
        r = self.r
        self.assertAlmostEqual(r["tips_reported"], 337.50, places=2)
        self.assertAlmostEqual(r["tips_a_mano"], 245.50, places=2,
                               msg="los tips y la gratuity de Bonita")
        self.assertAlmostEqual(r["tips_placed"], 92.00, places=2,
                               msg="al CSV solo van los tips y la gratuity de Gaslamp")
        self.assertEqual([a for a in r["avisos"] if a["tipo"] == "cuadre_tips"], [])
        self.assertEqual(r["problems"], [])

    def test_avisa_el_total_que_se_captura(self):
        avisos = [a for a in self.r["avisos"] if a["tipo"] == "tips_a_mano"]
        self.assertEqual(len(avisos), 1, "un aviso por empresa")
        aviso = avisos[0]
        self.assertEqual((aviso["nivel"], aviso["grupo"], aviso["company"]),
                         ("accion", "a_mano", self.BONITA))
        self.assertEqual((aviso["cheque"], aviso["efectivo"], aviso["gratuity"]),
                         (195.50, 20.00, 30.00))
        # El total primero: es el numero que Tany captura. Y el desglose en el
        # texto, que es lo que la pantalla muestra; los campos no los lee.
        self.assertIn("$245.50 en 3 renglon(es)", aviso["texto"])
        self.assertIn("'Tips and gratuity after pooling'", aviso["texto"])
        self.assertIn("$195.50 son tips al cheque", aviso["texto"])
        self.assertIn("$20.00 tips en efectivo", aviso["texto"])
        self.assertIn("$30.00 gratuity", aviso["texto"])


    def test_el_resultado_dice_con_que_version_se_armo(self):
        """La pantalla no muestra un resultado de otra version del codigo."""
        self.assertTrue(gusto_export.VERSION_DEL_RESULTADO)
        self.assertEqual(self.r["version"], gusto_export.VERSION_DEL_RESULTADO)

    def test_quien_solo_trae_gratuity_tambien_sale_en_la_lista(self):
        """El archivo ya no la lleva: si no saliera en la lista, nadie la
        capturaria."""
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        caro = esc.empleado("National City", "Ejemplo", "Caro", gusto_id="n00003",
                            job="Server")
        esc.turno(caro, "2026-09-07", horas=5.0, job="Server")
        r = esc.correr(self.INICIO, self.FIN, companias={self.BONITA}, tip_reports={
            self.BONITA: [self._fila("Caro Ejemplo", "Server", 0.0, gratuity=25.00)]})
        self.assertEqual(
            [(t["nombre"], t["cheque"], t["efectivo"], t["gratuity"])
             for t in r["tips_a_mano_por_renglon"]],
            [("Ejemplo, Caro", 0.0, 0.0, 25.00)])
        self.assertAlmostEqual(r["tips_a_mano"], 25.00, places=2)
        self.assertEqual(r["problems"], [])

    def test_nadie_sale_sin_tips_del_pool_por_capturarse_a_mano(self):
        """Ese aviso lee el reporte, no el archivo: Beto solo tiene tips al
        cheque, y si los tips a mano se contaran como 'nada' saldria ahi."""
        self.assertEqual(
            [a for a in self.r["avisos"] if a["tipo"] == "sin_tips_del_pool"], [])

    def test_el_diagnostico_lo_dice(self):
        texto = gusto_export.formatear_diagnostico(self.r, self.INICIO, self.FIN)
        self.assertIn("tips y gratuity a mano      tacos-franc-bonita-llc", texto)
        self.assertRegex(texto, r"a mano\s+245\.50\s+SIN EXPLICAR\s+\+0\.00")
        self.assertEqual(texto.count("(van vacios: se capturan a mano)"), 2,
                         "en los tips y en los service charges de Bonita")


# ── cuadre, retenidos y avisos, con un Toast de mentiras ──
#
# Todo lo de aqui corre sin credenciales: lo que antes solo se podia ver
# fallar con la cuenta real (el cuadre contra Toast, la pantalla despues de
# generar) se arma con toast_falso para que no dependa de nada de afuera.

BONITA, GASLAMP = "tacos-franc-bonita-llc", "tacos-franc-gaslamp-llc"
# Un periodo de dos semanas laborales, sabado a viernes.
PERIODO = (date(2026, 9, 5), date(2026, 9, 18))
SEMANA_1 = [f"2026-09-{dia:02d}" for dia in range(5, 12)]
SEMANA_2 = [f"2026-09-{dia:02d}" for dia in range(12, 19)]


CALIFORNIA = ZoneInfo(toast_payroll.TOAST_TIMEZONE)


def en_california(*partes) -> datetime:
    """Un instante en hora de California: en_california(2026, 9, 19, 4, 0)."""
    return datetime(*partes, tzinfo=CALIFORNIA)


def poner_el_reloj(instante, al_terminar):
    """Hasta que termine la prueba, para la herramienta es ese momento.

    `al_terminar` es el addCleanup de la prueba (o el addClassCleanup de la
    clase): al final el reloj vuelve a ser el del sistema.
    """
    al_terminar(setattr, toast_payroll, "reloj", toast_payroll.reloj)
    toast_payroll.reloj = instante if callable(instante) else (lambda: instante)


def reporte_de_tips(*renglones):
    """(nombre, job, tips al cheque) como lo deja load_tip_report."""
    return [{"employee": nombre, "job": job, "hours": 8.0, "cash": 0.0,
             "non_cash": cheque, "gratuity": 0.0}
            for nombre, job, cheque in renglones]


class ConEscenario(unittest.TestCase):
    """Un escenario de toast_falso y una carpeta para los archivos de la corrida."""

    INICIO, FIN = PERIODO

    def setUp(self):
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)
        self.carpeta = tempfile.mkdtemp(prefix="prueba_corrida_")
        self.addCleanup(shutil.rmtree, self.carpeta, True)

    def generar(self, **opciones):
        """Corre el exportador y escribe los archivos, como hace la pantalla."""
        resultado = self.esc.correr(self.INICIO, self.FIN, **opciones)
        self.escritos = gusto_export.escribir_corrida(
            resultado, self.INICIO, self.FIN, self.carpeta)
        return resultado

    def cuadre(self):
        """El cuadre contra lo que el Toast de mentiras tiene en este momento."""
        return self.esc.cuadre(self.carpeta, self.INICIO, self.FIN)

    @staticmethod
    def fila_de(resultado, apellido):
        return next(h for h in resultado["held_back"]
                    if h["nombre"].startswith(apellido))

    def leer_csv(self, ruta):
        with open(ruta, newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))


class TestLosArchivosDeLaCorrida(ConEscenario):
    """Los archivos de una corrida los escribe UNA funcion, para todos.

    La linea de comandos escribia los CSV y la lista de retenidos; la pantalla,
    solo los CSV, con su propio codigo. La prueba que compara contra Toast
    sumaba los retenidos de ese archivo que la pantalla no dejaba, y con 10
    personas retenidas el boton de los tests decia en rojo "horas sin explicar:
    Toast 3527.31, CSV 3152.80, retenidas 0.00". La diferencia era exactamente
    lo retenido, y quien corre la nomina leyo que las horas estaban mal.
    """

    def setUp(self):
        super().setUp()
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.lola = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola",
                                      en_el_mapeo=False)
        ciro = self.esc.empleado("National City", "Ejemplo", "Ciro", gusto_id="n00001")
        for dia in SEMANA_1[:5]:
            self.esc.turno(ana, dia, horas=8.0, con_meal=True)
            self.esc.turno(self.lola, dia, horas=10.0, con_meal=True)
        self.esc.turno(ciro, SEMANA_1[2], horas=6.0)

    ARCHIVOS = ["corrida_20260905_20260918.json",
                "gusto_import_bonita_20260905_20260918.csv",
                "gusto_import_gaslamp_20260905_20260918.csv",
                "retenidos_20260905_20260918.csv"]

    def test_deja_los_csv_la_lista_de_retenidos_y_el_registro(self):
        self.generar()
        self.assertEqual(sorted(os.listdir(self.carpeta)), self.ARCHIVOS)

    def test_el_csv_es_letra_por_letra_el_de_siempre(self):
        """Ni una coma distinta: ese archivo es el que se sube a Gusto."""
        resultado = self.generar()
        como_antes = os.path.join(tempfile.mkdtemp(dir=self.carpeta), "antes.csv")
        for company, ruta in self.escritos["csv"].items():
            filas = resultado["by_company"][company]
            with self.subTest(empresa=company):
                with open(ruta, "rb") as handle:
                    escrito = handle.read()
                # Asi lo escribia la linea de comandos antes de este cambio.
                toast_payroll.write_csv(como_antes, filas, gusto_export.GUSTO_COLUMNS)
                with open(como_antes, "rb") as handle:
                    self.assertEqual(escrito, handle.read())
                # Y es lo mismo que se descarga desde la pantalla.
                self.assertEqual(escrito,
                                 gusto_export.csv_de_gusto(filas).encode("utf-8"))
        gaslamp = self.leer_csv(self.escritos["csv"][GASLAMP])
        self.assertEqual([f["regular_hours"] for f in gaslamp], ["40.00"],
                         "el archivo tiene que traer horas o no se comparo nada")

    def test_la_lista_de_retenidos_conserva_sus_columnas_y_agrega_el_reparto(self):
        self.generar()
        filas = self.leer_csv(self.escritos["retenidos"])
        self.assertEqual(len(filas), 1)
        fila = filas[0]
        for columna in ("nombre", "horas", "tips", "prima", "motivo", "que_hacer"):
            self.assertIn(columna, fila, "no se quita ninguna columna que ya tenia")
        self.assertEqual((fila["nombre"], fila["sucursal"], fila["toast_guid"]),
                         ("Nueva, Lola", "Gaslamp Quarter", self.lola))
        # 5 dias de 10 h: 8 regulares y 2 de overtime cada dia.
        self.assertEqual([float(fila[c]) for c in ("horas", "regular", "overtime", "doble")],
                         [50.0, 40.0, 10.0, 0.0])

    def test_donde_no_hay_horas_el_reparto_va_vacio_y_no_en_cero(self):
        """Alguien con tips en el reporte y sin horas: no hay nada que repartir.
        Un 0.00 diria "no tuvo overtime", y eso no lo calculo nadie."""
        self.esc.empleado("Gaslamp Quarter", "Sinhoras", "Paco", en_el_mapeo=False)
        resultado = self.generar(tip_reports={GASLAMP: reporte_de_tips(
            ("Ana Prueba", "Taquero", 80.0), ("Paco Sinhoras", "Taquero", 25.0))})
        fila = self.fila_de(resultado, "Sinhoras")
        self.assertEqual((fila["horas"], fila["tips"]), (0.0, 25.0))
        self.assertEqual((fila["regular"], fila["overtime"], fila["doble"]),
                         (None, None, None))
        en_archivo = next(f for f in self.leer_csv(self.escritos["retenidos"])
                          if f["nombre"].startswith("Sinhoras"))
        self.assertEqual((en_archivo["regular"], en_archivo["overtime"],
                          en_archivo["doble"]), ("", "", ""))

    def test_sin_retenidos_no_deja_la_lista_de_una_corrida_anterior(self):
        """Si se queda, manda pagar a mano a gente que la corrida nueva ya metio
        al CSV, y el cuadre contaria sus horas dos veces."""
        resultado = self.generar()
        self.assertTrue(os.path.exists(self.escritos["retenidos"]))
        ya_sin_nadie = dict(resultado, held_back=[])
        escritos = gusto_export.escribir_corrida(
            ya_sin_nadie, self.INICIO, self.FIN, self.carpeta)
        self.assertEqual(escritos["retenidos"], "")
        self.assertNotIn("retenidos_20260905_20260918.csv", os.listdir(self.carpeta))

    def _registro(self):
        with open(self.escritos["corrida"], encoding="utf-8") as handle:
            return handle.read()

    def test_el_registro_guarda_lo_que_se_leyo_de_toast_por_sucursal(self):
        """Con eso el cuadre puede decir si Toast cambio despues de generar."""
        self.generar()
        registro = json.loads(self._registro())
        self.assertEqual(
            {sucursal: (datos["company"], datos["turnos"], datos["horas"])
             for sucursal, datos in registro["toast"].items()},
            {"Gaslamp Quarter": (GASLAMP, 10, 90.0), "National City": (BONITA, 1, 6.0)})
        self.assertEqual(registro["periodo"], {"inicio": "2026-09-05", "fin": "2026-09-18"})
        self.assertEqual((registro["horas_al_csv"], registro["horas_retenidas"]),
                         (46.0, 50.0))
        self.assertNotIn("Lola", self._registro(), "el registro no lleva nombres")

    def test_la_hora_de_lectura_solo_va_si_el_resultado_la_trae(self):
        """build() la pone y llega sola al registro, con su zona. Con un
        resultado que no la trae, el registro va sin ella: no se inventa."""
        clave = gusto_export.CLAVE_HORA_DE_LECTURA
        poner_el_reloj(en_california(2026, 9, 21, 15, 12), self.addCleanup)
        resultado = self.generar()
        self.assertEqual(resultado[clave], en_california(2026, 9, 21, 15, 12))
        self.assertEqual(json.loads(self._registro())[clave],
                         "2026-09-21T15:12:00-07:00")

        sin_hora = {k: v for k, v in resultado.items() if k != clave}
        self.escritos = gusto_export.escribir_corrida(
            sin_hora, self.INICIO, self.FIN, self.carpeta)
        self.assertNotIn(clave, json.loads(self._registro()))

        resultado[clave] = datetime(2026, 9, 19, 9, 30)
        self.escritos = gusto_export.escribir_corrida(
            resultado, self.INICIO, self.FIN, self.carpeta)
        self.assertEqual(json.loads(self._registro())[clave], "2026-09-19T09:30:00")

    def test_la_linea_de_comandos_escribe_con_la_misma_funcion(self):
        """main() de principio a fin, contra el Toast de mentiras."""
        # Con el reloj puesto: main() no corre un periodo que no ha cerrado, y
        # sin esto la prueba pasaba solo porque hoy es despues de ese cierre.
        poner_el_reloj(en_california(2026, 9, 21, 15, 12), self.addCleanup)
        with self.esc.configuracion() as cliente:
            self.addCleanup(setattr, gusto_export, "ToastClient", gusto_export.ToastClient)
            gusto_export.ToastClient = type(
                "ToastDeMentiras", (), {"from_env": staticmethod(lambda: cliente)})
            self.addCleanup(setattr, sys, "argv", sys.argv)
            sys.argv = ["gusto_export.py", "--start", "2026-09-05",
                        "--end", "2026-09-18", "--out-dir", self.carpeta]
            salida = io.StringIO()
            with contextlib.redirect_stdout(salida):
                with contextlib.redirect_stderr(io.StringIO()):
                    codigo = gusto_export.main()
        self.assertEqual(codigo, 5, "5 es 'se genero, pero hay gente retenida'")
        self.assertEqual(sorted(os.listdir(self.carpeta)), self.ARCHIVOS)
        dicho = salida.getvalue()
        self.assertIn("1 persona(s) NO entraron al CSV, con 50.00 h que hay que "
                      "pagar a mano", dicho)
        self.assertIn("reg 40.00  OT 10.00  DT 0.00", dicho,
                      "la linea de comandos tambien dice el reparto")

    def test_la_pantalla_no_arma_archivos_por_su_cuenta(self):
        fuente = fuente_de("app.py")
        self.assertIn("delivery.delivery_zip(result,period)", fuente)
        self.assertIn("ge.csv_de_gusto(rows)", fuente_de("payroll_delivery.py"))
        self.assertNotIn("DictWriter", fuente)


class TestElCuadreContraToast(ConEscenario):
    """Las horas de Toast contra los archivos generados, sin Toast de verdad.

    Es la comprobacion del boton "Correr los tests". Vivia dentro de una prueba
    que solo corre con credenciales, asi que nadie la vio fallar hasta que fallo
    en produccion, y por la razon equivocada. Tres cosas tenia mal: no contaba a
    la gente retenida cuando generaba la pantalla, se saltaba si se generaba una
    sola sucursal, y a cualquier diferencia le decia "horas sin explicar",
    tambien cuando lo que paso es que alguien corrigio Toast despues.
    """

    def setUp(self):
        super().setUp()
        self.ana = self.esc.empleado("National City", "Ejemplo", "Ana", gusto_id="n00001")
        elsa = self.esc.empleado("Gaslamp Quarter", "Prueba", "Elsa", gusto_id="g00001")
        lola = self.esc.empleado("National City", "Nueva", "Lola", en_el_mapeo=False)
        remo = self.esc.empleado("Gaslamp Quarter", "Nuevo", "Remo", en_el_mapeo=False)
        for dia in SEMANA_1[:5]:
            self.turno_de_ana = self.esc.turno(self.ana, dia, horas=8.0, con_meal=True)
            self.esc.turno(elsa, dia, horas=7.5, con_meal=True)
            self.esc.turno(lola, dia, horas=9.25, con_meal=True)
        self.esc.turno(remo, SEMANA_2[0], horas=5.5)
        # National City: 40 de Ana + 46.25 de Lola. Gaslamp: 37.5 de Elsa + 5.5
        # de Remo. Al CSV van las de Ana y Elsa; Lola y Remo quedan retenidos.

    def test_con_gente_retenida_cuadra(self):
        """El caso de la falsa alarma: dos sucursales y gente que no entra."""
        self.generar()
        cuadre = self.cuadre()
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual(cuadre["estado"], "cuadra")
        self.assertEqual((cuadre["toast"], cuadre["csv"], cuadre["retenidas"],
                          cuadre["personas_retenidas"]), (129.25, 77.5, 51.75, 2))
        self.assertIn("51.75 h son de 2 persona(s) que no entran al CSV y se "
                      "pagan a mano", cuadre["mensaje"])

    def test_sin_la_lista_de_retenidos_faltan_justo_las_horas_retenidas(self):
        """Asi dejaba la carpeta la pantalla: los CSV y nada mas. Por eso la
        lista y el registro tienen que escribirse siempre junto a los CSV."""
        self.generar()
        os.remove(self.escritos["retenidos"])
        os.remove(self.escritos["corrida"])
        cuadre = self.cuadre()
        self.assertFalse(cuadre["ok"])
        self.assertEqual(cuadre["estado"], "no_coincide")
        self.assertAlmostEqual(cuadre["diferencia"], 51.75, places=2)

    def test_con_una_sola_sucursal_compara_solo_esa(self):
        """Quien genera una sola a proposito no tiene por que ver la prueba
        saltada, ni un descuadre por las horas de la otra."""
        self.generar(companias={GASLAMP}, tip_reports={
            GASLAMP: reporte_de_tips(("Elsa Prueba", "Taquero", 50.0))})
        self.assertEqual([n for n in os.listdir(self.carpeta) if "gusto_import" in n],
                         ["gusto_import_gaslamp_20260905_20260918.csv"])
        cuadre = self.cuadre()
        self.assertNotEqual(cuadre["estado"], "sin_archivos",
                            "con una sola sucursal generada se saltaba")
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual(cuadre["sucursales"], ["Gaslamp Quarter"])
        self.assertEqual((cuadre["toast"], cuadre["csv"], cuadre["retenidas"]),
                         (43.0, 37.5, 5.5))

    def test_una_sola_sucursal_tambien_sin_el_registro_de_la_corrida(self):
        """Archivos de antes de que existiera el registro: se compara igual,
        solo contra la sucursal cuyo CSV esta."""
        self.generar(companias={GASLAMP}, tip_reports={
            GASLAMP: reporte_de_tips(("Elsa Prueba", "Taquero", 50.0))})
        os.remove(self.escritos["corrida"])
        cuadre = self.cuadre()
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual(cuadre["sucursales"], ["Gaslamp Quarter"])
        self.assertIsNone(cuadre["toast_al_generar"])

    def test_con_las_dos_sucursales_y_sin_retenidos(self):
        self.esc.limpiar()
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)
        ana = self.esc.empleado("National City", "Ejemplo", "Ana", gusto_id="n00001")
        elsa = self.esc.empleado("Gaslamp Quarter", "Prueba", "Elsa", gusto_id="g00001")
        for dia in SEMANA_1[:3]:
            self.esc.turno(ana, dia, horas=8.0, con_meal=True)
            self.esc.turno(elsa, dia, horas=6.0, con_meal=True)
        self.generar()
        cuadre = self.cuadre()
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual(cuadre["sucursales"], ["Gaslamp Quarter", "National City"])
        self.assertEqual((cuadre["toast"], cuadre["csv"], cuadre["retenidas"]),
                         (42.0, 42.0, 0.0))
        self.assertNotIn("a mano", cuadre["mensaje"])

    def test_sin_archivos_no_hay_nada_que_comparar(self):
        cuadre = self.cuadre()
        self.assertEqual(cuadre["estado"], "sin_archivos")
        self.assertFalse(cuadre["ok"])
        self.assertIn("Todavia no hay archivos generados", cuadre["mensaje"])

    def test_si_toast_cambio_lo_dice_en_palabras(self):
        """Alguien corrige un turno en Toast despues de generar. Eso no son
        "horas sin explicar": el archivo ya no corresponde y hay que generarlo
        otra vez."""
        self.generar()
        self.esc.turno(self.ana, SEMANA_2[1], horas=3.5)
        cuadre = self.cuadre()
        self.assertFalse(cuadre["ok"])
        self.assertEqual(cuadre["estado"], "toast_cambio")
        self.assertIn("Las horas de Toast cambiaron desde que generaste el archivo: "
                      "vuelve a generar", cuadre["mensaje"])
        self.assertIn("en National City habia 86.25 h al generar y ahora hay "
                      "89.75 h (+3.50)", cuadre["mensaje"])
        self.assertNotIn("Gaslamp", cuadre["mensaje"], "esa sucursal no cambio")
        self.assertNotIn("sin explicar", cuadre["mensaje"].lower())
        self.assertEqual(cuadre["cambios"], [
            {"sucursal": "National City", "al_generar": 86.25, "ahora": 89.75,
             "turnos_al_generar": 10, "turnos_ahora": 11, "que": "horas"}])

    def test_dos_minutos_corregidos_tambien_son_un_cambio(self):
        """La tolerancia del cuadre (0.05 h) lo dejaria pasar como si nada."""
        self.generar()
        self.turno_de_ana["regularHours"] = 8.03
        cuadre = self.cuadre()
        self.assertEqual(cuadre["estado"], "toast_cambio", cuadre["mensaje"])

    def test_el_mensaje_dice_cuando_se_leyo_toast_si_la_corrida_lo_trae(self):
        resultado = self.esc.correr(self.INICIO, self.FIN)
        resultado[gusto_export.CLAVE_HORA_DE_LECTURA] = "sabado 19 de sep a las 9:30"
        gusto_export.escribir_corrida(resultado, self.INICIO, self.FIN, self.carpeta)
        self.esc.turno(self.ana, SEMANA_2[1], horas=3.5)
        self.assertIn("lo que Toast tenia el sabado 19 de sep a las 9:30",
                      self.cuadre()["mensaje"])

    def test_la_hora_de_lectura_se_dice_en_palabras(self):
        """Como la va a poner build(): una fecha con su hora, no un texto."""
        resultado = self.esc.correr(self.INICIO, self.FIN)
        resultado[gusto_export.CLAVE_HORA_DE_LECTURA] = datetime(2026, 9, 19, 9, 30)
        gusto_export.escribir_corrida(resultado, self.INICIO, self.FIN, self.carpeta)
        self.esc.turno(self.ana, SEMANA_2[1], horas=3.5)
        self.assertIn("lo que Toast tenia el sabado 19 de sep a las 09:30",
                      self.cuadre()["mensaje"])

    def test_horas_que_faltan_en_el_archivo_no_se_confunden_con_un_cambio(self):
        """Toast esta igual que al generar, pero al CSV le faltan horas. Volver
        a generar no lo arregla: eso si hay que reportarlo."""
        self.generar()
        ruta = self.escritos["csv"][BONITA]
        filas = self.leer_csv(ruta)
        for fila in filas:
            fila["regular_hours"] = ""
        toast_payroll.write_csv(ruta, filas, gusto_export.GUSTO_COLUMNS)
        cuadre = self.cuadre()
        self.assertEqual(cuadre["estado"], "sin_explicar")
        self.assertAlmostEqual(cuadre["diferencia"], 40.0, places=2)
        self.assertIn("No subas los archivos", cuadre["mensaje"])
        self.assertNotIn("Toast cambiaron", cuadre["mensaje"])

    def test_si_falta_un_archivo_de_la_corrida_lo_dice(self):
        self.generar()
        os.remove(self.escritos["csv"][GASLAMP])
        cuadre = self.cuadre()
        self.assertEqual(cuadre["estado"], "falta_archivo")
        self.assertIn("Gaslamp Quarter", cuadre["mensaje"])
        self.assertIn("Vuelve a generar", cuadre["mensaje"])

    def test_un_registro_excluido_con_horas_no_descuadra(self):
        """Sus horas estan en Toast y en ningun archivo, a proposito. El cuadre
        las cuenta aparte y lo dice, con registro de la corrida o sin el."""
        cuenta = self.esc.empleado("National City", "Cocina", "Pantalla",
                                   accion="EXCLUIR")
        self.esc.turno(cuenta, SEMANA_1[0], horas=4.0)
        self.generar()
        cuadre = self.cuadre()
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual((cuadre["toast"], cuadre["excluidas"]), (133.25, 4.0))
        self.assertIn("4.00 h son de registros marcados EXCLUIR", cuadre["mensaje"])

        os.remove(self.escritos["corrida"])
        sin_registro = self.cuadre()
        self.assertTrue(sin_registro["ok"], sin_registro["mensaje"])
        self.assertEqual(sin_registro["excluidas"], 4.0)

    def test_la_prueba_con_toast_real_hace_esta_misma_cuenta(self):
        """Si la prueba con credenciales vuelve a traer su propia suma, lo que
        se prueba aqui deja de ser lo que corre el boton."""
        import inspect
        fuente = inspect.getsource(
            TestReconciliacion.test_las_horas_de_un_periodo_cerrado_cuadran_con_el_csv)
        self.assertIn("gusto_export.cuadre_contra_toast(self.client, CSV_DIR,", fuente)
        self.assertNotIn("regularHours", fuente)


class TestElPeriodoQueSeRevisa(unittest.TestCase):
    """La pantalla dice que periodo genero; si no, es el ultimo cerrado."""

    def setUp(self):
        anterior = os.environ.get("PAYROLL_CSV_PERIODO")
        self.addCleanup(lambda: os.environ.__setitem__("PAYROLL_CSV_PERIODO", anterior)
                        if anterior is not None
                        else os.environ.pop("PAYROLL_CSV_PERIODO", None))

    def test_el_que_genero_la_pantalla(self):
        os.environ["PAYROLL_CSV_PERIODO"] = "20261017_20261030"
        self.assertEqual(periodo_a_verificar(), (date(2026, 10, 17), date(2026, 10, 30)))

    def test_sin_dato_de_la_pantalla_es_el_ultimo_cerrado(self):
        for valor in (None, "", "cualquier cosa"):
            with self.subTest(valor=valor):
                if valor is None:
                    os.environ.pop("PAYROLL_CSV_PERIODO", None)
                else:
                    os.environ["PAYROLL_CSV_PERIODO"] = valor
                self.assertEqual(periodo_a_verificar(),
                                 toast_payroll.previous_closed_pay_period()[:2])


class TestNadieAvisadoSeCaeDeLaLista(ConEscenario):
    """Si se avisa que alguien queda retenido, tiene que estar en la lista.

    Esa prueba existia contra Toast real y no probaba nada: buscaba el texto
    "RETENIDO" en resultado["warnings"], y esos avisos son de nivel accion, que
    viven en resultado["avisos"]. Encontraba cero avisados, y cero menos lo que
    fuera siempre es cero. Aqui se arma un escenario con cada forma de quedar
    retenido y se ve que la comprobacion de verdad falla cuando falta una fila.
    """

    def setUp(self):
        super().setUp()
        esc = self.esc
        esc.jobs_sin_mapear = {"Raro"}
        nueva = esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        fuera = esc.empleado("Gaslamp Quarter", "Fuera", "Tina", gusto_id="zzz999",
                             en_template=False)
        dos = esc.empleado("National City", "Dospuestos", "Ugo", gusto_id="n00050")
        esc.renglon_de_gusto("National City", "Dospuestos", "Ugo", "n00050", job="Lead")
        otro = esc.empleado("Gaslamp Quarter", "Otropuesto", "Vera", gusto_id="g00060")
        esc.renglon_de_gusto("Gaslamp Quarter", "Otropuesto", "Vera", "g00060", job="Lead")
        esc.empleado("Gaslamp Quarter", "Sinhoras", "Paco", en_el_mapeo=False)
        esc.turno(nueva, SEMANA_1[0], horas=7.0)
        esc.turno(fuera, SEMANA_1[1], horas=5.0)
        esc.turno(dos, SEMANA_1[2], horas=6.0, job="Raro")
        esc.turno(otro, SEMANA_1[3], horas=4.0, job="Dishwasher")
        self.resultado = esc.correr(self.INICIO, self.FIN, tip_reports={
            GASLAMP: reporte_de_tips(("Vera Otropuesto", "Lead", 30.0),
                                     ("Paco Sinhoras", "Taquero", 12.0),
                                     ("Online Ordering", "", 9.0))})

    def test_cada_aviso_de_retenido_tiene_su_fila(self):
        avisados = {a["retenido"] for a in self.resultado["avisos"] if a.get("retenido")}
        self.assertGreaterEqual(len(avisados), 6,
                                "el escenario tiene que avisar de cada forma de "
                                "quedar retenido, o no se esta probando nada")
        self.assertEqual(gusto_export.retenidos_avisados_sin_fila(self.resultado), [])

    def test_si_falta_la_fila_de_alguien_avisado_se_nota(self):
        """Lo que hacia el filtro por nombre: el aviso ya emitido y la fila fuera."""
        for quitada in list(self.resultado["held_back"]):
            with self.subTest(quien=quitada["nombre"], caso=quitada["caso"]):
                resto = dict(self.resultado, held_back=[
                    h for h in self.resultado["held_back"] if h is not quitada])
                faltan = gusto_export.retenidos_avisados_sin_fila(resto)
                self.assertTrue(faltan, "se quito su fila y nadie lo noto")
                self.assertTrue(any(quitada["nombre"] in texto for texto in faltan))

    def test_los_avisos_de_retenido_son_de_accion_no_informativos(self):
        """Por eso buscarlos en resultado["warnings"] no encontraba ninguno."""
        self.assertEqual(
            [t for t in self.resultado["warnings"] if "RETENIDO" in t], [])
        self.assertTrue(any("RETENIDO" in t for t in self.resultado["revisar"]))

    def test_quien_checo_sin_horas_no_se_anuncia_como_retenido(self):
        """Su fila no queda en la lista (no hay nada que pagarle), asi que el
        aviso no puede decir RETENIDO ni mandar a pagarle. Antes lo decia, "con
        0.00 h", y era un nombre en pantalla sin fila que lo respaldara."""
        nadie = self.esc.empleado("Gaslamp Quarter", "Deprisa", "Nico", en_el_mapeo=False)
        self.esc.turno(nadie, SEMANA_1[4], horas=0.0)
        resultado = self.esc.correr(self.INICIO, self.FIN)
        suyos = [a for a in resultado["avisos"] if "Deprisa" in a["texto"]]
        self.assertEqual([(a["nivel"], a["tipo"]) for a in suyos],
                         [("informativo", "registro_sin_ligar_sin_horas")])
        self.assertNotIn("RETENIDO", suyos[0]["texto"])
        self.assertIn("sus checadas suman 0 horas y no trae tips ni prima",
                      suyos[0]["texto"])
        self.assertEqual([h for h in resultado["held_back"]
                          if h["nombre"].startswith("Deprisa")], [])
        self.assertEqual(gusto_export.retenidos_avisados_sin_fila(resultado), [])


class TestPorQueNoEntraAlCSV(ConEscenario):
    """A cada retenido se le dice su motivo real, y algo que si se puede hacer.

    Antes a todos: "no entra al CSV porque no tiene alta en Gusto. Hay que
    pagarle aparte o darlo de alta y repetir". Varios si estaban en Gusto, y
    darlos de alta no cambiaba nada: la herramienta no consulta Gusto, lee el
    mapeo y la plantilla que tiene. Lo que la herramienta sabe es que dice su
    mapeo de ese registro de Toast, y eso es lo que ahora dice.
    """

    def _retenido(self, apellido):
        resultado = self.esc.correr(self.INICIO, self.FIN)
        fila = self.fila_de(resultado, apellido)
        aviso = next(a for a in resultado["avisos"]
                     if a.get("retenido") == fila["clave"])
        return resultado, fila, aviso

    def test_un_registro_sin_fila_en_el_mapeo_es_nuevo_para_la_herramienta(self):
        lola = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        self.esc.turno(lola, SEMANA_1[0], horas=6.0)
        _, fila, aviso = self._retenido("Nueva")
        self.assertEqual(fila["caso"], "registro_nuevo")
        self.assertEqual(fila["motivo"],
                         "su registro de Toast todavia no esta ligado a un empleado "
                         "de Gusto porque es nuevo para la herramienta")
        self.assertEqual((fila["detalle"], fila["sugerido"]), ("", None))
        self.assertEqual(fila["que_hacer"],
                         "pagarle a mano con estas horas y avisar a quien "
                         "administra la herramienta para que ligue su registro")
        self.assertEqual((aviso["nivel"], aviso["tipo"]), ("accion", "retenido_sin_alta"))
        self.assertIn(fila["motivo"], aviso["texto"])
        self.assertIn("Hay que pagarle a mano con estas horas", aviso["texto"])

    def test_si_la_plantilla_tiene_a_alguien_parecido_lo_dice(self):
        """En Toast con los dos apellidos, en Gusto con uno: la misma comparacion
        de nombres con la que build_maps propone el mapeo."""
        lola = self.esc.empleado("Gaslamp Quarter", "Nueva Larga", "Lola",
                                 en_el_mapeo=False)
        self.esc.turno(lola, SEMANA_1[0], horas=6.0)
        self.esc.renglon_de_gusto("Gaslamp Quarter", "Nueva", "Lola", "g00050",
                                  primario=True)
        resultado, fila, aviso = self._retenido("Nueva Larga")
        self.assertEqual(fila["detalle"],
                         "en la plantilla de Gusto hay alguien que parece ser la "
                         "misma persona: Nueva, Lola")
        self.assertEqual(fila["sugerido"], {"gusto_employee_id": "g00050",
                                            "nombre": "Nueva, Lola",
                                            "confianza": "seguro"})
        self.assertIn(fila["detalle"], aviso["texto"])
        # El motivo va al diagnostico, que se pega en un chat: sin nombres.
        self.assertNotIn("Lola", fila["motivo"])
        diagnostico = gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN)
        seccion = diagnostico.split("NO ENTRARON AL CSV")[1].split("BLOQUEA")[0]
        self.assertNotIn("Lola", seccion)
        self.assertIn(fila["motivo"], seccion)

    def _dos_con_el_mismo_nombre(self, la_otra_trabajo):
        self.esc.limpiar()
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)
        otra = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", gusto_id="g00050")
        nueva = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        self.esc.turno(nueva, SEMANA_1[0], horas=6.0)
        if la_otra_trabajo:
            self.esc.turno(otra, SEMANA_1[1], horas=8.0, con_meal=True)
        resultado = self.esc.correr(self.INICIO, self.FIN)
        return next(h for h in resultado["held_back"] if h["toast_guid"] == nueva)

    def test_no_sugiere_a_quien_ya_cobra_por_otro_registro(self):
        """Si la de la plantilla ya esta ligada a OTRO registro que trabajo en
        el periodo, ya cobra por su lado: el parecido es de nombre nada mas, y
        decir "parece la misma persona" invitaria a pagarle dos veces."""
        fila = self._dos_con_el_mismo_nombre(la_otra_trabajo=True)
        self.assertEqual((fila["detalle"], fila["sugerido"]), ("", None))
        self.assertIn("OJO: el nombre se parece a", fila["que_hacer"],
                      "el aviso de nombres parecidos de siempre sigue ahi")

    def test_si_el_otro_registro_no_trabajo_si_la_sugiere(self):
        """El caso comun: a la persona le hicieron un registro nuevo en Toast y
        el viejo, que era el ligado, ya no ficha."""
        fila = self._dos_con_el_mismo_nombre(la_otra_trabajo=False)
        self.assertEqual(fila["sugerido"]["gusto_employee_id"], "g00050")
        self.assertIn("parece ser la misma persona: Nueva, Lola", fila["detalle"])

    def test_si_la_comparacion_de_nombres_tropieza_la_nomina_sale_igual(self):
        """El parecido es una pista, no un numero: un dato raro en un nombre no
        puede dejar a nadie sin su archivo el dia de pago."""
        lola = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        self.esc.turno(lola, SEMANA_1[0], horas=6.0)
        self.esc.renglon_de_gusto("Gaslamp Quarter", "Nueva", "Lola", "g00050",
                                  primario=True)

        def tropieza(*_args, **_kwargs):
            raise ValueError("un nombre que nadie previo")

        self.addCleanup(setattr, build_maps, "propose_employee",
                        build_maps.propose_employee)
        build_maps.propose_employee = tropieza
        resultado, fila, _ = self._retenido("Nueva")
        self.assertEqual((fila["horas"], fila["detalle"], fila["sugerido"]),
                         (6.0, "", None))
        self.assertEqual(resultado["problems"], [])

    def test_un_propuesto_sin_confirmar_dice_quien_es_el_propuesto(self):
        saul = self.esc.empleado("Gaslamp Quarter", "Propuesto", "Saul",
                                 gusto_id="g00077", accion="CONFIRMAR")
        self.esc.turno(saul, SEMANA_1[0], horas=6.0)
        resultado, fila, aviso = self._retenido("Propuesto")
        self.assertEqual(fila["caso"], "propuesto_sin_confirmar")
        self.assertEqual(fila["motivo"],
                         "su registro de Toast tiene un empleado de Gusto propuesto "
                         "que nadie ha confirmado")
        self.assertEqual(fila["detalle"],
                         "el propuesto es Propuesto, Saul (id de Gusto g00077)")
        self.assertEqual(fila["sugerido"]["gusto_employee_id"], "g00077")
        self.assertIn("confirme si es esa persona y ligue su registro", fila["que_hacer"])
        self.assertIn(fila["detalle"], aviso["texto"])
        # Y sigue sin pagarse con un id que nadie confirmo.
        self.assertEqual(toast_falso.horas_escritas(resultado), 0.0)

    def test_un_propuesto_que_no_esta_en_la_plantilla_lo_dice(self):
        saul = self.esc.empleado("Gaslamp Quarter", "Propuesto", "Saul",
                                 gusto_id="g00077", accion="CONFIRMAR",
                                 en_template=False)
        self.esc.turno(saul, SEMANA_1[0], horas=6.0)
        _, fila, _ = self._retenido("Propuesto")
        self.assertEqual(fila["detalle"],
                         "el propuesto es el id de Gusto g00077, que no aparece en "
                         "la plantilla de Gaslamp Quarter")

    def test_una_fila_del_mapeo_sin_empleado_asignado_lo_dice(self):
        rita = self.esc.empleado("Gaslamp Quarter", "Sinid", "Rita")
        self.esc.turno(rita, SEMANA_1[0], horas=6.0)
        _, fila, aviso = self._retenido("Sinid")
        self.assertEqual(fila["caso"], "sin_empleado_asignado")
        self.assertEqual(fila["motivo"],
                         "su registro de Toast esta en el mapeo de empleados sin un "
                         "empleado de Gusto asignado")
        self.assertIn(fila["motivo"], aviso["texto"])
        self.assertIn("pagarle a mano con estas horas", fila["que_hacer"])

    def test_ya_no_se_manda_a_dar_de_alta_en_gusto(self):
        """El aviso, el motivo de la lista, el texto del grupo en pantalla, el
        diagnostico y la linea de comandos: ninguno afirma que no tiene alta en
        Gusto ni manda a darlo de alta, porque eso no lo mete al archivo."""
        esc = self.esc
        for apellido, opciones in (("Nueva", {"en_el_mapeo": False}),
                                   ("Sinid", {}),
                                   ("Propuesto", {"gusto_id": "g00077",
                                                  "accion": "CONFIRMAR"})):
            quien = esc.empleado("Gaslamp Quarter", apellido, "Lola", **opciones)
            esc.turno(quien, SEMANA_1[0], horas=7.0)      # con prima de meal
        resultado = self.generar()
        self.assertEqual(len(resultado["held_back"]), 3)

        textos = [a["texto"] for a in resultado["avisos"] if a.get("retenido")]
        textos += [f"{h['motivo']} | {h['detalle']} | {h['que_hacer']}"
                   for h in resultado["held_back"]]
        textos.append(gusto_export.formatear_diagnostico(
            resultado, self.INICIO, self.FIN))
        with open(self.escritos["retenidos"], encoding="utf-8") as handle:
            textos.append(handle.read())
        for texto in textos:
            for frase in ("no tiene alta en Gusto", "sin alta en Gusto",
                          "darlo de alta", "darlos de alta", "dar de alta"):
                self.assertNotIn(frase, texto)

    def test_la_version_del_resultado_cubre_la_comparacion_de_nombres(self):
        """La lista de retenidos ahora depende de build_maps. Si ese archivo
        cambia, un resultado guardado en la sesion ya no es el de este codigo."""
        huella = hashlib.sha256()
        import payroll_exceptions
        for modulo in (gusto_export, ca_overtime, toast_payroll, build_maps, payroll_exceptions):
            with open(modulo.__file__, "rb") as handle:
                huella.update(handle.read())
        self.assertEqual(gusto_export.VERSION_DEL_RESULTADO, huella.hexdigest()[:12])

    def test_la_prima_que_no_tiene_renglon_tampoco_manda_a_dar_de_alta(self):
        """Un turno cerrado con las horas en cero dispara la violacion: queda
        con prima y sin horas. Su instruccion decia "o darlo de alta en Gusto"."""
        rita = self.esc.empleado("National City", "Sinalta", "Rita", en_el_mapeo=False)
        self.esc.turno(rita, SEMANA_1[0], horas=7.0)["regularHours"] = 0.0
        resultado = self.esc.correr(self.INICIO, self.FIN)
        fila = self.fila_de(resultado, "Sinalta")
        self.assertEqual((fila["horas"], fila["prima"]), (0.0, 1.0))
        self.assertNotIn("alta", fila["que_hacer"])


class TestElRepartoDeLosRetenidos(ConEscenario):
    """Cada retenido trae regular, overtime y doble, con las reglas del motor.

    A esa gente se le paga a mano. La lista daba solo el total, y con el total
    solo se le puede pagar de menos el overtime: de los 10 retenidos de un
    periodo real, cuatro traian overtime y la lista no lo decia.
    """

    # Semana 1: siete dias seguidos, uno arriba de 12 h. Semana 2: tres dias.
    HORAS = dict(zip(SEMANA_1 + SEMANA_2[:3],
                     (8.0, 9.5, 13.5, 8.0, 7.25, 8.0, 9.0, 10.0, 6.33, 4.1)))

    def _la_misma_quincena(self, ligada: bool):
        """La misma persona y los mismos turnos, ligada a Gusto o sin ligar."""
        esc = toast_falso.Escenario()
        self.addCleanup(esc.limpiar)
        if ligada:
            lola = esc.empleado("Gaslamp Quarter", "Nueva", "Lola", gusto_id="g00009")
        else:
            lola = esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        for dia, horas in self.HORAS.items():
            esc.turno(lola, dia, horas=horas, con_meal=True)
        return esc.correr(self.INICIO, self.FIN), lola

    def test_es_el_reparto_que_habria_escrito_el_csv(self):
        """Regla diaria, 40 semanales, doble arriba de 12 h y septimo dia: quien
        paga a mano usa los numeros que habria llevado el archivo."""
        en_el_csv, _ = self._la_misma_quincena(ligada=True)
        renglon = next(f for f in en_el_csv["by_company"][GASLAMP]
                       if f["gusto_employee_id"] == "g00009")
        retenida, guid = self._la_misma_quincena(ligada=False)
        fila = next(h for h in retenida["held_back"] if h["toast_guid"] == guid)

        self.assertEqual(
            (f"{fila['regular']:.2f}", f"{fila['overtime']:.2f}", f"{fila['doble']:.2f}"),
            (renglon["regular_hours"], renglon["overtime_hours"],
             renglon["double_overtime_hours"]))
        self.assertEqual((fila["horas"], fila["regular"], fila["overtime"], fila["doble"]),
                         (83.68, 58.43, 22.75, 2.5))
        aviso = next(a for a in retenida["avisos"] if a.get("retenido") == fila["clave"])
        self.assertIn("con 83.68 h (58.43 regulares, 22.75 de overtime, 2.50 dobles)",
                      aviso["texto"])

    def test_el_diagnostico_tambien_dice_el_reparto(self):
        """Quien revisa una corrida desde afuera ve los mismos tres numeros."""
        retenida, _ = self._la_misma_quincena(ligada=False)
        diagnostico = gusto_export.formatear_diagnostico(retenida, self.INICIO, self.FIN)
        seccion = diagnostico.split("NO ENTRARON AL CSV")[1].split("BLOQUEA")[0]
        self.assertIn("se pagan a mano con estas horas", seccion)
        self.assertRegex(seccion, r"83\.68 h  reg 58\.43  OT 22\.75  DT 2\.50")
        self.assertEqual(gusto_export.reparto_en_columnas(
            {"horas": 0.0, "regular": None}), "",
            "sin horas no hay reparto que decir")
        self.assertEqual(gusto_export.reparto_en_columnas(
            {"horas": 8.0, "regular": None}), "reparto sin calcular")

    def test_las_tres_suman_sus_horas_en_todas_las_filas(self):
        """Tambien cuando el dia se parte entre un puesto que si entra al CSV y
        uno que no, y a cada pedazo le toca una fraccion del overtime."""
        esc = self.esc
        esc.jobs_sin_mapear = {"Raro"}
        lola = esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        dos = esc.empleado("National City", "Dospuestos", "Ugo", gusto_id="n00050")
        esc.renglon_de_gusto("National City", "Dospuestos", "Ugo", "n00050", job="Lead")
        otro = esc.empleado("Gaslamp Quarter", "Otropuesto", "Vera", gusto_id="g00060")
        esc.renglon_de_gusto("Gaslamp Quarter", "Otropuesto", "Vera", "g00060", job="Lead")
        for dia, horas in self.HORAS.items():
            esc.turno(lola, dia, horas=horas, con_meal=True)
        esc.turno(dos, SEMANA_1[0], horas=5.6, job="Taquero")
        esc.turno(dos, SEMANA_1[0], horas=7.77, job="Raro")       # 13.37 h ese dia
        esc.turno(dos, SEMANA_1[1], horas=4.01, job="Raro")
        esc.turno(otro, SEMANA_1[2], horas=10.0, job="Dishwasher", con_meal=True)
        resultado = esc.correr(self.INICIO, self.FIN)

        con_horas = [h for h in resultado["held_back"] if h["horas"] > 0]
        self.assertEqual(len(con_horas), 3)
        for fila in con_horas:
            with self.subTest(quien=fila["nombre"]):
                partes = (fila["regular"], fila["overtime"], fila["doble"])
                self.assertNotIn(None, partes)
                self.assertEqual(round(sum(partes), 2), fila["horas"])
                self.assertEqual([round(p, 2) for p in partes], list(partes))
                self.assertTrue(all(p >= 0 for p in partes))
        # De las 13.37 h de ese dia (8 regulares, 4 de overtime, 1.37 dobles),
        # a las 7.77 sin destino les toca su proporcion; las 4.01 del otro dia
        # son todas regulares.
        ugo = self.fila_de(resultado, "Dospuestos")
        self.assertEqual((ugo["horas"], ugo["regular"], ugo["overtime"], ugo["doble"]),
                         (11.78, 8.66, 2.32, 0.8))
        # Un puesto que no esta entre los suyos: la celda ya traia su reparto.
        vera = self.fila_de(resultado, "Otropuesto")
        self.assertEqual((vera["horas"], vera["regular"], vera["overtime"], vera["doble"]),
                         (10.0, 8.0, 2.0, 0.0))
        # Y nada de esto movio el cuadre.
        self.assertAlmostEqual(toast_falso.hueco_de_horas(resultado), 0.0, places=2)

    def test_el_centesimo_que_sobra_va_a_la_parte_mas_grande(self):
        """Redondear cada parte por su lado puede dar tres numeros que no suman
        el total: 2.004 + 2.004 + 2.002 son 6.01, y redondeados, 6.00."""
        partes = gusto_export.reparto_que_suma(
            6.01, {"regular": 2.004, "overtime": 2.004, "double": 2.002})
        self.assertEqual(partes, {"regular": 2.01, "overtime": 2.0, "doble": 2.0})
        todo_overtime = gusto_export.reparto_que_suma(
            7.99, {"regular": 0.0, "overtime": 7.9949, "double": 0.0})
        self.assertEqual(todo_overtime, {"regular": 0.0, "overtime": 7.99, "doble": 0.0},
                         "el ajuste no puede inventar horas regulares")

    def test_sin_horas_o_sin_reparto_las_celdas_van_vacias(self):
        vacio = {"regular": None, "overtime": None, "doble": None}
        self.assertEqual(gusto_export.reparto_que_suma(0.0, {"regular": 0.0}), vacio)
        self.assertEqual(gusto_export.reparto_que_suma(8.0, None), vacio)
        self.assertEqual(
            gusto_export.reparto_que_suma(8.0, {"regular": 5.0, "overtime": 1.0}), vacio,
            "partes que no dan el total no se afirman")

    def test_cada_fila_trae_su_registro_de_toast_y_su_sucursal(self):
        """Es lo que hace falta para ligar el registro desde la pantalla."""
        a = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        b = self.esc.empleado("National City", "Nueva", "Lola", en_el_mapeo=False)
        self.esc.turno(a, SEMANA_1[0], horas=6.0)
        self.esc.turno(b, SEMANA_1[1], horas=5.0)
        resultado = self.esc.correr(self.INICIO, self.FIN)
        self.assertEqual(
            sorted((h["toast_guid"], h["sucursal"], h["horas"])
                   for h in resultado["held_back"]),
            sorted([(a, "Gaslamp Quarter", 6.0), (b, "National City", 5.0)]))


def fila_de_prueba(nombre, horas, regular=None, overtime=None, doble=None, **campos):
    """Una fila de retenidos armada a mano, con las llaves que trae build()."""
    fila = {"nombre": nombre, "sucursal": "Gaslamp Quarter", "toast_guid": "",
            "horas": horas, "regular": regular, "overtime": overtime, "doble": doble,
            "tips": 0.0, "prima": 0.0, "motivo": "un motivo", "detalle": "",
            "que_hacer": "pagarle a mano"}
    fila.update(campos)
    return fila












class TestElResumenDeLaCorrida(unittest.TestCase):
    """Lo que este archivo le deja a la pantalla cuando termina de correr.

    El letrero del boton sale de aqui y no de leer la salida cruda: de cada
    falla, el mensaje de la asercion (o la primera linea del docstring) sin la
    traza; de cada prueba saltada, si era de las que revisan los archivos.
    """

    @staticmethod
    def _correr(*clases):
        suite = unittest.TestSuite()
        for clase in clases:
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(clase))
        return CorredorConResumen(stream=io.StringIO(), verbosity=0).run(suite)

    def test_de_cada_falla_guarda_el_mensaje_y_no_la_traza(self):
        class DeEjemplo(unittest.TestCase):
            def test_las_horas_cuadran(self):
                """Las horas de Toast son las de los archivos."""
                self.assertTrue(False, "Las horas de Toast cambiaron: vuelve a generar.")

            def test_cada_renglon_trae_su_identidad(self):
                """Ningun renglon del archivo viene sin su id de Gusto."""
                self.assertEqual(["alguien"], [])

            def test_toast_responde(self):
                raise RuntimeError("No se pudo hablar con Toast despues de 6 intentos.")

            def test_algo_que_nadie_previo(self):
                return {}["no_esta"]

            def test_que_pasa(self):
                pass

        resumen = resumen_de_la_corrida(self._correr(DeEjemplo))
        self.assertEqual((resumen["corridas"], resumen["pasaron"], resumen["ok"]),
                         (5, 1, False))
        fallas = {f["titulo"]: (f["tipo"], f["mensaje"]) for f in resumen["fallas"]}
        self.assertEqual(fallas, {
            # El mensaje propio de la asercion, sin el "False is not true".
            "Al revisar: las horas cuadran":
                ("falla", "Las horas de Toast cambiaron: vuelve a generar."),
            # Sin mensaje propio, la primera linea del docstring.
            "Al revisar: cada renglon trae su identidad":
                ("falla", "Ningun renglon del archivo viene sin su id de Gusto."),
            # Un error que la herramienta ya explica se dice tal cual.
            "Al revisar: toast responde":
                ("error", "No se pudo hablar con Toast despues de 6 intentos."),
            "Al revisar: algo que nadie previo":
                ("error", "error inesperado (KeyError: 'no_esta')"),
        })
        self.assertNotIn("Traceback", json.dumps(resumen))

    def test_dice_si_la_prueba_saltada_revisaba_los_archivos(self):
        class RevisaLoGenerado(unittest.TestCase):
            VERIFICA_LA_CORRIDA = True

            def test_los_archivos(self):
                self.skipTest("todavia no hay archivos generados que revisar")

        class DeDesarrollo(unittest.TestCase):
            def test_el_reporte_de_referencia(self):
                self.skipTest("sin reporte de referencia")

        resumen = resumen_de_la_corrida(self._correr(RevisaLoGenerado, DeDesarrollo))
        self.assertTrue(resumen["ok"])
        self.assertEqual(
            [(s["motivo"], s["verifica_archivos"]) for s in resumen["saltadas"]],
            [("todavia no hay archivos generados que revisar", True),
             ("sin reporte de referencia", False)])

    def test_una_clase_que_se_salta_entera_tambien_se_reconoce(self):
        """Sin archivos generados, TestContratoDelCSV se salta desde su
        preparacion: unittest ya no entrega la prueba, solo su nombre."""
        vacia = tempfile.mkdtemp(prefix="sin_csv_")
        self.addCleanup(shutil.rmtree, vacia, True)
        self.addCleanup(globals().__setitem__, "CSV_DIR", CSV_DIR)
        globals()["CSV_DIR"] = vacia
        resumen = resumen_de_la_corrida(self._correr(TestContratoDelCSV))
        self.assertEqual(
            [(s["motivo"], s["verifica_archivos"]) for s in resumen["saltadas"]],
            [(MOTIVO_SIN_ARCHIVOS, True)])
        self.assertEqual(resumen["pasaron"], 0)

    def test_lleva_lo_que_las_pruebas_quieren_decir_cuando_todo_sale_bien(self):
        self.addCleanup(NOTAS_DEL_RESUMEN.clear)
        NOTAS_DEL_RESUMEN.append("Las horas coinciden con Toast.")
        resumen = resumen_de_la_corrida(self._correr())
        self.assertEqual(resumen["notas"], ["Las horas coinciden con Toast."])
        self.assertEqual(json.loads(json.dumps(resumen)), resumen,
                         "el resumen se guarda como JSON")


class TestRegistrosExcluidosConHoras(ConEscenario):
    """Un registro marcado EXCLUIR que tiene horas se dice, con nombre y horas.

    Sus horas se descartan de los dos lados del cuadre, sin fila y sin aviso.
    Para una cuenta de dispositivo esta bien. Pero la marca la pone build_maps
    por un pedazo del nombre ("training", "login", "kds"): si quien quedo
    excluido es una persona que trabajo, nadie se enteraba.
    """

    def setUp(self):
        super().setUp()
        self.ana = self.esc.empleado("National City", "Ejemplo", "Ana", gusto_id="n00001")
        self.esc.turno(self.ana, SEMANA_1[0], horas=8.0, con_meal=True)
        self.sin_el = self.esc.correr(self.INICIO, self.FIN)
        self.cuenta = self.esc.empleado("National City", "Training", "Beto",
                                        accion="EXCLUIR")

    def test_con_horas_se_avisa_con_su_nombre_y_sus_horas(self):
        self.esc.turno(self.cuenta, SEMANA_1[1], horas=6.5)
        self.esc.turno(self.cuenta, SEMANA_1[2], horas=5.0)
        resultado = self.esc.correr(self.INICIO, self.FIN)
        avisos = [a for a in resultado["avisos"] if a["tipo"] == "excluido_con_horas"]
        self.assertEqual(len(avisos), 1)
        aviso = avisos[0]
        self.assertEqual(aviso["nivel"], "informativo")
        self.assertEqual((aviso["nombre"], aviso["sucursal"], aviso["toast_guid"],
                          aviso["horas"]),
                         ("Training, Beto", "National City", self.cuenta, 11.5))
        self.assertIn("Training, Beto (National City) esta marcado EXCLUIR", aviso["texto"])
        self.assertIn("tiene 11.50 h en este periodo", aviso["texto"])
        self.assertIn("Revisa si debe seguir excluido", aviso["texto"])
        self.assertEqual(resultado["hours_excluded"], 11.5)
        self.assertEqual(resultado["excluidos_con_horas"][0]["horas"], 11.5)

        diagnostico = gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN)
        self.assertRegex(diagnostico,
                         r"horas de registros EXCLUIR\s+11\.50\s+en 1 registro")
        self.assertIn(aviso["texto"], diagnostico)

    def test_no_cambia_el_csv_ni_el_cuadre(self):
        self.esc.turno(self.cuenta, SEMANA_1[1], horas=6.5)
        resultado = self.esc.correr(self.INICIO, self.FIN)
        self.assertEqual(resultado["by_company"], self.sin_el["by_company"])
        for clave in ("hours_reported", "hours_placed", "hours_held", "problems",
                      "held_back"):
            self.assertEqual(resultado[clave], self.sin_el[clave], clave)

    def test_sin_horas_no_hay_nada_que_avisar(self):
        resultado = self.esc.correr(self.INICIO, self.FIN)
        self.assertEqual(
            [a for a in resultado["avisos"] if a["tipo"] == "excluido_con_horas"], [])
        self.assertEqual(resultado["hours_excluded"], 0.0)
        self.assertNotIn("registros EXCLUIR", gusto_export.formatear_diagnostico(
            resultado, self.INICIO, self.FIN))


class TestTurnosRepetidos(ConEscenario):
    """Si Toast devuelve el mismo turno dos veces, se cuenta una.

    La consulta es un dia por llamada y build() juntaba todo lo que llegara. Con
    los datos de hoy Toast no repite ninguno; el dia que lo haga, repetido se
    pagaria doble y con overtime de mas.
    """

    def setUp(self):
        super().setUp()
        self.ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.turno = self.esc.turno(self.ana, SEMANA_1[0], horas=9.0, con_meal=True)
        self.esc.turno(self.ana, SEMANA_1[2], horas=6.0)
        self.una_vez = self.esc.correr(self.INICIO, self.FIN)

    def test_el_mismo_turno_en_dos_dias_se_cuenta_una_vez(self):
        self.esc.repetir_turno(self.turno, SEMANA_1[1])
        resultado = self.esc.correr(self.INICIO, self.FIN)
        self.assertEqual(resultado["hours_reported"], 15.0, "9 + 6, no 9 + 9 + 6")
        self.assertEqual(resultado["by_company"], self.una_vez["by_company"],
                         "el archivo sale igual que si Toast no lo hubiera repetido")
        avisos = [a for a in resultado["avisos"] if a["tipo"] == "turnos_repetidos"]
        self.assertEqual([(a["nivel"], a["sucursal"], a["turnos"], a["horas"])
                          for a in avisos],
                         [("informativo", "Gaslamp Quarter", 1, 9.0)])
        self.assertIn("Toast devolvio 1 turno(s) repetido(s)", avisos[0]["texto"])
        self.assertIn("Se contaron una sola vez", avisos[0]["texto"])
        self.assertIn("turnos repetidos quitados", gusto_export.formatear_diagnostico(
            resultado, self.INICIO, self.FIN))

    def test_sin_repetidos_no_hay_aviso(self):
        self.assertEqual(
            [a for a in self.una_vez["avisos"] if a["tipo"] == "turnos_repetidos"], [])

    def test_dos_turnos_distintos_del_mismo_dia_no_son_repetidos(self):
        """Lo que se compara es el guid del turno, no la persona ni el dia."""
        self.esc.turno(self.ana, SEMANA_1[0], horas=2.0, job="Lead")
        resultado = self.esc.correr(self.INICIO, self.FIN)
        self.assertEqual(resultado["hours_reported"], 17.0)
        self.assertEqual(
            [a for a in resultado["avisos"] if a["tipo"] == "turnos_repetidos"], [])

    def test_dos_checadas_del_mismo_dia_en_el_mismo_puesto_son_dos_turnos(self):
        """Quien sale y vuelve a checar tiene dos turnos, cada uno con su guid:
        eso no es un repetido y se pagan los dos."""
        self.esc.turno(self.ana, SEMANA_1[0], horas=2.0)
        resultado = self.esc.correr(self.INICIO, self.FIN)
        self.assertEqual(resultado["hours_reported"], 17.0)
        self.assertEqual(
            [a for a in resultado["avisos"] if a["tipo"] == "turnos_repetidos"], [])

    def test_el_cuadre_contra_toast_tampoco_lo_cuenta_doble(self):
        self.esc.repetir_turno(self.turno, SEMANA_1[1])
        self.generar()
        cuadre = self.cuadre()
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual((cuadre["toast"], cuadre["csv"]), (15.0, 15.0))


class TestTurnoCerradoEnCero(ConEscenario):
    """Un turno con salida que Toast deja en 0 h pagables se avisa.

    Ese turno vale 0 en la nomina y nada lo decia. En los datos reales son solo
    checadas de segundos, de alguien que se equivoco de boton, y esas no se
    avisan. Media hora en cero es otra cosa: trabajo que no se esta pagando.
    """

    def setUp(self):
        super().setUp()
        self.ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.turno(self.ana, SEMANA_1[0], horas=8.0, con_meal=True)

    def _en_cero(self, minutos, dia=SEMANA_1[2], **cambios):
        """Un turno cerrado de esa duracion que Toast dejo sin horas."""
        turno = self.esc.turno(self.ana, dia, horas=minutos / 60)
        turno.update({"regularHours": 0.0, "overtimeHours": 0.0, **cambios})
        return turno

    def _avisos(self):
        resultado = self.esc.correr(self.INICIO, self.FIN)
        return [a for a in resultado["avisos"] if a["tipo"] == "turno_cerrado_en_cero"]

    def test_media_hora_en_cero_se_avisa_con_persona_dia_y_duracion(self):
        self._en_cero(30)
        avisos = self._avisos()
        self.assertEqual(len(avisos), 1)
        aviso = avisos[0]
        self.assertEqual((aviso["nivel"], aviso["grupo"]), ("accion", "turnos"))
        self.assertEqual((aviso["nombre"], aviso["dia"], aviso["sucursal"],
                          aviso["minutos"], aviso["toast_guid"]),
                         ("Prueba, Ana", "20260907", "Gaslamp Quarter", 30.0, self.ana))
        self.assertIn("Prueba, Ana tiene un turno cerrado el lunes 7 de sep en "
                      "Gaslamp Quarter que duro 30 min y en Toast vale 0 horas",
                      aviso["texto"])

    def test_las_horas_sin_dato_cuentan_igual_que_cero(self):
        self._en_cero(95, regularHours=None, overtimeHours=None)
        avisos = self._avisos()
        self.assertEqual(len(avisos), 1)
        self.assertIn("que duro 1 h 35 min", avisos[0]["texto"])

    def test_una_checada_de_segundos_no_se_avisa(self):
        self._en_cero(0.5)
        self.assertEqual(self._avisos(), [])

    def test_el_aviso_arranca_arriba_de_cinco_minutos(self):
        self.assertEqual(gusto_export.MINUTOS_DE_UN_TURNO_EN_CERO, 5)
        self._en_cero(5)
        self.assertEqual(self._avisos(), [], "cinco minutos justos todavia no")
        self._en_cero(6, dia=SEMANA_1[3])
        self.assertEqual([a["minutos"] for a in self._avisos()], [6.0])

    def test_un_turno_que_si_vale_horas_no_se_avisa(self):
        self.assertEqual(self._avisos(), [], "el turno de 8 h de Ana esta bien")

    def test_un_turno_abierto_no_es_un_turno_en_cero(self):
        """Sin salida no hay duracion que medir, y ya tiene su propio aviso."""
        self._en_cero(120, outDate=None)
        resultado = self.esc.correr(self.INICIO, self.FIN)
        tipos = [a["tipo"] for a in resultado["avisos"]]
        self.assertIn("turno_sin_clock_out", tipos)
        self.assertNotIn("turno_cerrado_en_cero", tipos)

    def test_no_cambia_lo_que_va_al_csv(self):
        antes = self.esc.correr(self.INICIO, self.FIN)["by_company"]
        self._en_cero(30)
        self.assertEqual(self.esc.correr(self.INICIO, self.FIN)["by_company"], antes)


class TestFechasEnPalabras(unittest.TestCase):
    """Los avisos nuevos dicen el dia como lo lee una persona, no como YYYYMMDD."""

    def test_el_dia(self):
        self.assertEqual(gusto_export.dia_en_palabras("20261117"), "martes 17 de nov")
        self.assertEqual(gusto_export.dia_en_palabras(20260905), "sabado 5 de sep")
        self.assertEqual(gusto_export.dia_en_palabras(date(2026, 1, 1)), "jueves 1 de ene")

    def test_la_hora_en_hora_de_california(self):
        """La hora de lectura de Toast llega como fecha o como texto ISO; con
        zona, se dice en la hora del restaurante."""
        self.assertEqual(gusto_export.hora_en_palabras(datetime(2026, 11, 28, 16, 5)),
                         "sabado 28 de nov a las 16:05")
        self.assertEqual(gusto_export.hora_en_palabras("2026-11-29T00:05:00+00:00"),
                         "sabado 28 de nov a las 16:05")
        self.assertEqual(gusto_export.hora_en_palabras("el sabado en la tarde"),
                         "el sabado en la tarde", "un texto que no es fecha se deja")

    def test_la_duracion(self):
        for minutos, dicho in ((2.4, "2 min"), (30, "30 min"), (60, "1 h"),
                               (95.4, "1 h 35 min"), (600, "10 h")):
            with self.subTest(minutos=minutos):
                self.assertEqual(gusto_export.duracion_en_palabras(minutos), dicho)


class TestElContratoConArchivosDeMentiras(ConEscenario):
    """El contrato del CSV, revisado sobre archivos que arma el Toast de mentiras.

    TestContratoDelCSV solo corre si ya hay archivos generados, asi que sin
    credenciales nunca se veia correr. Aqui se le dan los de una corrida de
    mentiras, con la configuracion de esa corrida: es tambien como lo corre el
    boton de la pantalla, que trabaja con su propia copia de los templates.
    """

    def setUp(self):
        super().setUp()
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.renglon_de_gusto("Gaslamp Quarter", "Prueba", "Ana", "g00001", job="Lead")
        ciro = self.esc.empleado("National City", "Ejemplo", "Ciro", gusto_id="n00001")
        self.esc.turno(ana, SEMANA_1[0], horas=13.0)        # prima y doble
        self.esc.turno(ana, SEMANA_1[1], horas=5.0, job="Lead")
        self.esc.turno(ciro, SEMANA_1[2], horas=6.0)
        self.generar(tip_reports={
            GASLAMP: reporte_de_tips(("Ana Prueba", "Taquero", 80.0)),
            BONITA: reporte_de_tips(("Ciro Ejemplo", "Taquero", 40.0))})

    def _contrato(self):
        """Corre TestContratoDelCSV sobre la carpeta de esta corrida."""
        self.addCleanup(globals().__setitem__, "CSV_DIR", CSV_DIR)
        globals()["CSV_DIR"] = self.carpeta
        with self.esc.configuracion():
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestContratoDelCSV)
            return CorredorConResumen(stream=io.StringIO(), verbosity=0).run(suite)

    def test_los_archivos_de_una_corrida_cumplen_el_contrato(self):
        resultado = self._contrato()
        self.assertEqual((resultado.testsRun, resultado.pasaron), (5, 5),
                         resultado.fallas_en_palabras)
        self.assertEqual(resultado.skipped, [])

    def test_compara_contra_el_template_de_la_corrida(self):
        """Si no encontrara el template de la corrida no compararia nada, y un
        title cambiado pasaria: es lo unico que le dice a Gusto a que puesto va
        cada renglon."""
        ruta = self.escritos["csv"][GASLAMP]
        filas = self.leer_csv(ruta)
        filas[1]["title"] = "Otro puesto"
        toast_payroll.write_csv(ruta, filas, gusto_export.GUSTO_COLUMNS)
        resultado = self._contrato()
        self.assertEqual([f["titulo"] for f in resultado.fallas_en_palabras],
                         ["Renglones del archivo contra la plantilla de Gusto"])


# ── el reparto contra Toast y el momento de la lectura ──
#
# Quien corre la nomina compara el archivo contra Toast columna por columna.
# El total de cada persona es el mismo; a unas pocas les cambia en que columna
# caen las horas, por dos reglas de California que Toast no aplica. Aqui se
# prueba que la herramienta lo explique persona por persona, que diga cuando
# leyo Toast y que avise de lo que se toco en Toast despues del cierre.

LUNES = 0


class TestElSeptimoDiaConOtroInicioDeSemana(unittest.TestCase):
    """El septimo dia se mide en la MISMA semana laboral que las 40 horas.

    is_seventh_consecutive_day armaba la semana con el inicio por default
    (sabado) aunque compute_overtime recibiera otro. No llego a afectar porque
    el inicio siempre ha sido sabado; con cualquier otro, el septimo dia se
    habria pagado en la semana equivocada.
    """

    # Siete dias seguidos de 6 h: de lunes 7 a domingo 13 de septiembre...
    DE_LUNES_A_DOMINGO = {f"202609{dia:02d}": 6.0 for dia in range(7, 14)}
    # ...y de sabado 5 a viernes 11.
    DE_SABADO_A_VIERNES = {f"202609{dia:02d}": 6.0 for dia in range(5, 12)}

    @staticmethod
    def septimos(calculo) -> list:
        return [dia for dia, partes in sorted(calculo["days"].items())
                if partes["rule"].startswith(ca_overtime.RULE_SEVENTH_DAY)]

    def test_con_semana_de_lunes_a_domingo_el_septimo_dia_es_el_domingo(self):
        calculo = compute_overtime({"X": self.DE_LUNES_A_DOMINGO}, LUNES)["X"]
        self.assertEqual(self.septimos(calculo), [date(2026, 9, 13)])
        self.assertEqual(calculo["totals"],
                         {"regular": 36.0, "overtime": 6.0, "double": 0.0})

    def test_con_semana_de_lunes_siete_dias_de_sabado_a_viernes_no_son_una_semana(self):
        """Son el fin de una semana laboral y el principio de la siguiente."""
        calculo = compute_overtime({"X": self.DE_SABADO_A_VIERNES}, LUNES)["X"]
        self.assertEqual(self.septimos(calculo), [])
        self.assertEqual(calculo["totals"],
                         {"regular": 42.0, "overtime": 0.0, "double": 0.0})

    def test_la_funcion_usa_el_inicio_de_semana_que_recibe(self):
        trabajados = {date(2026, 9, dia) for dia in range(7, 14)}
        domingo = date(2026, 9, 13)
        self.assertTrue(
            ca_overtime.is_seventh_consecutive_day(domingo, trabajados, LUNES))
        self.assertFalse(
            ca_overtime.is_seventh_consecutive_day(domingo, trabajados, SABADO))
        self.assertFalse(
            ca_overtime.is_seventh_consecutive_day(date(2026, 9, 12), trabajados, LUNES),
            "el sabado es el sexto dia de esa semana, no el septimo")

    def test_con_sabado_todo_sale_igual_que_siempre(self):
        por_default = compute_overtime({"X": self.DE_SABADO_A_VIERNES})["X"]
        self.assertEqual(por_default,
                         compute_overtime({"X": self.DE_SABADO_A_VIERNES}, SABADO)["X"])
        self.assertEqual(self.septimos(por_default), [date(2026, 9, 11)])
        self.assertEqual(por_default["totals"],
                         {"regular": 36.0, "overtime": 6.0, "double": 0.0})
        de_lunes = compute_overtime({"X": self.DE_LUNES_A_DOMINGO})["X"]
        self.assertEqual(self.septimos(de_lunes), [])
        self.assertEqual(de_lunes["totals"],
                         {"regular": 42.0, "overtime": 0.0, "double": 0.0})


def fuente_de(archivo: str) -> str:
    """El codigo de un archivo de la herramienta, como texto."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), archivo),
              encoding="utf-8") as handle:
        return handle.read()


class TestElCierreConHoraDeCalifornia(unittest.TestCase):
    """Un periodo cierra el sabado a las 4 a.m. de California.

    previous_closed_pay_period le preguntaba la fecha al servidor, que en la
    nube va en UTC: el viernes a las 4 de la tarde de California ya era sabado
    para el, y la pantalla ofrecia el periodo como cerrado con gente todavia
    trabajando. app.py repetia el error al decidir si un periodo seguia abierto.
    """

    # El periodo del 14 al 27 de noviembre de 2026 termina en viernes.
    EL_ANTERIOR = (date(2026, 10, 31), date(2026, 11, 13))
    EL_QUE_CIERRA = (date(2026, 11, 14), date(2026, 11, 27))
    VIERNES_2359 = (2026, 11, 27, 23, 59)
    SABADO_0359 = (2026, 11, 28, 3, 59)
    SABADO_0400 = (2026, 11, 28, 4, 0)

    def test_el_dia_de_negocio_cambia_a_las_cuatro_de_la_manana(self):
        for partes, dia in ((self.VIERNES_2359, date(2026, 11, 27)),
                            ((2026, 11, 28, 0, 0), date(2026, 11, 27)),
                            (self.SABADO_0359, date(2026, 11, 27)),
                            (self.SABADO_0400, date(2026, 11, 28))):
            with self.subTest(hora=partes):
                self.assertEqual(toast_payroll.dia_de_negocio(en_california(*partes)), dia)

    def test_el_periodo_no_cierra_hasta_el_sabado_a_las_cuatro(self):
        for partes, periodo in ((self.VIERNES_2359, self.EL_ANTERIOR),
                                (self.SABADO_0359, self.EL_ANTERIOR),
                                (self.SABADO_0400, self.EL_QUE_CIERRA)):
            with self.subTest(hora=partes):
                self.assertEqual(
                    toast_payroll.previous_closed_pay_period(
                        ahora=en_california(*partes))[:2], periodo)

    def test_con_el_reloj_del_servidor_en_utc_el_cierre_no_se_adelanta(self):
        """Lo que pasaba: viernes 4 de la tarde en California, sabado en UTC."""
        poner_el_reloj(datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc), self.addCleanup)
        self.assertEqual(toast_payroll.dia_de_negocio(), date(2026, 11, 27))
        self.assertEqual(toast_payroll.previous_closed_pay_period()[:2], self.EL_ANTERIOR)
        # Las 12:00 UTC del sabado son las 4:00 a.m. de California: ya cerro.
        poner_el_reloj(datetime(2026, 11, 28, 11, 59, tzinfo=timezone.utc), self.addCleanup)
        self.assertEqual(toast_payroll.previous_closed_pay_period()[:2], self.EL_ANTERIOR)
        poner_el_reloj(datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc), self.addCleanup)
        self.assertEqual(toast_payroll.previous_closed_pay_period()[:2], self.EL_QUE_CIERRA)

    def test_el_fin_de_semana_en_que_cambia_el_horario(self):
        """El domingo 1 de noviembre de 2026 el reloj se atrasa una hora a las
        2 a.m. El periodo del 17 al 30 de octubre cierra el sabado 31, y el
        corte del dia de negocio sigue siendo a las 4 del reloj de pared."""
        utc = timezone.utc
        self.assertEqual(toast_payroll.cierre_del_periodo(date(2026, 10, 30)).isoformat(),
                         "2026-10-31T04:00:00-07:00")
        el_de_antes = (date(2026, 10, 3), date(2026, 10, 16))
        el_de_octubre = (date(2026, 10, 17), date(2026, 10, 30))
        for instante, periodo in (
                (en_california(2026, 10, 31, 3, 59), el_de_antes),
                (en_california(2026, 10, 31, 4, 0), el_de_octubre),
                (datetime(2026, 10, 31, 10, 59, tzinfo=utc), el_de_antes),
                (datetime(2026, 10, 31, 11, 0, tzinfo=utc), el_de_octubre),
                # El domingo del cambio el periodo sigue siendo ese.
                (datetime(2026, 11, 1, 9, 30, tzinfo=utc), el_de_octubre)):
            with self.subTest(instante=instante.isoformat()):
                self.assertEqual(
                    toast_payroll.previous_closed_pay_period(ahora=instante)[:2], periodo)
        for instante, dia in (
                (datetime(2026, 11, 1, 8, 30, tzinfo=utc), date(2026, 10, 31)),   # 1:30, verano
                (datetime(2026, 11, 1, 9, 30, tzinfo=utc), date(2026, 10, 31)),   # 1:30 otra vez
                (datetime(2026, 11, 1, 11, 59, tzinfo=utc), date(2026, 10, 31)),  # 3:59
                (datetime(2026, 11, 1, 12, 0, tzinfo=utc), date(2026, 11, 1)),    # 4:00
                # Y en marzo, cuando de las 2 se salta a las 3.
                (datetime(2026, 3, 8, 10, 59, tzinfo=utc), date(2026, 3, 7)),     # 3:59
                (datetime(2026, 3, 8, 11, 0, tzinfo=utc), date(2026, 3, 8))):     # 4:00
            with self.subTest(instante=instante.isoformat()):
                self.assertEqual(toast_payroll.dia_de_negocio(instante), dia)
        # El cierre siguiente ya cae en horario de invierno.
        self.assertEqual(toast_payroll.cierre_del_periodo(date(2026, 11, 13)).isoformat(),
                         "2026-11-14T04:00:00-08:00")

    def test_un_instante_sin_zona_se_toma_como_hora_de_california(self):
        self.assertEqual(toast_payroll.dia_de_negocio(datetime(*self.SABADO_0359)),
                         date(2026, 11, 27))
        self.assertEqual(toast_payroll.dia_de_negocio(datetime(*self.SABADO_0400)),
                         date(2026, 11, 28))

    def test_con_un_dia_ya_calculado_responde_como_siempre(self):
        """`today` sigue sirviendo: es un dia de negocio que alguien ya calculo."""
        self.assertEqual(toast_payroll.previous_closed_pay_period(date(2026, 11, 27))[:2],
                         self.EL_ANTERIOR)
        self.assertEqual(toast_payroll.previous_closed_pay_period(date(2026, 11, 28))[:2],
                         self.EL_QUE_CIERRA)

    def test_la_pantalla_decide_con_el_mismo_reloj(self):
        import ast
        from types import SimpleNamespace
        node = next(n for n in ast.parse(fuente_de("app.py")).body if isinstance(n, ast.FunctionDef) and n.name == "closed")
        ns = {"tp": toast_payroll}
        exec(compile(ast.Module(body=[node],type_ignores=[]), "app.py", "exec"), ns)
        viernes = date(2026, 11, 27)
        for partes in (self.VIERNES_2359, self.SABADO_0359):
            poner_el_reloj(en_california(*partes), self.addCleanup)
            self.assertFalse(ns["closed"](viernes))
        poner_el_reloj(en_california(*self.SABADO_0400), self.addCleanup)
        self.assertTrue(ns["closed"](viernes))

    def test_la_linea_de_comandos_no_corre_un_periodo_que_no_ha_cerrado(self):
        self.addCleanup(setattr, sys, "argv", sys.argv)
        sys.argv = ["gusto_export.py", "--start", "2026-11-14", "--end", "2026-11-27"]

        # Si deja pasar el periodo, lo siguiente es pedir las credenciales:
        # aqui no las hay, y asi no se llama a Toast.
        def sin_credenciales():
            raise RuntimeError("en esta prueba no hay credenciales de Toast")
        self.addCleanup(setattr, gusto_export, "ToastClient", gusto_export.ToastClient)
        gusto_export.ToastClient = type(
            "SinCredenciales", (), {"from_env": staticmethod(sin_credenciales)})

        def correr():
            errores = io.StringIO()
            with contextlib.redirect_stderr(errores):
                with contextlib.redirect_stdout(io.StringIO()):
                    return gusto_export.main(), errores.getvalue()

        poner_el_reloj(en_california(*self.SABADO_0359), self.addCleanup)
        codigo, dicho = correr()
        self.assertEqual(codigo, 2)
        self.assertIn("todavia hay gente checando", dicho)
        self.assertIn("El periodo cierra el sabado 28 de nov a las 04:00, hora de "
                      "California", dicho)
        poner_el_reloj(en_california(*self.SABADO_0400), self.addCleanup)
        codigo, dicho = correr()
        self.assertEqual(codigo, 1, "ya cerro: lo unico que falta son las credenciales")
        self.assertIn("en esta prueba no hay credenciales de Toast", dicho)

    def test_nadie_le_pregunta_la_fecha_al_servidor(self):
        """La fecha del servidor no es la de California: se pregunta a
        toast_payroll.dia_de_negocio, que es el que se puede probar."""
        for archivo in ("app.py", "toast_payroll.py", "gusto_export.py"):
            fuente = fuente_de(archivo)
            for prohibido in ("date.today()", "datetime.now()", "utcnow("):
                with self.subTest(archivo=archivo, llamada=prohibido):
                    self.assertNotIn(prohibido, fuente)


class TestLaHoraDeLecturaDeToast(ConEscenario):
    """El archivo es una foto de Toast, y ahora dice de que hora es la foto.

    Sin eso, si alguien corrige un turno en Toast despues de generar, nada
    indica que el archivo que ya se bajo dejo de corresponder.
    """

    CLAVE = "toast_leido_en"
    ENCABEZADO_DE_GUSTO = (
        "last_name,first_name,title,gusto_employee_id,regular_hours,overtime_hours,"
        "double_overtime_hours,missed_break_hours,bonus,commission,paycheck_tips,"
        "cash_tips,correction_payment,custom_earning_distributed_service_charges,"
        "custom_earning_meal_break_violation,reimbursement,personal_note")

    def setUp(self):
        super().setUp()
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.turno(ana, SEMANA_1[2], horas=8.0, con_meal=True)

    def test_el_resultado_dice_cuando_se_leyo_toast_en_hora_de_california(self):
        self.assertEqual(gusto_export.CLAVE_HORA_DE_LECTURA, self.CLAVE)
        # El servidor de la nube va en UTC: las 22:12 son las 15:12 de California.
        poner_el_reloj(datetime(2026, 9, 21, 22, 12, 33, 250000, tzinfo=timezone.utc),
                       self.addCleanup)
        resultado = self.generar()
        self.assertEqual(resultado[self.CLAVE].isoformat(), "2026-09-21T15:12:33-07:00")
        self.assertEqual(resultado["diagnostico"][self.CLAVE], "2026-09-21T15:12:33-07:00")

    def test_es_la_hora_de_antes_de_leer_toast(self):
        """Lo que se corrija en Toast despues de esa hora puede no venir en el
        archivo; lo de antes viene seguro. Con la hora de DESPUES de leer, un
        cambio hecho a media lectura quedaria como si ya viniera."""
        antes = en_california(2026, 9, 21, 15, 12)
        despues = en_california(2026, 9, 21, 15, 14)
        ahora = [antes]
        poner_el_reloj(lambda: ahora[0], self.addCleanup)
        leer = toast_falso.ClienteFalso.get_time_entries_by_business_date

        def leer_tarda_dos_minutos(cliente, *argumentos):
            ahora[0] = despues
            return leer(cliente, *argumentos)
        self.addCleanup(setattr, toast_falso.ClienteFalso,
                        "get_time_entries_by_business_date", leer)
        toast_falso.ClienteFalso.get_time_entries_by_business_date = leer_tarda_dos_minutos

        resultado = self.generar()
        self.assertEqual(ahora[0], despues, "la prueba no llego a leer Toast")
        self.assertEqual(resultado[self.CLAVE], antes)

    def test_el_nombre_de_descarga_lleva_la_hora_y_el_archivo_temporal_no(self):
        marca = "20261114_20261127"
        con_hora = "gusto_import_bonita_20261114_20261127_generado_20261130_1512.csv"
        self.assertEqual(gusto_export.nombre_de_descarga(
            BONITA, marca, en_california(2026, 11, 30, 15, 12)), con_hora)
        # Como texto y en UTC, que es como queda guardada: sigue siendo la
        # hora de California la que va en el nombre.
        self.assertEqual(gusto_export.nombre_de_descarga(
            BONITA, marca, "2026-11-30T23:12:00+00:00"), con_hora)
        self.assertEqual(gusto_export.nombre_de_descarga(BONITA, marca),
                         "gusto_import_bonita_20261114_20261127.csv",
                         "sin hora de lectura, el nombre de siempre")

        poner_el_reloj(en_california(2026, 9, 21, 15, 12), self.addCleanup)
        resultado = self.generar()
        # El archivo que revisan los tests conserva su nombre.
        self.assertEqual(os.path.basename(self.escritos["csv"][GASLAMP]),
                         "gusto_import_gaslamp_20260905_20260918.csv")
        self.assertEqual(
            gusto_export.nombre_de_descarga(GASLAMP, self.escritos["marca"],
                                            resultado[self.CLAVE]),
            "gusto_import_gaslamp_20260905_20260918_generado_20260921_1512.csv")

    def test_dentro_del_csv_de_gusto_no_se_agrega_nada(self):
        """Gusto rechaza un archivo con columnas o renglones que no espera."""
        poner_el_reloj(en_california(2026, 9, 21, 15, 12), self.addCleanup)
        resultado = self.generar()
        with open(self.escritos["csv"][GASLAMP], encoding="utf-8", newline="") as handle:
            texto = handle.read()
        renglones = texto.splitlines()
        self.assertEqual(renglones[0], self.ENCABEZADO_DE_GUSTO)
        self.assertEqual(renglones[1:],
                         ["Prueba,Ana,Taquero (Primary),g00001,8.00,,,,,,,,,,,,"])
        self.assertEqual(texto, gusto_export.csv_de_gusto(resultado["by_company"][GASLAMP]))


    def test_el_diagnostico_tambien_la_trae(self):
        poner_el_reloj(en_california(2026, 9, 21, 15, 12), self.addCleanup)
        texto = gusto_export.formatear_diagnostico(self.generar(), self.INICIO, self.FIN)
        self.assertIn("Toast leido el lunes 21 de sep a las 15:12, hora de California",
                      texto.split("CONFIGURACION")[0])


class TestTurnosTocadosDespuesDelCierre(ConEscenario):
    """Los turnos del periodo que alguien creo o edito en Toast ya cerrado el periodo.

    Paso de verdad: el periodo cerro un viernes y el sabado, entre las 12:00 y
    las 18:59, se crearon o editaron 24 turnos de 12 personas. Un archivo
    generado antes de esa hora ya no coincidia con Toast y nada lo decia.
    El periodo de estas pruebas termina el viernes 18 de septiembre: cierra el
    sabado 19 a las 4:00 a.m. de California.
    """

    TIPO = "turnos_tocados_despues_del_cierre"

    def setUp(self):
        super().setUp()
        self.ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.beto = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Beto", gusto_id="g00002")
        self.ciro = self.esc.empleado("National City", "Muestra", "Ciro", gusto_id="n00001")

    def turno(self, quien, dia, **fechas):
        return self.esc.turno(quien, dia, horas=8.0, con_meal=True, **fechas)

    def tocados(self, resultado) -> list:
        return [(t["nombre"], t["dia"], t["horas"], t["que"], t["tocado_en"])
                for t in resultado[self.TIPO]]

    def avisos(self, resultado) -> list:
        return [a for a in resultado["avisos"] if a["tipo"] == self.TIPO]

    def con_cambios_del_sabado(self):
        # A tiempo: creado al entrar y cerrado esa misma noche.
        self.turno(self.ana, "2026-09-07", creado=en_california(2026, 9, 7, 9, 0),
                   modificado=en_california(2026, 9, 7, 17, 5))
        # Capturados a mano el sabado, ya cerrado el periodo.
        self.turno(self.ana, "2026-09-16", creado=en_california(2026, 9, 19, 12, 10),
                   modificado=en_california(2026, 9, 19, 12, 10))
        self.turno(self.ana, "2026-09-17", creado=en_california(2026, 9, 19, 12, 15))
        # Creado a tiempo y corregido el sabado en la tarde.
        self.turno(self.beto, "2026-09-10", creado=en_california(2026, 9, 10, 9, 0),
                   modificado=en_california(2026, 9, 19, 18, 59))
        # Sin fechas: Toast no siempre las manda.
        self.turno(self.ciro, "2026-09-11")

    def test_el_periodo_cierra_el_sabado_siguiente_a_las_cuatro(self):
        self.assertEqual(toast_payroll.cierre_del_periodo(self.FIN),
                         en_california(2026, 9, 19, 4, 0))
        self.turno(self.ana, "2026-09-07")
        self.assertEqual(self.generar()["cierre_del_periodo"], "2026-09-19T04:00:00-07:00")

    def test_avisa_cuantos_turnos_de_cuantas_personas_y_cuando_fue_el_ultimo(self):
        self.con_cambios_del_sabado()
        resultado = self.generar()
        avisos = self.avisos(resultado)
        self.assertEqual(len(avisos), 1)
        aviso = avisos[0]
        self.assertEqual(aviso["nivel"], "informativo")
        for frase in ("Despues del cierre del periodo (sabado 19 de sep a las 04:00, "
                      "hora de California)",
                      "3 turno(s) de 2 persona(s)",
                      "(2 creado(s) y 1 editado(s))",
                      "el ultimo cambio fue el sabado 19 de sep a las 18:59",
                      "Este archivo YA trae esos cambios: usa este.",
                      "Un archivo de este periodo generado antes de esa hora ya no "
                      "coincide con Toast y habria que volver a generarlo: si tienes "
                      "uno asi, descartalo."):
            with self.subTest(frase=frase):
                self.assertIn(frase, aviso["texto"])
        self.assertEqual(
            (aviso["turnos"], aviso["personas"], aviso["creados"], aviso["editados"],
             aviso["ultimo_cambio"], aviso["cierre"]),
            (3, 2, 2, 1, "2026-09-19T18:59:00-07:00", "2026-09-19T04:00:00-07:00"))
        self.assertEqual(resultado["problems"], [], "avisa; no detiene la nomina")
        self.assertNotIn(aviso["texto"], resultado["revisar"])

    def test_el_resultado_trae_la_lista_con_persona_dia_horas_y_que_paso(self):
        self.con_cambios_del_sabado()
        resultado = self.generar()
        # El cambio mas reciente primero.
        self.assertEqual(self.tocados(resultado), [
            ("Ejemplo, Beto", "20260910", 8.0, "editado", "2026-09-19T18:59:00-07:00"),
            ("Prueba, Ana", "20260917", 8.0, "creado", "2026-09-19T12:15:00-07:00"),
            ("Prueba, Ana", "20260916", 8.0, "creado", "2026-09-19T12:10:00-07:00")])
        primero = resultado[self.TIPO][0]
        self.assertEqual((primero["sucursal"], primero["toast_guid"]),
                         ("Gaslamp Quarter", self.beto))
        self.assertEqual(
            resultado["diagnostico"][self.TIPO],
            {"turnos": 3, "personas": 2, "creados": 2, "editados": 1,
             "ultimo_cambio": "2026-09-19T18:59:00-07:00"})

    def test_la_salida_de_madrugada_del_viernes_no_cuenta(self):
        """Quien cierra el viernes sale el sabado a la 1 a.m.: ese cambio es su
        propia salida y es anterior al cierre. Cuenta lo POSTERIOR a las 4:00."""
        entrada = en_california(2026, 9, 18, 17, 0)
        self.turno(self.ana, "2026-09-18", creado=entrada,
                   modificado=en_california(2026, 9, 19, 1, 30))
        self.turno(self.beto, "2026-09-18", creado=entrada,
                   modificado=en_california(2026, 9, 19, 4, 0, 0))
        self.turno(self.ciro, "2026-09-18", creado=entrada,
                   modificado=en_california(2026, 9, 19, 4, 0, 1))
        resultado = self.generar()
        self.assertEqual(self.tocados(resultado), [
            ("Muestra, Ciro", "20260918", 8.0, "editado", "2026-09-19T04:00:01-07:00")])
        self.assertIn("1 turno(s) de 1 persona(s)", self.avisos(resultado)[0]["texto"])

    def test_un_turno_de_la_semana_anterior_no_es_del_periodo(self):
        """La semana anterior se lee para medir el overtime, pero no se paga aqui."""
        self.turno(self.ana, "2026-09-02", creado=en_california(2026, 9, 19, 12, 0))
        self.turno(self.ana, "2026-09-07", creado=en_california(2026, 9, 7, 9, 0))
        resultado = self.generar()
        self.assertEqual(resultado[self.TIPO], [])
        self.assertEqual(self.avisos(resultado), [])

    def test_sin_cambios_despues_del_cierre_no_hay_aviso(self):
        self.turno(self.ana, "2026-09-07", creado=en_california(2026, 9, 7, 9, 0),
                   modificado=en_california(2026, 9, 18, 23, 0))
        resultado = self.generar()
        self.assertEqual(resultado[self.TIPO], [])
        self.assertEqual(self.avisos(resultado), [])
        self.assertNotIn("TURNOS TOCADOS", gusto_export.formatear_diagnostico(
            resultado, self.INICIO, self.FIN))

    def test_una_fecha_que_no_se_entiende_no_detiene_la_nomina(self):
        turno = self.turno(self.ana, "2026-09-07")
        turno["createdDate"] = "esto no es una fecha"
        turno["modifiedDate"] = 20260919
        self.turno(self.beto, "2026-09-08", creado=en_california(2026, 9, 19, 12, 0))
        resultado = self.generar()
        self.assertEqual([t[0] for t in self.tocados(resultado)], ["Ejemplo, Beto"])
        self.assertEqual([a["texto"] for a in resultado["avisos"]
                          if a["tipo"] == "explicacion_incompleta"], [])
        self.assertEqual(toast_falso.horas_escritas(resultado), 16.0)

    def test_no_cambia_lo_que_va_al_csv(self):
        self.con_cambios_del_sabado()
        con_fechas = self.generar()["by_company"]
        self.assertEqual(sum(len(filas) for filas in con_fechas.values()), 3)
        for turnos in self.esc._turnos.values():
            for turno in turnos:
                turno.pop("createdDate", None)
                turno.pop("modifiedDate", None)
        self.assertEqual(self.generar()["by_company"], con_fechas)

    def test_la_tabla_de_la_pantalla_y_el_diagnostico(self):
        self.con_cambios_del_sabado()
        resultado = self.generar()
        texto = gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN)
        self.assertIn("TURNOS TOCADOS EN TOAST DESPUES DEL CIERRE (3)", texto)
        self.assertIn("3 turno(s) de 2 persona(s): 2 creado(s) y 1 editado(s) "
                      "despues del cierre", texto)
        self.assertRegex(texto, r"ultimo cambio\s+sabado 19 de sep a las 18:59")
        seccion = texto.split("TURNOS TOCADOS EN TOAST")[1].split("\n\n")[0]
        self.assertNotIn("Beto", seccion, "esa parte del diagnostico va sin nombres")


# Cuatro casos medidos en una nomina real, sin nombres. De cada persona, las
# horas por dia de negocio de sabado a viernes: la semana anterior al periodo
# (None si no hace falta) y las dos del periodo. Los dias de 0.02 a 0.06 h
# son checadas de uno a cuatro minutos.
CASOS_MEDIDOS = {
    "J": ([10.87, 9.37, 3.92, 8.68, 0, 0, 6.52],
          [5.90, 9.08, 5.75, 5.94, 6.25, 0.02, 11.86],
          [8.81, 5.53, 5.65, 5.96, 10.64, 0.02, 5.94]),
    "K": ([7.07, 6.99, 7.12, 0.62, 0, 6.06, 6.86],
          [7.94, 5.93, 6.57, 0.03, 5.90, 6.14, 5.43],
          [7.34, 7.05, 6.10, 0.06, 6.69, 0, 12.90]),
    # Siete dias de trabajo de verdad en la primera semana.
    "S": (None,
          [9.44, 6.72, 3.60, 11.17, 7.33, 6.96, 10.04],
          [8.03, 0, 0, 13.14, 9.27, 10.46, 7.61]),
    "F": (None,
          [2.91, 0, 0, 0, 0, 0, 0],
          [9.43, 10.88, 13.48, 0, 0, 11.89, 9.19]),
}
# Lo que se midio: (regular, overtime) de Toast y (regular, overtime, doble)
# de la herramienta, que es lo que va en el archivo.
REPARTO_MEDIDO = {
    "J": ((78.96, 8.39), (65.02, 18.47, 3.86)),
    "K": ((73.18, 4.90), (67.75, 9.43, 0.90)),
    "S": ((79.61, 24.16), (79.61, 20.98, 3.18)),
    "F": ((42.91, 14.87), (42.91, 13.39, 1.48)),
}
SABADO_ANTERIOR = "2026-08-29"


class ConLosCasosMedidos(ConEscenario):
    """Los cuatro casos, mas alguien con un horario sin nada especial."""

    def setUp(self):
        super().setUp()
        self.guid = {}
        for n, (letra, semanas) in enumerate(CASOS_MEDIDOS.items(), start=1):
            self.guid[letra] = self.esc.empleado(
                "Gaslamp Quarter", f"Caso{letra}", "Persona", gusto_id=f"g{n:05d}")
            for sabado, horas in zip((SABADO_ANTERIOR, SEMANA_1[0], SEMANA_2[0]), semanas):
                if horas:
                    self.esc.semana(self.guid[letra], sabado, horas)
        # Cinco dias de 9 h: una de overtime por dia, igual en Toast.
        normal = self.esc.empleado("Gaslamp Quarter", "Normal", "Persona",
                                   gusto_id="g00009")
        self.esc.semana(normal, SEMANA_1[0], [9.0] * 5 + [0, 0])
        self.resultado = self.generar()
        self.entrada = {e["nombre"].split(",")[0].removeprefix("Caso"): e
                        for e in self.resultado["reparto_distinto"]}

    def avisos_de(self, tipo):
        return [a for a in self.resultado["avisos"] if a["tipo"] == tipo]


class TestElRepartoContraToast(ConLosCasosMedidos):
    """Persona por persona, por que su reparto no es el de Toast.

    ca_overtime aplica dos reglas de California que Toast no aplica: el
    septimo dia seguido de la semana laboral y el doble arriba de 12 h en un
    dia. Quien corre la nomina comparo columna por columna contra Toast y lo
    leyo como "horas mal calculadas".
    """

    def test_salen_los_cuatro_casos_con_el_reparto_de_cada_lado(self):
        self.assertEqual(sorted(self.entrada), ["F", "J", "K", "S"],
                         "quien reparte igual que Toast no entra a la lista")
        for letra, (de_toast, nuestro) in REPARTO_MEDIDO.items():
            entrada = self.entrada[letra]
            with self.subTest(caso=letra):
                self.assertEqual(
                    (entrada["toast"]["regular"], entrada["toast"]["overtime"]), de_toast)
                self.assertEqual(
                    tuple(entrada["herramienta"][c] for c in ("regular", "overtime", "doble")),
                    nuestro)
                self.assertEqual((entrada["empresa"], entrada["sucursal"],
                                  entrada["toast_guid"], entrada["donde"]),
                                 (GASLAMP, "Gaslamp Quarter", self.guid[letra], "archivo"))

    def test_el_total_de_horas_de_cada_persona_es_el_de_toast(self):
        for letra, entrada in self.entrada.items():
            with self.subTest(caso=letra):
                self.assertAlmostEqual(sum(entrada["toast"].values()),
                                       sum(entrada["herramienta"].values()), places=2)
                self.assertAlmostEqual(entrada["horas"],
                                       sum(entrada["toast"].values()), places=2)

    def test_los_motivos_dicen_el_dia_la_regla_y_cuantas_horas_cambian(self):
        septimo, doce = ca_overtime.RULE_SEVENTH_DAY, ca_overtime.RULE_DAILY_DOUBLE
        self.assertEqual((septimo, doce), ("7mo dia consecutivo", "diaria >12h"))

        def motivos(letra):
            return [(m["dia"], m["regla"], m["horas"], m["de"], m["a"])
                    for m in self.entrada[letra]["motivos"]]

        self.assertEqual(motivos("K"), [
            ("20260911", septimo, 5.43, "regular", "overtime"),
            ("20260918", doce, 0.90, "overtime", "doble")])
        self.assertEqual(motivos("J"), [
            ("20260911", septimo, 8.00, "regular", "overtime"),
            ("20260911", septimo, 3.86, "overtime", "doble"),
            ("20260918", septimo, 5.94, "regular", "overtime")])
        # Siete dias de trabajo real: la semana ya pasaba de 40 h rectas, asi
        # que el septimo dia no saca nada de regular; solo sube a doble lo que
        # pasa de 8 h ese dia.
        self.assertEqual(motivos("S"), [
            ("20260911", septimo, 2.04, "overtime", "doble"),
            ("20260915", doce, 1.14, "overtime", "doble")])
        self.assertEqual(motivos("F"), [("20260914", doce, 1.48, "overtime", "doble")])
        # La checada de la que depende el septimo dia va con su motivo.
        self.assertEqual(self.entrada["K"]["motivos"][0]["checadas"],
                         [{"dia": "20260908", "minutos": 1.8}])
        self.assertEqual(self.entrada["S"]["motivos"][0]["checadas"], [])

    def test_lo_movido_explica_la_diferencia_completa(self):
        for letra, entrada in self.entrada.items():
            esperado = dict(entrada["toast"], doble=0.0)
            for motivo in entrada["motivos"]:
                esperado[motivo["de"]] -= motivo["horas"]
                esperado[motivo["a"]] += motivo["horas"]
            with self.subTest(caso=letra):
                for columna in ("regular", "overtime", "doble"):
                    self.assertAlmostEqual(esperado[columna],
                                           entrada["herramienta"][columna], places=2)
                self.assertTrue(entrada["explicado"])
                self.assertEqual(entrada["residuo"],
                                 {"regular": 0.0, "overtime": 0.0, "doble": 0.0})
                self.assertNotIn("SIN EXPLICAR", entrada["por_que"])

    def test_el_archivo_trae_exactamente_esas_horas(self):
        """La explicacion es del archivo: los numeros de la lista son los que
        quedaron escritos en el CSV, y los del CSV son los de siempre."""
        escrito = {f["last_name"].removeprefix("Caso"):
                   (f["regular_hours"], f["overtime_hours"], f["double_overtime_hours"])
                   for f in self.leer_csv(self.escritos["csv"][GASLAMP])}
        self.assertEqual(escrito, {
            "J": ("65.02", "18.47", "3.86"), "K": ("67.75", "9.43", "0.90"),
            "S": ("79.61", "20.98", "3.18"), "F": ("42.91", "13.39", "1.48"),
            "Normal": ("40.00", "5.00", "")})
        for letra, entrada in self.entrada.items():
            with self.subTest(caso=letra):
                self.assertEqual(
                    tuple(f"{entrada['archivo'][c]:.2f}"
                          for c in ("regular", "overtime", "doble")), escrito[letra])

    def test_el_por_que_se_dice_en_palabras(self):
        self.assertEqual(
            self.entrada["K"]["por_que"],
            "Viernes 11 de sep: fue su septimo dia seguido de trabajo en la semana, "
            "contando la checada de 2 min del martes 8 de sep, asi que 5.43 h pasan "
            "de regular a overtime. Eso depende de esa checada: hay que decidir que "
            "fue, en \"Antes de subir\". Viernes 18 de sep: trabajo mas de 12 horas "
            "ese dia, asi que 0.90 h pasan de overtime a doble.")
        self.assertEqual(
            self.entrada["S"]["por_que"],
            "Viernes 11 de sep: fue su septimo dia seguido de trabajo en la semana, "
            "asi que 2.04 h pasan de overtime a doble. Martes 15 de sep: trabajo mas "
            "de 12 horas ese dia, asi que 1.14 h pasan de overtime a doble.")
        self.assertIn("8.00 h pasan de regular a overtime y 3.86 h de overtime a doble",
                      self.entrada["J"]["por_que"])

    def test_explicar_no_dejo_nada_a_medias(self):
        self.assertEqual(self.avisos_de("explicacion_incompleta"), [])
        self.assertEqual(self.resultado["problems"], [])

    def test_el_diagnostico_de_texto_tambien_lo_trae(self):
        texto = gusto_export.formatear_diagnostico(self.resultado, self.INICIO, self.FIN)
        self.assertIn("REPARTO DISTINTO AL DE TOAST (4)   el total de horas de cada "
                      "persona es el de Toast; cambia en que columna caen", texto)
        seccion = texto.split("REPARTO DISTINTO AL DE TOAST")[1].split("\n\n")[0]
        self.assertRegex(
            seccion, r"Gaslamp Quarter\s+Toast reg\s+73\.18\s+OT\s+4\.90\s+->\s+"
                     r"reg\s+67\.75\s+OT\s+9\.43\s+DT\s+0\.90\s+va en el archivo")
        self.assertRegex(
            seccion, r"viernes 11 de sep\s+7mo dia consecutivo\s+5\.43 h de regular a "
                     r"overtime\s+\(la checada de 2 min del martes 8 de sep\)")
        self.assertRegex(
            seccion, r"lunes 14 de sep\s+diaria >12h\s+1\.48 h de overtime a doble")
        self.assertNotIn("Caso", seccion, "esa parte del diagnostico va sin nombres")
        self.assertNotIn("SIN EXPLICAR", seccion)

    def test_la_linea_de_comandos_tambien_lo_dice(self):
        with self.esc.configuracion() as cliente:
            self.addCleanup(setattr, gusto_export, "ToastClient", gusto_export.ToastClient)
            gusto_export.ToastClient = type(
                "ToastDeMentiras", (), {"from_env": staticmethod(lambda: cliente)})
            self.addCleanup(setattr, sys, "argv", sys.argv)
            sys.argv = ["gusto_export.py", "--start", "2026-09-05",
                        "--end", "2026-09-18", "--out-dir", self.carpeta]
            poner_el_reloj(en_california(2026, 9, 21, 15, 12), self.addCleanup)
            salida = io.StringIO()
            with contextlib.redirect_stdout(salida):
                with contextlib.redirect_stderr(io.StringIO()):
                    gusto_export.main()
        dicho = salida.getvalue()
        self.assertIn("Toast leido el lunes 21 de sep a las 15:12, hora de California",
                      dicho)
        self.assertIn("4 persona(s) traen horas en otra columna que en Toast", dicho)
        self.assertRegex(dicho, r"CasoK, Persona\s+Toast reg\s+73\.18 OT\s+4\.90\s+->\s+"
                                r"reg\s+67\.75 OT\s+9\.43 DT\s+0\.90")



class TestElSeptimoDiaPorUnaChecada(ConLosCasosMedidos):
    """Cuando el septimo dia existe por una checada de minutos, se pregunta.

    Medido: checadas de 36 a 108 segundos en el dia libre completaron la
    semana de siete dias de dos personas y movieron de 5 a 14 horas de regular
    a overtime. El motor sigue contando ese dia como trabajado: no adivina si
    fue un error. Solo se le dice a quien corre la nomina, que es quien puede
    saberlo.
    """

    TIPO = "septimo_dia_por_checada"

    def test_sale_para_quien_depende_de_una_checada_y_solo_para_ellos(self):
        self.assertEqual([a["nombre"] for a in self.avisos_de(self.TIPO)],
                         ["CasoJ, Persona", "CasoK, Persona"],
                         "con siete dias de trabajo real (S) no hay nada que preguntar")
        for aviso in self.avisos_de(self.TIPO):
            self.assertEqual((aviso["nivel"], aviso["grupo"]), ("accion", "turnos"))
            self.assertIn(aviso["texto"], self.resultado["revisar"])

    def test_dice_quien_que_checada_que_septimo_dia_cuantas_horas_y_que_hacer(self):
        aviso = next(a for a in self.avisos_de(self.TIPO) if a["nombre"].startswith("CasoK"))
        self.assertEqual(
            aviso["texto"],
            "CasoK, Persona (Gaslamp Quarter): con la checada de 2 min del martes 8 "
            "de sep completa los siete dias de la semana, asi que el viernes 11 de "
            "sep cuenta como su septimo dia seguido: 5.43 h pasan de regular a "
            "overtime. No cambies estas horas a mano en Gusto para igualarlas a "
            "Toast. Lo que hay que decidir es que fue esa checada: si fue un error "
            "de marcaje, borrala en Toast y vuelve a generar (esas horas regresan a "
            "su columna); si de verdad trabajo ese dia, el archivo esta bien asi.")
        self.assertEqual(aviso["casos"], [{
            "septimo_dia": "20260911",
            "checadas": [{"dia": "20260908", "minutos": 1.8}],
            "movimientos": [{"horas": 5.43, "de": "regular", "a": "overtime"}]}])
        self.assertEqual((aviso["horas"], aviso["toast_guid"], aviso["sucursal"]),
                         (5.43, self.guid["K"], "Gaslamp Quarter"))

    def test_con_dos_semanas_asi_un_solo_aviso_dice_las_dos(self):
        aviso = next(a for a in self.avisos_de(self.TIPO) if a["nombre"].startswith("CasoJ"))
        for frase in ("con la checada de 1 min del jueves 10 de sep completa los siete "
                      "dias de la semana, asi que el viernes 11 de sep cuenta como su "
                      "septimo dia seguido: 8.00 h pasan de regular a overtime y 3.86 h "
                      "de overtime a doble",
                      "Ademas, con la checada de 1 min del jueves 17 de sep",
                      "el viernes 18 de sep cuenta como su septimo dia seguido: 5.94 h "
                      "pasan de regular a overtime",
                      "No cambies estas horas a mano en Gusto para igualarlas a Toast.",
                      "si fueron un error de marcaje, borralas en Toast y vuelve a "
                      "generar (esas horas regresan a su columna)",
                      "si de verdad trabajo esos dias, el archivo esta bien asi."):
            with self.subTest(frase=frase):
                self.assertIn(frase, aviso["texto"])
        self.assertEqual(aviso["horas"], 17.8)

    def test_el_motor_sigue_contando_ese_dia(self):
        """Se explica y se avisa; lo que va al archivo no cambia. Con la
        checada, las 5.43 h del viernes van como overtime; sin ella serian
        regulares, y eso lo decide quien la borre en Toast, no la herramienta."""
        fila = next(f for f in self.resultado["by_company"][GASLAMP]
                    if f["last_name"] == "CasoK")
        self.assertEqual((fila["regular_hours"], fila["overtime_hours"],
                          fila["double_overtime_hours"]), ("67.75", "9.43", "0.90"))
        del_martes = (toast_falso.GUIDS["Gaslamp Quarter"], "20260908")
        self.esc._turnos[del_martes] = [
            t for t in self.esc._turnos[del_martes]
            if t["employeeReference"]["guid"] != self.guid["K"]]
        sin_la_checada = self.generar()
        fila = next(f for f in sin_la_checada["by_company"][GASLAMP]
                    if f["last_name"] == "CasoK")
        self.assertEqual((fila["regular_hours"], fila["overtime_hours"],
                          fila["double_overtime_hours"]), ("73.15", "4.00", "0.90"))
        self.assertEqual([a["nombre"] for a in sin_la_checada["avisos"]
                          if a["tipo"] == self.TIPO], ["CasoJ, Persona"])


class TestElLimiteDeUnaChecada(ConEscenario):
    """Que cuenta como checada y cuando vale la pena preguntar."""

    TIPO = "septimo_dia_por_checada"

    def avisados(self, resultado) -> list:
        return [a["nombre"] for a in resultado["avisos"] if a["tipo"] == self.TIPO]

    def test_una_checada_es_menos_de_quince_minutos(self):
        self.assertEqual(gusto_export.MINUTOS_DE_UNA_CHECADA_CORTA, 15)
        catorce = self.esc.empleado("Gaslamp Quarter", "Catorce", "Ciro", gusto_id="g00001")
        quince = self.esc.empleado("Gaslamp Quarter", "Quince", "Dino", gusto_id="g00002")
        # Seis dias de 6 h y, el martes, 0.24 h (14.4 min) o 0.25 h (15 min).
        self.esc.semana(catorce, SEMANA_1[0], [6, 6, 6, 0.24, 6, 6, 6])
        self.esc.semana(quince, SEMANA_1[0], [6, 6, 6, 0.25, 6, 6, 6])
        resultado = self.generar()
        self.assertEqual(self.avisados(resultado), ["Catorce, Ciro"])
        aviso = next(a for a in resultado["avisos"] if a["tipo"] == self.TIPO)
        self.assertIn("la checada de 14 min del martes 8 de sep", aviso["texto"])
        # A los dos se les explica el reparto; solo a uno se le pregunta.
        por_que = {e["nombre"]: e["por_que"] for e in resultado["reparto_distinto"]}
        self.assertEqual(sorted(por_que), ["Catorce, Ciro", "Quince, Dino"])
        self.assertEqual(por_que["Quince, Dino"],
                         "Viernes 11 de sep: fue su septimo dia seguido de trabajo en "
                         "la semana, asi que 6.00 h pasan de regular a overtime.")

    def test_una_checada_que_no_mueve_ninguna_hora_no_se_pregunta(self):
        """Cinco dias de 8 h, una checada y un septimo dia de 5 h: esas 5 h ya
        eran overtime por pasar de 40 en la semana. No hay nada que decidir."""
        lleno = self.esc.empleado("Gaslamp Quarter", "Lleno", "Beto", gusto_id="g00001")
        self.esc.semana(lleno, SEMANA_1[0], [8, 8, 8, 8, 8, 0.02, 5])
        resultado = self.generar()
        self.assertEqual(self.avisados(resultado), [])
        self.assertEqual(resultado["reparto_distinto"], [])
        fila = resultado["by_company"][GASLAMP][0]
        self.assertEqual((fila["regular_hours"], fila["overtime_hours"]), ("40.00", "5.02"))

    def test_una_checada_de_segundos_no_dice_cero_minutos(self):
        medio = self.esc.empleado("Gaslamp Quarter", "Medio", "Lalo", gusto_id="g00001")
        turnos = self.esc.semana(medio, SEMANA_1[0], [6, 6, 6, 0.01, 6, 6, 6])
        turnos[3]["regularHours"] = 0.005        # 18 segundos
        aviso = next(a for a in self.generar()["avisos"] if a["tipo"] == self.TIPO)
        self.assertIn("la checada de menos de 1 min del martes 8 de sep", aviso["texto"])


class TestElRepartoQueNoSeExplica(ConEscenario):
    """Lo que difiere de Toast sin que lo explique una regla no se calla."""

    def entradas(self, resultado) -> dict:
        return {e["nombre"]: e for e in resultado["reparto_distinto"]}

    def test_un_residuo_se_dice_con_claridad(self):
        """Aqui Toast marca las 10 h de cada dia como regulares, que no es lo
        que hace: es para ver que pasa el dia que algo no coincida."""
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        for dia in SEMANA_1[:5]:
            self.esc.turno(ana, dia, horas=10.0, con_meal=True)
        resultado = self.generar()
        entrada = self.entradas(resultado)["Prueba, Ana"]
        self.assertFalse(entrada["explicado"])
        self.assertEqual(entrada["residuo"],
                         {"regular": -10.0, "overtime": 10.0, "doble": 0.0})
        self.assertEqual(entrada["motivos"], [])
        self.assertEqual(
            entrada["por_que"],
            "SIN EXPLICAR: 10.00 h estan como overtime en la herramienta y como "
            "regulares en Toast, y no es por el septimo dia ni por las 12 horas. "
            "Revisalo contra Toast y avisa a quien administra la herramienta.")
        texto = gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN)
        self.assertIn("SIN EXPLICAR: 10.00 h estan como overtime en la herramienta y "
                      "como regulares en Toast", texto)
        # El archivo sale igual: explicar no cambia lo que se paga.
        fila = resultado["by_company"][GASLAMP][0]
        self.assertEqual((fila["regular_hours"], fila["overtime_hours"]), ("40.00", "10.00"))

    def test_se_lista_lo_que_difiere_en_mas_de_dos_centesimos(self):
        self.assertEqual(gusto_export.TOLERANCIA_DEL_REPARTO, 0.02)
        dos = self.esc.empleado("Gaslamp Quarter", "Dos", "Fito", gusto_id="g00001")
        tres = self.esc.empleado("Gaslamp Quarter", "Tres", "Gala", gusto_id="g00002")
        self.esc.turno(dos, SEMANA_1[2], horas=8.02)     # Toast: todo regular
        self.esc.turno(tres, SEMANA_1[2], horas=8.03)
        entradas = self.entradas(self.generar())
        self.assertEqual(sorted(entradas), ["Tres, Gala"])
        self.assertEqual(entradas["Tres, Gala"]["residuo"],
                         {"regular": -0.03, "overtime": 0.03, "doble": 0.0})

    def test_quien_trae_horas_dobles_se_lista_aunque_sea_un_centesimo(self):
        """Toast no tiene horas dobles: cualquiera que salga en el archivo es
        una columna que en Toast no existe, por poco que sea."""
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.semana(ana, SEMANA_1[0], [12.01, 0, 0, 0, 0, 0, 0])
        entrada = self.entradas(self.generar())["Prueba, Ana"]
        self.assertEqual(entrada["toast"], {"regular": 8.0, "overtime": 4.01})
        self.assertEqual(entrada["herramienta"],
                         {"regular": 8.0, "overtime": 4.0, "doble": 0.01})
        self.assertTrue(entrada["explicado"])

    def test_lo_que_se_explica_es_lo_que_quedo_escrito_en_el_archivo(self):
        """Para quien va en el archivo, Toast mas lo movido tiene que dar lo
        que se escribio en el CSV. Si un dia la explicacion y el archivo no
        coinciden, la entrada lo dice en vez de darlo por bueno."""
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.semana(ana, SEMANA_1[0], [13.0, 0, 0, 0, 0, 0, 0])
        de_verdad = gusto_export.reparto_contra_toast

        def explica_de_mas(*argumentos, **opciones):
            # Como si la explicacion dijera que subieron a doble 2 h, y no 1.
            entrada = de_verdad(*argumentos, **opciones)
            entrada["movido"] = {"regular": 0.0, "overtime": -2.0, "doble": 2.0}
            return entrada
        self.addCleanup(setattr, gusto_export, "reparto_contra_toast", de_verdad)
        gusto_export.reparto_contra_toast = explica_de_mas

        entrada = self.entradas(self.generar())["Prueba, Ana"]
        self.assertEqual(entrada["archivo"], {"regular": 8.0, "overtime": 4.0, "doble": 1.0})
        self.assertFalse(entrada["explicado"])
        self.assertEqual(entrada["residuo"],
                         {"regular": 0.0, "overtime": 1.0, "doble": -1.0})
        self.assertIn("SIN EXPLICAR: la diferencia con Toast que queda es de +0.00 h "
                      "regulares, +1.00 h de overtime y -1.00 h dobles", entrada["por_que"])

    def test_quien_se_paga_a_mano_trae_el_reparto_de_su_lista(self):
        lola = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        self.esc.semana(lola, SEMANA_1[0], [13.0, 0, 0, 0, 0, 0, 0])
        resultado = self.generar()
        entrada = self.entradas(resultado)["Nueva, Lola"]
        self.assertEqual((entrada["donde"], entrada["archivo"], entrada["toast_guid"],
                          entrada["horas_fuera_del_archivo"]), ("a_mano", None, lola, 13.0))
        self.assertEqual(entrada["toast"], {"regular": 8.0, "overtime": 5.0})
        self.assertEqual(entrada["herramienta"],
                         {"regular": 8.0, "overtime": 4.0, "doble": 1.0})
        fila = self.fila_de(resultado, "Nueva")
        self.assertEqual({c: fila[c] for c in ("regular", "overtime", "doble")},
                         entrada["herramienta"], "es el reparto de la lista de pago a mano")
        self.assertTrue(entrada["explicado"])

    def test_dos_registros_de_la_misma_persona_se_explican_aparte(self):
        """Toast calcula cada registro por separado; la herramienta suma los de
        una persona confirmada. Seis horas en cada sucursal el mismo dia son
        doce: 8 regulares y 4 de overtime, repartidas entre las dos empresas."""
        for sucursal, gusto_id in (("Gaslamp Quarter", "g00001"), ("National City", "n00001")):
            guid = self.esc.empleado(sucursal, "Doble", "Dora", gusto_id=gusto_id,
                                     person_key="dora", confirmada="si")
            self.esc.turno(guid, SEMANA_1[2], horas=6.0)
        entradas = self.generar()["reparto_distinto"]
        self.assertEqual([e["empresa"] for e in entradas], [BONITA, GASLAMP])
        for entrada in entradas:
            with self.subTest(empresa=entrada["empresa"]):
                self.assertEqual(entrada["toast"], {"regular": 6.0, "overtime": 0.0})
                self.assertEqual(entrada["archivo"],
                                 {"regular": 4.0, "overtime": 2.0, "doble": 0.0})
                self.assertEqual(
                    [(m["regla"], m["horas"], m["de"], m["a"]) for m in entrada["motivos"]],
                    [(gusto_export.REGLA_VARIOS_REGISTROS, 2.0, "regular", "overtime")])
                self.assertTrue(entrada["explicado"])
                self.assertIn("Tiene mas de un registro de Toast", entrada["por_que"])

    def test_si_la_explicacion_tropieza_la_nomina_sale_igual(self):
        """La explicacion es un agregado: el dia de pago, un archivo sin
        explicacion es mejor que ningun archivo."""
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.semana(ana, SEMANA_1[0], [13.0, 9.0, 0, 0, 0, 0, 0])
        bien = self.generar()
        self.assertEqual(len(bien["reparto_distinto"]), 1)

        def tropieza(*_argumentos, **_opciones):
            raise ZeroDivisionError("un dato que nadie previo")
        self.addCleanup(setattr, gusto_export, "reparto_contra_toast",
                        gusto_export.reparto_contra_toast)
        gusto_export.reparto_contra_toast = tropieza
        resultado = self.generar()
        self.assertEqual(resultado["by_company"], bien["by_company"])
        self.assertEqual(resultado["reparto_distinto"], [])
        self.assertEqual(resultado["problems"], [])
        avisos = [a for a in resultado["avisos"] if a["tipo"] == "explicacion_incompleta"]
        self.assertEqual([a["nivel"] for a in avisos], ["informativo"])
        self.assertIn("No se pudo armar la explicacion de por que el reparto de horas "
                      "no es el de Toast", avisos[0]["texto"])
        self.assertIn("Los archivos no cambian por esto", avisos[0]["texto"])
        self.assertNotIn("Traceback", avisos[0]["texto"])


PAGADO_DE_10_MIN = "0a094a4a-9df2-42cb-bc07-7c0fb12c05f9"
PAGADO_DE_SIEMPRE = "6cc1e49a-1fe3-49de-8714-559d8cd46b8b"


class TestElDescansoPagadoDeDiezMinutos(unittest.TestCase):
    """El descanso pagado de 10 minutos de una sucursal no estaba en la lista.

    Un tipo que no esta en ninguna lista se toma como descanso NO pagado, sin
    decir nada. Solo afectaba a la jornada trabajada de un turno, que cuenta
    cuando Toast le deja 0 horas pagables.
    """

    @staticmethod
    def turno(horas_de_reloj, pagables, descanso=None):
        entrada = datetime(2026, 9, 10, 16, 0, tzinfo=timezone.utc)
        breaks = []
        if descanso:
            empieza = entrada + timedelta(hours=2)
            breaks.append({
                "guid": "b1", "breakType": {"guid": descanso},
                "inDate": toast_falso.fecha_de_toast(empieza),
                "outDate": toast_falso.fecha_de_toast(empieza + timedelta(minutes=10)),
                "missed": False, "waived": False, "deleted": False})
        return {
            "guid": "t1", "businessDate": 20260910, "deleted": False,
            "inDate": toast_falso.fecha_de_toast(entrada),
            "outDate": toast_falso.fecha_de_toast(entrada + timedelta(hours=horas_de_reloj)),
            "regularHours": pagables, "overtimeHours": 0.0, "hourlyWage": 18.0,
            "breaks": breaks, "employeeReference": {"guid": "e1"},
            "jobReference": {"guid": "j1"},
        }

    def test_esta_en_la_lista_de_descansos_pagados(self):
        self.assertEqual(toast_payroll.PAID_REST_BREAK_TYPE_GUIDS,
                         {PAGADO_DE_SIEMPRE, PAGADO_DE_10_MIN})
        descanso = toast_payroll.normalize_meal_breaks(
            self.turno(8.0, 8.0, PAGADO_DE_10_MIN))[0]
        self.assertTrue(descanso["is_paid_rest"])
        self.assertFalse(descanso["counts_as_meal"], "pagado, pero no es la comida")

    def test_ya_no_se_descuenta_de_la_jornada_trabajada(self):
        def jornada(tipo):
            return toast_payroll.audit_time_entry(
                self.turno(8.0, 8.0, tipo))["work_period_hours"]
        self.assertEqual(jornada(PAGADO_DE_10_MIN), 8.0)
        self.assertEqual(jornada(PAGADO_DE_SIEMPRE), 8.0)
        self.assertAlmostEqual(jornada("un-tipo-que-nadie-conoce"), 8.0 - 10 / 60, places=3)

    def test_las_violaciones_de_comida_se_deciden_igual_que_antes(self):
        """El unico turno donde este descanso pesaba: cerrado, con 0 horas
        pagables. Seis horas y cinco minutos de reloj con ese descanso de 10
        daban 5.92 h para el disparador, sin violacion, y asi se queda: una hora
        de prima que aparece por reclasificar un descanso la decide una persona."""
        def violaciones(*turno):
            return toast_payroll.audit_time_entry(self.turno(*turno))["violations"]
        seis_y_cinco = 6 + 5 / 60
        self.assertEqual(violaciones(seis_y_cinco, 0.0, PAGADO_DE_10_MIN), [])
        self.assertEqual(violaciones(seis_y_cinco, 0.0), ["Missed Meal Break"],
                         "sin el descanso, ese mismo turno si pasa de 6 h")
        self.assertEqual(violaciones(seis_y_cinco, 0.0, "un-tipo-que-nadie-conoce"), [])
        # Con horas pagables manda lo que Toast calculo, con o sin descanso.
        self.assertEqual(violaciones(6.6, 6.5, PAGADO_DE_10_MIN), ["Missed Meal Break"])
        self.assertEqual(violaciones(6.1, 5.9, PAGADO_DE_10_MIN), [])


class TestTiposDeDescansoQueNadieConoce(ConEscenario):
    """Un tipo de descanso que no esta en ninguna lista ya no pasa inadvertido."""

    TIPO = "descanso_de_tipo_desconocido"

    def setUp(self):
        super().setUp()
        self.ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.ciro = self.esc.empleado("National City", "Muestra", "Ciro", gusto_id="n00001")

    def turno(self, quien, dia):
        return self.esc.turno(quien, dia, horas=8.0, con_meal=True)

    def avisos(self, resultado) -> list:
        return [a for a in resultado["avisos"] if a["tipo"] == self.TIPO]

    def test_avisa_cuantos_descansos_y_su_duracion_mediana(self):
        for dia, minutos in zip(SEMANA_1[2:5], (10, 12, 20)):
            self.esc.descanso(self.turno(self.ana, dia), "tipo-nuevo-de-prueba",
                              minutos=minutos)
        # Sin tipo y sin hora de salida, en la otra sucursal.
        self.esc.descanso(self.turno(self.ciro, SEMANA_2[1]), None, minutos=None)
        resultado = self.generar()
        self.assertEqual(resultado["descansos_sin_clasificar"], [
            {"sucursal": "Gaslamp Quarter", "tipo": "tipo-nuevo-de-prueba",
             "descansos": 3, "minutos_mediana": 12.0},
            {"sucursal": "National City", "tipo": "", "descansos": 1,
             "minutos_mediana": None}])
        avisos = self.avisos(resultado)
        self.assertEqual([a["nivel"] for a in avisos], ["informativo", "informativo"])
        self.assertEqual(
            avisos[0]["texto"],
            "Gaslamp Quarter: 3 descanso(s) de un tipo que la herramienta no conoce "
            "(tipo tipo-nuevo-de-prueba), con duracion mediana de 12 min. No esta en "
            "la lista de descansos de comida ni en la de descansos pagados, asi que "
            "se toma como descanso NO pagado y no cuenta como comida. Avisa a quien "
            "administra la herramienta para que lo clasifique.")
        self.assertEqual((avisos[0]["tipo_de_descanso"], avisos[0]["descansos"],
                          avisos[0]["minutos_mediana"]),
                         ("tipo-nuevo-de-prueba", 3, 12.0))
        self.assertIn("National City: 1 descanso(s) de un tipo que la herramienta no "
                      "conoce (sin tipo), sin duracion registrada", avisos[1]["texto"])
        self.assertEqual([a["texto"] for a in resultado["avisos"]
                          if a["tipo"] == "explicacion_incompleta"], [])
        self.assertEqual(resultado["diagnostico"]["descansos_sin_clasificar"],
                         resultado["descansos_sin_clasificar"])
        texto = gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN)
        self.assertIn("TIPOS DE DESCANSO SIN CLASIFICAR (2)", texto)
        self.assertRegex(texto, r"Gaslamp Quarter\s+3 descanso\(s\)\s+mediana 12\.0 min"
                                r"\s+tipo tipo-nuevo-de-prueba")

    def test_los_tipos_que_si_conoce_no_avisan(self):
        """La comida y los dos descansos pagados, incluido el de 10 minutos
        que faltaba en la lista."""
        turno = self.turno(self.ana, SEMANA_1[2])       # ya trae su comida
        self.esc.descanso(turno, PAGADO_DE_SIEMPRE, minutos=10, a_las=1.0)
        self.esc.descanso(turno, PAGADO_DE_10_MIN, minutos=10, a_las=6.0)
        resultado = self.generar()
        self.assertEqual(resultado["descansos_sin_clasificar"], [])
        self.assertEqual(self.avisos(resultado), [])
        self.assertNotIn("TIPOS DE DESCANSO SIN CLASIFICAR",
                         gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN))

    def test_solo_cuenta_los_descansos_del_periodo(self):
        self.esc.descanso(self.turno(self.ana, "2026-09-02"), "tipo-nuevo-de-prueba")
        self.turno(self.ana, SEMANA_1[2])
        resultado = self.generar()
        self.assertEqual(resultado["descansos_sin_clasificar"], [])
        self.assertEqual(self.avisos(resultado), [])

    def test_no_cambia_lo_que_va_al_csv(self):
        turnos = [self.turno(self.ana, dia) for dia in SEMANA_1[:6]]
        sin_descansos = self.generar()["by_company"]
        for turno in turnos:
            self.esc.descanso(turno, "tipo-nuevo-de-prueba", minutos=10)
            self.esc.descanso(turno, PAGADO_DE_10_MIN, minutos=10, a_las=6.0)
        resultado = self.generar()
        self.assertEqual(len(self.avisos(resultado)), 1)
        self.assertEqual(resultado["by_company"], sin_descansos)
        fila = resultado["by_company"][GASLAMP][0]
        self.assertEqual((fila["regular_hours"], fila["overtime_hours"]), ("40.00", "8.00"))




# ── despues de la revision ──
#
# Tres revisores intentaron romper los cambios de arriba. Lo que encontraron y
# se corrigio se prueba aqui, y tambien lo que ya funcionaba pero ninguna prueba
# vigilaba: se podia quitar sin que nada fallara.

class TestSiToastCambioConElMismoTotal(ConEscenario):
    """El boton de los tests no da por bueno un archivo que Toast ya dejo atras.

    El cuadre comparaba solo el total de horas por sucursal. Si un turno pasaba
    de una persona a otra, o dos dias de 8 y 8 se corregian a 13 y 3, el total
    era el mismo y decia "las horas coinciden con Toast" de un archivo que ya
    le pagaba a quien no le tocaba. Y borrar una checada de segundos, que es
    lo que el aviso del septimo dia manda hacer, mueve el total un centesimo:
    lo que se pierde al guardarlo redondeado.
    """

    def setUp(self):
        super().setUp()
        self.ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.beto = self.esc.empleado("Gaslamp Quarter", "Ejemplo", "Beto",
                                      gusto_id="g00002")
        self.de_ana = [self.esc.turno(self.ana, dia, horas=8.0, con_meal=True)
                       for dia in SEMANA_1[:5]]
        self.de_beto = self.esc.turno(self.beto, SEMANA_1[0], horas=8.0, con_meal=True)

    def horas_de(self, resultado, apellido):
        fila = next(f for f in resultado["by_company"][GASLAMP]
                    if f["last_name"] == apellido)
        return (fila["regular_hours"], fila["overtime_hours"],
                fila["double_overtime_hours"])

    def cambio(self, cuadre):
        self.assertFalse(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual(cuadre["estado"], "toast_cambio")
        self.assertEqual(len(cuadre["cambios"]), 1, cuadre["cambios"])
        return cuadre["cambios"][0]

    def test_sin_cambios_cuadra_y_el_registro_guarda_la_huella(self):
        self.generar()
        cuadre = self.cuadre()
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        with open(self.escritos["corrida"], encoding="utf-8") as handle:
            de_gaslamp = json.load(handle)["toast"]["Gaslamp Quarter"]
        self.assertEqual(de_gaslamp["turnos"], 6)
        self.assertRegex(de_gaslamp["huella"], r"^[0-9a-f]{16}$")

    def test_un_turno_que_pasa_a_otra_persona_con_el_mismo_total(self):
        self.generar()
        self.de_beto["employeeReference"] = {"guid": self.ana}
        cuadre = self.cuadre()
        self.assertEqual(self.cambio(cuadre), {
            "sucursal": "Gaslamp Quarter", "al_generar": 48.0, "ahora": 48.0,
            "turnos_al_generar": 6, "turnos_ahora": 6, "que": "los_mismos_totales"})
        self.assertTrue(cuadre["mensaje"].startswith(
            "En Toast se corrigieron turnos desde que generaste el archivo, aunque "
            "el total de horas es el mismo o casi el mismo: vuelve a generar."),
            cuadre["mensaje"])
        self.assertIn("en Gaslamp Quarter hay las mismas 48.00 h en 6 turno(s), pero "
                      "ya no son los mismos turnos: a alguno le cambiaron la persona, "
                      "el dia, el puesto, las horas o los descansos", cuadre["mensaje"])
        for frase in ("Las horas de Toast cambiaron", "coinciden con Toast",
                      "sin explicar"):
            self.assertNotIn(frase, cuadre["mensaje"])

    def test_dos_dias_que_se_corrigen_con_el_mismo_total(self):
        """De 8 y 8 a 13 y 3: las mismas 16 h, y otro archivo."""
        antes = self.generar()
        self.de_ana[0]["regularHours"], self.de_ana[1]["regularHours"] = 13.0, 3.0
        self.assertEqual(self.cambio(self.cuadre())["que"], "los_mismos_totales")
        self.assertEqual(self.horas_de(antes, "Prueba"), ("40.00", "", ""))
        self.assertEqual(self.horas_de(self.generar(), "Prueba"),
                         ("35.00", "4.00", "1.00"),
                         "el archivo que saldria al volver a generar es otro")

    def test_borrar_una_checada_de_segundos_tambien_es_un_cambio(self):
        """El flujo que pide el aviso del septimo dia: borrarla en Toast."""
        cata = self.esc.empleado("Gaslamp Quarter", "Checada", "Cata", gusto_id="g00003")
        turnos = self.esc.semana(cata, SEMANA_1[0],
                                 [7.94, 5.93, 6.57, 0.01, 5.90, 6.14, 5.43])
        con_la_checada = self.generar()
        self.assertEqual(self.horas_de(con_la_checada, "Checada"),
                         ("32.49", "5.43", ""))
        turnos[3]["deleted"] = True
        cuadre = self.cuadre()
        cambio = self.cambio(cuadre)
        self.assertEqual((cambio["que"], cambio["turnos_al_generar"],
                          cambio["turnos_ahora"]), ("turnos", 13, 12))
        self.assertLessEqual(abs(cambio["ahora"] - cambio["al_generar"]),
                             gusto_export.TOLERANCIA_DE_LECTURA,
                             "el total solo no lo delata: por eso se cuentan los turnos")
        self.assertIn("en Gaslamp Quarter habia 13 turno(s) al generar y ahora hay 12, "
                      "aunque el total de horas es casi el mismo (85.92 h y 85.91 h)",
                      cuadre["mensaje"])
        # El archivo que se quedo en pantalla pagaba 5.43 h a 1.5x que ya no tocan.
        self.assertEqual(self.horas_de(self.generar(), "Checada"), ("37.91", "", ""))
        self.assertTrue(self.cuadre()["ok"], "con el archivo nuevo ya cuadra")

    def test_un_descanso_que_se_borra_cambia_la_prima_y_tambien_se_nota(self):
        antes = self.generar()
        self.de_ana[0]["breaks"] = []
        self.de_ana[0]["regularHours"] = 6.5      # arriba de 6 h y sin comida
        self.de_ana[1]["regularHours"] = 9.5      # el total no cambia
        self.assertEqual(self.cambio(self.cuadre())["que"], "los_mismos_totales")

        def prima(resultado):
            return next(f["missed_break_hours"] for f in resultado["by_company"][GASLAMP]
                        if f["last_name"] == "Prueba")
        self.assertEqual((prima(antes), prima(self.generar())), ("", "1.00"))

    def test_un_registro_de_antes_sin_huella_se_compara_por_horas(self):
        """Los archivos de una corrida anterior a este cambio no traen la huella
        ni tienen por que dar una falsa alarma: se comparan como siempre."""
        self.generar()
        with open(self.escritos["corrida"], encoding="utf-8") as handle:
            registro = json.load(handle)
        for datos in registro["toast"].values():
            del datos["huella"], datos["turnos"]
        with open(self.escritos["corrida"], "w", encoding="utf-8") as handle:
            json.dump(registro, handle)
        self.assertTrue(self.cuadre()["ok"])
        self.esc.turno(self.ana, SEMANA_2[0], horas=2.0)
        self.assertEqual(self.cambio(self.cuadre())["que"], "horas")

    def test_la_huella_cambia_con_todo_lo_que_decide_el_archivo(self):
        turno = {"turno_guid": "t1", "employee_guid": "e1", "business_date": 20260907,
                 "job_guid": "j1", "regular_hours": 8.0, "overtime_hours": 0.0,
                 "violations": []}
        otro = dict(turno, turno_guid="t2", employee_guid="e2")
        base = gusto_export.huella_de_turnos([turno, otro])
        self.assertEqual(base, gusto_export.huella_de_turnos([otro, turno]),
                         "el orden en que Toast los devuelva no importa")
        for campo, valor in (("turno_guid", "t9"), ("employee_guid", "e9"),
                             ("business_date", 20260908), ("job_guid", "j9"),
                             ("regular_hours", 7.99), ("overtime_hours", 0.01),
                             ("violations", ["Missed Meal Break"])):
            with self.subTest(campo=campo):
                self.assertNotEqual(
                    base, gusto_export.huella_de_turnos([dict(turno, **{campo: valor}),
                                                         otro]))
        self.assertNotEqual(base, gusto_export.huella_de_turnos([turno]))


class TestElRegistroDeLaCorridaNoDetieneNada(ConEscenario):
    """El registro sirve para comprobar, no para pagar: si falla, la nomina sale."""

    def setUp(self):
        super().setUp()
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        lola = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        self.esc.turno(ana, SEMANA_1[0], horas=8.0, con_meal=True)
        self.esc.turno(lola, SEMANA_1[0], horas=5.0)
        self.ruta = os.path.join(self.carpeta, "corrida_20260905_20260918.json")

    def test_si_no_se_puede_escribir_los_archivos_salen_igual(self):
        """Antes la generacion entera se daba por fallida, con los CSV ya
        escritos en la carpeta."""
        os.makedirs(self.ruta)           # una carpeta donde iria el archivo
        self.generar()
        self.assertEqual(self.escritos["corrida"], "")
        self.assertTrue(os.path.isfile(self.escritos["csv"][GASLAMP]))
        self.assertTrue(os.path.isfile(self.escritos["retenidos"]))
        # Y el cuadre trabaja sin el registro.
        cuadre = self.cuadre()
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual((cuadre["csv"], cuadre["retenidas"]), (8.0, 5.0))

    def test_un_registro_maltrecho_se_toma_como_si_no_estuviera(self):
        self.generar()
        for maltrecho in ({"toast": ["no", "es", "un", "dict"]},
                          {"toast": "texto", "archivos": ["tampoco"]},
                          {"toast": {"Gaslamp Quarter": "sin datos"}},
                          ["ni", "siquiera", "un", "dict"]):
            with self.subTest(registro=maltrecho):
                with open(self.ruta, "w", encoding="utf-8") as handle:
                    json.dump(maltrecho, handle)
                cuadre = self.cuadre()
                self.assertTrue(cuadre["ok"], cuadre["mensaje"])
                self.assertIsNone(cuadre["toast_al_generar"])

    def test_con_el_registro_bien_pero_los_archivos_sin_dict_tampoco_truena(self):
        self.generar()
        with open(self.ruta, encoding="utf-8") as handle:
            registro = json.load(handle)
        registro["archivos"] = ["una", "lista"]
        with open(self.ruta, "w", encoding="utf-8") as handle:
            json.dump(registro, handle)
        self.assertTrue(self.cuadre()["ok"])


class TestUnTurnoEnCeroSinEmpleado(ConEscenario):
    """Un turno que Toast manda sin empleado no puede dejar sin nomina.

    El aviso de turno cerrado en cero tomaba el nombre del empleado y, si el
    turno no traia ninguno, tronaba: sin archivo el dia de pago, por un turno
    que vale 0 h. Antes de ese aviso el mismo turno no estorbaba.
    """

    TIPO = "turno_cerrado_en_cero"

    def setUp(self):
        super().setUp()
        self.ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.turno(self.ana, SEMANA_1[0], horas=8.0, con_meal=True)
        self.sin_nada_raro = self.esc.correr(self.INICIO, self.FIN)

    def en_cero(self, dia, de_quien):
        turno = self.esc.turno(self.ana, dia, horas=3.0)
        turno.update({"regularHours": 0.0, "overtimeHours": 0.0,
                      "employeeReference": de_quien})
        return turno

    def avisos(self, resultado):
        return [a for a in resultado["avisos"] if a["tipo"] == self.TIPO]

    def test_sin_empleado_la_nomina_sale_y_el_aviso_se_puede_leer(self):
        for de_quien in (None, {}, {"guid": None}, {"guid": ""}):
            with self.subTest(employeeReference=de_quien):
                turno = self.en_cero(SEMANA_1[1], de_quien)
                resultado = self.esc.correr(self.INICIO, self.FIN)
                self.assertEqual(resultado["by_company"], self.sin_nada_raro["by_company"])
                self.assertEqual(resultado["problems"], [])
                avisos = self.avisos(resultado)
                self.assertEqual(len(avisos), 1)
                self.assertTrue(avisos[0]["texto"].startswith(
                    "Un turno que Toast manda sin empleado tiene un turno cerrado el "
                    "domingo 6 de sep en Gaslamp Quarter que duro 3 h y en Toast vale "
                    "0 horas"), avisos[0]["texto"])
                self.assertEqual(avisos[0]["toast_guid"], "")
                turno["deleted"] = True

    def test_junto_a_otro_turno_en_cero_con_nombre_tampoco_truena(self):
        """Ordenar los avisos comparaba un None con un nombre."""
        self.en_cero(SEMANA_1[1], None)
        self.en_cero(SEMANA_1[2], {"guid": self.ana})
        self.en_cero(SEMANA_1[3], None)
        nombres = [a["nombre"] for a in self.avisos(self.esc.correr(self.INICIO, self.FIN))]
        self.assertEqual(sorted(nombres), ["Prueba, Ana",
                                           "Un turno que Toast manda sin empleado",
                                           "Un turno que Toast manda sin empleado"])

    def test_de_un_empleado_que_no_viene_en_la_lista_no_sale_un_guid_suelto(self):
        self.en_cero(SEMANA_1[1], {"guid": "9f1c-no-viene-en-la-lista"})
        aviso = self.avisos(self.esc.correr(self.INICIO, self.FIN))[0]
        self.assertTrue(aviso["texto"].startswith(
            "Un registro de Toast que no viene en la lista de empleados "
            "(9f1c-no-viene-en-la-lista) tiene un turno cerrado el domingo 6 de sep"),
            aviso["texto"])
        self.assertEqual(aviso["toast_guid"], "9f1c-no-viene-en-la-lista")

    def test_un_turno_abierto_sin_empleado_tambien_se_puede_leer(self):
        turno = self.en_cero(SEMANA_1[1], None)
        turno["outDate"] = None
        resultado = self.esc.correr(self.INICIO, self.FIN)
        abiertos = [a["texto"] for a in resultado["avisos"]
                    if a["tipo"] == "turno_sin_clock_out"]
        self.assertEqual(len(abiertos), 1)
        self.assertTrue(abiertos[0].startswith(
            "Un turno que Toast manda sin empleado tiene un turno SIN clock-out"))

    def test_un_tipo_de_descanso_que_no_es_texto_no_tumba_su_revision(self):
        turno = self.esc.turno(self.ana, SEMANA_1[1], horas=8.0, con_meal=True)
        self.esc.descanso(turno, "tipo-que-nadie-conoce")
        self.esc.descanso(turno, 12345)
        resultado = self.esc.correr(self.INICIO, self.FIN)
        self.assertEqual(resultado["explicaciones_incompletas"], [])
        self.assertEqual(sorted(d["tipo"] for d in resultado["descansos_sin_clasificar"]),
                         ["12345", "tipo-que-nadie-conoce"])


class TestLosTipsRetenidosSonDeCadaRegistro(ConEscenario):
    """Los tips de quien se paga a mano van en la fila de SU registro de Toast.

    Se atribuian por nombre de pantalla: con tres registros sin ligar llamados
    igual, dos en una sucursal y uno en la otra, los tips de las dos empresas
    caian juntos en una sola fila, y en cual dependia del arranque de Python.
    Cada fila trae su sucursal y su registro, asi que el monto se leia como
    suyo.
    """

    def setUp(self):
        super().setUp()
        esc = self.esc
        self.uno = esc.empleado("Gaslamp Quarter", "Igual", "Nombre", en_el_mapeo=False)
        self.dos = esc.empleado("Gaslamp Quarter", "Igual", "Nombre", en_el_mapeo=False)
        self.tres = esc.empleado("National City", "Igual", "Nombre", en_el_mapeo=False)
        ana = esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        ciro = esc.empleado("National City", "Ejemplo", "Ciro", gusto_id="n00001")
        for dia in SEMANA_1[:3]:
            esc.turno(self.uno, dia, horas=8.0, con_meal=True)
            esc.turno(self.tres, dia, horas=6.0)
            esc.turno(ana, dia, horas=8.0, con_meal=True)
            esc.turno(ciro, dia, horas=8.0, con_meal=True)
        for dia in SEMANA_1[:6]:
            esc.turno(self.dos, dia, horas=9.0, con_meal=True)
        self.reportes = {
            GASLAMP: reporte_de_tips(("Nombre Igual", "Taquero", 60.0),
                                     ("Ana Prueba", "Taquero", 10.0)),
            BONITA: reporte_de_tips(("Nombre Igual", "Taquero", 15.0),
                                    ("Ciro Ejemplo", "Taquero", 10.0))}

    def filas(self, resultado):
        return {h["toast_guid"]: (h["sucursal"], h["horas"], h["tips"])
                for h in resultado["held_back"]}

    def test_los_tips_de_cada_empresa_van_en_la_fila_de_esa_empresa(self):
        resultado = self.generar(tip_reports=self.reportes)
        self.assertEqual(self.filas(resultado), {
            # El reporte de Gaslamp se liga al primer registro con ese nombre.
            self.uno: ("Gaslamp Quarter", 24.0, 60.0),
            self.dos: ("Gaslamp Quarter", 54.0, 0.0),
            self.tres: ("National City", 18.0, 15.0)})
        # Al cuadre de tips llega lo mismo que antes: nada se pierde ni se duplica.
        self.assertEqual(sum(resultado["tips_held"].values()), 75.0)
        self.assertEqual(sum(h["tips"] for h in resultado["held_back"]), 75.0)
        self.assertEqual(resultado["problems"], [])

    def test_no_depende_del_arranque_de_python(self):
        """El orden de un set cambia de una corrida a otra: se corre en
        procesos aparte, cada uno con otra semilla."""
        import subprocess
        guion = (
            "import sys, json; from datetime import date\n"
            "import toast_falso\n"
            "esc = toast_falso.Escenario()\n"
            "a = esc.empleado('Gaslamp Quarter', 'Igual', 'Nombre', en_el_mapeo=False)\n"
            "b = esc.empleado('Gaslamp Quarter', 'Igual', 'Nombre', en_el_mapeo=False)\n"
            "c = esc.empleado('Gaslamp Quarter', 'Prueba', 'Ana', gusto_id='g00001')\n"
            "for g, h in ((a, 5.0), (b, 7.0), (c, 8.0)):\n"
            "    esc.turno(g, '2026-09-07', horas=h)\n"
            "rep = [{'employee': n, 'job': 'Taquero', 'hours': 8.0, 'cash': 0.0,\n"
            "        'non_cash': m, 'gratuity': 0.0}\n"
            "       for n, m in (('Nombre Igual', 60.0), ('Ana Prueba', 10.0))]\n"
            "r = esc.correr(date(2026, 9, 5), date(2026, 9, 18),\n"
            "               {'tacos-franc-gaslamp-llc': rep})\n"
            "esc.limpiar()\n"
            "print(json.dumps([(h['toast_guid'], h['horas'], h['tips'])\n"
            "                  for h in r['held_back']]))\n")
        vistas = set()
        for semilla in ("0", "1", "2", "5"):
            entorno = dict(os.environ, PYTHONHASHSEED=semilla, PYTHONIOENCODING="utf-8")
            corrida = subprocess.run(
                [sys.executable, "-c", guion], capture_output=True, text=True,
                env=entorno, cwd=os.path.dirname(os.path.abspath(__file__)))
            self.assertEqual(corrida.returncode, 0, corrida.stderr)
            vistas.add(corrida.stdout.strip())
        self.assertEqual(vistas, {json.dumps([["emp-0001", 5.0, 60.0],
                                              ["emp-0002", 7.0, 0.0]])})

    def test_quien_trae_tips_y_no_trabajo_tiene_su_propia_fila(self):
        """Mismo nombre que alguien que si trabajo: antes sus tips se sumaban a
        la fila del otro."""
        esc = self.esc
        sin_turnos = esc.empleado("National City", "Otro", "Igual", en_el_mapeo=False)
        con_turnos = esc.empleado("Gaslamp Quarter", "Otro", "Igual", en_el_mapeo=False)
        esc.turno(con_turnos, SEMANA_1[0], horas=4.0)
        self.reportes[BONITA] += reporte_de_tips(("Igual Otro", "Taquero", 30.0))
        resultado = self.generar(tip_reports=self.reportes)
        filas = self.filas(resultado)
        self.assertEqual(filas[con_turnos], ("Gaslamp Quarter", 4.0, 0.0))
        self.assertEqual(filas[sin_turnos], ("National City", 0.0, 30.0))
        fila = next(h for h in resultado["held_back"] if h["toast_guid"] == sin_turnos)
        self.assertEqual((fila["caso"], fila["clave"]),
                         ("tips_sin_identidad", f"tips:{sin_turnos}"))
        self.assertEqual(gusto_export.retenidos_avisados_sin_fila(resultado), [])
        self.assertEqual(sum(h["tips"] for h in resultado["held_back"]), 105.0)


class TestQuienSoloTieneTipsOPrima(ConEscenario):
    """A quien no trae horas no se le manda pagar "con estas horas"."""

    def setUp(self):
        super().setUp()
        esc = self.esc
        ana = esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        esc.turno(ana, SEMANA_1[0], horas=8.0, con_meal=True)
        self.reporte = reporte_de_tips(("Ana Prueba", "Taquero", 10.0))

    def con(self, apellido, horas, tips, **opciones):
        quien = self.esc.empleado("Gaslamp Quarter", apellido, "Lola", **opciones)
        self.esc.turno(quien, SEMANA_1[0], horas=horas)
        if tips:
            self.reporte += reporte_de_tips((f"Lola {apellido}", "Taquero", tips))
        return quien

    def test_con_solo_tips_dice_tips(self):
        self.con("Nueva", 0.0, 25.0, en_el_mapeo=False)
        self.con("Propuesta", 0.0, 12.5, gusto_id="g00077", accion="CONFIRMAR")
        self.con("Conhoras", 6.0, 5.0, en_el_mapeo=False)
        resultado = self.generar(tip_reports={GASLAMP: self.reporte})
        que_hacer = {h["nombre"]: h["que_hacer"] for h in resultado["held_back"]}
        self.assertEqual(que_hacer, {
            "Nueva, Lola": "pagarle a mano sus tips y avisar a quien administra la "
                           "herramienta para que ligue su registro",
            "Propuesta, Lola": "pagarle a mano sus tips y avisar a quien administra "
                               "la herramienta para que confirme si es esa persona y "
                               "ligue su registro",
            "Conhoras, Lola": "pagarle a mano con estas horas y avisar a quien "
                              "administra la herramienta para que ligue su registro"})
        avisos = {a["nombre"]: a["texto"] for a in resultado["avisos"]
                  if a["tipo"] == "retenido_sin_alta"}
        self.assertTrue(avisos["Nueva, Lola"].startswith(
            "RETENIDO: Nueva, Lola (Gaslamp Quarter) no trae horas en este periodo, "
            "pero tiene $25.00 de tips que no entran al CSV: su registro de Toast "
            "todavia no esta ligado"), avisos["Nueva, Lola"])
        self.assertTrue(avisos["Nueva, Lola"].endswith(
            "Hay que pagarle a mano sus tips y avisar a quien administra la "
            "herramienta para que ligue su registro."))
        self.assertNotIn("0.00 h", avisos["Nueva, Lola"])
        self.assertIn("con 6.00 h (todas regulares) no entra al CSV",
                      avisos["Conhoras, Lola"])

    def test_sin_horas_ni_tips_sigue_sin_fila(self):
        self.con("Nueva", 0.0, 0.0, en_el_mapeo=False)
        resultado = self.generar(tip_reports={GASLAMP: self.reporte})
        self.assertEqual(resultado["held_back"], [])


class TestLoQueSeDiceDeGusto(ConEscenario):
    """La herramienta no consulta Gusto: habla de la plantilla que tiene.

    Seguian saliendo "no existe en Gusto" y "agrega ese job en Gusto y vuelve a
    generar", en la misma lista cuyo texto de arriba dice que la herramienta no
    consulta Gusto. Agregar algo en Gusto no cambia nada aqui hasta que se sube
    la plantilla nueva, y eso es lo que ahora se dice.
    """

    VIEJAS = ("no existe en Gusto", "no tiene title en Gusto", "renglon en Gusto",
              "Crea el job en Gusto", "Agrega ese job en Gusto",
              "agregar ese job en Gusto", "job_map.csv", "template de ninguna",
              "Vuelve a bajar el template", "volver a bajar el template", "fichando",
              "ficho sin elegir")
    SUBIR = ("baja de Gusto la plantilla nueva, subela en 'Cambiar la configuracion de "
             "esta sesion' y vuelve a generar")

    def textos(self, resultado):
        return ([a["texto"] for a in resultado["avisos"]]
                + [f"{h['motivo']} | {h['que_hacer']}" for h in resultado["held_back"]])

    def revisar(self, resultado):
        for texto in self.textos(resultado):
            for frase in self.VIEJAS:
                with self.subTest(frase=frase):
                    self.assertNotIn(frase, texto)


    def test_un_puesto_sin_renglon_en_la_plantilla(self):
        esc = self.esc
        pili = esc.empleado("Gaslamp Quarter", "Dospuestos", "Pili", gusto_id="g00001")
        esc.renglon_de_gusto("Gaslamp Quarter", "Dospuestos", "Pili", "g00001",
                             job="Cajero")
        esc.turno(pili, SEMANA_1[2], horas=8.0, job="Taquero")
        esc.turno(pili, SEMANA_1[3], horas=6.0, job="Parrillero")
        resultado = self.generar()
        self.revisar(resultado)
        fila = self.fila_de(resultado, "Dospuestos")
        self.assertEqual(fila["motivo"],
                         "trabajo 'Parrillero' y ese puesto no tiene renglon en la "
                         "plantilla de Gusto que tiene la herramienta (tiene Taquero, "
                         "Cajero)")
        self.assertEqual(fila["que_hacer"],
                         "pagarle esas horas a mano con la tarifa que corresponda. Si "
                         "el puesto del turno esta mal, corregirlo en Toast y volver a "
                         "generar; si ese puesto ya existe en Gusto para esta persona, "
                         "bajar de Gusto la plantilla nueva, subirla en 'Cambiar la "
                         "configuracion de esta sesion' y volver a generar")
        aviso = next(a["texto"] for a in resultado["avisos"]
                     if a["tipo"] == "horas_sin_renglon")
        self.assertIn("no tienen renglon en la plantilla de Gusto que tiene la "
                      "herramienta", aviso)
        self.assertTrue(aviso.endswith(self.SUBIR + "."), aviso)

    def test_no_se_le_dice_que_se_parece_a_si_misma(self):
        """El resto de sus horas si va en el CSV, con su propio nombre: "OJO:
        el nombre se parece a..." mandaba a confirmar que ella es ella."""
        esc = self.esc
        pili = esc.empleado("Gaslamp Quarter", "Dospuestos", "Pili", gusto_id="g00001")
        esc.renglon_de_gusto("Gaslamp Quarter", "Dospuestos", "Pili", "g00001",
                             job="Cajero")
        esc.turno(pili, SEMANA_1[2], horas=8.0, job="Taquero")
        esc.turno(pili, SEMANA_1[3], horas=6.0, job="Parrillero")
        # Lo mismo cuando lo que no tiene destino es un puesto sin mapear.
        esc.jobs_sin_mapear = {"PuestoNuevo"}
        esc.turno(pili, SEMANA_1[4], horas=4.0, job="PuestoNuevo")
        resultado = self.generar()
        self.assertEqual(sorted(h["caso"] for h in resultado["held_back"]),
                         ["horas_sin_destino", "puesto_sin_renglon"])
        for fila in resultado["held_back"]:
            self.assertNotIn("OJO", fila["que_hacer"])
        self.assertEqual([a for a in resultado["avisos"]
                          if a["tipo"] == "retenido_homonimo"], [])

    def test_de_otra_persona_con_nombre_parecido_si_se_avisa(self):
        """Lo que el aviso cuida de verdad: dos registros que pueden ser, o no,
        la misma persona."""
        esc = self.esc
        pagada = esc.empleado("Gaslamp Quarter", "Dospuestos Luna", "Pili",
                              gusto_id="g00001")
        nueva = esc.empleado("Gaslamp Quarter", "Dospuestos", "Pili", en_el_mapeo=False)
        esc.turno(pagada, SEMANA_1[2], horas=8.0)
        esc.turno(nueva, SEMANA_1[2], horas=5.0)
        resultado = self.generar()
        fila = self.fila_de(resultado, "Dospuestos, Pili")
        self.assertIn("OJO: el nombre se parece a 'dospuestos luna pili'",
                      fila["que_hacer"])
        self.assertEqual(len([a for a in resultado["avisos"]
                              if a["tipo"] == "retenido_homonimo"]), 1)

    def test_un_id_de_gusto_que_no_esta_en_la_plantilla(self):
        esc = self.esc
        paco = esc.empleado("Gaslamp Quarter", "Fuera", "Paco", gusto_id="g00009",
                            en_template=False)
        ana = esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        esc.turno(paco, SEMANA_1[2], horas=5.0)
        esc.turno(ana, SEMANA_1[2], horas=5.0)
        resultado = self.generar()
        self.revisar(resultado)
        fila = self.fila_de(resultado, "Fuera")
        self.assertEqual(fila["motivo"], "su id de Gusto (g00009) no aparece en la "
                                         "plantilla de Gusto que tiene la herramienta")
        self.assertEqual(fila["que_hacer"],
                         "pagarle a mano con estas horas. Si la persona sigue en Gusto, "
                         "bajar de Gusto la plantilla nueva, subirla en 'Cambiar la "
                         "configuracion de esta sesion' y volver a generar; si ya no "
                         "esta en Gusto y sigue checando en Toast, hay que decidir si "
                         "se le paga y como")
        aviso = next(a["texto"] for a in resultado["avisos"] if a.get("retenido"))
        self.assertIn("ese id no esta en la plantilla de Gusto que tiene la herramienta",
                      aviso)
        self.assertTrue(aviso.endswith(
            "Hay que pagarle a mano; si la persona sigue en Gusto, " + self.SUBIR + "."),
            aviso)

    def test_un_puesto_que_no_esta_en_el_mapeo_de_puestos(self):
        esc = self.esc
        esc.jobs_sin_mapear = {"PuestoNuevo"}
        pili = esc.empleado("Gaslamp Quarter", "Dospuestos", "Pili", gusto_id="g00001")
        esc.renglon_de_gusto("Gaslamp Quarter", "Dospuestos", "Pili", "g00001",
                             job="Cajero")
        beto = esc.empleado("Gaslamp Quarter", "Unpuesto", "Beto", gusto_id="g00002")
        esc.turno(pili, SEMANA_1[2], horas=8.0, job="PuestoNuevo")
        esc.turno(beto, SEMANA_1[2], horas=8.0, job="PuestoNuevo")
        sin_puesto = esc.turno(pili, SEMANA_1[3], horas=5.0)
        sin_puesto["jobReference"] = None
        resultado = self.generar()
        self.revisar(resultado)
        por_tipo = {}
        for aviso in resultado["avisos"]:
            por_tipo.setdefault(aviso["tipo"], []).append(aviso["texto"])
        self.assertEqual(len(por_tipo["job_no_existe_en_gusto"]), 1)
        self.assertRegex(
            por_tipo["job_no_existe_en_gusto"][0],
            r"^Unpuesto, Beto: su puesto 'PuestoNuevo' de .+ no esta en el mapeo de "
            r"puestos de la herramienta, asi que sus horas se pagaron como 'Taquero', "
            r"el unico puesto que tiene en la plantilla de Gusto\.$")
        de_puestos = sorted(por_tipo["job_sin_title_en_gusto"])
        self.assertEqual(len(de_puestos), 2)
        self.assertRegex(
            de_puestos[0],
            r"^El puesto 'PuestoNuevo' de .+ no esta en el mapeo de puestos de la "
            r"herramienta \(1 persona\(s\): Dospuestos, Pili\)\. Las horas de ese "
            r"puesto no van en el archivo: estan en la lista de quien se paga a mano\. "
            r"Si el puesto del turno esta mal, corrigelo en Toast y vuelve a generar; "
            r"si esta bien, avisa a quien administra la herramienta para que lo "
            r"agregue al mapeo de puestos\.$")
        self.assertEqual(
            de_puestos[1],
            "En Gaslamp Quarter hay turnos sin puesto en Toast (checaron sin elegir "
            "puesto) y no se sabe a que puesto de la plantilla de Gusto van (1 "
            "persona(s): Dospuestos, Pili). Esas horas no van en el archivo: estan en "
            "la lista de quien se paga a mano. Corrige el puesto de esos turnos en "
            "Toast y vuelve a generar.")
        fila = self.fila_de(resultado, "Dospuestos")
        self.assertEqual(fila["horas"], 13.0)
        self.assertEqual(fila["motivo"],
                         "checo sin elegir puesto en Toast y tiene 2 puestos en la "
                         "plantilla de Gusto, asi que no se sabe a cual van")
        self.assertEqual(fila["que_hacer"],
                         "pagarle esas horas a mano. Si el puesto del turno esta mal, "
                         "corregirlo en Toast y volver a generar; si esta bien, avisar "
                         "a quien administra la herramienta para que lo agregue al "
                         "mapeo de puestos")


class TestSiUnaExplicacionNoSePuedeArmar(ConEscenario):
    """Una explicacion que tropieza no se confunde con "no hay nada que explicar".

    Si la explicacion del reparto fallaba, la seccion desaparecia junto con el
    aviso de la checada, el diagnostico decia "REPARTO DISTINTO AL DE TOAST
    (0)" y el unico rastro era un aviso, en un desplegable cerrado, con el
    nombre de una excepcion a la vista.
    """

    def setUp(self):
        super().setUp()
        k = self.esc.empleado("Gaslamp Quarter", "CasoK", "Persona", gusto_id="g00001")
        _anterior, semana_1, semana_2 = CASOS_MEDIDOS["K"]
        self.esc.semana(k, SEMANA_1[0], semana_1)
        self.esc.semana(k, SEMANA_2[0], semana_2)

    def tropezar(self, nombre, error):
        def tropieza(*_argumentos, **_opciones):
            raise error
        self.addCleanup(setattr, gusto_export, nombre, getattr(gusto_export, nombre))
        setattr(gusto_export, nombre, tropieza)

    def test_el_reparto_que_no_se_pudo_explicar_no_dice_cero(self):
        bien = self.generar()
        self.assertEqual(bien["explicaciones_incompletas"], [])
        self.assertEqual(len(bien["reparto_distinto"]), 1)
        self.tropezar("reparto_contra_toast", KeyError("un dato que nadie previo"))
        resultado = self.generar()
        self.assertEqual(resultado["by_company"], bien["by_company"])
        self.assertEqual(resultado["explicaciones_incompletas"], ["reparto"])
        aviso = next(a for a in resultado["avisos"]
                     if a["tipo"] == "explicacion_incompleta")
        self.assertEqual(
            aviso["texto"],
            "No se pudo armar la explicacion de por que el reparto de horas no es el "
            "de Toast. Los archivos no cambian por esto: las horas, los tips y la "
            "prima son los de siempre. Si las horas de alguna persona no coinciden "
            "con Toast columna por columna, no las cambies a mano en Gusto. Avisa a "
            "quien administra la herramienta.")
        # El nombre del error es para quien administra: va en el dato y en el
        # diagnostico, no en la frase que lee quien corre la nomina.
        self.assertEqual((aviso["explicacion"], aviso["error"]), ("reparto", "KeyError"))
        diagnostico = gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN)
        self.assertIn("REPARTO DISTINTO AL DE TOAST   NO SE PUDO CALCULAR (KeyError): "
                      "puede haber personas con horas en otra columna que en Toast y "
                      "aqui no salen", diagnostico)
        self.assertNotIn("REPARTO DISTINTO AL DE TOAST (0)", diagnostico)

    def test_cuando_nadie_difiere_el_diagnostico_si_dice_cero(self):
        self.esc = toast_falso.Escenario()
        self.addCleanup(self.esc.limpiar)
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.turno(ana, SEMANA_1[0], horas=8.0)
        diagnostico = gusto_export.formatear_diagnostico(
            self.generar(), self.INICIO, self.FIN)
        self.assertIn("REPARTO DISTINTO AL DE TOAST (0)", diagnostico)
        self.assertNotIn("NO SE PUDO", diagnostico)

    def test_las_otras_dos_explicaciones_tambien_lo_dicen(self):
        self.tropezar("instante_de_toast", ValueError("fecha rara"))
        self.addCleanup(setattr, gusto_export.statistics, "median",
                        gusto_export.statistics.median)
        turno = self.esc.turno(
            self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00002"),
            SEMANA_1[0], horas=8.0)
        self.esc.descanso(turno, "tipo-que-nadie-conoce")

        def mediana_rota(_valores):
            raise TypeError("sin mediana")
        gusto_export.statistics.median = mediana_rota
        resultado = self.generar()
        self.assertEqual(resultado["explicaciones_incompletas"], ["tocados", "descansos"])
        self.assertEqual(resultado["problems"], [])
        diagnostico = gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN)
        self.assertIn("TURNOS TOCADOS EN TOAST DESPUES DEL CIERRE   NO SE PUDO REVISAR "
                      "(ValueError)", diagnostico)
        self.assertIn("TIPOS DE DESCANSO SIN CLASIFICAR   NO SE PUDO REVISAR (TypeError)",
                      diagnostico)
        for aviso in resultado["avisos"]:
            if aviso["tipo"] == "explicacion_incompleta":
                for jerga in ("ValueError", "TypeError", "Traceback"):
                    self.assertNotIn(jerga, aviso["texto"])


class TestElSeptimoDiaEnLosBordes(ConEscenario):
    """El aviso de la checada y la explicacion del reparto, en casos que los
    cuatro medidos no tienen."""

    TIPO = "septimo_dia_por_checada"

    def avisos(self, resultado):
        return [a for a in resultado["avisos"] if a["tipo"] == self.TIPO]

    def test_en_un_septimo_dia_de_mas_de_12_horas_los_dos_dicen_lo_mismo(self):
        """De las 5 h dobles de un septimo dia de 13 h, 4 son por el septimo
        dia y 1 lo seria de todos modos por pasar de 12. La explicacion decia
        "5.00 h de overtime a doble" por el septimo dia y el aviso, de la misma
        persona y el mismo dia, 4.00: en la misma pantalla, una contradiccion."""
        tere = self.esc.empleado("Gaslamp Quarter", "Trece", "Tere", gusto_id="g00001")
        self.esc.semana(tere, SEMANA_1[0], [6, 6, 6, 0.02, 6, 6, 13])
        resultado = self.generar()
        fila = resultado["by_company"][GASLAMP][0]
        self.assertEqual((fila["regular_hours"], fila["overtime_hours"],
                          fila["double_overtime_hours"]), ("30.02", "8.00", "5.00"))
        aviso = self.avisos(resultado)[0]
        lo_del_septimo = "8.00 h pasan de regular a overtime y 4.00 h de overtime a doble"
        self.assertIn(f"cuenta como su septimo dia seguido: {lo_del_septimo}. No "
                      f"cambies", aviso["texto"])
        self.assertEqual(aviso["horas"], 12.0)
        entrada = resultado["reparto_distinto"][0]
        self.assertEqual(
            [(m["regla"], m["horas"], m["de"], m["a"]) for m in entrada["motivos"]],
            [(ca_overtime.RULE_SEVENTH_DAY, 8.0, "regular", "overtime"),
             (ca_overtime.RULE_SEVENTH_DAY, 4.0, "overtime", "doble"),
             (ca_overtime.RULE_DAILY_DOUBLE, 1.0, "overtime", "doble")])
        self.assertTrue(entrada["explicado"])
        self.assertEqual(
            entrada["por_que"],
            "Viernes 11 de sep: fue su septimo dia seguido de trabajo en la semana, "
            f"contando la checada de 1 min del martes 8 de sep, asi que {lo_del_septimo}"
            ". Eso depende de esa checada: hay que decidir que fue, en \"Antes de "
            "subir\". Ademas ese dia trabajo mas de 12 horas, asi que 1.00 h pasan de "
            "overtime a doble; eso no depende del septimo dia.")

    def test_sin_checada_la_explicacion_no_manda_a_decidir_nada(self):
        tere = self.esc.empleado("Gaslamp Quarter", "Siete", "Tere", gusto_id="g00001")
        self.esc.semana(tere, SEMANA_1[0], [6, 6, 6, 6, 6, 6, 13])
        resultado = self.generar()
        self.assertEqual(self.avisos(resultado), [])
        self.assertNotIn("Antes de subir", resultado["reparto_distinto"][0]["por_que"])

    def test_un_septimo_dia_de_la_semana_anterior_no_es_de_este_periodo(self):
        """Los siete dias de contexto se leen para medir la racha, no para
        avisar: ese septimo dia se pago, o no, en la nomina anterior."""
        ana = self.esc.empleado("Gaslamp Quarter", "Antes", "Ana", gusto_id="g00001")
        self.esc.semana(ana, SABADO_ANTERIOR, [6, 6, 6, 0.02, 6, 6, 6])
        self.esc.semana(ana, SEMANA_1[0], [8, 0, 0, 0, 0, 0, 0])
        resultado = self.generar()
        self.assertEqual(self.avisos(resultado), [])
        self.assertEqual(resultado["reparto_distinto"], [])

    def test_con_registros_en_las_dos_sucursales_el_aviso_nombra_las_dos(self):
        """La checada esta en una sucursal y casi toda la semana en la otra:
        cada empresa mueve su parte del septimo dia."""
        dora = {}
        for sucursal, gusto_id in (("Gaslamp Quarter", "g00001"),
                                   ("National City", "n00001")):
            dora[sucursal] = self.esc.empleado(sucursal, "Doble", "Dora",
                                               gusto_id=gusto_id, person_key="dora",
                                               confirmada="si")
        self.esc.semana(dora["Gaslamp Quarter"], SEMANA_1[0], [6, 6, 6, 0, 6, 6, 3])
        self.esc.semana(dora["National City"], SEMANA_1[0], [0, 0, 0, 0.03, 0, 0, 3])
        resultado = self.generar()
        avisos = self.avisos(resultado)
        self.assertEqual(len(avisos), 1)
        self.assertTrue(avisos[0]["texto"].startswith(
            "Doble, Dora (Gaslamp Quarter, National City): con la checada de 2 min "
            "del martes 8 de sep"), avisos[0]["texto"])
        self.assertIn("6.00 h pasan de regular a overtime", avisos[0]["texto"])
        self.assertEqual((avisos[0]["sucursal"], avisos[0]["toast_guid"]),
                         ("Gaslamp Quarter, National City", ""))
        for entrada in resultado["reparto_distinto"]:
            with self.subTest(empresa=entrada["empresa"]):
                self.assertEqual(
                    [(m["regla"], m["horas"], m["de"], m["a"])
                     for m in entrada["motivos"]],
                    [(ca_overtime.RULE_SEVENTH_DAY, 3.0, "regular", "overtime")])
                self.assertTrue(entrada["explicado"])


class TestQuienVaSoloEnParteAlArchivo(ConEscenario):
    """Unas horas en el CSV y otras en la lista de pago a mano.

    Para esa persona el total del archivo NO es el de Toast, y su renglon sale
    debajo de la frase que dice que el total es el mismo. Lo unico que lo
    aclara es lo que dice su "por que".
    """

    def setUp(self):
        super().setUp()
        esc = self.esc
        esc.jobs_sin_mapear = {"PuestoNuevo"}
        self.pili = esc.empleado("Gaslamp Quarter", "Parte", "Pili", gusto_id="g00001")
        esc.renglon_de_gusto("Gaslamp Quarter", "Parte", "Pili", "g00001", job="Lead")

    def test_un_dia_de_13_horas_con_un_puesto_que_no_tiene_destino(self):
        self.esc.turno(self.pili, SEMANA_1[2], horas=5.0, job="Taquero", overtime=0.0)
        self.esc.turno(self.pili, SEMANA_1[2], horas=8.0, job="PuestoNuevo", overtime=5.0)
        resultado = self.generar()
        self.assertEqual(len(resultado["reparto_distinto"]), 1)
        entrada = resultado["reparto_distinto"][0]
        self.assertEqual(entrada["donde"], "parte")
        self.assertEqual(entrada["toast"], {"regular": 8.0, "overtime": 5.0})
        self.assertEqual(entrada["herramienta"],
                         {"regular": 8.0, "overtime": 4.0, "doble": 1.0})
        self.assertEqual(entrada["archivo"],
                         {"regular": 3.08, "overtime": 1.54, "doble": 0.38})
        self.assertEqual(entrada["horas_fuera_del_archivo"], 8.0)
        self.assertTrue(entrada["explicado"])
        self.assertEqual(
            entrada["por_que"],
            "Lunes 7 de sep: trabajo mas de 12 horas ese dia, asi que 1.00 h pasan de "
            "overtime a doble. Ademas, 8.00 h de esta persona no van en el archivo: "
            "estan en la lista de quien se paga a mano.")
        # Lo demas esta en su fila de la lista: entre las dos, su jornada completa.
        fila = self.fila_de(resultado, "Parte")
        self.assertEqual((fila["regular"], fila["overtime"], fila["doble"]),
                         (4.92, 2.46, 0.62))
        diagnostico = gusto_export.formatear_diagnostico(resultado, self.INICIO, self.FIN)
        self.assertRegex(diagnostico,
                         r"Toast reg\s+8\.00\s+OT\s+5\.00\s+->\s+reg\s+3\.08\s+OT\s+"
                         r"1\.54\s+DT\s+0\.38\s+parte en el archivo y parte a mano")

    def test_un_residuo_tampoco_se_calla_cuando_va_en_parte(self):
        """Toast marca todo regular, que no es lo que hace: 10 h quedan sin
        explicar aunque solo una parte de la persona vaya en el archivo."""
        for dia in SEMANA_1[:5]:
            self.esc.turno(self.pili, dia, horas=6.0, job="Taquero")
            self.esc.turno(self.pili, dia, horas=4.0, job="PuestoNuevo")
        entrada = self.generar()["reparto_distinto"][0]
        self.assertEqual((entrada["donde"], entrada["explicado"]), ("parte", False))
        self.assertEqual(entrada["residuo"],
                         {"regular": -10.0, "overtime": 10.0, "doble": 0.0})
        self.assertTrue(entrada["por_que"].startswith(
            "SIN EXPLICAR: 10.00 h estan como overtime en la herramienta y como "
            "regulares en Toast"))
        self.assertTrue(entrada["por_que"].endswith(
            "Ademas, 20.00 h de esta persona no van en el archivo: estan en la lista "
            "de quien se paga a mano."))


class TestElResiduoFueraDelArchivo(ConEscenario):
    """Lo que no explica ninguna regla se dice tambien de quien se paga a mano,
    en el sentido contrario y en la linea de comandos."""

    def test_de_quien_se_paga_a_mano(self):
        lola = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        for dia in SEMANA_1[:5]:
            self.esc.turno(lola, dia, horas=10.0, con_meal=True)   # Toast: todo regular
        entrada = self.generar()["reparto_distinto"][0]
        self.assertEqual((entrada["donde"], entrada["explicado"]), ("a_mano", False))
        self.assertEqual(entrada["residuo"],
                         {"regular": -10.0, "overtime": 10.0, "doble": 0.0})
        self.assertIn("SIN EXPLICAR: 10.00 h estan como overtime en la herramienta y "
                      "como regulares en Toast", entrada["por_que"])

    def test_cuando_toast_marca_overtime_donde_la_herramienta_no(self):
        """Puede pasar si Toast mide la semana con otro dia de arranque."""
        ana = self.esc.empleado("Gaslamp Quarter", "Alreves", "Ana", gusto_id="g00001")
        self.esc.turno(ana, SEMANA_1[2], horas=7.0, overtime=3.0)
        entrada = self.generar()["reparto_distinto"][0]
        self.assertFalse(entrada["explicado"])
        self.assertEqual(entrada["residuo"],
                         {"regular": 3.0, "overtime": -3.0, "doble": 0.0})
        self.assertEqual(
            entrada["por_que"],
            "SIN EXPLICAR: 3.00 h estan como regulares en la herramienta y como "
            "overtime en Toast, y no es por el septimo dia ni por las 12 horas. "
            "Revisalo contra Toast y avisa a quien administra la herramienta.")

    def test_la_linea_de_comandos_lo_marca(self):
        lola = self.esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        for dia in SEMANA_1[:5]:
            self.esc.turno(lola, dia, horas=10.0, con_meal=True)
        self.esc.semana(ana, SEMANA_1[0], [13.0, 0, 0, 0, 0, 0, 0])
        with self.esc.configuracion() as cliente:
            self.addCleanup(setattr, gusto_export, "ToastClient", gusto_export.ToastClient)
            gusto_export.ToastClient = type(
                "ToastDeMentiras", (), {"from_env": staticmethod(lambda: cliente)})
            self.addCleanup(setattr, sys, "argv", sys.argv)
            sys.argv = ["gusto_export.py", "--start", "2026-09-05",
                        "--end", "2026-09-18", "--out-dir", self.carpeta]
            poner_el_reloj(en_california(2026, 9, 21, 15, 12), self.addCleanup)
            salida = io.StringIO()
            with contextlib.redirect_stdout(salida):
                with contextlib.redirect_stderr(io.StringIO()):
                    gusto_export.main()
        lineas = {linea.split()[0]: linea for linea in salida.getvalue().splitlines()
                  if "Toast reg" in linea}
        self.assertTrue(lineas["Nueva,"].endswith("SIN EXPLICAR, revisar"),
                        lineas["Nueva,"])
        self.assertNotIn("SIN EXPLICAR", lineas["Prueba,"])


class TestVariosRegistrosDeLaMismaPersona(ConEscenario):
    """Cuando una persona tiene mas de un registro de Toast.

    Toast calcula cada registro aparte y la herramienta los suma: a cada
    renglon de pago le toca su proporcion del dia, y de eso sale lo que se
    explica.
    """

    def dos_empresas(self):
        return {sucursal: self.esc.empleado(sucursal, "Doble", "Dora", gusto_id=gusto_id,
                                            person_key="dora", confirmada="si")
                for sucursal, gusto_id in (("Gaslamp Quarter", "g00001"),
                                           ("National City", "n00001"))}

    def motivos(self, entrada):
        return [(m["regla"], m["horas"], m["de"], m["a"]) for m in entrada["motivos"]]

    def test_el_doble_de_un_dia_se_reparte_entre_las_dos_empresas(self):
        """Siete horas en cada una el mismo dia son catorce: 8, 4 y 2."""
        for guid in self.dos_empresas().values():
            self.esc.turno(guid, SEMANA_1[2], horas=7.0)
        entradas = self.generar()["reparto_distinto"]
        self.assertEqual([e["empresa"] for e in entradas], [BONITA, GASLAMP])
        for entrada in entradas:
            with self.subTest(empresa=entrada["empresa"]):
                self.assertEqual(entrada["toast"], {"regular": 7.0, "overtime": 0.0})
                self.assertEqual(entrada["archivo"],
                                 {"regular": 4.0, "overtime": 2.0, "doble": 1.0})
                self.assertEqual(self.motivos(entrada), [
                    (ca_overtime.RULE_DAILY_DOUBLE, 1.0, "overtime", "doble"),
                    (gusto_export.REGLA_VARIOS_REGISTROS, 3.0, "regular", "overtime")])
                self.assertTrue(entrada["explicado"])

    def test_cuando_la_suma_baja_el_overtime_tambien_se_dice_en_ese_sentido(self):
        """Cuatro horas en cada una, y Toast le marco una de overtime a cada
        registro: sumadas son ocho, todas regulares."""
        for guid in self.dos_empresas().values():
            self.esc.turno(guid, SEMANA_1[2], horas=4.0, overtime=1.0)
        entradas = self.generar()["reparto_distinto"]
        self.assertEqual(len(entradas), 2)
        for entrada in entradas:
            with self.subTest(empresa=entrada["empresa"]):
                self.assertEqual(self.motivos(entrada), [
                    (gusto_export.REGLA_VARIOS_REGISTROS, 1.0, "overtime", "regular")])
                self.assertTrue(entrada["por_que"].endswith(
                    "asi que 1.00 h pasan de overtime a regular."))

    def test_dos_registros_con_el_mismo_renglon_de_pago_son_una_entrada(self):
        """Un reingreso: dos registros de Toast en la misma sucursal, ligados
        al mismo empleado de Gusto. Se compara su renglon del archivo contra
        la suma de los dos, no cada registro contra el mismo renglon."""
        uno = self.esc.empleado("Gaslamp Quarter", "Reingreso", "Rita", gusto_id="g00001")
        dos = self.esc.empleado("Gaslamp Quarter", "Reingreso", "Rita", gusto_id="g00001",
                                en_template=False)
        self.esc.turno(uno, SEMANA_1[2], horas=6.0)
        self.esc.turno(dos, SEMANA_1[2], horas=7.0)
        entradas = self.generar()["reparto_distinto"]
        self.assertEqual(len(entradas), 1)
        entrada = entradas[0]
        self.assertEqual((entrada["donde"], entrada["toast_guid"]), ("archivo", ""))
        self.assertEqual(entrada["toast"], {"regular": 13.0, "overtime": 0.0})
        self.assertEqual(entrada["archivo"],
                         {"regular": 8.0, "overtime": 4.0, "doble": 1.0})
        self.assertEqual(self.motivos(entrada), [
            (ca_overtime.RULE_DAILY_DOUBLE, 1.0, "overtime", "doble"),
            (gusto_export.REGLA_VARIOS_REGISTROS, 5.0, "regular", "overtime")])
        self.assertTrue(entrada["explicado"])

    def test_la_entrada_lleva_el_nombre_del_archivo_que_es_donde_se_busca(self):
        """En Toast usa otro nombre que en la plantilla de Gusto."""
        lupe = self.esc.empleado("Gaslamp Quarter", "Apodo", "Guadalupe",
                                 gusto_id="g00001", chosen="Lupita")
        nueva = self.esc.empleado("Gaslamp Quarter", "Nueva", "Dolores", chosen="Lola",
                                  en_el_mapeo=False)
        self.esc.semana(lupe, SEMANA_1[0], [13.0, 0, 0, 0, 0, 0, 0])
        self.esc.semana(nueva, SEMANA_1[0], [13.0, 0, 0, 0, 0, 0, 0])
        nombres = {e["donde"]: (e["nombre"], e["nombre_en_toast"])
                   for e in self.generar()["reparto_distinto"]}
        self.assertEqual(nombres, {
            "archivo": ("Apodo, Guadalupe", "Apodo, Lupita"),
            # Quien no va en el archivo, como esta en Toast.
            "a_mano": ("Nueva, Lola", "Nueva, Lola")})


class TestLosExcluidosNoEntranALasExplicaciones(ConEscenario):
    """Un registro EXCLUIR con horas tiene su propio aviso, y nada mas.

    No es alguien a quien se le pague: no sale en "Reparto distinto al de
    Toast" como persona que se paga a mano, ni entre los turnos tocados
    despues del cierre.
    """

    def setUp(self):
        super().setUp()
        self.cuenta = self.esc.empleado("Gaslamp Quarter", "Training", "Cuenta",
                                        accion="EXCLUIR")
        self.turno = self.esc.turno(self.cuenta, SEMANA_1[2], horas=13.0, overtime=5.0,
                                    creado=en_california(2026, 9, 19, 12, 0))
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.turno(ana, SEMANA_1[2], horas=8.0, con_meal=True)

    def test_ni_en_el_reparto_ni_en_los_turnos_tocados(self):
        resultado = self.generar()
        self.assertEqual(resultado["hours_excluded"], 13.0)
        self.assertEqual(resultado["reparto_distinto"], [])
        self.assertEqual(resultado["turnos_tocados_despues_del_cierre"], [])
        self.assertEqual(sorted({a["tipo"] for a in resultado["avisos"]
                                 if a["tipo"] != "falta_template"}),
                         ["excluido_con_horas"])

    def test_un_tipo_de_descanso_desconocido_si_se_avisa_aunque_sea_suyo(self):
        """A proposito: el aviso no es de la persona sino del tipo de descanso,
        que falta clasificar en la herramienta para toda la sucursal."""
        self.esc.descanso(self.turno, "tipo-que-nadie-conoce", minutos=12)
        resultado = self.generar()
        self.assertEqual(resultado["descansos_sin_clasificar"], [
            {"sucursal": "Gaslamp Quarter", "tipo": "tipo-que-nadie-conoce",
             "descansos": 1, "minutos_mediana": 12.0}])


class TestElUltimoCambioDespuesDelCierre(ConEscenario):
    """Un turno creado despues del cierre y editado mas tarde todavia."""

    def setUp(self):
        super().setUp()
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.turno(ana, SEMANA_1[2], horas=8.0, con_meal=True,
                       creado=en_california(2026, 9, 19, 12, 0),
                       modificado=en_california(2026, 9, 20, 9, 30))
        self.resultado = self.generar()

    def test_cuenta_el_ultimo_de_los_dos_cambios(self):
        tocado = self.resultado["turnos_tocados_despues_del_cierre"][0]
        self.assertEqual((tocado["que"], tocado["tocado_en"]),
                         ("creado", "2026-09-20T09:30:00-07:00"))
        aviso = next(a for a in self.resultado["avisos"]
                     if a["tipo"] == "turnos_tocados_despues_del_cierre")
        self.assertIn("el ultimo cambio fue el domingo 20 de sep a las 09:30",
                      aviso["texto"])
        self.assertEqual(aviso["ultimo_cambio"], "2026-09-20T09:30:00-07:00")

    def test_el_diagnostico_dice_cuando_cerro_el_periodo(self):
        texto = gusto_export.formatear_diagnostico(self.resultado, self.INICIO, self.FIN)
        self.assertRegex(texto, r"cierre del periodo\s+sabado 19 de sep a las 04:00, "
                                r"hora de California")
        self.assertRegex(texto, r"ultimo cambio\s+domingo 20 de sep a las 09:30")


class TestElRelojDeLaHerramienta(unittest.TestCase):
    """El reloj que todos usan da la hora de California, y nadie le da la vuelta.

    La prueba que busca "date.today()" en el codigo es una lista de lo que no
    se debe escribir, y hay muchas formas de escribirlo: datetime.today() no
    contiene "date.today()". Aqui se prueba el reloj mismo.
    """

    def test_da_la_hora_de_california_con_su_zona(self):
        ahora = toast_payroll._reloj_del_sistema()
        self.assertIsNotNone(ahora.tzinfo, "sin zona se tomaria la hora de la maquina "
                                           "como si fuera la de California")
        self.assertEqual(str(ahora.tzinfo), toast_payroll.TOAST_TIMEZONE)
        self.assertLess(abs((ahora - datetime.now(timezone.utc)).total_seconds()), 5)
        self.assertEqual(ahora.utcoffset(),
                         datetime.now(timezone.utc).astimezone(CALIFORNIA).utcoffset())
        self.assertIs(toast_payroll.reloj, toast_payroll._reloj_del_sistema,
                      "ninguna prueba dejo puesto otro reloj")

    def test_nadie_lee_el_reloj_de_la_maquina_por_otro_camino(self):
        """Tampoco build_maps, que arma con la fecha su ventana de turnos."""
        for archivo in ("app.py", "toast_payroll.py", "gusto_export.py",
                        "build_maps.py"):
            fuente = fuente_de(archivo)
            for prohibido in ("date.today()", ".today()", "datetime.now()", "utcnow(",
                              "time.time(", "date.fromtimestamp("):
                with self.subTest(archivo=archivo, llamada=prohibido):
                    self.assertNotIn(prohibido, fuente)
        # El unico lugar que le pregunta la hora al sistema, y con su zona.
        self.assertEqual(fuente_de("toast_payroll.py").count("datetime.now("), 1)
        self.assertIn("return datetime.now(ZoneInfo(TOAST_TIMEZONE))",
                      fuente_de("toast_payroll.py"))


class TestLoQueElLetreroDiceDeCadaPrueba(unittest.TestCase):
    """Los titulos y los casos que no son una falla de la nomina.

    El titulo de cada falla era el nombre de la prueba vuelto frase, y se leia
    como afirmacion: "Las horas de un periodo cerrado cuadran con el csv: las
    horas de Toast cambiaron...". Y si Toast no respondia, salia "La
    preparacion de TestReconciliacion" bajo "1 prueba fallo: no subas los
    archivos".
    """

    @staticmethod
    def _correr(*clases):
        suite = unittest.TestSuite()
        for clase in clases:
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(clase))
        return CorredorConResumen(stream=io.StringIO(), verbosity=0).run(suite)

    def con_credenciales(self, valor):
        for variable in ("TOAST_CLIENT_ID", "TOAST_CLIENT_SECRET"):
            anterior = os.environ.get(variable)
            self.addCleanup(
                lambda v=variable, a=anterior: os.environ.__setitem__(v, a)
                if a is not None else os.environ.pop(v, None))
            if valor is None:
                os.environ.pop(variable, None)
            else:
                os.environ[variable] = valor

    def test_las_pruebas_que_revisan_los_archivos_tienen_titulo_propio(self):
        for clase in (TestContratoDelCSV, TestReconciliacion):
            pruebas = unittest.defaultTestLoader.getTestCaseNames(clase)
            self.assertEqual(sorted(clase.TITULOS), sorted(pruebas), clase.__name__)
            for prueba in pruebas:
                titulo = titulo_de_prueba(clase(prueba))
                self.assertEqual(titulo, clase.TITULOS[prueba])
                # Un tema, no algo que se lea como que ya paso.
                self.assertNotRegex(titulo, r"\b(cuadran|cierra|queda|son|esta)\b")
        self.assertEqual(
            titulo_de_prueba(TestReconciliacion(
                "test_las_horas_de_un_periodo_cerrado_cuadran_con_el_csv")),
            "Comparacion de los archivos contra Toast")

    def test_si_toast_no_responde_no_es_una_falla_de_la_nomina(self):
        self.con_credenciales("de-mentiras")

        def sin_red(_cls):
            raise OSError("[Errno 11001] getaddrinfo failed")
        self.addCleanup(setattr, toast_payroll.ToastClient, "from_env",
                        toast_payroll.ToastClient.__dict__["from_env"])
        toast_payroll.ToastClient.from_env = classmethod(sin_red)
        resumen = resumen_de_la_corrida(self._correr(TestReconciliacion))
        self.assertFalse(resumen["ok"])
        self.assertEqual([(f["titulo"], f["tipo"], f["mensaje"]) for f in resumen["fallas"]],
                         [("Conexion con Toast", "sin_conexion",
                           "No se pudo hablar con Toast para revisar los archivos. No "
                           "es una falla de la nomina: intenta de nuevo en unos minutos "
                           "y, si sigue igual, avisa a quien administra la "
                           "herramienta.")])


    def test_las_demas_pruebas_no_se_leen_como_afirmacion(self):
        class DeEjemplo(unittest.TestCase):
            def test_las_horas_cuadran(self):
                self.fail("no cuadran")
        resumen = resumen_de_la_corrida(self._correr(DeEjemplo))
        self.assertEqual(resumen["fallas"][0]["titulo"], "Al revisar: las horas cuadran")

    def test_sin_credenciales_el_motivo_dice_a_quien_avisar(self):
        self.con_credenciales(None)
        resumen = resumen_de_la_corrida(self._correr(TestReconciliacion))
        self.assertEqual({(s["motivo"], s["verifica_archivos"])
                          for s in resumen["saltadas"]},
                         {(MOTIVO_SIN_CREDENCIALES, True)})
        self.assertIn("avisa a quien administra la herramienta", MOTIVO_SIN_CREDENCIALES)


class TestLasPruebasConToastRevisanElPeriodoGenerado(ConEscenario):
    """Las pruebas que hablan con Toast revisan el periodo que se genero.

    Dos de ellas corrian el ultimo periodo cerrado aunque la pantalla hubiera
    generado otro: si fallaban, citaban un periodo que la persona no tenia
    enfrente. Aqui corren contra el Toast de mentiras.
    """

    def test_el_periodo_es_el_que_dice_la_pantalla(self):
        ana = self.esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        self.esc.turno(ana, SEMANA_1[0], horas=8.0, con_meal=True)
        anterior = os.environ.get("PAYROLL_CSV_PERIODO")
        self.addCleanup(lambda: os.environ.__setitem__("PAYROLL_CSV_PERIODO", anterior)
                        if anterior is not None
                        else os.environ.pop("PAYROLL_CSV_PERIODO", None))
        os.environ["PAYROLL_CSV_PERIODO"] = "20260905_20260918"
        # Para el reloj ya pasaron varios periodos: el ultimo cerrado es otro.
        poner_el_reloj(en_california(2026, 11, 30, 15, 12), self.addCleanup)
        self.assertNotEqual(toast_payroll.previous_closed_pay_period()[:2], PERIODO)

        pedidos = []
        de_verdad = gusto_export.build

        def build_que_anota(cliente, inicio, fin, *resto, **opciones):
            pedidos.append((inicio, fin))
            return de_verdad(cliente, inicio, fin, *resto, **opciones)
        self.addCleanup(setattr, gusto_export, "build", de_verdad)
        gusto_export.build = build_que_anota

        with self.esc.configuracion() as cliente:
            for atributo in ("client", "locations"):
                self.addCleanup(lambda a=atributo: TestReconciliacion.__dict__.get(a)
                                is not None and delattr(TestReconciliacion, a))
            TestReconciliacion.client = cliente
            TestReconciliacion.locations = toast_payroll.resolve_locations(cliente)
            for nombre in ("test_toda_location_que_trabajo_esta_mapeada",
                           "test_nadie_se_cae_de_la_lista_de_retenidos",
                           "test_el_cuadre_de_horas_cierra_sin_hueco"):
                with self.subTest(prueba=nombre):
                    resultado = unittest.TestResult()
                    TestReconciliacion(nombre).run(resultado)
                    self.assertEqual(resultado.testsRun, 1)
                    self.assertEqual(resultado.failures + resultado.errors, [])
        self.assertEqual(pedidos, [PERIODO, PERIODO])












# ── el resumen de la corrida, para el boton de la pantalla ──
#
# El boton "Correr los tests" corre este archivo y tiene que decir, en
# palabras, que paso. Antes leia la salida cruda: contaba "skipped=N" con una
# expresion regular y pegaba las ultimas lineas, traza incluida. Aqui se arma lo
# que la pantalla necesita, con el mensaje de cada falla, y se deja en el archivo
# que diga PAYROLL_RESUMEN_TESTS.

def nombre_de_prueba(prueba) -> str:
    """'TestX.test_y', o lo que unittest diga de un setUpClass que fallo."""
    return str(prueba.id() if hasattr(prueba, "id") else prueba).replace("__main__.", "")


def clase_de_prueba(prueba):
    """La clase a la que pertenece una prueba, tambien si se salto entera."""
    if isinstance(prueba, unittest.TestCase):
        caso = getattr(prueba, "test_case", prueba)      # un subTest trae el suyo
        return type(caso)
    encontrada = re.search(r"\b(Test\w+)", nombre_de_prueba(prueba))
    return globals().get(encontrada.group(1)) if encontrada else None


def titulo_de_prueba(prueba) -> str:
    """Como se llama la prueba en el letrero del boton.

    Las que revisan los archivos de la corrida traen su titulo (TITULOS): un
    tema, no una afirmacion. De las demas se usa el nombre, que ya dice que se
    revisa, con "Al revisar:" delante para que no se lea como que eso paso.
    """
    clase = clase_de_prueba(prueba)
    metodo = getattr(getattr(prueba, "test_case", prueba), "_testMethodName", "")
    if metodo:
        propio = (getattr(clase, "TITULOS", None) or {}).get(metodo)
        if propio:
            return propio
        return f"Al revisar: {metodo.removeprefix('test_').replace('_', ' ')}"
    si_no_arranca = getattr(clase, "SI_NO_ARRANCA", None)
    if si_no_arranca:
        return si_no_arranca["titulo"]
    return (f"Al preparar las pruebas de {clase.__name__}" if clase
            else nombre_de_prueba(prueba))


def mensaje_en_palabras(prueba, error, tipo: str) -> str:
    """Lo que dice la falla, sin la traza.

    Si la asercion trae su propio mensaje, ese: unittest lo pone despues de
    " : ". Si no lo trae, la primera linea del docstring, que dice que se
    estaba revisando. Un error que no es una asercion se dice como tal.
    """
    texto = str(error).strip()
    if tipo == "error":
        primera = (texto.splitlines() or [""])[0]
        # Los RuntimeError de la herramienta ya explican que paso y que hacer.
        dicho = texto if isinstance(error, RuntimeError) else (
            f"error inesperado ({type(error).__name__}: {primera})")
    elif " : " in texto:
        dicho = texto.split(" : ", 1)[1]
    else:
        caso = getattr(prueba, "test_case", prueba)
        descripcion = (caso.shortDescription()
                       if hasattr(caso, "shortDescription") else None)
        dicho = descripcion or (texto.splitlines() or ["fallo"])[0]
    dicho = " ".join(dicho.split())
    return dicho if len(dicho) <= 700 else dicho[:700].rstrip() + "…"




class ResultadoConResumen(unittest.TextTestResult):
    """El resultado de siempre, mas lo que hace falta para decirlo en palabras."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pasaron = 0
        self.fallas_en_palabras = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.pasaron += 1

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._anotar(test, err, "falla")

    def addError(self, test, err):
        super().addError(test, err)
        self._anotar(test, err, "error")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            es_falla = issubclass(err[0], test.failureException)
            self._anotar(subtest, err, "falla" if es_falla else "error")

    def _anotar(self, prueba, err, tipo):
        mensaje = mensaje_en_palabras(prueba, err[1], tipo)
        # Una clase que no pudo ni empezar (unittest no entrega una prueba,
        # sino un marcador) puede traer dicho que significa eso: el error
        # crudo queda en la salida tecnica.
        if not isinstance(prueba, unittest.TestCase):
            si_no_arranca = getattr(clase_de_prueba(prueba), "SI_NO_ARRANCA", None)
            if si_no_arranca:
                tipo, mensaje = si_no_arranca["tipo"], si_no_arranca["mensaje"]
        self.fallas_en_palabras.append({
            "prueba": nombre_de_prueba(prueba),
            "titulo": titulo_de_prueba(prueba),
            "mensaje": mensaje,
            "tipo": tipo,
        })


class CorredorConResumen(unittest.TextTestRunner):
    resultclass = ResultadoConResumen


def resumen_de_la_corrida(resultado) -> dict:
    """Lo que la pantalla necesita saber de una corrida de la suite.

    De cada prueba saltada dice si era de las que revisan los archivos
    generados (VERIFICA_LA_CORRIDA): esas, saltadas, significan que lo que se
    va a subir no se reviso. Las demas son de desarrollo y no deben asustar.
    """
    return {
        "corridas": resultado.testsRun,
        "pasaron": resultado.pasaron,
        "ok": resultado.wasSuccessful(),
        "fallas": list(resultado.fallas_en_palabras),
        "saltadas": [{
            "prueba": nombre_de_prueba(prueba),
            "motivo": motivo,
            "verifica_archivos": bool(getattr(clase_de_prueba(prueba),
                                              "VERIFICA_LA_CORRIDA", False)),
        } for prueba, motivo in resultado.skipped],
        "notas": list(NOTAS_DEL_RESUMEN),
    }


def correr_la_suite() -> int:
    programa = unittest.main(verbosity=2, exit=False, testRunner=CorredorConResumen)
    ruta = os.environ.get("PAYROLL_RESUMEN_TESTS")
    if ruta:
        with open(ruta, "w", encoding="utf-8") as h:
            json.dump(resumen_de_la_corrida(programa.result), h,
                      ensure_ascii=False, indent=1)
    return 0 if programa.result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(correr_la_suite())
