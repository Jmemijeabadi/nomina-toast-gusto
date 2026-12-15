"""V4 offline synthetic tests; real calculation engine, simulated DB transactions."""
from copy import deepcopy
from datetime import date
import unittest
from cryptography.fernet import Fernet
from gusto_client import GustoError
from gusto_mapping import (suggestions, dynamic_template, effective, decision,
                           apply_decision, empty, MappingStore)
from gusto_vault import Vault
import gusto_export as ge
import toast_payroll as tp
from toast_falso import Escenario
from test_gusto_integration import COMPANY, EMP, JOB, EMPLOYEE, ROW

OTHER='77777777-7777-4777-8777-777777777777'
EMP2='88888888-8888-4888-8888-888888888888'
JOB2='99999999-9999-4999-8999-999999999999'
LOC={'short':'National City','guid':'2bef5cef-4e30-4d2a-860f-d43406a5ff29'}
E={**EMPLOYEE,'jobs':[{**EMPLOYEE['jobs'][0],'primary':True}]}
T={'guid':'toast-1','firstName':'Test','lastName':'Person','email':'test@example.org','deleted':False}
J={'guid':'toast-job-1','title':'Server','deleted':False}
M={'toast-1':{'toast_location':LOC['short'],'gusto_employee_id':'X123AB','pendiente':False,'excluir':False}}
JM={(LOC['short'],'server'):'Server'}

def eff(state=None, roster=None, people=None, jobs=None, old=None, old_jobs=None):
    return effective(LOC,COMPANY, [E] if roster is None else roster,
        [T] if people is None else people, [J] if jobs is None else jobs,
        M if old is None else old, JM if old_jobs is None else old_jobs,[ROW],state or empty())

class MappingTests(unittest.TestCase):
    def test_suggestion_never_assigns(self):
        self.assertTrue(suggestions(T,[E]))
        self.assertTrue(eff(old={})['employees']['toast-1']['pendiente'])
    def test_partial_name_preferred(self):
        e={**E,'first_name':'Legal','last_name':'Person Other','preferred_first_name':'Test'}
        self.assertIn('Nombre parcial',suggestions(T,[e])[0][2])
    def test_legacy_revalidated(self):
        self.assertEqual(eff()['employees']['toast-1']['gusto_employee_id'],'X123AB')
    def test_legacy_changed_name_pending(self):
        self.assertTrue(eff(roster=[{**E,'last_name':'Changed'}])['employees']['toast-1']['pendiente'])
    def test_explicit_uuid_survives_name_difference(self):
        st=apply_decision(empty(),decision('employee','toast-1',EMP,'Verified identity'))
        r=eff(st,roster=[{**E,'first_name':'Legal'}],old={})
        self.assertEqual(r['employees']['toast-1']['gusto_employee_id'],'X123AB')
        self.assertIn('toast-1',r['verified'])
    def test_pending_overrides_legacy(self):
        st=apply_decision(empty(),decision('employee_pending','toast-1','','Review'))
        self.assertTrue(eff(st)['employees']['toast-1']['pendiente'])
    def test_exclusion_requires_reason(self):
        with self.assertRaises(GustoError): decision('employee_exclusion','toast-1','','')
        st=apply_decision(empty(),decision('employee_exclusion','toast-1','','System account'))
        self.assertTrue(eff(st)['employees']['toast-1']['excluir'])
    def test_duplicate_uuid_rejected(self):
        st=apply_decision(empty(),decision('employee','toast-1',EMP,'Verified'))
        with self.assertRaises(GustoError): apply_decision(st,decision('employee','toast-2',EMP,'Verified'))
    def test_duplicate_legacy_destination_held(self):
        r=eff(people=[T,{**T,'guid':'toast-2'}],old={**M,'toast-2':M['toast-1']})
        self.assertTrue(all(x['pendiente'] for x in r['employees'].values()))
    def test_inactive_destination_held(self):
        st=apply_decision(empty(),decision('employee','toast-1',EMP,'Verified'))
        self.assertTrue(eff(st,roster=[{**E,'terminated':True}])['employees']['toast-1']['pendiente'])
    def test_cross_company_catalog_rejected(self):
        with self.assertRaises(GustoError): dynamic_template([{**E,'company_uuid':OTHER}],COMPANY)
    def test_cross_location_legacy_rejected(self):
        with self.assertRaises(GustoError): eff(old={'toast-1':{**M['toast-1'],'toast_location':'Other'}})
    def test_joint_employer_key_not_changed_silently(self):
        st=apply_decision(empty(),decision('employee','toast-1',EMP,'Verified'))
        self.assertTrue(eff(st,roster=[{**E,'employee_code':'NEW'}],old={'toast-1':{**M['toast-1'],'person_key':'person','persona_confirmada':'CONFIRMAR'}})['employees']['toast-1']['pendiente'])
    def test_dynamic_template_primary_and_secondary(self):
        e=deepcopy(E);e['jobs'].append({'uuid':JOB2,'title':'Host','primary':False})
        rows,issues=dynamic_template([e],COMPANY)
        self.assertEqual([r['title'] for r in rows],['Server (Primary)','Host'])
        self.assertFalse(issues);self.assertEqual(set(rows[0]),set(ge.GUSTO_COLUMNS))
        self.assertEqual(rows[0]['regular_hours'],'')
    def test_missing_title_or_duplicate_primary_held(self):
        for j in ({'uuid':JOB2,'title':'','primary':False},{'uuid':JOB2,'title':'Host','primary':True},{'uuid':JOB2,'title':'server','primary':False}):
            e=deepcopy(E);e['jobs'].append(j)
            self.assertFalse(dynamic_template([e],COMPANY)[0])
    def test_duplicate_employee_code_held(self):
        self.assertFalse(dynamic_template([E,{**E,'uuid':EMP2}],COMPANY)[0])
    def test_unmapped_job_not_inferred(self):
        self.assertFalse(eff(old_jobs={})['jobs'])
    def test_explicit_job_mapping(self):
        st=apply_decision(empty(),decision('job','toast-job-1','Server','Verified'))
        self.assertEqual(eff(st,old_jobs={})['jobs'],JM)
    def test_pending_job_overrides(self):
        st=apply_decision(empty(),decision('job_pending','toast-job-1','','Review'))
        self.assertFalse(eff(st)['jobs'])
    def test_duplicate_toast_titles_held(self):
        self.assertFalse(eff(jobs=[J,{**J,'guid':'second'}])['jobs'])

class Cursor:
    def __init__(self,db): self.db=db; self.result=None
    def __enter__(self): return self
    def __exit__(self,*a): pass
    def execute(self,q,p):
        if 'INSERT INTO public.payroll_mapping_state' in q:
            self.db.rows.setdefault(p[:3],(0,p[3]))
        elif 'SELECT revision,ciphertext' in q: self.result=self.db.rows.get(p)
        elif 'UPDATE public.payroll_mapping_state' in q: self.db.rows[p[2:]]=(p[0],p[1])
        elif 'INSERT INTO public.payroll_mapping_audit' in q: self.db.audit.setdefault(p[:3],[]).append((p[3],'now',p[4]))
        elif 'SELECT revision,created_at' in q: self.result=self.db.audit.get(p,[])
        else: raise AssertionError('Unexpected SQL')
    def fetchone(self): return self.result
    def fetchall(self): return self.result
class Connection:
    def __init__(self,db): self.db=db
    def __enter__(self): self.before=deepcopy((self.db.rows,self.db.audit)); return self
    def __exit__(self,t,*a):
        if t: self.db.rows,self.db.audit=self.before
    def cursor(self): return Cursor(self.db)
class FakeVault(Vault):
    def __init__(self):
        super().__init__('fake',Fernet.generate_key().decode()); self.rows={};self.audit={}
    def connect(self): return Connection(self)
class StoreTests(unittest.TestCase):
    def setUp(self):
        self.v=FakeVault();self.s=MappingStore(self.v,'production',COMPANY,LOC['guid'])
        self.d=decision('employee','toast-1',EMP,'Verified')
    def test_persistence_across_instances(self):
        self.assertEqual(self.s.read(),(0,empty()))
        self.assertEqual(self.s.save(0,[self.d],'Operator'),1)
        s=MappingStore(self.v,'production',COMPANY,LOC['guid'])
        self.assertEqual(s.read(),(1,apply_decision(empty(),self.d)))
        self.assertNotIn(EMP.encode(),self.v.rows[s.scope][1])
        self.assertEqual(s.history()[0]['Revisión'],1)
    def test_revision_conflict(self):
        self.s.save(0,[self.d],'Operator')
        with self.assertRaises(GustoError): self.s.save(0,[self.d],'Other')
        self.assertEqual(self.s.read()[0],1)
    def test_scope_enforced(self):
        self.s.save(0,[self.d],'Operator')
        s=MappingStore(self.v,'production',OTHER,LOC['guid'])
        self.assertEqual(s.read(),(0,empty()))
        with self.assertRaises(GustoError): s.unseal(self.v.rows[self.s.scope][1])
    def test_no_operator_no_save(self):
        with self.assertRaises(GustoError): self.s.save(0,[self.d],'')
        self.assertEqual(self.s.read()[0],0)
    def test_tamper(self):
        self.s.save(0,[self.d],'Operator')
        n,b=self.v.rows[self.s.scope];self.v.rows[self.s.scope]=(n,b[:-10])
        with self.assertRaises(GustoError): self.s.read()

class EngineTests(unittest.TestCase):
    def setUp(self):
        self.esc=Escenario();self.addCleanup(self.esc.limpiar)
        self.g=self.esc.empleado('National City','Person','Test',en_el_mapeo=False,job='Server')
        self.esc.turno(self.g,'2026-09-07',horas=8.0,job='Server',con_meal=True)
    def run_engine(self,confirm=True,job=True,exclude=False,mapped_title="Server"):
        with self.esc.configuracion() as c:
            locs=tp.resolve_locations(c); loc=next(x for x in locs if x['short']=='National City')
            st=empty()
            if confirm: st=apply_decision(st,decision('employee_exclusion' if exclude else 'employee',self.g,'' if exclude else EMP,'Reviewed'))
            if job:
                j=c.get_jobs(loc['guid'])[0]
                st=apply_decision(st,decision('job',j['guid'],'Server','Reviewed'))
            e=effective(loc,COMPANY,[E],c.get_employees(loc['guid']),c.get_jobs(loc['guid']),{}, {},[],st)
            snap={**e,'templates':{x['company']:e['template'] if x['guid']==loc['guid'] else [] for x in locs}}
            if job and mapped_title != 'Server':
                # Global equivalence exists, but this worker has only Server.
                snap['jobs'][(loc['short'], ge.norm('Server'))] = mapped_title
            return ge.build(c,date(2026,9,5),date(2026,9,18),{},mapping_snapshot=snap)
    def test_new_employee_without_static_template_paid_after_confirmation(self):
        r=self.run_engine(); self.assertAlmostEqual(r['hours_placed'],8.0); self.assertAlmostEqual(r['hours_held'],0)
        self.assertTrue(any(x['gusto_employee_id']=='X123AB' for rs in r['by_company'].values() for x in rs))
    def test_managed_reassignment_does_not_shadow_job_resolver(self):
        r=self.run_engine(mapped_title='Host')
        self.assertAlmostEqual(r['hours_placed'],8.0)
        self.assertAlmostEqual(r['hours_held'],0.0)
        self.assertTrue(any(a['tipo']=='job_pagado_distinto' for a in r['avisos']))
        snapshots=[x for rows in r['gusto_shift_snapshot'].values() for x in rows]
        self.assertTrue(snapshots)
        self.assertEqual(snapshots[0]['gusto_title'],'Host')
        self.assertTrue(any(x['gusto_employee_id']=='X123AB' and float(x['regular_hours'] or 0)==8.0
                            for rs in r['by_company'].values() for x in rs))
    def test_no_confirmation_holds_hours(self):
        r=self.run_engine(confirm=False); self.assertAlmostEqual(r['hours_placed'],0); self.assertAlmostEqual(r['hours_held'],8)
    def test_no_job_confirmation_holds_hours_even_one_job(self):
        r=self.run_engine(job=False); self.assertAlmostEqual(r['hours_placed'],0); self.assertAlmostEqual(r['hours_held'],8)
    def test_excluded_with_hours_visible(self):
        r=self.run_engine(exclude=True); self.assertTrue(r['excluidos_con_horas'])

if __name__=='__main__': unittest.main()
