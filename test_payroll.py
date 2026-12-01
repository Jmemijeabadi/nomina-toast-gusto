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

    @classmethod
    def setUpClass(cls):
        if not (os.environ.get("TOAST_CLIENT_ID")
                and os.environ.get("TOAST_CLIENT_SECRET")):
            raise unittest.SkipTest("sin credenciales de Toast")
        cls.client = toast_payroll.ToastClient.from_env()
        cls.locations = toast_payroll.resolve_locations(cls.client)

    def test_toda_location_que_trabajo_esta_mapeada(self):
        """Fijar el numero de locations en 2 hacia fallar este test cada vez que
        abriera una sucursal. Lo que importa no es cuantas hay sino que ninguna
        con horas se quede fuera de Gusto: una sucursal dada de alta pero sin
        turnos todavia no le debe dinero a nadie."""
        inicio, fin, _ = toast_payroll.previous_closed_pay_period()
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
        inicio, fin, _ = toast_payroll.previous_closed_pay_period()
        resultado = gusto_export.build(self.client, inicio, fin, {})
        sin_fila = gusto_export.retenidos_avisados_sin_fila(resultado)
        self.assertEqual(
            sin_fila, [],
            "se aviso que alguien quedaba retenido pero no esta en la lista, asi "
            "que sus horas no cuentan en el cuadre ni las ve quien paga a mano. "
            "Los avisos sin fila: " + " | ".join(sin_fila))

    def test_el_cuadre_de_horas_cierra_sin_hueco(self):
        """entro == al CSV + retenido. Si no, hay horas que no estan en ningun lado."""
        inicio, fin, _ = toast_payroll.previous_closed_pay_period()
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


class TestLaPantallaDeResultados(unittest.TestCase):
    """El veredicto y las descargas, que es lo que se usa casi siempre.

    La pantalla se reorganizo porque la descarga estaba en el paso 6 de 7 y el
    veredicto hasta el final. Este test corre app.py de verdad con un resultado
    real y fija lo que no se puede romper: que haya veredicto, que diga lo
    correcto en cada caso, y que un resultado bloqueado NO ofrezca descargas —
    bajar un archivo roto por accidente es justo lo que el candado evita.
    """

    INICIO, FIN = date(2026, 9, 5), date(2026, 9, 18)

    @classmethod
    def setUpClass(cls):
        if not (os.environ.get("TOAST_CLIENT_ID") and os.environ.get("TOAST_CLIENT_SECRET")):
            raise unittest.SkipTest("sin credenciales de Toast")
        import importlib.util
        if importlib.util.find_spec("streamlit.testing.v1") is None:
            raise unittest.SkipTest("esta version de streamlit no trae AppTest")
        rep = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reference")
        nc = os.path.join(rep, "tips_NC_2026-09-05_2026-09-18.csv")
        gl = os.path.join(rep, "tips_GL_2026-09-05_2026-09-18.csv")
        if not (os.path.exists(nc) and os.path.exists(gl)):
            raise unittest.SkipTest("faltan los reportes de tips de referencia")
        cls.base = gusto_export.build(
            toast_payroll.ToastClient.from_env(), cls.INICIO, cls.FIN, {
                "tacos-franc-bonita-llc": gusto_export.load_tip_report(nc),
                "tacos-franc-gaslamp-llc": gusto_export.load_tip_report(gl)})

    def _app(self, resultado):
        """Corre app.py de verdad con este resultado ya generado."""
        from streamlit.testing.v1 import AppTest
        anterior = os.environ.get("APP_PASSWORD")
        os.environ["APP_PASSWORD"] = "prueba"
        self.addCleanup(lambda: os.environ.__setitem__("APP_PASSWORD", anterior)
                        if anterior is not None else os.environ.pop("APP_PASSWORD", None))
        at = AppTest.from_file("app.py", default_timeout=180)
        at.session_state["acceso_ok"] = True
        at.run()
        sel = at.selectbox[0]
        sel.set_value(next(i for i, o in enumerate(sel.options) if "05 Sep" in str(o)))
        at.run()
        at.session_state["resultado"] = resultado
        at.session_state["huella"] = (self.INICIO, self.FIN, ())
        at.run()
        self.assertFalse(at.exception, f"la pantalla tronó: {at.exception}")
        return at

    @staticmethod
    def _marcos(at):
        return [(t.value.data if hasattr(t.value, "data") else t.value) for t in at.dataframe]

    def _pintar(self, resultado):
        at = self._app(resultado)
        veredicto = next((e for e in at.main if type(e).__name__ in ("Error", "Warning", "Success")
                          and "###" in (getattr(e, "value", "") or "")), None)
        botones = [b for b in at.get("download_button") if "⬇" in (b.label or "")]
        return veredicto, botones

    def test_bloqueado_no_ofrece_descargas(self):
        import copy
        r = copy.deepcopy(self.base)
        r["problems"] = ["Cierre de HORAS: faltan 12.00 h sin explicar"]
        r["hours_held"] -= 12.0
        veredicto, botones = self._pintar(r)
        self.assertEqual(type(veredicto).__name__, "Error")
        self.assertIn("No subas", veredicto.value)
        self.assertEqual(botones, [], "un resultado bloqueado no debe dejar bajar nada")

    def test_con_pendientes_avisa_y_ofrece_las_dos_descargas(self):
        veredicto, botones = self._pintar(self.base)
        self.assertEqual(type(veredicto).__name__, "Warning")
        self.assertIn("revisa", veredicto.value)
        self.assertEqual(len(botones), 2, "una descarga por empresa")
        # Con gente que no entra al CSV, el letrero lo dice antes que nada.
        if any(h["horas"] > 0.005 for h in self.base["held_back"]):
            self.assertIn("FUERA del archivo", veredicto.value)
            self.assertNotIn("Las cuentas cuadran", veredicto.value)

    def _tablas(self, resultado):
        """Las tablas de la vista previa y de totales, tal como se pintaron."""
        marcos = self._marcos(self._app(resultado))
        # Con "Reg": la lista de tips a mano tambien tiene "Empleado".
        previas = [m for m in marcos if "Empleado" in m.columns and "Reg" in m.columns]
        totales = [m for m in marcos if "" in m.columns and "Reg" in m.columns]
        return previas, totales

    def test_la_vista_previa_muestra_cada_renglon_una_sola_vez(self):
        """Ningun renglon del CSV se pierde ni se duplica al separar efectivo."""
        previas, _ = self._tablas(self.base)
        recibe, resto = previas[0], previas[1]
        bonita = self.base["by_company"]["tacos-franc-bonita-llc"]
        cols = ("regular_hours", "overtime_hours", "double_overtime_hours",
                "missed_break_hours", "paycheck_tips", "cash_tips",
                "custom_earning_distributed_service_charges")
        con_dato = [f for f in bonita if any((f[c] or "") for c in cols)]
        self.assertEqual(len(recibe) + len(resto), len(con_dato),
                         "la vista previa no muestra exactamente los renglones del CSV")

        efectivo = gusto_export.PUESTOS_CON_EFECTIVO["tacos-franc-bonita-llc"]
        for p in recibe["Puesto"]:
            self.assertIn(p.replace(" (Primary)", "").lower(), efectivo,
                          f"'{p}' no recibe efectivo y quedo en esa tabla")
        for p in resto["Puesto"]:
            self.assertNotIn(p.replace(" (Primary)", "").lower(), efectivo,
                             f"'{p}' recibe efectivo y quedo en 'solo cheque'")

    def test_los_totales_de_pantalla_son_los_del_archivo(self):
        """De las dos empresas: Bonita ya no lleva dinero en el archivo, y solo
        con ella las columnas de $ se comparaban 0.00 contra 0.00."""
        _, totales = self._tablas(self.base)
        empresas = sorted(c for c, filas in self.base["by_company"].items() if filas)
        self.assertEqual(len(totales), len(empresas), "una tabla de totales por empresa")
        pares = (("Reg", "regular_hours"), ("OT", "overtime_hours"),
                 ("Break premium hrs", "missed_break_hours"),
                 ("Tips cheque", "paycheck_tips"), ("Tips efectivo", "cash_tips"),
                 ("Distributed service charges",
                  "custom_earning_distributed_service_charges"))
        for tabla, company in zip(totales, empresas):
            filas = self.base["by_company"][company]
            en_pantalla = tabla.iloc[0]
            for titulo, col in pares:
                archivo = sum(float(f[col]) if (f[col] or "").strip() else 0.0
                              for f in filas)
                with self.subTest(empresa=company, columna=titulo):
                    self.assertAlmostEqual(
                        float(en_pantalla[titulo]), archivo, places=2,
                        msg=f"el total de '{titulo}' en pantalla no es el del CSV")
        gaslamp = self.base["by_company"]["tacos-franc-gaslamp-llc"]
        self.assertGreater(sum(float(f["paycheck_tips"] or 0) for f in gaslamp), 0,
                           "sin dinero en ninguna empresa la prueba no compara nada")

    def test_el_efectivo_en_un_puesto_que_no_lo_recibe_se_ve(self):
        """Si la columna se quitara de 'solo cheque', ese dinero seria invisible."""
        import copy
        r = copy.deepcopy(self.base)
        victima = next(f for f in r["by_company"]["tacos-franc-bonita-llc"]
                       if f["title"].startswith("Taquero") and (f["regular_hours"] or ""))
        victima["cash_tips"] = "45.00"
        previas, _ = self._tablas(r)
        resto = previas[1]
        self.assertIn("Tips efectivo", resto.columns,
                      "la tabla 'solo cheque' perdio la columna de efectivo")
        fila = resto[resto["Empleado"].str.startswith(victima["last_name"])]
        self.assertEqual(len(fila), 1)
        self.assertAlmostEqual(float(fila.iloc[0]["Tips efectivo"]), 45.0, places=2)

    def _app_con_reportes(self, archivos):
        """La app de verdad, con estos archivos subidos. Devuelve (app, Generar)."""
        from streamlit.testing.v1 import AppTest
        if not hasattr(AppTest, "file_uploader"):
            self.skipTest("esta version de streamlit no simula subir archivos")
        anterior = os.environ.get("APP_PASSWORD")
        os.environ["APP_PASSWORD"] = "prueba"
        self.addCleanup(lambda: os.environ.__setitem__("APP_PASSWORD", anterior)
                        if anterior is not None else os.environ.pop("APP_PASSWORD", None))
        at = AppTest.from_file("app.py", default_timeout=300)
        at.session_state["acceso_ok"] = True
        at.run()
        sel = at.selectbox[0]
        sel.set_value(next(i for i, o in enumerate(sel.options) if "05 Sep" in str(o)))
        at.run()
        if archivos:
            at.file_uploader[0].set_value(archivos)
            at.run()
        self.assertFalse(at.exception, f"la pantalla tronó: {at.exception}")
        return at, next(b for b in at.button if b.label == "Generar")

    @staticmethod
    def _archivo(prefijo):
        rep = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reference")
        with open(os.path.join(rep, f"tips_{prefijo}_2026-09-05_2026-09-18.csv"), "rb") as h:
            # Con el nombre con que Toast lo baja, que es igual para las dos.
            return ("EmployeeTipTotals-2026_09_05-2026_09_18.csv", h.read(), "text/csv")

    def test_sin_reportes_no_deja_generar(self):
        _, boton = self._app_con_reportes([])
        self.assertTrue(boton.disabled)

    def test_un_archivo_que_no_sirve_detiene_aunque_el_otro_este_bien(self):
        """Quien sube dos espera dos archivos: uno malo no se salta en silencio."""
        _, boton = self._app_con_reportes(
            [self._archivo("NC"), ("otro.csv", b"a,b\n1,2\n", "text/csv")])
        self.assertTrue(boton.disabled)

    def test_la_vista_previa_explica_las_columnas_que_se_confunden(self):
        """En Bonita la gratuity se leyo como meal violations: es la unica columna
        con dolares junto a la de meal, que va vacia a proposito."""
        textos = " ".join(c.value for c in self._app(self.base).caption)
        for frase in ("Break premium hrs", "meal violations",
                      "Distributed service charges", "Meal Break Violation",
                      "va vacia a proposito"):
            self.assertIn(frase, textos)

    def test_el_cuadre_incluye_la_prima(self):
        cuadre = next(m for m in self._marcos(self._app(self.base)) if "Entro" in m.columns)
        fila = cuadre[cuadre[""] == "Break premium hrs"]
        self.assertEqual(len(fila), 1, "el cuadre no muestra la prima")
        self.assertAlmostEqual(float(fila.iloc[0]["Sin explicar"]), 0.0, places=2)

    def test_la_prima_de_un_retenido_se_ve(self):
        """Si no se ve, quien le paga a mano no sabe que tambien se le debe."""
        import copy
        r = copy.deepcopy(self.base)
        victima = next(h for h in r["held_back"] if h["horas"] > 0)
        victima["prima"] = 2.0
        r["premium_reported"] += 2.0
        r["premium_held"] += 2.0
        tabla = next(m for m in self._marcos(self._app(r)) if "Por que" in m.columns)
        fila = tabla[tabla["Persona"] == victima["nombre"]]
        self.assertEqual(len(fila), 1)
        self.assertEqual(fila.iloc[0]["Break premium hrs"], "2.00")

    def test_el_dinero_en_puesto_no_principal_cuenta_la_gratuity(self):
        import copy
        r = copy.deepcopy(self.base)
        filas = r["by_company"]["tacos-franc-bonita-llc"]
        victima = next(f for f in filas if "(Primary)" not in f["title"])
        columna = "custom_earning_distributed_service_charges"
        victima[columna] = f"{float(victima[columna] or 0) + 12.34:.2f}"
        esperado = sum(gusto_export.dinero_del_renglon(f)
                       for filas_ in r["by_company"].values()
                       for f in gusto_export.dinero_en_puestos_no_primarios(filas_))
        etiquetas = [e.label for e in self._app(r).expander
                     if "puesto que no es el principal" in (e.label or "")]
        self.assertEqual(len(etiquetas), 1)
        self.assertIn(f"${esperado:,.2f}", etiquetas[0])

    def test_la_lista_de_retenidos_sale_aunque_no_haya_avisos_de_alta(self):
        """Quien queda retenido por su job (y no por falta de alta) solo tenia
        avisos del grupo de jobs: la lista de retenidos, a la que remiten los
        avisos, no salia."""
        import copy
        r = copy.deepcopy(self.base)
        self.assertTrue(any(h["horas"] > 0 for h in r["held_back"]))
        r["avisos"] = [a for a in r["avisos"] if a["grupo"] != "alta_en_gusto"]
        tablas = [m for m in self._marcos(self._app(r)) if "Por que" in m.columns]
        self.assertEqual(len(tablas), 1, "la lista de retenidos no salio")

    def test_con_un_solo_reporte_genera_esa_sucursal(self):
        at, boton = self._app_con_reportes([self._archivo("NC")])
        self.assertFalse(boton.disabled, "con un reporte ya se debe poder generar")
        at = boton.click().run()
        self.assertFalse(at.exception, f"la pantalla tronó: {at.exception}")
        botones = [b.label for b in at.get("download_button") if "⬇" in (b.label or "")]
        self.assertEqual(botones, ["⬇  Plaza Bonita"])
        avisos = " ".join(i.value for i in at.info)
        self.assertIn("Gaslamp", avisos, "no dijo que Gaslamp quedo sin generar")

    def test_los_tips_a_mano_se_listan_antes_de_subir(self):
        """El archivo de Bonita va sin tips ni gratuity y se ve completo: la
        lista con la que se capturan tiene que estar en pantalla, y sumar lo
        mismo."""
        self.assertGreater(self.base["tips_a_mano"], 0)
        at = self._app(self.base)
        etiquetas = [e.label for e in at.expander if "a mano" in (e.label or "")]
        self.assertEqual(len(etiquetas), 1)
        self.assertIn(f"${self.base['tips_a_mano']:,.2f}", etiquetas[0])
        tabla = next(m for m in self._marcos(at) if "Paycheck tips" in m.columns)
        self.assertEqual(len(tabla), len(self.base["tips_a_mano_por_renglon"]))
        self.assertGreater(tabla["Gratuity"].fillna(0).sum(), 0,
                           "en ese periodo Bonita si tuvo gratuity")
        partes = sum(tabla[c].fillna(0).sum()
                     for c in ("Paycheck tips", "Cash tips", "Gratuity"))
        self.assertAlmostEqual(partes, self.base["tips_a_mano"], places=2)
        self.assertAlmostEqual(tabla["Tips and gratuity"].sum(), self.base["tips_a_mano"],
                               places=2, msg="el total de cada renglon es lo que se "
                                             "captura")
        # Renglon por renglon: con solo sumas, dos columnas cruzadas pasaban.
        esperado = de_app("NOMBRE_EMPRESA", "_DINERO_A_MANO", "marco_a_mano")[
            "marco_a_mano"](self.base["tips_a_mano_por_renglon"])
        self.assertEqual(montos(tabla), montos(esperado))

    def test_un_resultado_de_otra_version_no_se_pinta(self):
        """Ni el cuadre ni las descargas: se armo con las reglas de antes."""
        import copy
        r = copy.deepcopy(self.base)
        r["version"] = "de-antes"
        at = self._app(r)
        botones = [b for b in at.get("download_button") if "⬇" in (b.label or "")]
        self.assertEqual(botones, [])
        self.assertIn("se actualizo", " ".join(i.value for i in at.info))

    def test_la_pestana_de_bonita_dice_que_va_sin_tips_ni_gratuity(self):
        textos = " ".join(c.value for c in self._app(self.base).caption)
        self.assertIn("Tips cheque, Tips efectivo y Distributed service charges salen "
                      "vacios", textos)

    def test_el_cuadre_cuenta_lo_que_va_a_mano(self):
        cuadre = next(m for m in self._marcos(self._app(self.base)) if "Entro" in m.columns)
        fila = cuadre[cuadre[""] == "Tips y service charges"].iloc[0]
        self.assertEqual(fila["A mano"], f"${self.base['tips_a_mano']:,.2f}")
        hueco = float(fila["Sin explicar"].replace("$", "").replace(",", ""))
        self.assertAlmostEqual(hueco, 0.0, places=2)


def de_app(*nombres) -> dict:
    """Funciones y constantes de app.py, sacadas sin correr la app.

    app.py es un script de Streamlit: importarlo la arranca. Se toman de su
    codigo las definiciones con esos nombres y se ejecutan aparte, con pandas a
    la mano.
    """
    import ast
    import pandas as pd
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py"),
              encoding="utf-8") as h:
        src = h.read()

    def nombre(nodo):
        if isinstance(nodo, ast.FunctionDef):
            return nodo.name
        if isinstance(nodo, ast.Assign) and len(nodo.targets) == 1 \
                and isinstance(nodo.targets[0], ast.Name):
            return nodo.targets[0].id
        return None

    codigo = "\n".join(ast.get_source_segment(src, n) for n in ast.parse(src).body
                       if nombre(n) in nombres)
    # Lo que app.py importa arriba y sus funciones usan. `date` va para que,
    # si alguna vuelve a preguntarle la fecha al servidor, la prueba falle
    # por lo que afirma y no por un nombre que falta.
    ns = {"pd": pd, "gusto_export": gusto_export, "toast_payroll": toast_payroll,
          "previous_closed_pay_period": toast_payroll.previous_closed_pay_period,
          "date": date, "timedelta": timedelta}
    exec(codigo, ns)
    faltan = [n for n in nombres if n not in ns]
    if faltan:
        raise AssertionError(f"app.py ya no define {faltan}")
    return ns


def montos(marco) -> list:
    """Los renglones de un DataFrame como tuplas, con None donde hay NaN."""
    return [tuple(None if isinstance(v, float) and v != v else v for v in fila)
            for fila in marco.itertuples(index=False)]


class TestMarcaDeEfectivo(unittest.TestCase):
    """El rojo va SOLO en efectivo distinto de cero. Se prueba la funcion real,
    sacada de app.py sin correr la app."""

    def test_solo_marca_lo_que_trae_dinero(self):
        import pandas as pd
        ns = de_app("_numero", "_marcar_efectivo")
        df = pd.DataFrame({"Tips efectivo": [45.0, 0.0, None]})
        estilo = df.style.map(ns["_marcar_efectivo"], subset=["Tips efectivo"])
        estilo._compute()
        marcadas = {fila for (fila, _), css in estilo.ctx.items() if css}
        self.assertEqual(marcadas, {0}, "solo el renglon con $45 debe ir en rojo")


class TestResultadoDeOtraVersion(unittest.TestCase):
    """Un resultado guardado en la sesion solo se muestra si lo armo este codigo.

    La sesion sobrevive a una actualizacion de la app. Sin esto, el resultado de
    antes se seguia mostrando con sus descargas debajo de las reglas nuevas: con
    la gratuity de Bonita, un CSV que la traia en una pantalla que dice que va
    vacia.
    """

    def setUp(self):
        self.motivo = de_app("motivo_para_volver_a_generar")["motivo_para_volver_a_generar"]
        self.huella = (date(2026, 9, 5), date(2026, 9, 18), ())

    def test_el_de_esta_version_y_estas_entradas_se_muestra(self):
        self.assertEqual(self.motivo({"version": "v2"}, self.huella, self.huella, "v2"), "")

    def test_el_de_otra_version_no_aunque_las_entradas_sean_las_mismas(self):
        motivo = self.motivo({"version": "v1"}, self.huella, self.huella, "v2")
        self.assertIn("se actualizo", motivo)
        self.assertIn("Generar", motivo)

    def test_el_de_antes_de_que_hubiera_version_tampoco(self):
        self.assertIn("se actualizo", self.motivo({}, self.huella, self.huella, "v2"))

    def test_otras_entradas_piden_generar_otra_vez(self):
        otra = (date(2026, 9, 19), date(2026, 10, 2), ())
        self.assertIn("Cambiaste el periodo",
                      self.motivo({"version": "v2"}, self.huella, otra, "v2"))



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

    def test_la_lista_en_pantalla_trae_cada_monto_en_su_columna(self):
        """La tabla de 'Antes de subir', armada por la funcion real de app.py.

        Cada columna de tips lleva el nombre del campo de Gusto donde va, y la
        ultima es el numero que copia Tany: una columna cruzada o un total sin
        la gratuity es un cheque equivocado. Vacio, y no $0.00, donde no hay nada.
        """
        marco = de_app("NOMBRE_EMPRESA", "_DINERO_A_MANO", "marco_a_mano")[
            "marco_a_mano"](self.r["tips_a_mano_por_renglon"])
        self.assertEqual(list(marco.columns),
                         ["Empresa", "Empleado", "Puesto", "Paycheck tips", "Cash tips",
                          "Gratuity", "Tips and gratuity"])
        self.assertEqual(montos(marco), [
            ("Plaza Bonita", "Ejemplo, Ana", "Server (Primary)", 100.00, 20.00, 30.00, 150.00),
            ("Plaza Bonita", "Ejemplo, Ana", "bartender", 55.50, None, None, 55.50),
            ("Plaza Bonita", "Ejemplo, Beto", "Taquero (Primary)", 40.00, None, None, 40.00)])
        self.assertAlmostEqual(marco["Tips and gratuity"].sum(), self.r["tips_a_mano"],
                               places=2)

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
        marco = de_app("NOMBRE_EMPRESA", "_DINERO_A_MANO", "marco_a_mano")[
            "marco_a_mano"](r["tips_a_mano_por_renglon"])
        self.assertEqual(montos(marco), [
            ("Plaza Bonita", "Ejemplo, Caro", "Server (Primary)", None, None, 25.00, 25.00)])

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
        """app.py escribe con escribir_corrida y descarga lo que arma
        csv_de_gusto: si vuelve a traer su propio escritor, puede divergir."""
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py"),
                  encoding="utf-8") as handle:
            fuente = handle.read()
        self.assertIn("gusto_export.escribir_corrida(resultado, inicio, fin, destino)",
                      fuente)
        self.assertIn("data=gusto_export.csv_de_gusto(filas)", fuente)
        self.assertNotIn("DictWriter", fuente,
                         "app.py volvio a escribir un CSV con su propio codigo")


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
            {"sucursal": "National City", "al_generar": 86.25, "ahora": 89.75}])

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
        textos.append(de_app("TEXTO_DE_RETENIDOS")["TEXTO_DE_RETENIDOS"])
        textos.append(gusto_export.formatear_diagnostico(
            resultado, self.INICIO, self.FIN))
        with open(self.escritos["retenidos"], encoding="utf-8") as handle:
            textos.append(handle.read())
        for texto in textos:
            for frase in ("no tiene alta en Gusto", "sin alta en Gusto",
                          "darlo de alta", "darlos de alta", "dar de alta"):
                self.assertNotIn(frase, texto)

        del_grupo = textos[-3]
        self.assertIn("hay que pagarlo a mano", del_grupo)
        self.assertIn("la herramienta no consulta Gusto", del_grupo)
        self.assertIn("regulares, de overtime y dobles", del_grupo)

    def test_la_version_del_resultado_cubre_la_comparacion_de_nombres(self):
        """La lista de retenidos ahora depende de build_maps. Si ese archivo
        cambia, un resultado guardado en la sesion ya no es el de este codigo."""
        huella = hashlib.sha256()
        for modulo in (gusto_export, ca_overtime, toast_payroll, build_maps):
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


class TestLaListaDeRetenidosEnPantalla(unittest.TestCase):
    """La lista y el letrero de arriba, con las funciones reales de app.py.

    Con gente retenida el letrero decia "Listos" y "las cuentas cuadran", y la
    lista vivia en un desplegable cerrado: se podia subir el archivo sin
    enterarse de que a diez personas habia que pagarles a mano.
    """

    def setUp(self):
        app = de_app("COLUMNAS_DE_RETENIDOS", "marco_retenidos", "fuera_del_archivo",
                     "texto_del_veredicto")
        self.marco, self.veredicto = app["marco_retenidos"], app["texto_del_veredicto"]
        self.fuera = app["fuera_del_archivo"]
        self.retenidos = [
            fila_de_prueba("Nueva, Lola", 43.59, 40.0, 3.59, 0.0, toast_guid="e1",
                           prima=2.0, motivo="registro nuevo",
                           detalle="en la plantilla hay alguien parecido: Nueva, Lola"),
            fila_de_prueba("Nuevo, Remo", 14.0, 8.0, 4.0, 2.0, toast_guid="e2"),
            fila_de_prueba("Sinhoras, Paco", 0.0, tips=25.0, toast_guid="e3"),
        ]

    def test_la_tabla_trae_regular_overtime_y_doble(self):
        tabla = self.marco(self.retenidos)
        self.assertEqual(list(tabla.columns),
                         ["Persona", "Sucursal", "Horas", "Regular", "Overtime", "Doble",
                          "Tips y service charges", "Break premium hrs", "Por que",
                          "Que hacer"])
        self.assertEqual(
            [tuple(f) for f in tabla[["Persona", "Horas", "Regular", "Overtime",
                                      "Doble"]].itertuples(index=False)],
            [("Nueva, Lola", "43.59", "40.00", "3.59", "0.00"),
             ("Nuevo, Remo", "14.00", "8.00", "4.00", "2.00"),
             # Sin horas no hay reparto: vacio, no 0.00.
             ("Sinhoras, Paco", "0.00", "", "", "")])
        self.assertEqual(list(tabla["Break premium hrs"]), ["2.00", "", ""])
        self.assertEqual(tabla.iloc[0]["Por que"],
                         "registro nuevo. En la plantilla hay alguien parecido: "
                         "Nueva, Lola")
        self.assertEqual(tabla.iloc[1]["Que hacer"], "pagarle a mano")

    def test_el_letrero_dice_cuanta_gente_y_cuantas_horas_quedaron_fuera(self):
        nivel, texto = self.veredicto("14 Nov – 27 Nov 2026", False, True, 3,
                                      self.retenidos)
        self.assertEqual(nivel, "warning")
        self.assertIn("### ⚠️ 3 persona(s) con 57.59 h quedaron FUERA del archivo", texto)
        self.assertIn("hay que pagarles a mano", texto)
        self.assertIn("Ademas revisa otras 2 cosa(s) antes de subir", texto)
        self.assertNotIn("Las cuentas cuadran", texto)
        self.assertNotIn("Listos —", texto)

    def test_si_lo_unico_pendiente_es_esa_gente_no_inventa_otras_cosas(self):
        _, texto = self.veredicto("14 Nov – 27 Nov 2026", False, True, 1, self.retenidos)
        self.assertNotIn("Ademas revisa", texto)

    def test_con_solo_tips_o_prima_fuera_no_dice_cero_horas(self):
        _, texto = self.veredicto("14 Nov – 27 Nov 2026", False, True, 1,
                                  [self.retenidos[2]])
        self.assertIn("1 persona(s) tienen tips o break premium FUERA del archivo", texto)
        self.assertNotIn("0.00 h", texto)

    def test_sin_nadie_fuera_el_letrero_es_el_de_siempre(self):
        self.assertEqual(self.veredicto("14 Nov – 27 Nov 2026", False, True, 0, [])[0],
                         "success")
        nivel, texto = self.veredicto("14 Nov – 27 Nov 2026", False, True, 2, [])
        self.assertEqual(nivel, "warning")
        self.assertIn("Listos — revisa 2 cosa(s) antes de subir", texto)
        nivel, texto = self.veredicto("14 Nov – 27 Nov 2026", True, False, 2,
                                      self.retenidos)
        self.assertEqual(nivel, "error")
        self.assertIn("No subas estos archivos", texto)

    def test_dos_registros_con_el_mismo_nombre_son_dos_personas(self):
        """Se cuenta por registro de Toast: en dos sucursales puede haber dos
        personas que se llaman igual."""
        iguales = [fila_de_prueba("Nueva, Lola", 6.0, 6.0, 0.0, 0.0, toast_guid="e1"),
                   fila_de_prueba("Nueva, Lola", 5.0, 5.0, 0.0, 0.0, toast_guid="e2",
                                  sucursal="National City")]
        self.assertEqual(self.fuera(iguales), (2, 11.0))


class PantallaConToastFalso(unittest.TestCase):
    """app.py de verdad, de principio a fin, contra un Toast de mentiras.

    Las pruebas de la pantalla que ya habia necesitan credenciales y los
    reportes de referencia, asi que donde se corre la nomina se saltan. Por eso
    nadie vio que la pantalla escribia sus archivos distinto de la linea de
    comandos. Estas no necesitan nada de afuera: ni Toast, ni secretos, ni red.
    Se sube un reporte de tips, se oprime Generar y se mira lo que quedo.

    Cada clase arma su escenario en setUpClass y llama a abrir_y_generar.
    """

    ENCABEZADO_DEL_REPORTE = (
        "Employee,Job,Hours worked,Cash tips after pooling,"
        "Non-cash tips after pooling,Cash gratuity after pooling,"
        "Non-cash gratuity after pooling,Tips and gratuity after pooling\n")

    @staticmethod
    def _limpiar_lo_guardado_por_streamlit():
        """La app guarda el cliente de Toast para no crearlo cada vez, y lo
        guardado vive mientras viva el proceso: sin limpiar, estas pruebas le
        dejarian su Toast de mentiras a las que corren con el de verdad, o
        recibirian el de verdad."""
        import streamlit as st
        st.cache_resource.clear()
        st.cache_data.clear()

    @classmethod
    def _dejar_como_estaba(cls, variable):
        """Al terminar, la variable de entorno vuelve a lo que tenia."""
        anterior = os.environ.get(variable)
        cls.addClassCleanup(
            lambda: os.environ.__setitem__(variable, anterior)
            if anterior is not None else os.environ.pop(variable, None))

    @classmethod
    def preparar_streamlit(cls):
        """Se salta la clase si no se puede simular la pantalla aqui."""
        import importlib.util
        try:
            hay_apptest = importlib.util.find_spec("streamlit.testing.v1") is not None
        except ModuleNotFoundError:          # ni siquiera esta streamlit
            hay_apptest = False
        if not hay_apptest:
            raise unittest.SkipTest("falta streamlit, o esta version no trae AppTest")
        from streamlit.testing.v1 import AppTest
        if not hasattr(AppTest, "file_uploader"):
            raise unittest.SkipTest("esta version de streamlit no simula subir archivos")
        # Fuera de una app de verdad Streamlit llena la salida de avisos que no
        # dicen nada ("missing ScriptRunContext"). Se callan mientras dura esta
        # clase y al final el nivel vuelve a como estaba.
        from streamlit import logger as registro
        cls.addClassCleanup(registro.set_log_level,
                            getattr(registro, "_global_log_level", logging.INFO))
        registro.set_log_level(logging.ERROR)

    @classmethod
    def abrir_y_generar(cls, esc, reporte: bytes):
        """Abre la pantalla contra ese escenario, sube el reporte de Gaslamp y
        oprime Generar. Deja la pantalla en cls.at, la carpeta de los archivos
        en cls.carpeta y lo que ofrecio para descargar en cls.descargas."""
        import streamlit as st
        from streamlit.testing.v1 import AppTest
        esc._escribir()
        cliente = toast_falso.ClienteFalso(esc._empleados, esc._turnos, esc._jobs)

        # La app pide su cliente a ToastClient.from_env: se le entrega el de
        # mentiras. Las credenciales solo tienen que existir para que la app no
        # se detenga a pedirlas; si ya hay unas de verdad, no se tocan ni se usan.
        cls.addClassCleanup(setattr, toast_payroll.ToastClient, "from_env",
                            toast_payroll.ToastClient.__dict__["from_env"])
        toast_payroll.ToastClient.from_env = classmethod(lambda _cls: cliente)
        for variable in ("TOAST_CLIENT_ID", "TOAST_CLIENT_SECRET", "PAYROLL_DATA_DIR"):
            cls._dejar_como_estaba(variable)
        os.environ.setdefault("TOAST_CLIENT_ID", "de-mentiras")
        os.environ.setdefault("TOAST_CLIENT_SECRET", "de-mentiras")
        # La app apunta toast_payroll a la configuracion de la sesion.
        cls.addClassCleanup(setattr, toast_payroll, "DATA_DIR", toast_payroll.DATA_DIR)
        cls.addClassCleanup(cls._limpiar_lo_guardado_por_streamlit)
        cls._limpiar_lo_guardado_por_streamlit()

        # La pantalla simulada no deja ver con que nombre ofrece cada descarga,
        # asi que se anota al pasar: el boton de verdad se sigue pintando.
        cls.descargas = []
        boton_de_verdad = st.download_button
        cls.addClassCleanup(setattr, st, "download_button", boton_de_verdad)

        def boton_que_anota(etiqueta, *args, **opciones):
            cls.descargas.append({"etiqueta": etiqueta,
                                  "nombre": opciones.get("file_name"),
                                  "contenido": opciones.get("data")})
            return boton_de_verdad(etiqueta, *args, **opciones)
        st.download_button = boton_que_anota

        at = AppTest.from_file("app.py", default_timeout=120)
        # Con secretos propios, Streamlit no abre el archivo de secretos real.
        at.secrets["APP_PASSWORD"] = "prueba"
        at.session_state["acceso_ok"] = True
        at.session_state["dir_config"] = esc._dir
        at.run()
        assert not at.exception, f"la pantalla trono al abrir: {at.exception}"
        at.file_uploader[0].set_value([("EmployeeTipTotals.csv", reporte, "text/csv")])
        at.run()
        generar = next(b for b in at.button if b.label == "Generar")
        assert not generar.disabled, "con el reporte de Gaslamp ya se puede generar"
        cls.descargas.clear()
        generar.click().run()
        assert not at.exception, f"la pantalla trono al generar: {at.exception}"
        cls.at = at
        cls.carpeta = at.session_state["dir_csv"]
        cls.addClassCleanup(shutil.rmtree, cls.carpeta, True)

    def tablas_con(self, columna):
        """Las tablas de la pantalla que traen esa columna."""
        return [t.value for t in self.at.dataframe if columna in t.value.columns]


class TestLaPantallaConToastFalso(PantallaConToastFalso):
    """Generar desde la pantalla con alguien que no entra al archivo."""

    REPORTE = (PantallaConToastFalso.ENCABEZADO_DEL_REPORTE
               + "Ana Prueba,Taquero,40,0,100,0,0,100\n"
                 "Lola Nueva,Taquero,50,0,30,0,0,30\n").encode()

    @classmethod
    def setUpClass(cls):
        cls.preparar_streamlit()
        # El periodo que la pantalla ofrece primero: el ultimo que cerro.
        cls.inicio, cls.fin, _ = toast_payroll.previous_closed_pay_period()
        cls.marca = gusto_export.marca_del_periodo(cls.inicio, cls.fin)
        esc = cls.esc = toast_falso.Escenario()
        cls.addClassCleanup(esc.limpiar)
        ana = esc.empleado("Gaslamp Quarter", "Prueba", "Ana", gusto_id="g00001")
        cls.lola = esc.empleado("Gaslamp Quarter", "Nueva", "Lola", en_el_mapeo=False)
        ciro = esc.empleado("National City", "Ejemplo", "Ciro", gusto_id="n00001")
        for n in range(5):
            dia = (cls.inicio + timedelta(days=n)).isoformat()
            esc.turno(ana, dia, horas=8.0, con_meal=True)
            # Como lo entrega Toast: de las 10 h, 2 ya vienen como overtime.
            esc.turno(cls.lola, dia, horas=10.0, overtime=2.0, con_meal=True)
        esc.turno(ciro, cls.inicio.isoformat(), horas=6.0)
        cls.abrir_y_generar(esc, cls.REPORTE)

    def test_generar_deja_la_lista_de_retenidos_y_el_registro_junto_al_csv(self):
        """Lo que le faltaba a la pantalla. Solo se subio el reporte de Gaslamp,
        asi que hay un solo CSV: tampoco con una sola sucursal falta nada."""
        self.assertEqual(sorted(os.listdir(self.carpeta)),
                         [f"corrida_{self.marca}.json",
                          f"gusto_import_gaslamp_{self.marca}.csv",
                          f"retenidos_{self.marca}.csv"])
        self.assertEqual(self.at.session_state["periodo_csv"], self.marca,
                         "el boton de los tests necesita saber que periodo se genero")

    def test_lo_que_genero_la_pantalla_cuadra_contra_toast(self):
        """La falsa alarma, de principio a fin: se genera desde la pantalla con
        alguien retenido y la comprobacion del boton tiene que pasar."""
        cuadre = self.esc.cuadre(self.carpeta, self.inicio, self.fin)
        self.assertTrue(cuadre["ok"], cuadre["mensaje"])
        self.assertEqual(cuadre["sucursales"], ["Gaslamp Quarter"])
        self.assertEqual((cuadre["toast"], cuadre["csv"], cuadre["retenidas"]),
                         (90.0, 40.0, 50.0))

    def test_el_letrero_dice_que_hay_gente_fuera_del_archivo(self):
        letreros = [w.value for w in self.at.warning if "###" in (w.value or "")]
        self.assertEqual(len(letreros), 1)
        self.assertIn("1 persona(s) con 50.00 h quedaron FUERA del archivo", letreros[0])
        self.assertNotIn("Las cuentas cuadran", letreros[0])

    def test_la_lista_de_esa_gente_abre_expandida(self):
        """En un desplegable cerrado se podia subir el archivo sin verla."""
        abierto = {e.label: e.proto.expanded for e in self.at.expander}
        de_retenidos = [etiqueta for etiqueta in abierto
                        if "Gente que no entra al CSV" in etiqueta]
        self.assertEqual(len(de_retenidos), 1, list(abierto))
        self.assertIn("1 · 50.00 h", de_retenidos[0])
        self.assertTrue(abierto[de_retenidos[0]], "la lista salio cerrada")
        self.assertFalse(abierto["Como cuadran las cuentas"],
                         "lo demas sigue cerrado: si todo abre, nada resalta")
        textos = [c.value for c in self.at.caption]
        self.assertIn(de_app("TEXTO_DE_RETENIDOS")["TEXTO_DE_RETENIDOS"], textos)

    def test_la_lista_trae_el_reparto_y_el_motivo(self):
        # "Que hacer" solo lo trae la lista de quien se paga a mano; la tabla
        # del reparto distinto al de Toast tambien tiene un "Por que".
        tablas = self.tablas_con("Que hacer")
        self.assertEqual(len(tablas), 1)
        fila = tablas[0].iloc[0]
        self.assertEqual(
            (fila["Persona"], fila["Sucursal"], fila["Horas"], fila["Regular"],
             fila["Overtime"], fila["Doble"]),
            ("Nueva, Lola", "Gaslamp Quarter", "50.00", "40.00", "10.00", "0.00"))
        self.assertIn("nuevo para la herramienta", fila["Por que"])
        self.assertIn("pagarle a mano con estas horas", fila["Que hacer"])

    def test_la_descarga_sigue_ahi(self):
        botones = [b.label for b in self.at.get("download_button")
                   if "⬇" in (b.label or "")]
        self.assertEqual(botones, ["⬇  Gaslamp"])

    def test_si_el_reparto_es_el_de_toast_no_hay_nada_que_explicar(self):
        """Aqui Toast y la herramienta reparten igual (8 regulares y 2 de
        overtime por dia): la seccion no sale, ni con una tabla vacia."""
        self.assertEqual(self.at.session_state["resultado"]["reparto_distinto"], [])
        self.assertNotIn("#### Reparto distinto al de Toast",
                         [m.value for m in self.at.markdown])
        self.assertEqual(self.tablas_con("Toast regular"), [])


def bloque_del_boton_de_los_tests():
    """El `if st.button("Correr los tests", ...)` de app.py, como arbol."""
    import ast
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py"),
              encoding="utf-8") as handle:
        arbol = ast.parse(handle.read())
    for nodo in ast.walk(arbol):
        if (isinstance(nodo, ast.If) and isinstance(nodo.test, ast.Call)
                and getattr(nodo.test.func, "attr", "") == "button"
                and nodo.test.args
                and getattr(nodo.test.args[0], "value", "") == "Correr los tests"):
            return nodo
    raise AssertionError("app.py ya no tiene el boton 'Correr los tests'")


class TestElLetreroDeLosTests(unittest.TestCase):
    """Lo que dice el boton "Correr los tests", con la funcion real de app.py.

    Decia "Hay tests FALLANDO: no corras la nomina" y debajo la salida cruda,
    con su traza. Quien corre la nomina leyo ahi "horas sin explicar" y entendio
    que las horas se estaban calculando mal. Ahora arriba va, en palabras, que
    prueba fallo y que hacer; lo tecnico queda abajo, en un desplegable cerrado.
    """

    def setUp(self):
        self.letrero = de_app("letrero_de_tests")["letrero_de_tests"]

    @staticmethod
    def _resumen(**cambios):
        resumen = {"corridas": 150, "pasaron": 150, "ok": True, "fallas": [],
                   "saltadas": [], "notas": []}
        resumen.update(cambios)
        return resumen

    def test_una_falla_se_dice_en_palabras(self):
        mensaje = ("Las horas de Toast cambiaron desde que generaste el archivo: "
                   "vuelve a generar. Periodo 2026-11-14 a 2026-11-27: en National "
                   "City habia 86.25 h al generar y ahora hay 89.75 h (+3.50).")
        letrero = self.letrero(self._resumen(ok=False, fallas=[{
            "prueba": "TestReconciliacion.test_las_horas",
            "titulo": "Las horas de un periodo cerrado cuadran con el csv",
            "mensaje": mensaje, "tipo": "falla"}]), 1)
        self.assertEqual(letrero["nivel"], "error")
        self.assertEqual(letrero["titulo"],
                         "1 prueba fallo: no subas los archivos todavia")
        self.assertEqual(letrero["puntos"][0],
                         "**Las horas de un periodo cerrado cuadran con el csv:** "
                         + mensaje)
        self.assertIn("**Que hacer:**", letrero["puntos"][-1])
        self.assertIn("vuelve a generar y corre los tests otra vez",
                      letrero["puntos"][-1])
        todo = " ".join([letrero["titulo"], *letrero["puntos"], letrero["nota"]])
        for tecnicismo in ("Traceback", "AssertionError", "File ", "FALLANDO"):
            self.assertNotIn(tecnicismo, todo)

    def test_si_no_se_han_generado_archivos_no_dice_todo_bien(self):
        """Lo que se va a subir no se reviso: eso no es un "todos pasan"."""
        letrero = self.letrero(self._resumen(saltadas=[
            {"prueba": "setUpClass (TestContratoDelCSV)", "verifica_archivos": True,
             "motivo": MOTIVO_SIN_ARCHIVOS},
            {"prueba": "TestReconciliacion.test_las_horas", "verifica_archivos": True,
             "motivo": MOTIVO_SIN_ARCHIVOS}]), 0)
        self.assertEqual(letrero["nivel"], "warning")
        self.assertIn("los archivos todavia no se revisaron", letrero["titulo"])
        self.assertEqual(letrero["puntos"],
                         ["Todavia no hay archivos generados que revisar: genera los "
                          "archivos del periodo y corre los tests otra vez"],
                         "el mismo motivo dos veces se dice una")

    def test_las_pruebas_de_desarrollo_que_se_saltan_no_asustan(self):
        """Las que necesitan los reportes de referencia se saltan siempre donde
        se corre la nomina. Antes cualquier salto daba "N test(s) se SALTARON...
        Genera los CSV primero", tambien despues de haber generado."""
        letrero = self.letrero(self._resumen(
            notas=["Las horas coinciden con Toast: Toast tiene 129.25 h."],
            saltadas=[{"prueba": "setUpClass (TestLaPantallaDeResultados)",
                       "verifica_archivos": False,
                       "motivo": "faltan los reportes de tips de referencia"}]), 0)
        self.assertEqual(letrero["nivel"], "success")
        self.assertEqual(letrero["titulo"], "Todo bien: pasaron las 150 pruebas")
        self.assertEqual(letrero["puntos"],
                         ["Las horas coinciden con Toast: Toast tiene 129.25 h."],
                         "cuando cuadra, se dice con los numeros")
        self.assertEqual(letrero["nota"],
                         "1 prueba(s) de desarrollo no se corrieron (faltan los "
                         "reportes de tips de referencia). No tienen que ver con los "
                         "archivos que generaste.")

    def test_si_la_revision_no_termino_lo_dice(self):
        """Sin resumen no se sabe nada: ni verde ni un mensaje a medias."""
        letrero = self.letrero(None, 1)
        self.assertEqual(letrero["nivel"], "error")
        self.assertEqual(letrero["titulo"], "No se pudieron correr las pruebas")
        self.assertIn("No corras la nomina todavia", letrero["puntos"][0])

    def test_un_codigo_de_error_sin_fallas_anotadas_tampoco_es_verde(self):
        letrero = self.letrero(self._resumen(), 1)
        self.assertEqual(letrero["nivel"], "error")
        self.assertIn("no subas los archivos todavia", letrero["titulo"])

    def test_la_salida_cruda_va_en_un_desplegable_cerrado(self):
        """Ninguna traza a la vista: el unico st.code del boton esta dentro de un
        st.expander, y ese expander no abre solo."""
        import ast
        boton = bloque_del_boton_de_los_tests()

        def es(llamada, nombre):
            return (isinstance(llamada, ast.Call)
                    and getattr(llamada.func, "attr", "") == nombre)

        desplegables = [n for n in ast.walk(boton) if isinstance(n, ast.With)
                        and es(n.items[0].context_expr, "expander")]
        self.assertEqual(len(desplegables), 1)
        desplegable = desplegables[0]
        self.assertEqual(
            [k.arg for k in desplegable.items[0].context_expr.keywords], [],
            "el desplegable del detalle tecnico tiene que abrir cerrado")
        dentro = {id(n) for n in ast.walk(desplegable)}
        crudos = [n for n in ast.walk(boton) if es(n, "code") or es(n, "exception")]
        self.assertEqual(len(crudos), 1)
        self.assertIn(id(crudos[0]), dentro, "hay salida cruda fuera del desplegable")

    def test_el_boton_dice_que_carpeta_y_que_periodo_revisar(self):
        import ast
        fuente = ast.unparse(bloque_del_boton_de_los_tests())
        for variable in ("PAYROLL_CSV_DIR", "PAYROLL_CSV_PERIODO",
                         "PAYROLL_RESUMEN_TESTS"):
            self.assertIn(variable, fuente)
        self.assertIn("letrero_de_tests(resumen, proceso.returncode)", fuente)
        # Solo se dan por revisados los archivos que armo esta version: si la
        # herramienta se actualizo a media sesion, los de antes no cuentan.
        self.assertIn("== gusto_export.VERSION_DEL_RESULTADO", fuente)
        self.assertRegex(
            fuente,
            r"if generados and vigentes:\s+entorno\['PAYROLL_CSV_DIR'\] = generados")
        # En Windows, sin esto un acento en la salida tira la corrida entera.
        self.assertIn("PYTHONIOENCODING", fuente)
        self.assertIn("errors='replace'", fuente)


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
            "Las horas cuadran":
                ("falla", "Las horas de Toast cambiaron: vuelve a generar."),
            # Sin mensaje propio, la primera linea del docstring.
            "Cada renglon trae su identidad":
                ("falla", "Ningun renglon del archivo viene sin su id de Gusto."),
            # Un error que la herramienta ya explica se dice tal cual.
            "Toast responde":
                ("error", "No se pudo hablar con Toast despues de 6 intentos."),
            "Algo que nadie previo":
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
                         ["Las filas son exactamente las del template"])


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
    """El nombre de la prueba como frase: los nombres ya dicen que se revisa."""
    metodo = getattr(getattr(prueba, "test_case", prueba), "_testMethodName", "")
    if metodo:
        frase = metodo.removeprefix("test_").replace("_", " ")
        return frase[:1].upper() + frase[1:]
    clase = clase_de_prueba(prueba)
    return f"La preparacion de {clase.__name__}" if clase else nombre_de_prueba(prueba)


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
        self.fallas_en_palabras.append({
            "prueba": nombre_de_prueba(prueba),
            "titulo": titulo_de_prueba(prueba),
            "mensaje": mensaje_en_palabras(prueba, err[1], tipo),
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
