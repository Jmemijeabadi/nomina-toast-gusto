"""Tabla 'Qué falta para poder descargar': causa exacta y qué hacer por caso, y qué mensajes
técnicos de bloqueo solo repiten esos casos. Sin Streamlit, credenciales ni base de datos."""
import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
import unittest
import gusto_export as ge
import gusto_mapping as gm
import payroll_casos as casos
import payroll_delivery as delivery
import payroll_workspace as w
import workspace_ui_state as ux

A, B = w.COMPANIES          # Plaza Bonita, Gaslamp
LABEL = w.LABEL


def gusto(uuid, code, first, last, *, terminated=False, status='onboarding_completed', jobs=None, email=''):
    return dict(uuid=uuid, employee_code=code, first_name=first, last_name=last, terminated=terminated,
                onboarding_status=status, email=email,
                jobs=jobs if jobs is not None else [dict(uuid='j-' + uuid, title='Server', rate='16.90', payment_unit='Hour', primary=True)])


def data(people, *, roster=(), historical=(), links=None, codes=None, status=None, issues=(), jobs=None, toast_jobs=None, template=()):
    return {'people': people, 'jobs': toast_jobs or [{'guid': 'jb', 'title': 'Busser'}],
            'roster': list(roster), 'historical': list(historical), 'state': {'employees': {}},
            'effective': {'identity_links': links or {}, 'employees': {g: {'gusto_employee_id': c} for g, c in (codes or {}).items()},
                          'jobs': jobs or {}, 'individual_jobs': {}, 'issues': list(issues), 'template': list(template),
                          'status': [{'GUID Toast': g, 'Estado': e} for g, e in (status or {}).items()]}}


def one(d, hours=10.0, short='NC'):
    g = d['people'][0]['guid']
    return {A: ({'short': short}, d, {'shifts': [{'toast_id': g, 'toast_job_id': 'jb', 'hours': hours}], 'people': {g: hours}}, None, {'rows': []})}


PERSON = [{'guid': 'p', 'firstName': 'Lucia', 'lastName': 'Ferrer', 'email': 'lucia@tacos.example'}]


class Formato(unittest.TestCase):
    def test_pendiente(self):
        self.assertEqual(casos.pendiente(21.35, 84.60), '21.35 h y $84.60 de propinas')
        self.assertEqual(casos.pendiente(propinas=25.10), '$25.10 de propinas')
        self.assertEqual(casos.pendiente(6.45, 0, 1), '6.45 h y 1.00 h de prima de comida')
        self.assertEqual(casos.pendiente(1234.5, 2000, 2), '1,234.50 h, 2.00 h de prima de comida y $2,000.00 de propinas')
        self.assertEqual(casos.pendiente(), '—')

    def test_markdown_literal(self):
        self.assertEqual(casos.md('$1 y $2 *x* _y_ [z]'), '\\$1 y \\$2 \\*x\\* \\_y\\_ \\[z\\]')
        self.assertEqual(casos.md('Plaza Bonita'), 'Plaza Bonita')


class Persona(unittest.TestCase):
    def accion(self, d, **kw):
        return casos.accion_persona(A, 'p', one(d), legacy={}, sucursal='Plaza Bonita', **kw)

    def test_puesto_sin_titulo_dice_que_titulo_poner(self):
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', jobs=[dict(uuid='j', title='', rate='16.90', payment_unit='Hour', primary=True)])
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''},
                 status={'p': 'Identidad confirmada · catálogo laboral incompleto'},
                 issues=[{'Empleado': 'Lucia Ferrer', 'Código': 'c-k', 'Motivos': 'Puesto sin título'}],
                 jobs={('NC', 'busser'): 'busser'})
        self.assertEqual(self.accion(d), 'Su puesto en Gusto no tiene título. En Gusto, ponle “busser” (el que corresponde '
                                         'a Busser de Toast), escrito exactamente así: con otras mayúsculas se pueden trabar '
                                         'las horas de otros empleados. Luego pulsa Actualizar datos.')
        d['effective']['jobs'] = {}
        self.assertIn('ponle el título del puesto que hace (en Toast: Busser), escrito igual que a los demás empleados de '
                      'Gusto con ese puesto. Luego', self.accion(d))

    def test_cada_motivo_del_catalogo_tiene_accion(self):
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer')
        for motivo, esperado in (('Sin puestos', 'agrégale un puesto por hora'), ('Títulos de puesto duplicados', 'mismo título'),
                                 ('Debe existir un único puesto primario', 'dato técnico inválido (Debe existir'),
                                 ('Nombre incompleto', 'nombre o apellido')):
            d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''},
                     issues=[{'Empleado': 'Lucia Ferrer', 'Código': 'c-k', 'Motivos': motivo}])
            self.assertIn(esperado, self.accion(d))
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''},
                 issues=[{'Empleado': 'Lucia Ferrer', 'Código': 'c-k', 'Motivos': 'Código de empleado duplicado'}])
        self.assertEqual(self.accion(d), 'Su perfil de Gusto tiene un dato técnico inválido (Código de empleado duplicado). '
                                         + casos.DESARROLLO)
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''},
                 issues=[{'Empleado': 'Lucia Ferrer', 'Código': 'c-k', 'Motivos': 'Puesto sin título, Indicador primario inválido'}])
        self.assertIn('Además, su perfil tiene un dato técnico inválido', self.accion(d))
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''})
        self.assertIn('no tiene un puesto que se pueda usar', self.accion(d))
        # El motivo de otro empleado no se usa.
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''},
                 issues=[{'Empleado': 'Otra Persona', 'Código': 'c-k', 'Motivos': 'Puesto sin título'}])
        self.assertIn('no tiene un puesto que se pueda usar', self.accion(d))

    def test_motivos_que_son_consecuencia_de_otro(self):
        def con(jobs, motivos):
            k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', jobs=jobs)
            return self.accion(data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''}, jobs={('NC', 'busser'): 'busser'},
                                    issues=[{'Empleado': 'Lucia Ferrer', 'Código': 'c-k', 'Motivos': motivos}]))
        # Sin ningún puesto, Gusto también marca que falta el puesto principal: se corrige en Gusto.
        texto = con([], 'Sin puestos, Debe existir un único puesto primario')
        self.assertEqual(texto, 'No tiene puesto en Gusto. En Gusto, agrégale un puesto por hora con su tarifa y ponle “busser” '
                                '(el que corresponde a Busser de Toast), escrito exactamente así: con otras mayúsculas se pueden '
                                'trabar las horas de otros empleados. Luego pulsa Actualizar datos.')
        # Dos puestos sin título también cuentan como "títulos repetidos": basta con ponerles
        # título, pero distinto a cada uno (el mismo a los dos los vuelve a trabar).
        vacios = [dict(uuid='j1', title='', payment_unit='Hour', primary=True), dict(uuid='j2', title=' ', payment_unit='Hour', primary=False)]
        texto = con(vacios, 'Puesto sin título, Títulos de puesto duplicados')
        self.assertEqual(texto, 'Tiene 2 puestos sin título en Gusto. Ponle a cada uno el título del puesto que es (en Toast '
                                'trabajó de Busser), escrito igual que a los demás empleados de Gusto con ese puesto y sin repetir '
                                'el mismo título en dos; si alguno sobra, bórralo. Luego pulsa Actualizar datos.')
        repetidos = [*vacios[:1], dict(uuid='j2', title='Server', primary=False), dict(uuid='j3', title='server', primary=False)]
        self.assertIn('mismo título', con(repetidos, 'Puesto sin título, Títulos de puesto duplicados'))
        # Un dato técnico de verdad sí va a Desarrollo, en la misma oración.
        texto = con(vacios[:1], 'Puesto sin título, Indicador primario inválido')
        self.assertTrue(texto.endswith('Luego pulsa Actualizar datos. Además, su perfil tiene un dato técnico inválido: pide '
                                       'apoyo a Desarrollo con el diagnóstico.'))

    def test_perfil_ya_vinculado_a_otro_registro(self):
        people = [{'guid': 'nuevo', 'firstName': 'Elias', 'lastName': 'Varela'},
                  {'guid': 'viejo', 'firstName': 'Elias', 'lastName': 'Varela', 'deleted': True}]
        j = gusto('u-j', 'c-j', 'Elias', 'Varela')
        accion = lambda d: casos.accion_persona(A, 'nuevo', {A: ({'short': 'NC'}, d, {'shifts': [], 'people': {'nuevo': 20}}, None, {'rows': []})},
                                                legacy={}, sucursal='Plaza Bonita')
        d = data(people, roster=[j], links={'viejo': 'u-j'}, codes={'viejo': 'c-j'})
        self.assertEqual(accion(d), 'No está vinculado. En Gusto ya existe “Elias Varela”, que coincide con este registro, pero ese '
                                    'perfil ya está vinculado a otro registro de Toast (“Elias Varela”, archivado en Toast). Si es la '
                                    'misma persona, no lo des de alta otra vez en Gusto: pide apoyo a Desarrollo para pasar el '
                                    'vínculo a este registro. Si es otra persona, dalo de alta en Gusto y pulsa Actualizar datos.')
        # Apartado con una decisión guardada, o de un registro que Toast ya no lista: igual.
        d = data(people[:1], roster=[j])
        d['state']['employees'] = {'viejo': {'kind': 'employee', 'target': 'u-j'}}
        self.assertIn('vinculado a otro registro de Toast (uno que Toast ya no lista). Si es la misma persona, no lo des de alta',
                      accion(d))
        # Si solo coincide una parte del nombre, no se da por la misma persona.
        d = data(people, roster=[gusto('u-j', 'c-j', 'Elias', 'Varela Solis')], links={'viejo': 'u-j'})
        self.assertTrue(accion(d).startswith('No está vinculado y no hay nadie con su nombre o correo en Gusto'))
        # El perfil exacto ocupado va antes que alguien libre que solo se parece en parte del
        # nombre: vincular a ese le pagaría a otra persona.
        for baja in (False, True):
            parcial = gusto('u-p', 'c-p', 'Elias', 'Varela Solis', terminated=baja)
            d = data(people, roster=[j] + ([] if baja else [parcial]), historical=[parcial] if baja else [], links={'viejo': 'u-j'})
            texto = accion(d)
            self.assertTrue(texto.startswith('No está vinculado. En Gusto ya existe “Elias Varela”, que coincide con este registro'))
            self.assertTrue(texto.endswith('En Gusto también aparece “Elias Varela Solis”, pero solo coincide en parte del nombre: '
                                           'no lo vincules sin confirmar que es la misma persona.'))
        # Con dos "Elias Varela" ocupados en Gusto, se señala el que coincide por correo (por
        # UUID), no el primero con ese nombre.
        people[0]['email'] = 'elias@tacos.example'
        otro = gusto('u-a', 'c-a', 'Elias', 'Varela')
        suyo = gusto('u-j', 'c-j', 'Elias', 'Varela', email='elias@tacos.example')
        d = data(people + [{'guid': 'otro_elias', 'firstName': 'Elias', 'lastName': 'Varela'}], roster=[otro, suyo],
                 links={'otro_elias': 'u-a', 'viejo': 'u-j'})
        self.assertIn('ya está vinculado a otro registro de Toast (“Elias Varela”, archivado en Toast)', accion(d))

    def test_dado_de_baja_sin_nada_en_el_periodo(self):
        # En Empleados se ve a gente sin horas: no hay pago final del que hablar.
        r = gusto('u-r', 'c-r', 'Tomas', 'Quiroga', terminated=True)
        d = data([{'guid': 'p', 'firstName': 'Tomas', 'lastName': 'Quiroga'}], historical=[r], links={'p': 'u-r'}, codes={'p': ''})
        f = one(d); f[A][2]['shifts'] = []; f[A][2]['people'] = {}
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita')
        self.assertIn('Si ya no trabaja ahí y no tiene horas ni propinas en este periodo, no hace falta hacer nada.', texto)
        self.assertNotIn('pago final', texto)
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita', tip_rows=[{'reason': 'vinculo_no_verificado', 'total': 5}])
        self.assertIn('pago final', texto)

    def test_turnos_sin_puesto_se_corrigen_en_toast(self):
        dos = [dict(uuid='j1', title='busser', rate='16.90', payment_unit='Hour', primary=True),
               dict(uuid='j2', title='Server', rate='16.90', payment_unit='Hour', primary=False)]
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', jobs=dos)
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': 'c-k'},
                 template=[{'gusto_employee_id': 'c-k', 'title': 'busser (Primary)'}, {'gusto_employee_id': 'c-k', 'title': 'Server'}])
        f = one(d)
        f[A][2]['shifts'] = [{'toast_id': 'p', 'toast_job_id': '', 'hours': 6.5, 'date': '2026-12-02'},
                             {'toast_id': 'p', 'toast_job_id': 'borrado', 'hours': 4, 'date': '2026-12-01'}]
        d['jobs'].append({'guid': 'borrado', 'title': 'Prep', 'deleted': True})
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita', jobs={'', 'borrado'})
        self.assertEqual(texto, 'Tiene 2 turnos sin puesto en Toast (2026-12-01 y 2026-12-02). En Toast, ponles el puesto que '
                                'trabajó y pulsa Actualizar datos.')
        # Con un puesto válido además, también se pide elegir su puesto aquí.
        f[A][2]['shifts'].append({'toast_id': 'p', 'toast_job_id': 'jb', 'hours': 3, 'date': '2026-12-03'})
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita', jobs={'', 'jb'})
        self.assertIn('ponles el puesto que trabajó y pulsa Actualizar datos. Abajo, en este pendiente, elige a cuál de sus '
                      'puestos de Gusto van sus horas y propinas de Busser', texto)
        # Con un solo puesto por hora en Gusto, el motor paga ahí los turnos sin puesto: no se mencionan.
        k['jobs'] = dos[:1]
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita', jobs={'jb'})
        self.assertNotIn('sin puesto en Toast', texto)

    def test_propinas_de_un_puesto_que_toast_no_tiene(self):
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', jobs=[dict(uuid='j1', title='busser', rate='16.90', payment_unit='Hour', primary=True)])
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': 'c-k'}, template=[{'gusto_employee_id': 'c-k', 'title': 'busser'}])
        f = one(d); f[A][2]['shifts'] = []
        fila = {'reason': 'puesto_sin_equivalencia', 'job': 'Catering', 'total': 12.5}
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita', jobs=set(), tip_rows=[fila])
        self.assertTrue(texto.startswith('Tips Manager le repartió $12.50 como “Catering”, que no es un puesto de Toast en Plaza '
                                         'Bonita. En Toast, corrige el puesto de esos turnos o del reparto; luego vuelve a bajar'))
        self.assertNotIn('Guardar puesto', texto)

    def test_solo_se_pide_elegir_el_puesto_que_no_entra(self):
        # Sin puesto marcado por el análisis, la tarjeta trae todos los que trabajó: elegir el de
        # uno que ya entra bien movería horas bien pagadas.
        dos = [dict(uuid='j1', title='Server', rate='16.90', payment_unit='Hour', primary=True),
               dict(uuid='j2', title='Expo', rate='16.90', payment_unit='Hour', primary=False)]
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', jobs=dos)
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': 'c-k'}, jobs={('NC', 'server'): 'Server'},
                 toast_jobs=[{'guid': 'js', 'title': 'Server'}, {'guid': 'jx', 'title': 'Expo Line'}],
                 template=[{'gusto_employee_id': 'c-k', 'title': 'Server (Primary)'}, {'gusto_employee_id': 'c-k', 'title': 'Expo'}])
        f = one(d); f[A][2]['shifts'] = [{'toast_id': 'p', 'toast_job_id': 'js', 'hours': 8}]
        catering = {'reason': 'puesto_sin_equivalencia', 'job': 'Catering', 'total': 12.5}
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita', jobs={'js'}, tip_rows=[catering])
        self.assertTrue(texto.startswith('Tips Manager le repartió $12.50 como “Catering”'))
        self.assertNotIn('Guardar puesto', texto)
        # El puesto de las propinas sí existe en Toast y no tiene destino: se pide elegir solo ese.
        expo = {'reason': 'puesto_sin_equivalencia', 'job': 'Expo Line', 'total': 7}
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita', jobs={'js', 'jx'}, tip_rows=[expo])
        self.assertEqual(texto, 'Abajo, en este pendiente, elige a cuál de sus puestos de Gusto van sus horas y propinas de '
                                'Expo Line en Toast y pulsa Guardar puesto.')
        # Si todo lo que trabajó ya tiene su puesto (p. ej. propinas de un puesto de Toast
        # borrado y vuelto a crear), volver a guardar el mismo puesto no lo resuelve.
        server = {'reason': 'puesto_sin_equivalencia', 'job': 'Server', 'total': 80}
        texto = casos.accion_persona(A, 'p', f, legacy={}, sucursal='Plaza Bonita', jobs={'js'}, tip_rows=[server])
        self.assertEqual(texto, 'Lo que trabajó en Toast ya tiene su puesto en Gusto, así que no es de puesto: la app dejó fuera '
                                'sus horas o propinas por otra causa. ' + casos.DESARROLLO)

    def test_excluido_con_horas(self):
        d = data(PERSON)
        d['effective']['employees'] = {'p': {'gusto_employee_id': '', 'excluir': True}}
        texto = self.accion(d)
        self.assertIn('vincúlala abajo, en este pendiente', texto)
        self.assertIn('en Toast pasa esos turnos a quien los trabajó', texto)

    def test_perfil_inactivo_distingue_baja_de_alta_sin_terminar(self):
        def con(**kw):
            r = gusto('u-r', 'c-r', 'Tomas', 'Quiroga', **kw)
            return data([{'guid': 'p', 'firstName': 'Tomas', 'lastName': 'Quiroga'}], historical=[r], links={'p': 'u-r'},
                        codes={'p': ''}, status={'p': 'Identidad confirmada · empleado no activo'})
        baja = self.accion(con(terminated=True))
        self.assertTrue(baja.startswith('Ya está vinculado en la app, pero su perfil de Gusto está dado de baja. Si sigue '
                                        'trabajando, recontrátalo en Gusto con la fecha en que volvió'))
        self.assertIn('sus horas van en su pago final', baja)
        self.assertIn('la app todavía no permite sacarlas de esta nómina', baja)
        alta = self.accion(con(status='self_onboarding_invited'))
        self.assertEqual(alta, 'Ya está vinculado en la app, pero su alta en Gusto no está terminada: ya tiene la invitación, '
                               'pero no ha empezado a llenar sus datos. Pídele que abra el correo de Gusto y llene sus datos '
                               '(para reenviárselo: People > Onboarding > Send a reminder). Cuando termine, revisa sus datos '
                               'y aprueba su alta. Después pulsa Actualizar datos.')
        for status in casos.ALTA:
            texto = self.accion(con(status=status))
            self.assertIn(casos.ALTA[status][0], texto)
            self.assertIn(casos.ALTA[status][1], texto)
        self.assertIn('Gusto no dice en qué paso va (estado: algo_nuevo). En Gusto, abre su perfil en People',
                      self.accion(con(status='algo_nuevo')))
        self.assertIn('(estado: sin dato)', self.accion(con(status=None)))
        self.assertIn('su perfil de Gusto no está activo. En Gusto, abre su perfil en People', self.accion(con(terminated=None)))

    def test_perfil_inactivo_con_otro_perfil_activo(self):
        viejo = gusto('u-r', 'c-r', 'Tomas', 'Quiroga', terminated=True)
        nuevo = gusto('u-n', 'c-n', 'Tomas', 'Quiroga')
        lejano = gusto('u-x', 'c-x', 'Tomas', 'Quiroga Solis')            # solo "Nombre parcial": no cuenta
        d = data([{'guid': 'p', 'firstName': 'Tomas', 'lastName': 'Quiroga'}], roster=[nuevo, lejano], historical=[viejo],
                 links={'p': 'u-r'}, codes={'p': ''}, status={'p': 'Identidad confirmada · empleado no activo'})
        texto = self.accion(d)
        self.assertEqual(texto, 'Ya está vinculado en la app, pero su perfil de Gusto está dado de baja. En Gusto hay otro '
                                'perfil activo que coincide (“Tomas Quiroga”): si es la misma persona, en Empleados cámbiale el '
                                'vínculo a ese perfil. Si no lo es: si sigue trabajando, recontrátalo en Gusto con la fecha '
                                'en que volvió (People > Dismissed > su nombre > Work > Rehire) y pulsa Actualizar datos. Si '
                                'ya no trabaja ahí, sus horas van en su pago final, que se hace en Gusto con una nómina '
                                'off-cycle desde la pestaña Dismissed; avisa a Desarrollo, porque la app todavía no permite '
                                'sacarlas de esta nómina.')
        # Si el otro perfil ya está vinculado a otro registro de Toast, no se sugiere.
        d['effective']['identity_links']['otro'] = 'u-n'
        self.assertNotIn('otro perfil activo', self.accion(d))

    def test_sin_vinculo(self):
        people = [{'guid': 'p', 'firstName': 'Lucia', 'lastName': 'Ferrer', 'email': 'lucia@tacos.example'}]
        activo = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', email='lucia@tacos.example')
        texto = self.accion(data(people, roster=[activo]))
        self.assertEqual(texto, 'No está vinculado. Abajo, en este pendiente, la app sugiere a “Lucia Ferrer” de Gusto: '
                                'si es la misma persona, vincúlalo.')
        inactivo = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', email='lucia@tacos.example', terminated=True)
        texto = self.accion(data(people, historical=[inactivo]))
        self.assertIn('La app sugiere a “Lucia Ferrer”, pero su perfil de Gusto está dado de baja', texto)
        parecido = gusto('u-x', 'c-x', 'Lucia', 'Ferrer')       # sin correo: no hay sugerencia única
        texto = self.accion(data(people, roster=[parecido, gusto('u-y', 'c-y', 'Lucia', 'Ferrer')]))
        self.assertTrue(texto.startswith('No está vinculado. Abajo, en este pendiente, elige quién es en Gusto (posibles: '))
        texto = self.accion(data(people, historical=[gusto('u-x', 'c-x', 'Lucia', 'Ferrer', status='admin_onboarding_incomplete')]))
        self.assertIn('En Gusto solo aparece “Lucia Ferrer”, pero su alta en Gusto no está terminada', texto)
        texto = self.accion(data(people, roster=[gusto('u-z', 'c-z', 'Otra', 'Persona')]))
        self.assertEqual(texto, 'No está vinculado y no hay nadie con su nombre o correo en Gusto de Plaza Bonita. Si es nuevo, '
                                'dalo de alta en Gusto y pulsa Actualizar datos. Si ya existe con otro nombre, vincúlalo '
                                'abajo, en este pendiente.')

    def test_otros_estados_del_vinculo(self):
        d = data(PERSON, status={'p': 'Identidad o código duplicado: revisar'})
        self.assertIn('Dos registros de Toast apuntan a la misma persona de Gusto', self.accion(d))
        d = data(PERSON)
        d['effective']['employees'] = {'p': {'gusto_employee_id': '', 'excluir': True}}
        self.assertIn('Está marcado como excluido', self.accion(d))
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer')
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''},
                 status={'p': 'Identidad confirmada · relación entre LLCs pendiente de revisar'})
        self.assertIn('Trabaja en las dos empresas', self.accion(d))

    def test_vinculado_con_codigo_pero_sin_puesto(self):
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', jobs=[dict(uuid='j', title='busser', rate='16.90', payment_unit='Hour', primary=True)])
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': 'c-k'},
                 template=[{'gusto_employee_id': 'c-k', 'title': 'busser (Primary)'}])
        self.assertEqual(self.accion(d), 'Abajo, en este pendiente, elige a cuál de sus puestos de Gusto van sus horas y '
                                         'propinas de Busser en Toast y pulsa Guardar puesto.')
        d['effective']['template'] = []
        self.assertEqual(self.accion(d), 'En Gusto no tiene un puesto para lo que trabajó de Busser en Toast. Si sí trabajó '
                                         'ese puesto, agrégaselo en Gusto con su tarifa por hora; si el puesto del turno está '
                                         'mal, corrígelo en Toast. Luego pulsa Actualizar datos.')
        self.assertIn('Pulsa Actualizar datos', self.accion(d, held_cases=['id_fuera_de_la_plantilla']))
        self.assertEqual(self.accion(d, held_cases=['prima_sin_renglon']),
                         'Su prima de comida no tiene renglón en el CSV. ' + casos.DESARROLLO)


class Propinas(unittest.TestCase):
    def test_cada_motivo(self):
        textos = {reason: casos.accion_propina({'reason': reason, 'row': 9}) for reason in
                  ('cuenta_sistema', 'nombre_ambiguo', 'confirmacion_propina_no_vigente', 'nombre_no_encontrado',
                   'registro_excluido', 'vinculo_no_verificado', 'puesto_sin_equivalencia', 'otro')}
        self.assertEqual(textos['cuenta_sistema'],
                         'El pool de Toast dejó ese dinero en una cuenta que no es persona. En Toast, asígnalo en Tips Manager a '
                         'quien le corresponda; luego vuelve a bajar de Toast el reporte de propinas (EmployeeTipTotals) de esa '
                         'sucursal y, aquí, pulsa Quitar reporte guardado y sube el nuevo (Actualizar datos no vuelve a leer el '
                         'reporte). Mientras el pool siga dejando dinero ahí, va a bloquear cada nómina: revisa con quien '
                         'administra Toast por qué le reparte a esa cuenta.')
        # Toda acción que cambia el reporte dice cómo reemplazarlo: Actualizar datos no lo vuelve a leer.
        for reason in ('nombre_no_encontrado', 'registro_excluido', 'otro'):
            self.assertIn('pulsa Quitar reporte guardado y sube el nuevo', textos[reason])
        self.assertIn('confirma quién es', textos['nombre_ambiguo'])
        # La decisión es de esta misma fila: lo que cambió es la persona, no el reporte. A veces
        # su vínculo cambió a propósito, al perfil correcto: basta con volver a elegirla.
        self.assertIn('La persona que se confirmó para esta fila cambió desde entonces', textos['confirmacion_propina_no_vigente'])
        self.assertIn('vuelve a elegir a quien le corresponde (aunque sea la misma persona) y pulsa Guardar destinatario de esta '
                      'fila', textos['confirmacion_propina_no_vigente'])
        self.assertIn('no coincide con nadie de Toast', textos['nombre_no_encontrado'])
        self.assertIn('fila 9', textos['otro'])
        self.assertEqual(len(set(textos.values())), len(textos))

    def test_ambigua_sin_nadie_a_quien_elegir(self):
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer')
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': 'c-k'}, template=[{'gusto_employee_id': 'c-k', 'title': 'Server'}])
        d['effective']['verified'] = {'p'}
        r = {'company': A, 'reason': 'nombre_ambiguo', 'candidates': ['p']}
        normal = casos.accion_propina(r)
        self.assertEqual(casos.accion_propina(r, one(d)), normal)        # la tarjeta deja elegir a Lucia
        d['effective']['verified'] = set()
        self.assertTrue(casos.accion_propina(r, one(d)).startswith(
            'El nombre del reporte coincide con más de una persona de Toast y todavía no se puede elegir a ninguna'))
        del d['effective']['verified']                                   # sin saberlo, el texto de siempre
        self.assertEqual(casos.accion_propina(r, one(d)), normal)


def escenario():
    """Los tres casos que bloquearon el 28 nov-11 dic, con datos inventados."""
    k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer', jobs=[dict(uuid='j-k', title='', rate='16.90', payment_unit='Hour', primary=True)])
    r = gusto('u-r', 'c-r', 'Tomas', 'Quiroga', status='self_onboarding_invited')
    dA = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': ''},
              status={'p': 'Identidad confirmada · catálogo laboral incompleto'},
              issues=[{'Empleado': 'Lucia Ferrer', 'Código': 'c-k', 'Motivos': 'Puesto sin título'}], jobs={('NC', 'busser'): 'busser'})
    dB = data([{'guid': 'r', 'firstName': 'Tomas', 'lastName': 'Quiroga'}], historical=[r], links={'r': 'u-r'}, codes={'r': ''},
              status={'r': 'Identidad confirmada · empleado no activo'}, toast_jobs=[{'guid': 'jc', 'title': 'Cashier'}],
              jobs={('GQ', 'cashier'): 'cashier'})
    found = {A: ({'short': 'NC'}, dA, {'shifts': [{'toast_id': 'p', 'toast_job_id': 'jb', 'hours': 44.18}], 'people': {'p': 44.18}}, None, {'rows': []}),
             B: ({'short': 'GQ'}, dB, {'shifts': [{'toast_id': 'r', 'toast_job_id': 'jc', 'hours': 21.35}], 'people': {'r': 21.35}}, None, {'rows': []})}
    tip = lambda c, row, who, job, total, status, reason, g: dict(company=c, row=row, employee=who, job=job, cash=0, non_cash=total, gratuity=0,
                                                                  total=total, status=status, reason=reason, toast_guid=g, candidates=[g] if g else [])
    result = {'held_back': [dict(clave='toast:p', toast_guid='p', horas=44.18, prima=0, tips=121.40, caso='sin_empleado_asignado'),
                            dict(clave='toast:r', toast_guid='r', horas=21.35, prima=0, tips=84.60, caso='sin_empleado_asignado'),
                            dict(clave='cuenta:Online Ordering', toast_guid='', horas=0, prima=0, tips=25.10, caso='cuenta_que_no_es_persona')],
              'gusto_shift_snapshot': {A: [{'toast_guid': 'p'}], B: [{'toast_guid': 'r'}]},
              'tip_trace': [tip(A, 40, 'Lucia Ferrer', 'Busser', 121.40, 'identidad_pendiente', 'vinculo_no_verificado', 'p'),
                            tip(B, 7, 'Tomas Quiroga', 'Cashier', 84.60, 'identidad_pendiente', 'vinculo_no_verificado', 'r'),
                            tip(B, 2, 'Online Ordering', 'Online Ordering', 25.10, 'cuenta_no_persona', 'cuenta_sistema', None)]}
    return found, result


class Tabla(unittest.TestCase):
    def test_los_tres_casos_reales(self):
        found, result = escenario()
        cases = ux.action_cases(found, result, gm, delivery)
        rows, por_caso, explicados = casos.tabla(found, result, cases, [], LABEL)
        self.assertEqual([(r['Caso'], r['Sucursal'], r['Qué está pendiente']) for r in rows],
                         [('Tomas Quiroga', 'Gaslamp', '21.35 h y $84.60 de propinas'),
                          ('Lucia Ferrer', 'Plaza Bonita', '44.18 h y $121.40 de propinas'),
                          ('Cuenta “Online Ordering”', 'Gaslamp', '$25.10 de propinas')])
        self.assertIn('alta en Gusto no está terminada', rows[0]['Qué hacer'])
        self.assertIn('ponle “busser”', rows[1]['Qué hacer'])
        self.assertIn('Tips Manager', rows[2]['Qué hacer'])
        self.assertEqual(set(por_caso), set(cases))
        self.assertEqual(explicados, set())

    def test_cada_caso_dice_que_partidas_cubre(self):
        # explicados() depende de esto: sin held y tip_rows ningún mensaje se da por explicado.
        found, result = escenario()
        result['held_back'][1]['prima'] = 2
        cases = ux.action_cases(found, result, gm, delivery)
        tomas = cases['person', B, 'r']
        self.assertEqual((tomas['held'], tomas['tip_rows'], tomas['hours'], tomas['tips'], tomas['premium']),
                         (['toast:r'], [(B, 7)], 21.35, 84.60, 2.0))
        self.assertEqual(cases['person', A, 'p']['held'], ['toast:p'])
        self.assertNotIn('held', cases['tip', B, 2])

    def test_bloqueos_que_no_salen_de_un_caso_tienen_fila(self):
        found, result = escenario()
        cases = ux.action_cases(found, result, gm, delivery)
        blockers = [B + ': verificación final de Gusto no disponible o incompleta.', 'Algo que nadie conoce.',
                    'Toast tiene una sucursal sin empresa de Gusto con turnos en el periodo (o no se pudieron leer). x']
        rows, _, explicados = casos.tabla(found, result, cases, blockers, LABEL)
        self.assertEqual(explicados, set())
        extra = rows[3:]
        self.assertEqual([r['Caso'] for r in extra], ['Comprobación de Gusto', 'Control de la app', 'Sucursal sin empresa en Gusto'])
        self.assertEqual(extra[0]['Sucursal'], 'Gaslamp')
        self.assertEqual(extra[1]['Qué hacer'], casos.DESARROLLO)

    def test_falla_al_armar_una_fila_no_tumba_la_tabla(self):
        found, result = escenario()
        cases = ux.action_cases(found, result, gm, delivery)
        roto = {**found, A: (found[A][0], {**found[A][1], 'effective': None}, *found[A][2:])}
        rows, _, _ = casos.tabla(roto, result, cases, [], LABEL)
        self.assertEqual(len(rows), 3)
        self.assertIn(casos.DESARROLLO, [r['Qué hacer'] for r in rows])

    def test_horas_sin_persona_tienen_su_fila(self):
        found, result = escenario()
        result['held_back'].append(dict(clave='toast:fantasma', toast_guid='fantasma', nombre='fantasma', sucursal='Gaslamp Quarter',
                                        horas=3.5, prima=0, tips=0, caso='sin_empleado_asignado'))
        result['held_back'].append(dict(clave='gusto:c-9', toast_guid='', nombre='Varios Registros', sucursal='National City',
                                        horas=2, prima=1, tips=0, caso='id_fuera_de_la_plantilla'))
        found[B][0]['short'] = 'Gaslamp Quarter'; found[A][0]['short'] = 'National City'
        cases = ux.action_cases(found, result, gm, delivery)
        blockers = [casos.M_HORAS, 'Horas o primas pendientes sin identificación de sucursal o persona.']
        rows, _, explicados = casos.tabla(found, result, cases, blockers, LABEL)
        self.assertNotIn(casos.M_HORAS, explicados)
        sueltas = rows[3:]
        self.assertEqual([(r['Caso'], r['Sucursal'], r['Qué está pendiente']) for r in sueltas],
                         [('fantasma', 'Gaslamp', '3.50 h'), ('Varios Registros', 'Plaza Bonita', '2.00 h y 1.00 h de prima de comida')])
        self.assertIn('En Toast, revisa que esos turnos estén asignados a quien los trabajó', sueltas[0]['Qué hacer'])
        self.assertEqual(sueltas[1]['Qué hacer'], 'La app no pudo ligar estas horas a un solo registro de Toast. ' + casos.DESARROLLO)
        # Los dos mensajes ya quedan dichos por esas filas: no salen además como "Control de la app".
        self.assertNotIn('Control de la app', [r['Caso'] for r in rows])

    def test_mensajes_con_accion_fija(self):
        filas = lambda b: casos.filas_de_bloqueo(b, {}, LABEL)
        r = filas('El reporte de tips que se subio como Gaslamp Quarter es de National City: 90% de sus personas ...')
        self.assertEqual((r[0]['Caso'], r[0]['Qué hacer']), ('Reportes de propinas', casos.DOS_REPORTES))
        r = filas('Hay descansos sin clasificar; revisa las reglas antes de exportar.')
        self.assertIn('Pide a Desarrollo que lo clasifique', r[0]['Qué hacer'])
        r = filas(B + ': hay empleados con actividad sin vincular.')
        self.assertEqual((r[0]['Caso'], r[0]['Sucursal']), ('Turnos sin persona', 'Gaslamp'))
        r = filas(A + ': hay turnos en un puesto de Gusto que no es por hora o cuya compensación no se puede verificar. Revisa el puesto en Gusto.')
        self.assertEqual(r[0]['Caso'], 'Puestos de Gusto')
        r = filas('Faltan $5.00 en el cuadre.')
        self.assertEqual((r[0]['Caso'], r[0]['Qué está pendiente'], r[0]['Qué hacer']), ('Control de la app', 'Faltan $5.00 en el cuadre.', casos.DESARROLLO))

    def test_excluido_muestra_sus_horas(self):
        d = data(PERSON)
        d['effective']['employees'] = {'p': {'gusto_employee_id': '', 'excluir': True}}
        found = one(d, hours=4.25)
        result = {'held_back': [], 'tip_trace': [], 'gusto_shift_snapshot': {A: [{'toast_guid': 'p'}]},
                  'excluidos_con_horas': [{'toast_guid': 'p', 'nombre': 'Lucia Ferrer', 'horas': 4.25}]}
        cases = ux.action_cases(found, result, gm, delivery)
        rows, _, _ = casos.tabla(found, result, cases, [], LABEL)
        self.assertEqual((rows[0]['Caso'], rows[0]['Qué está pendiente']), ('Lucia Ferrer', '4.25 h'))
        self.assertIn('excluido', rows[0]['Qué hacer'])

    def test_un_error_inesperado_deja_filas_genericas(self):
        # Es solo presentación: un error raro no tumba la pantalla del operador.
        found, result = escenario()
        cases = ux.action_cases(found, result, gm, delivery)
        with patch.object(casos, 'explicados', side_effect=RuntimeError('raro')):
            rows, por_caso, explicados = casos.tabla(found, result, cases, ['Algo bloquea.'], LABEL)
        self.assertEqual(explicados, set())
        self.assertEqual(len(rows), len(cases) + 1)
        self.assertEqual({r['Qué hacer'] for r in rows}, {casos.DESARROLLO})
        self.assertEqual(rows[-1]['Qué está pendiente'], 'Algo bloquea.')
        self.assertEqual(set(por_caso), set(cases))

    def test_partida_sin_tarjeta_no_repite_las_propinas(self):
        # Las propinas de la partida son las mismas filas del reporte que ya tienen su caso.
        found, result = escenario()
        result['held_back'].append(dict(clave='toast:fant', toast_guid='fant', nombre='Ana Fantasma', sucursal='GQ', horas=5, prima=0,
                                        tips=40, caso='sin_empleado_asignado'))
        result['tip_trace'].append(dict(company=B, row=12, employee='Ana Fantasma', job='Server', cash=0, non_cash=40, gratuity=0, total=40,
                                        status='identidad_pendiente', reason='vinculo_no_verificado', toast_guid='fant', candidates=['fant']))
        cases = ux.action_cases(found, result, gm, delivery)
        rows, _, _ = casos.tabla(found, result, cases, [], LABEL)
        self.assertEqual(sorted((r['Sucursal'], r['Qué está pendiente']) for r in rows if r['Caso'] == 'Ana Fantasma'),
                         [('Gaslamp', '$40.00 de propinas'), ('Gaslamp', '5.00 h')])

    def test_casos_que_se_ven_iguales_no_se_juntan(self):
        found, result = escenario()
        for fila, puesto in ((20, 'Server'), (21, 'Busser')):
            result['tip_trace'].append(dict(company=B, row=fila, employee='Nadia', job=puesto, cash=0, non_cash=20, gratuity=0, total=20,
                                            status='sin_destino', reason='nombre_no_encontrado', toast_guid=None, candidates=[]))
        cases = ux.action_cases(found, result, gm, delivery)
        rows, _, _ = casos.tabla(found, result, cases, ['Genera una vista previa.', 'Genera una vista previa.'], LABEL)
        self.assertEqual(sorted(r['Caso'] for r in rows if r['Caso'].startswith('Nadia')),
                         ['Nadia (fila 20 del reporte)', 'Nadia (fila 21 del reporte)'])
        self.assertEqual([r['Caso'] for r in rows].count('Vista previa'), 1)    # los mensajes iguales sí se juntan

    def test_aviso_bloqueante_no_repite_su_fila(self):
        found, result = escenario()
        cases = ux.action_cases(found, result, gm, delivery)
        al_reves = 'Los dos reportes de tips quedaron AL REVES: el de Gaslamp Quarter es de National City.'
        result['avisos'] = [{'nivel': 'bloquea', 'tipo': 'reportes_al_reves', 'texto': al_reves}]
        rows, _, explicados = casos.tabla(found, result, cases, [al_reves, casos.M_INTEGRIDAD], LABEL)
        self.assertEqual(explicados, {casos.M_INTEGRIDAD})
        self.assertEqual([(r['Caso'], r['Qué hacer']) for r in rows[3:]], [('Reportes de propinas', casos.DOS_REPORTES)])
        # Si un aviso bloqueante no salió con su texto, el mensaje general se queda con su fila.
        result['avisos'].append({'nivel': 'bloquea', 'tipo': 'otro', 'texto': 'Algo grave.'})
        rows, _, explicados = casos.tabla(found, result, cases, [al_reves, casos.M_INTEGRIDAD], LABEL)
        self.assertEqual(explicados, set())
        self.assertEqual([r['Caso'] for r in rows[3:]], ['Reportes de propinas', 'Control de la app'])

    def test_en_desarrollo_no_hay_tarjeta_abajo(self):
        found, result = escenario()
        result['tip_trace'].append(dict(company=B, row=30, employee='Ana', job='Server', cash=0, non_cash=9, gratuity=0, total=9,
                                        status='sin_destino', reason='nombre_ambiguo', toast_guid=None, candidates=['r']))
        found[A][1]['effective']['identity_links'] = {}                    # Lucia sin vincular: "abajo, en este pendiente"
        cases = ux.action_cases(found, result, gm, delivery)
        blockers = ['Los dos reportes de tips quedaron AL REVES: x', 'No se pudo verificar el detalle de partidas pendientes.']
        rows, _, _ = casos.tabla(found, result, cases, blockers, LABEL)
        self.assertTrue(any('abajo, en este pendiente' in r['Qué hacer'].lower() for r in rows))
        for r in rows:
            texto = casos.para_desarrollo(r['Qué hacer'])
            self.assertNotIn('abajo, en este pendiente', texto.lower())
            self.assertNotIn('aquí', texto)
        self.assertIn('En Preparar nómina, pulsa Quitar reporte guardado en los dos reportes', casos.para_desarrollo(casos.DOS_REPORTES))

    def test_tarifa_no_verificable_por_persona(self):
        result = {'gusto_run_audit': {A: {'salary': [
            {'Empleado Toast': 'Ana', 'Puesto Gusto': 'Lead', 'Estado': 'Puesto no horario o unidad no verificable', 'Salaried': False, 'Horas del turno': 5},
            {'Empleado Toast': 'Ana', 'Puesto Gusto': 'Lead', 'Estado': 'Puesto no horario o unidad no verificable', 'Salaried': False, 'Horas del turno': 3},
            {'Empleado Toast': 'Beto', 'Puesto Gusto': 'Lead', 'Estado': 'Puesto no horario o unidad no verificable', 'Salaried': True, 'Horas del turno': 3}]}}}
        b = A + ': hay turnos en un puesto de Gusto que no es por hora o cuya compensación no se puede verificar. Revisa el puesto en Gusto.'
        rows = casos.filas_de_bloqueo(b, result, LABEL)
        self.assertEqual(rows, [{'Caso': 'Ana', 'Sucursal': 'Plaza Bonita', 'Qué está pendiente': '8.00 h',
                                 'Qué hacer': 'En Gusto, el puesto “Lead” no se paga por hora en Gusto. Si debe ser por hora, '
                                              'cámbialo en Gusto; si es asalariado, avisa a Desarrollo, y pulsa Actualizar datos.'}])


class Explicados(unittest.TestCase):
    """Con el motor real: los 7 mensajes del 15 dic salen solo de los 3 casos."""

    def setUp(self):
        self.found, self.result = escenario()
        r = self.result
        # Lo que policy_reasons lee: totales, CSV, identidades y auditoría de turnos.
        r.update(hours_reported='65.53', hours_placed='0', hours_held='65.53', hours_excluded='0', premium_reported='0',
                 premium_placed='0', premium_held='0', tips_reported='231.10', tips_placed='0', by_company={A: [], B: []},
                 confirmed_identities={'p': 'u-k', 'r': 'u-r'})
        snap = {A: [{'toast_guid': 'p', 'hours': 44.18, 'code': None, 'gusto_title': 'busser', 'pending': True, 'identity_verified': False}],
                B: [{'toast_guid': 'r', 'hours': 21.35, 'code': None, 'gusto_title': 'cashier', 'pending': True, 'identity_verified': False}]}
        r['gusto_shift_snapshot'] = snap
        r['gusto_run_audit'] = {c: {'salary': [{'UUID empleado Gusto': None}], 'reports': []} for c in (A, B)}
        self.cases = ux.action_cases(self.found, r, gm, delivery)
        self.blockers = [casos.M_HORAS, casos.M_PROPINAS, casos.M_TOTAL,
                         B + ': hay turnos sin destino laboral verificado en el CSV.',
                         B + ': las horas de uno o más destinos no cuadran con sus turnos de origen.',
                         A + ': hay turnos sin destino laboral verificado en el CSV.',
                         A + ': las horas de uno o más destinos no cuadran con sus turnos de origen.']

    def test_todos_explicados(self):
        self.assertEqual(casos.explicados(self.blockers, self.result, self.cases), set(self.blockers))
        rows, _, _ = casos.tabla(self.found, self.result, self.cases, self.blockers, LABEL)
        self.assertEqual(len(rows), 3)

    def test_sin_casos_nada_esta_explicado(self):
        self.assertEqual(casos.explicados(self.blockers, self.result, {}), set())

    def test_una_partida_sin_pendiente_deja_su_mensaje(self):
        r = self.result
        r['held_back'].append(dict(clave='toast:x', toast_guid='x', horas=2, prima=0, tips=0, caso='registro_nuevo'))
        self.assertNotIn(casos.M_HORAS, casos.explicados(self.blockers, r, self.cases))

    def test_propina_sin_pendiente_deja_sus_mensajes(self):
        r = self.result
        r['tip_trace'].append(dict(company=B, row=30, employee='Nadie', job='Server', cash=0, non_cash=5, gratuity=0, total=5,
                                   status='sin_destino', reason='nombre_no_encontrado', toast_guid=None, candidates=[]))
        explicados = casos.explicados(self.blockers, r, self.cases)
        self.assertNotIn(casos.M_PROPINAS, explicados)
        self.assertNotIn(casos.M_TOTAL, explicados)

    def test_total_distinto_al_pendiente_no_se_explica(self):
        self.result['tips_reported'] = '300.00'
        self.assertNotIn(casos.M_TOTAL, casos.explicados(self.blockers, self.result, self.cases))

    def test_horas_de_otro_destino_no_se_explican(self):
        r = self.result
        r['gusto_shift_snapshot'][A].append({'toast_guid': 'z', 'hours': 3, 'code': 'c-z', 'gusto_title': 'Server', 'pending': False,
                                             'identity_verified': True})
        r['gusto_run_audit'][A]['salary'].append({'UUID empleado Gusto': 'u-z'})
        r['confirmed_identities']['z'] = 'u-z'
        explicados = casos.explicados(self.blockers, r, self.cases)
        self.assertNotIn(A + ': las horas de uno o más destinos no cuadran con sus turnos de origen.', explicados)
        self.assertNotIn(A + ': hay turnos sin destino laboral verificado en el CSV.', explicados)
        self.assertIn(B + ': las horas de uno o más destinos no cuadran con sus turnos de origen.', explicados)

    def test_turno_en_el_csv_de_alguien_con_caso_de_propinas_no_se_explica(self):
        # Zoe tiene un caso solo por una fila de propinas; su turno sí está en el CSV, pero la
        # comprobación de Gusto falla por otra cosa. Resolver sus propinas no lo quitaría.
        r = self.result
        z = gusto('u-z', 'c-z', 'Zoe', 'Vidal', jobs=[dict(uuid='jz', title='Server', payment_unit='Hour', primary=True),
                                                    dict(uuid='jz2', title='Expo', payment_unit='Hour', primary=False)])
        dA = self.found[A][1]
        dA['people'].append({'guid': 'z', 'firstName': 'Zoe', 'lastName': 'Vidal'})
        dA['roster'].append(z); dA['effective']['identity_links']['z'] = 'u-z'
        dA['effective']['employees']['z'] = {'gusto_employee_id': 'c-z'}
        r['tip_trace'].append(dict(company=A, row=50, employee='Zoe Vidal', job='Catering', cash=0, non_cash=5, gratuity=0, total=5,
                                   status='sin_destino', reason='puesto_sin_equivalencia', toast_guid='z', candidates=['z']))
        r['gusto_shift_snapshot'][A].append({'toast_guid': 'z', 'hours': 3, 'code': 'c-z', 'gusto_title': 'Server', 'pending': False,
                                             'identity_verified': False})
        r['gusto_run_audit'][A]['salary'].append({'UUID empleado Gusto': 'u-z'})
        r['confirmed_identities']['z'] = 'u-z'
        renglon = dict.fromkeys(ge.GUSTO_COLUMNS, ''); renglon.update(first_name='Zoe', last_name='Vidal', gusto_employee_id='c-z',
                                                                     title='Server', regular_hours='3')
        r['by_company'][A] = [renglon]
        cases = ux.action_cases(self.found, r, gm, delivery)
        self.assertEqual(cases['person', A, 'z']['held'], [])
        explicados = casos.explicados(self.blockers, r, cases)
        self.assertNotIn(A + ': hay turnos sin destino laboral verificado en el CSV.', explicados)
        self.assertIn(B + ': hay turnos sin destino laboral verificado en el CSV.', explicados)

    def test_excluidos_con_pendiente_se_explican(self):
        r = self.result
        r['excluidos_con_horas'] = [{'toast_guid': 'p', 'horas': 1}]
        r['hours_excluded'] = '1'
        blockers = self.blockers + [casos.M_EXCLUIDOS]
        explicados = casos.explicados(blockers, r, self.cases)
        self.assertIn(casos.M_HORAS, explicados); self.assertIn(casos.M_EXCLUIDOS, explicados)
        r['excluidos_con_horas'] = [{'toast_guid': 'nadie', 'horas': 1}]
        explicados = casos.explicados(blockers, r, self.cases)
        self.assertNotIn(casos.M_HORAS, explicados); self.assertNotIn(casos.M_EXCLUIDOS, explicados)
        # Horas excluidas sin el detalle de quién: no se explica.
        r['excluidos_con_horas'] = []
        self.assertNotIn(casos.M_HORAS, casos.explicados(blockers, r, self.cases))

    def test_mensajes_de_integridad_nunca_se_explican(self):
        otros = ['Propinas y cargos: diferencia sin explicar en el detalle por fila.', 'El motor registró un aviso bloqueante de integridad.',
                 A + ': verificación final de Gusto no disponible o incompleta.', A + ': turnos abiertos.']
        self.assertEqual(casos.explicados(otros, self.result, self.cases), set())


class Pantalla(unittest.TestCase):
    """Las funciones de app.py con Streamlit simulado."""
    SRC = Path(__file__).with_name('app.py').read_text(encoding='utf-8')

    def load(self, names, ns):
        tree = ast.parse(self.SRC)
        for name in names:
            f = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
            exec(compile(ast.Module(body=[f], type_ignores=[]), 'app.py', 'exec'), ns)
        return ns

    def test_tabla_arriba_y_mensajes_tecnicos_aparte(self):
        found, result = escenario()
        st = MagicMock(); S = {}
        st.selectbox.side_effect = lambda label, ids, **kw: ids[0]
        ns = self.load(('pending_table', 'show_case_table', 'compact_pending'),
                       dict(st=st, S=S, ux=ux, gm=gm, delivery=delivery, casos=casos, C=w.COMPANIES, LABEL=LABEL,
                            tp=SimpleNamespace(load_employee_map=lambda: {}), pd=__import__('pandas'),
                            compact_person=Mock(), compact_tip=Mock()))
        ns['compact_pending'](found, result, {}, ('2026-11-28', '2026-12-11'), 'Operadora', [casos.M_HORAS])
        st.subheader.assert_called_once_with('Qué falta para poder descargar')
        frame = st.table.call_args.args[0]
        self.assertEqual(list(frame.columns), list(casos.COLUMNAS))
        self.assertEqual(list(frame['Caso']), ['Tomas Quiroga', 'Lucia Ferrer', 'Cuenta “Online Ordering”'])
        self.assertEqual(frame['Qué está pendiente'][0], '21.35 h y \\$84.60 de propinas')
        st.expander.assert_called_once_with('Mensajes técnicos del control de descarga', expanded=False)
        st.info.assert_called_once()                       # el qué hacer del caso elegido, una sola vez
        ns['compact_person'].assert_called_once()
        self.assertFalse(ns['compact_person'].call_args.kwargs['advice'])


    def test_periodo_procesado_avisa_que_no_se_pago(self):
        found, result = escenario()
        st = MagicMock(); S = {}
        st.selectbox.side_effect = lambda label, ids, **kw: ids[0]
        ns = self.load(('pending_table', 'show_case_table', 'compact_pending'),
                       dict(st=st, S=S, ux=ux, gm=gm, delivery=delivery, casos=casos, C=w.COMPANIES, LABEL=LABEL,
                            tp=SimpleNamespace(load_employee_map=lambda: {}), pd=__import__('pandas'),
                            compact_person=Mock(), compact_tip=Mock()))
        ns['compact_pending'](found, result, {}, ('2026-11-28', '2026-12-11'), 'Operadora', [casos.M_HORAS], processed=True)
        aviso = st.warning.call_args.args[0]
        self.assertIn('Este periodo ya se procesó en Gusto, y esta tabla usa los datos de hoy', aviso)
        # No lo afirma: alguien dado de baja después sale en la tabla aunque sí se le pagó.
        self.assertIn('Antes de pagar algo aparte, revisa en Gusto la nómina de ese periodo', aviso)
        st.reset_mock()
        ns['compact_pending'](found, result, {}, ('2026-11-28', '2026-12-11'), 'Operadora', [casos.M_HORAS])
        st.warning.assert_not_called()

    def test_tarjeta_de_persona_no_contradice_la_tabla(self):
        k = gusto('u-k', 'c-k', 'Lucia', 'Ferrer')
        d = data(PERSON, roster=[k], links={'p': 'u-k'}, codes={'p': 'c-k'})
        found = one(d)
        for advice, llamadas in ((False, 0), (True, 1)):
            st = MagicMock()
            ns = self.load(('compact_person',), dict(st=st, gm=gm, LABEL=LABEL, fmt=str, casos=casos, guided=__import__('payroll_resolution'),
                                                     tp=SimpleNamespace(load_employee_map=lambda: {})))
            ns['compact_person'](A, 'p', found, 'Operadora', job_filter={''}, advice=advice)          # turno sin puesto
            self.assertEqual(st.warning.call_count, llamadas)
            ns['compact_person'](A, 'p', found, 'Operadora', job_filter=set(), advice=advice)
            self.assertEqual(st.info.call_count, llamadas)


if __name__ == '__main__':
    unittest.main()
