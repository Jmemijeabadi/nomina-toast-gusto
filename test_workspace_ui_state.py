"""Regression contracts for operator workflow and technical access (offline)."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import ast
import json
import unittest
import workspace_ui_state as ux
import gusto_mapping as gm
import payroll_delivery as delivery
from payroll_workspace import COMPANIES

A,B=COMPANIES
NOW=datetime(2026,12,15,18,tzinfo=timezone.utc)

class DevelopmentAccess(unittest.TestCase):
    def setUp(self):
        # El límite de intentos es de toda la app: cada prueba empieza sin fallos previos.
        ux._ATTEMPTS.update(failures=[],until=None)
    tearDown=setUp
    def test_distinct_password_required(self):
        for secret in ('','  ','operator'):
            s={};self.assertFalse(ux.authenticate(s,secret,secret,'operator',NOW));self.assertFalse(ux.unlocked(s,secret,NOW))
    def test_correct_password_expires_and_reconfiguration_revokes(self):
        s={};self.assertTrue(ux.authenticate(s,'developer','developer','operator',NOW));self.assertTrue(ux.unlocked(s,'developer',NOW));self.assertFalse(ux.unlocked(s,'changed',NOW));self.assertFalse(ux.unlocked(s,'developer',NOW+ux.DEV_TTL));self.assertNotIn('developer',str(s))
    def test_wrong_password_and_lock(self):
        s={};ux.authenticate(s,'developer','developer','operator',NOW);self.assertFalse(ux.authenticate(s,'wrong','developer','operator',NOW));self.assertFalse(ux.unlocked(s,'developer',NOW));ux.authenticate(s,'developer','developer','operator',NOW);ux.lock(s);self.assertFalse(ux.unlocked(s,'developer',NOW))
    def test_password_that_only_differs_in_case_or_spaces_is_not_distinct(self):
        for secret in ('Operator',' operator ','OPERATOR'):
            self.assertFalse(ux.valid_password(secret,'operator'),secret)
        self.assertTrue(ux.valid_password('developer','operator'))
    def test_lockout_after_repeated_failures(self):
        s={}
        for _ in range(ux.MAX_ATTEMPTS): self.assertFalse(ux.authenticate(s,'wrong','developer','operator',NOW))
        self.assertEqual(ux.lockout_scope(s,NOW),'sesion')
        # Ni la contraseña correcta entra mientras dura la espera; después sí.
        self.assertFalse(ux.authenticate(s,'developer','developer','operator',NOW+timedelta(minutes=1)))
        self.assertTrue(ux.authenticate(s,'developer','developer','operator',NOW+ux.LOCKOUT+timedelta(seconds=1)))
        self.assertFalse(ux.locked_out(s,NOW+ux.LOCKOUT+timedelta(seconds=1)));self.assertNotIn('development_failures',s)
    def test_one_session_mistakes_do_not_close_development_for_others(self):
        # Un error de dedo (o varios) solo cierra la sesión de quien se equivoca.
        s={}
        for _ in range(ux.MAX_ATTEMPTS): ux.authenticate(s,'wrong','developer','operator',NOW)
        other={}
        self.assertTrue(ux.locked_out(s,NOW));self.assertIsNone(ux.lockout_scope(other,NOW))
        self.assertTrue(ux.authenticate(other,'developer','developer','operator',NOW))
        # Mientras su sesión espera, sus intentos no cuentan para el límite de la app.
        for _ in range(50): ux.authenticate(s,'wrong','developer','operator',NOW+timedelta(minutes=1))
        self.assertEqual(len(ux._ATTEMPTS['failures']),ux.MAX_ATTEMPTS);self.assertIsNone(ux._ATTEMPTS['until'])
    def test_many_failures_across_sessions_close_development_for_the_app(self):
        # Recargar o Cerrar sesión da otra sesión, pero los fallos suman al límite de la app.
        for i in range(ux.APP_MAX_ATTEMPTS):
            self.assertFalse(ux.authenticate({},'wrong','developer','operator',NOW+timedelta(seconds=i)))
        later=NOW+timedelta(seconds=ux.APP_MAX_ATTEMPTS)
        self.assertEqual(ux.lockout_scope({},later),'app')
        self.assertFalse(ux.authenticate({},'developer','developer','operator',later))
        # Quien ya estaba dentro sigue dentro, y al vencer la espera se puede entrar.
        inside={};ux._ATTEMPTS.update(failures=[],until=None)
        self.assertTrue(ux.authenticate(inside,'developer','developer','operator',NOW))
        for i in range(ux.APP_MAX_ATTEMPTS): ux.authenticate({},'wrong','developer','operator',NOW+timedelta(seconds=i))
        self.assertTrue(ux.unlocked(inside,'developer',later))
        self.assertTrue(ux.authenticate({},'developer','developer','operator',later+ux.APP_LOCKOUT))
    def test_app_limit_is_high_enough_for_mistakes(self):
        # Una sesión que se equivoca y espera no cierra la app antes de 15 fallos.
        self.assertGreaterEqual(ux.APP_MAX_ATTEMPTS,3*ux.MAX_ATTEMPTS)
        self.assertGreaterEqual(ux.APP_LOCKOUT,ux.LOCKOUT)
    def test_limit_windows_and_durations(self):
        # Por sesión la ventana es LOCKOUT: 4 fallos y uno más pasado ese tiempo no cierran.
        s={}
        for _ in range(ux.MAX_ATTEMPTS-1): ux.authenticate(s,'wrong','developer','operator',NOW)
        late=NOW+ux.LOCKOUT+timedelta(minutes=1)
        self.assertFalse(ux.authenticate(s,'wrong','developer','operator',late));self.assertIsNone(ux.lockout_scope(s,late))
        # Para la app la ventana es APP_LOCKOUT: 14 fallos, uno por minuto, y el 15 cierra.
        ux._ATTEMPTS.update(failures=[],until=None)
        for i in range(ux.APP_MAX_ATTEMPTS-1): ux.authenticate({},'wrong','developer','operator',NOW+timedelta(minutes=i))
        last=NOW+timedelta(minutes=ux.APP_MAX_ATTEMPTS-1)
        self.assertIsNone(ux.lockout_scope({},last))
        ux.authenticate({},'wrong','developer','operator',last)
        self.assertEqual(ux.lockout_scope({},last),'app')
        # Y dura APP_LOCKOUT, no LOCKOUT.
        self.assertEqual(ux.lockout_scope({},last+ux.LOCKOUT+timedelta(seconds=1)),'app')
        self.assertIsNone(ux.lockout_scope({},last+ux.APP_LOCKOUT+timedelta(seconds=1)))
    def test_counter_from_an_older_version_does_not_break_login(self):
        # Una sesión viva al actualizar la app puede traer el contador como entero.
        s={'development_failures':3}
        self.assertFalse(ux.authenticate(s,'wrong','developer','operator',NOW));self.assertEqual(s['development_failures'],[NOW])
        self.assertTrue(ux.authenticate({'development_failures':3},'developer','developer','operator',NOW))
    def test_old_failures_expire(self):
        # Cuatro errores de dedo un día y uno al siguiente no bloquean a quien sí la sabe.
        s={}
        for _ in range(ux.MAX_ATTEMPTS-1): ux.authenticate(s,'wrong','developer','operator',NOW)
        later=NOW+timedelta(days=1)
        self.assertFalse(ux.authenticate(s,'wrong','developer','operator',later))
        self.assertFalse(ux.locked_out(s,later));self.assertEqual(ux._ATTEMPTS['failures'],[later])
        self.assertTrue(ux.authenticate(s,'developer','developer','operator',later))
    def test_success_clears_session_failures(self):
        s={}
        for _ in range(ux.MAX_ATTEMPTS-1): ux.authenticate(s,'wrong','developer','operator',NOW)
        self.assertTrue(ux.authenticate(s,'developer','developer','operator',NOW))
        ux.lock(s);self.assertFalse(ux.authenticate(s,'wrong','developer','operator',NOW))
        self.assertFalse(ux.locked_out(s,NOW))
    def test_missing_secrets_message_before_any_query(self):
        source=Path(__file__).with_name('app.py').read_text(encoding='utf-8')
        self.assertIn("('Gusto',gs.configured())",source);self.assertIn("secret('TOAST_CLIENT_SECRET')",source)
        self.assertLess(source.index('if missing_secrets:'),source.index('with st.sidebar:'))
        self.assertLess(source.index('\naccess()\n'),source.index('if missing_secrets:'))
    def test_navigation_guard_before_technical_configuration(self):
        source=Path(__file__).with_name('app.py').read_text(encoding='utf-8'); tree=ast.parse(source)
        self.assertIn("NAV=('Preparar nómina','Empleados','Historial','Desarrollo')",source)
        self.assertIn("if technical:\n    require_development()",source)
        self.assertLess(source.index('    require_development()'),source.index("if page=='Configuración':"))
        self.assertIn('if processed and technical:',source)
        self.assertIn("if technical:\n        with st.expander('Descargar archivos de revisión",source)
        self.assertTrue(any(isinstance(n,ast.FunctionDef) and n.name=='require_development' for n in tree.body))

class ConnectionStatus(unittest.TestCase):
    def test_secret_is_not_connection_proof(self):
        self.assertEqual(ux.connection_status({'APP_PASSWORD':'x'},'Gusto',COMPANIES,NOW),('Sin verificar',None))
    def test_both_companies_must_be_successful_and_current(self):
        s={};ux.record(s,'Gusto',A,True,NOW,'Calendario');self.assertEqual(ux.connection_status(s,'Gusto',COMPANIES,NOW)[0],'Consulta pendiente');ux.record(s,'Gusto',B,True,NOW+timedelta(seconds=1),'Calendario');self.assertEqual(ux.connection_status(s,'Gusto',COMPANIES,NOW+timedelta(seconds=2)),('Conectado',NOW));self.assertEqual(ux.connection_status(s,'Gusto',COMPANIES,NOW+timedelta(minutes=16))[0],'No actualizado')
    def test_failure_does_not_reuse_old_success_as_green(self):
        s={}
        for c in COMPANIES: ux.record(s,'Toast',c,True,NOW,'Turnos',('2026-11-28','2026-12-11'))
        ux.record(s,'Toast',A,False,NOW+timedelta(seconds=1),'Consulta fallida');self.assertEqual(ux.connection_status(s,'Toast',COMPANIES,NOW+timedelta(seconds=2)),('Consulta pendiente',NOW));self.assertEqual(ux.connection_status(s,'Gusto',COMPANIES,NOW)[0],'Sin verificar');json.dumps(ux.public_checks(s))
    def test_connection_ping_is_not_period_refresh(self):
        s={};ux.record(s,'Toast',A,True,NOW,'Turnos',('2026-11-28','2026-12-11'));ux.record(s,'Toast',A,True,NOW+timedelta(minutes=1),'Sucursales');e=s['connection_checks']['Toast'][A];self.assertEqual(e['data_at'],NOW);self.assertNotEqual(e['success'],e['data_at'])

class ActionCases(unittest.TestCase):
    def setUp(self):
        self.d={'people':[{'guid':'p','firstName':'Person'},{'guid':'q','firstName':'Other'}], 'jobs':[{'guid':'j','title':'Expo'}], 'effective':{'identity_links':{'p':'p-id','q':'q-id'},'employees':{'p':{'gusto_employee_id':None},'q':{'gusto_employee_id':'q-code'}}}}
        self.a={'shifts':[{'toast_id':'p','toast_job_id':'j','hours':50},{'toast_id':'q','toast_job_id':'j','hours':20}], 'people':{'p':50,'q':20}}
        self.summary={'rows':[{'person':'q','category':'wages','job':'j'}]}
        self.found={A:(None,self.d,self.a,None,self.summary)}
        self.r={'held_back':[{'toast_guid':'p','horas':50,'prima':0,'tips':136.08}],'gusto_shift_snapshot':{A:[{'toast_guid':'p'},{'toast_guid':'q'}]},'tip_trace':[dict(company=A,row=2,employee='Person',job='Expo',cash=0,non_cash=136.08,gratuity=0,total=136.08,status='identidad_pendiente',reason='vinculo_no_verificado',toast_guid='p',candidates=['p']),dict(company=A,row=3,employee='Online Ordering',job='System',cash=0,non_cash=38.22,gratuity=0,total=38.22,status='cuenta_no_persona',reason='cuenta_sistema',toast_guid=None,candidates=[])]}
    def test_only_pending_actions_not_advisory_wages(self):
        cases=ux.action_cases(self.found,self.r,gm,delivery);self.assertEqual(len(cases),2);p=cases['person',A,'p'];self.assertEqual(p['hours'],50);self.assertEqual(p['tips'],136.08);self.assertIn('Completar perfil',p['label']);self.assertNotIn(('person',A,'q'),cases);self.assertIn(('tip',A,3),cases)
    def test_tip_only_person_still_gets_action(self):
        self.d['effective']['identity_links'].pop('p');self.a['shifts']=[];self.r['held_back']=[];cases=ux.action_cases(self.found,self.r,gm,delivery);self.assertIn('Vincular empleado',cases['person',A,'p']['label'])
    def test_resolved_cases_disappear(self):
        self.r['held_back']=[];self.r['tip_trace']=[];self.assertEqual(ux.action_cases(self.found,self.r,gm,delivery),{})
    def test_open_turn_action(self):
        self.a['shifts'][1].update(open=True,date='2026-12-01');cases=ux.action_cases(self.found,self.r,gm,delivery);self.assertIn(('time',A,'q','2026-12-01'),cases)

class ActualUIFunctions(unittest.TestCase):
    def function(self,name,ns):
        src=Path(__file__).with_name('app.py').read_text(encoding='utf-8'); tree=ast.parse(src)
        f=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name)
        exec(compile(ast.Module(body=[f],type_ignores=[]),'app.py','exec'),ns)
        return ns[name]
    def test_direct_navigation_requires_second_password(self):
        from unittest.mock import Mock, MagicMock
        class Stop(Exception): pass
        st=MagicMock();st.stop.side_effect=Stop;st.form_submit_button.return_value=False;st.button.return_value=False
        s={'expert_access':True,'main_nav':'Desarrollo'}; ns={'S':s,'ux':ux,'st':st,'secret':lambda k:{'DEVELOPMENT_PASSWORD':'developer','APP_PASSWORD':'operator'}[k],'now':lambda:NOW}
        gate=self.function('require_development',ns)
        with self.assertRaises(Stop): gate()
        ux.authenticate(s,'developer','developer','operator',NOW);gate()
        ux.lock(s)
        with self.assertRaises(Stop): gate()
    def test_development_messages_and_who_stays_inside(self):
        from unittest.mock import MagicMock
        class Stop(Exception): pass
        ux._ATTEMPTS.update(failures=[],until=None)
        try:
            st=MagicMock();st.stop.side_effect=Stop;st.form_submit_button.return_value=True;st.button.return_value=False;st.text_input.return_value='wrong'
            ns={'S':{'expert_access':True,'main_nav':'Desarrollo'},'ux':ux,'st':st,'now':lambda:NOW,
                'secret':lambda k:{'DEVELOPMENT_PASSWORD':'developer','APP_PASSWORD':'operator'}[k]}
            gate=self.function('require_development',ns)
            for _ in range(ux.MAX_ATTEMPTS-1):
                with self.assertRaises(Stop): gate()
            self.assertEqual(st.error.call_args[0][0],'Contraseña incorrecta.')
            with self.assertRaises(Stop): gate()
            message=st.error.call_args[0][0]
            self.assertIn('en esta sesión',message);self.assertIn(f'{ux.LOCKOUT.seconds//60} minutos',message)
            # Cerrada para toda la app: el mensaje lo dice y dice cómo liberarla.
            ns['S']={'expert_access':True,'main_nav':'Desarrollo'};ux._ATTEMPTS['until']=NOW+ux.APP_LOCKOUT
            with self.assertRaises(Stop): gate()
            message=st.error.call_args[0][0]
            self.assertIn('toda la app',message);self.assertIn('reinicia la app',message);self.assertIn(f'{ux.APP_LOCKOUT.seconds//60} minutos',message)
            # Quien ya estaba dentro sigue dentro aunque la app esté cerrada.
            ux._ATTEMPTS.update(until=None);inside={'expert_access':True,'main_nav':'Desarrollo'};ns['S']=inside
            self.assertTrue(ux.authenticate(inside,'developer','developer','operator',NOW))
            ux._ATTEMPTS['until']=NOW+ux.APP_LOCKOUT
            self.assertIsNone(gate())
        finally:
            ux._ATTEMPTS.update(failures=[],until=None)
    def test_check_connections_calls_real_read_paths_independently(self):
        from unittest.mock import Mock, MagicMock
        s={'expert_approval':('old','operator')};toast=Mock(); locations=Mock(side_effect=RuntimeError('simulated Toast failure')); calendar=Mock();ui=Mock()
        check=self.function('check_connections',{'S':s,'toast':toast,'toast_locations':locations,'refresh_calendar':calendar,'ui':ui})
        check();calendar.assert_called_once();locations.assert_called_once();ui.record_error.assert_called_once();self.assertNotIn('expert_approval',s)
    def test_unconfigured_toast_location_does_not_stop_the_query(self):
        # 15 dic: una tercera sucursal en Toast tumbó Actualizar datos en las dos empresas.
        from types import SimpleNamespace
        from unittest.mock import Mock
        locs=[{'guid':'g1','toast_name':'Bonita','company':A,'configured':True},{'guid':'g2','toast_name':'Gaslamp','company':B,'configured':True},{'guid':'g3','toast_name':'Sucursal nueva','company':'','configured':False}]
        s={}; tp=SimpleNamespace(resolve_locations=Mock(return_value=locs))
        f=self.function('toast_locations',{'S':s,'tp':tp,'C':COMPANIES,'ux':ux,'now':lambda:NOW})
        self.assertEqual(f(object()),locs)
        self.assertEqual(s['toast_unconfigured_locations'],['Sucursal nueva'])
        self.assertEqual(ux.connection_status(s,'Toast',COMPANIES,NOW)[0],'Conectado')
    def test_shift_read_failure_is_attributed_to_toast_only(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, Mock
        locs=[{'guid':'g1','toast_name':'Bonita','company':A,'configured':True},{'guid':'g2','toast_name':'Gaslamp','company':B,'configured':True}]
        def read_period(t,l,period):
            if l['company']==A: raise RuntimeError('Toast 503')
            return {'people':{},'shifts':[]}
        def stage_failure(t,l):
            if l['company']==B: raise RuntimeError('Neon')
            return {'time':NOW}
        s={}; err=Mock()
        ns={'S':s,'C':COMPANIES,'LABEL':{A:'Bonita',B:'Gaslamp'},'ux':ux,'now':lambda:NOW,'st':MagicMock(),'invalidate':lambda:None,'toast':lambda:object(),
            'tp':SimpleNamespace(set_session_data_dir=lambda d:None),'toast_locations':lambda t:locs,'ui':SimpleNamespace(fetch=stage_failure),
            'pf':SimpleNamespace(read_period=read_period),'gs':SimpleNamespace(connection_identity=lambda:'id'),'error':err}
        for c in COMPANIES: ux.record(s,'Gusto',c,True,NOW,'Calendario')
        self.function('refresh_analysis',ns)(('2026-11-28','2026-12-11'))
        checks=s['connection_checks']
        # Bonita: falló la lectura de turnos (Toast); Gusto ya había respondido.
        self.assertFalse(checks['Toast'][A]['ok']);self.assertTrue(checks['Gusto'][A]['ok'])
        # Gaslamp: falló empleados y puestos (Toast, Gusto o Neon): no se adivina.
        self.assertFalse(checks['Toast'][B]['ok']);self.assertFalse(checks['Gusto'][B]['ok'])
        self.assertEqual(err.call_count,2)
    def test_missing_configured_company_still_stops_the_query(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        s={}; tp=SimpleNamespace(resolve_locations=Mock(return_value=[{'guid':'g1','toast_name':'Bonita','company':A,'configured':True}]))
        f=self.function('toast_locations',{'S':s,'tp':tp,'C':COMPANIES,'ux':ux,'now':lambda:NOW})
        with self.assertRaises(RuntimeError): f(object())
        self.assertEqual(ux.connection_status(s,'Toast',COMPANIES,NOW)[0],'Consulta pendiente')
    def test_last_period_read_does_not_follow_a_different_period_or_ping(self):
        s={};p=('2026-11-28','2026-12-11')
        for c in COMPANIES: ux.record(s,'Toast',c,True,NOW,'Turnos',p)
        ux.record(s,'Toast',B,True,NOW+timedelta(minutes=1),'Sucursales')
        self.assertEqual(ux.period_read_times(s,COMPANIES,p)['Toast'],NOW)
        self.assertIsNone(ux.period_read_times(s,COMPANIES,('2026-12-12','2026-12-25'))['Toast'])
    def test_preview_shows_actual_source_times_not_fake_current_time(self):
        r={'by_company':{A:[],B:[]},'toast_leido_en':NOW,'gusto_run_audit':{A:{'time':NOW.isoformat()},B:{'time':(NOW+timedelta(seconds=1)).isoformat()}}}
        self.assertEqual(ux.run_read_times(r,COMPANIES),{'Toast':NOW,'Gusto':NOW})
        r['gusto_run_audit'][B]['error']='not verified';self.assertIsNone(ux.run_read_times(r,COMPANIES)['Gusto'])
