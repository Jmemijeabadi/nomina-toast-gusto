"""Synthetic V5 tests: queue, one-click decision effect, pseudonymized report."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import unittest
import gusto_mapping as gm
import gusto_debug as gd
from test_gusto_mapping import eff, E, T, J, M, LOC, EMP, EMP2, JOB, JM
from test_gusto_integration import COMPANY, BONITA, ROW


def data(state=None, roster=None, people=None, old=None):
    state=state or gm.empty(); roster=[E] if roster is None else roster
    people=[T] if people is None else people; old=M if old is None else old
    return dict(scope=('production',COMPANY,LOC['guid']),revision=3,time=datetime.now(timezone.utc),state=state,
        roster=roster,people=people,jobs=[J],effective=eff(state,roster,people,old=old))


class QueueTests(unittest.TestCase):
    def test_confirmed_existing_link_is_hidden_and_verified(self):
        d=data(); self.assertEqual(gm.employee_queue(d),[])
        self.assertIn('toast-1',d['effective']['verified'])
        self.assertEqual(len(gm.employee_queue(d,only_pending=False)),1)
    def test_new_candidate_is_not_a_link_until_confirmed(self):
        d=data(old={}); self.assertEqual(len(gm.employee_queue(d)),1)
        self.assertEqual(d['effective']['employees']['toast-1']['gusto_employee_id'],'')
        st=gm.apply_decision(gm.empty(),gm.decision('employee','toast-1',EMP,'Reviewed'))
        d=data(st,old={}); self.assertEqual(gm.employee_queue(d),[])
        self.assertEqual(d['effective']['employees']['toast-1']['gusto_employee_id'],'X123AB')
    def test_prioritize_hours_and_exclude_deleted_without_hours(self):
        people=[T,{**T,'guid':'toast-2','firstName':'Another'}, {**T,'guid':'toast-3','deleted':True}]
        d=data(people=people,old={})
        self.assertEqual([r['GUID Toast'] for r in gm.employee_queue(d,{'toast-1':10,'toast-2':20})],['toast-2','toast-1'])
        self.assertEqual(gm.employee_queue(d,{'toast-3':40})[0]['GUID Toast'],'toast-3')
    def test_worked_exclusion_is_reviewed(self):
        st=gm.apply_decision(gm.empty(),gm.decision('employee_exclusion','toast-1','','Not person'))
        d=data(st,old={}); self.assertFalse(gm.employee_queue(d,{}))
        self.assertTrue(gm.employee_queue(d,{'toast-1':2})[0]['needs_review'])
    def test_unknown_work_is_not_zero(self):
        d=data(old={}); self.assertIsNone(gm.employee_queue(d)[0]['hours'])
        self.assertEqual(gm.employee_queue(d,{})[0]['hours'],0)
    def test_preselection_requires_evidence_and_no_tie(self):
        self.assertIsNone(gm.preferred_candidate([(100,EMP,'Código del mapa')]))
        self.assertIsNone(gm.preferred_candidate([(40,EMP,'Nombre normalizado coincide')]))
        s=[(120,EMP,'Correo coincide, Nombre normalizado coincide')]
        self.assertEqual(gm.preferred_candidate(s),EMP)
        self.assertIsNone(gm.preferred_candidate(s+[(120,EMP2,s[0][2])]))
    def test_stale_legacy_record_not_auto_linked(self):
        self.assertTrue(data(people=[])['effective']['employees']['toast-1']['pendiente'])
    def test_wrong_name_without_old_toast_name_not_auto_linked(self):
        self.assertTrue(data(people=[{**T,'firstName':'Different'}])['effective']['employees']['toast-1']['pendiente'])


class DebugTests(unittest.TestCase):
    def setUp(self):
        e=deepcopy(E); e.update(email='private@example.com',phone='6199990000',ssn='SENSITIVE_SSN',date_of_birth='PRIVATE_DOB',garnishments=['SECRET_GARNISHMENT'])
        t={**T,'email':'private@example.com','private':'SECRET_TOAST'}
        self.d=data(roster=[e],people=[t],old={})
        self.c=gd.capture_catalog(self.d,{})
        self.run={'version':'test','by_company':{BONITA:[{**ROW,'first_name':'PRIVATE_NAME','personal_note':'PRIVATE_NOTE'}]},
          'gusto_shift_snapshot':{BONITA:[{'toast_guid':'toast-1','job_guid':'toast-job-1','code':'X123AB','date':'2026-12-01','employee':'PRIVATE_NAME','toast_title':'Server','gusto_title':'Server','hours':5,'rate':'20.00','pending':True}]},
          'held_back':[{'toast_guid':'toast-1','sucursal':'National City','nombre':'PRIVATE_NAME','caso':'horas_sin_destino','detalle':'PRIVATE_NOTE','horas':5}],
          'gusto_run_audit':{BONITA:{'salary':[{'Empleado Toast':'PRIVATE_NAME','Código':'X123AB','Fecha':'2026-12-01','Tarifa Toast':'20','Tarifa Gusto':'21','Diferencia USD/h':'1','Estado':'Diferencia salarial'}]}},
          'problems':['PRIVATE_NAME'], 'avisos':[{'nivel':'accion','tipo':'retenido_sin_alta','texto':'PRIVATE_NAME'}], 'tips_held':{'PRIVATE_NAME':12}}
    def test_report_joins_catalog_shift_and_export_without_raw_identifiers(self):
        key=b'a'*32
        r=gd.report({BONITA:self.c},self.run,('2026-11-28','2026-12-11'),alias_key=key)
        c=r['catalogs'][BONITA]; p=r['run']['companies'][BONITA]; link=c['links'][0]
        self.assertEqual(link['toast_id'],p['shifts'][0]['toast_id'])
        self.assertEqual(link['toast_id'],r['run']['held'][0]['toast_id'])
        self.assertEqual(c['roster'][0]['code'],p['export_rows'][0]['code'])
        self.assertEqual(link['candidates'][0]['gusto_id'],c['roster'][0]['gusto_id'])
        self.assertEqual(link['toast_id'],gd.Aliases(key).id(BONITA,'toast','toast-1'))
        self.assertEqual(r['run']['tips_held_total'],'12')
        self.assertEqual(p['salary_audit'][0]['difference'],'1')
    def test_no_sensitive_data_or_raw_ids(self):
        s=gd.dumps({BONITA:self.c},self.run,alias_key=b'a'*32)
        for value in ('private@example.com','6199990000','SENSITIVE_SSN','PRIVATE_DOB','SECRET_GARNISHMENT','SECRET_TOAST','PRIVATE_NAME','PRIVATE_NOTE','toast-1','toast-job-1',EMP,JOB,COMPANY,'X123AB','Test Person'):
            self.assertNotIn(value,s)
        self.assertEqual(json.loads(s)['schema'],gd.SCHEMA)
    def test_scope_and_session_aliases(self):
        a=gd.Aliases(b'a'*32); b=gd.Aliases(b'b'*32)
        self.assertNotEqual(a.id(BONITA,'code','x'),a.id('gaslamp','code','x'))
        self.assertNotEqual(a.id(BONITA,'code','x'),b.id(BONITA,'code','x'))
    def test_error_without_raw_secrets(self):
        try: raise RuntimeError('postgresql://user:secret@example.com TLS')
        except Exception as e: error=gd.safe_error(e)
        s=gd.dumps({},errors={'catalog:'+BONITA:error})
        self.assertIn('database_tls',s); self.assertNotIn('secret@example.com',s)
    def test_empty_or_stale_run(self):
        self.assertNotIn('run',gd.report({}))
        r=gd.report({},self.run,('2026-12-12','2026-12-25'),stale=True,run_period=('2026-11-28','2026-12-11'))
        self.assertTrue(r['stale_run']);self.assertEqual(r['run']['period'][1],'2026-12-11')
    def test_missing_salary_is_not_success(self):
        r=gd.report({},dict(self.run,gusto_run_audit={BONITA:{'error':'PRIVATE_NOTE'}}))
        self.assertTrue(r['run']['companies'][BONITA]['audit_error'])
        self.assertFalse(r['run']['companies'][BONITA]['audit_available'])

if __name__=='__main__': unittest.main()
