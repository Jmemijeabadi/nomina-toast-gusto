"""Identity persistence and payroll eligibility are deliberately independent."""
import unittest
from copy import deepcopy
from pathlib import Path
import gusto_mapping as gm
import gusto_preflight as pf
import gusto_dashboard as dash
import gusto_debug as gd
import gusto_audit_v7 as av
import payroll_resolution as guided
from test_gusto_preflight import analysis,entry,data
from test_gusto_mapping import E,T,J,M,LOC,EMP,EMP2,JOB2,JM,FakeVault
from test_gusto_integration import COMPANY,BONITA,ROW
from gusto_client import GustoError


def saved():
    return gm.apply_decision(gm.empty(),gm.decision('employee','toast-1',EMP,'Identidad verificada'))


def with_rosters(active, historical=(), state=None, people=None, old=None):
    people=[T] if people is None else people
    state=gm.empty() if state is None else state
    d=data(state=state,roster=active,people=people,old={} if old is None else old)
    d['historical']=list(historical)
    d['effective']=gm.effective(LOC,COMPANY,active,people,[J],old or {},JM,[ROW],state,identity_roster=active+list(historical))
    return d

class IdentityCatalog(unittest.TestCase):
    def test_blank_title_identity_is_saved_but_hours_not_authorized(self):
        e=deepcopy(E); e['jobs'][0]['title']=''
        d=with_rosters([e],state=saved()); eff=d['effective']
        self.assertEqual(eff['identity_links']['toast-1'],EMP)
        self.assertEqual(eff['employees']['toast-1']['gusto_employee_id'],'')
        self.assertTrue(eff['employees']['toast-1']['pendiente']);self.assertNotIn('toast-1',eff['verified'])
        self.assertEqual(eff['template'],[])
        p=analysis(entry()); self.assertIn('job_employee_catalog_incomplete',pf.period_issues(d,p)[0]['reasons'])
        summary=dash.summarize(d,p); self.assertEqual(summary['hours']['identity'],0); self.assertEqual(summary['hours']['jobs'],5)
        self.assertEqual(guided.action_for(d,'toast-1',summary['rows'])[0],'Completar perfil en Gusto')
    def test_missing_code_and_empty_jobs_are_selectable(self):
        for e in ({**E,'employee_code':'','email':T['email']},{**E,'jobs':[],'email':T['email']}):
            d=with_rosters([e]); targets,_,_,preferred,_=guided.identity_options(d,'toast-1',{},analysis(entry()))
            self.assertIn(EMP,targets); self.assertEqual(preferred,EMP);self.assertFalse(guided.job_options(d,e))
            held=with_rosters([e],state=saved())['effective'];self.assertEqual(held['identity_links']['toast-1'],EMP);self.assertFalse(held['verified'])
    def test_persist_and_restore_payment_eligibility_without_relink(self):
        e={**E,'jobs':[]}; vault=FakeVault(); store=gm.MappingStore(vault,'production',COMPANY,LOC['guid'])
        store.save(0,[gm.decision('employee','toast-1',EMP,'Identidad verificada')],'Operator'); rev,state=store.read()
        self.assertEqual(rev,1); self.assertEqual(with_rosters([e],state=state)['effective']['identity_links']['toast-1'],EMP)
        fixed=with_rosters([E],state=state)['effective'];self.assertIn('toast-1',fixed['verified']);self.assertEqual(fixed['employees']['toast-1']['gusto_employee_id'],E['employee_code']);self.assertEqual(store.read()[0],1)
    def test_archived_identity_not_payable(self):
        e={**E,'terminated':True,'email':T['email']};d=with_rosters([],historical=[e],state=saved());eff=d['effective']
        self.assertEqual(eff['identity_links']['toast-1'],EMP);self.assertFalse(eff['verified']);self.assertFalse(guided.job_options(d,e))
        self.assertIn(EMP,guided.identity_options(d,'toast-1',{},analysis(entry()))[0])
    def test_missing_uuid_not_accepted_as_identity(self):
        d=with_rosters([],state=saved());self.assertFalse(d['effective']['identity_links'])
    def test_cross_company_identity_rejected(self):
        with self.assertRaises(GustoError): with_rosters([],historical=[{**E,'company_uuid':EMP2}],state=saved())
    def test_saved_incomplete_identity_reserves_uuid(self):
        d=with_rosters([{**E,'jobs':[]}],state=saved(),people=[T,{**T,'guid':'toast-2'}])
        self.assertNotIn(EMP,guided.identity_options(d,'toast-2',{},analysis(entry(g='toast-2')))[0])
    def test_legacy_and_explicit_collision_still_held(self):
        st=gm.apply_decision(gm.empty(),gm.decision('employee','toast-2',EMP,'Reviewed'))
        d=with_rosters([E],state=st,people=[T,{**T,'guid':'toast-2'}],old=M)
        self.assertFalse(d['effective']['identity_links']);self.assertFalse(d['effective']['verified'])
    def test_cross_llc_relationship_keeps_payment_blocked_but_identity_saved(self):
        old={'toast-1':{**M['toast-1'],'person_key':'linked','persona_confirmada':'CONFIRMAR'}}
        d=with_rosters([{**E,'employee_code':'NEW'}],state=saved(),old=old); eff=d['effective']
        self.assertEqual(eff['identity_links']['toast-1'],EMP);self.assertFalse(eff['verified']); self.assertTrue(eff['employees']['toast-1']['pendiente'])
    def test_registered_and_worked_toast_roles(self):
        d=with_rosters([E],people=[{**T,'jobReferences':[{'guid':'other-role'}]}]); d['jobs']+=[{'guid':'other-role','title':'Host'}]
        p=analysis(entry(),{**entry(),'guid':'another','hourlyWage':21});rows=guided.worked_roles(d,p,'toast-1')
        self.assertEqual(sum(r['Horas'] for r in rows),10);self.assertIn('Host',[r['Puesto Toast'] for r in rows]);self.assertEqual(len(rows),3)
    def test_job_options_only_employee_own_template_rows(self):
        e=deepcopy(E); e['jobs'].append({'uuid':JOB2,'title':'Runner','primary':False,'rate':'20','payment_unit':'Hour'})
        d=with_rosters([e],state=saved());opts=guided.job_options(d,e); self.assertIn(JOB2,opts)
        st=gm.apply_decision(saved(),av.binding('toast-1',J['guid'],EMP,JOB2,'Authorized'))
        self.assertEqual(with_rosters([e],state=st)['effective']['individual_jobs'][('toast-1',J['guid'])],'Runner')
        self.assertEqual(with_rosters([E],state=st)['effective']['individual_jobs'][('toast-1',J['guid'])],'')
    def test_debug_identity_distinct_from_payee_and_aliased(self):
        d=with_rosters([{**E,'jobs':[]}],state=saved());c=gd.capture_catalog(d,{})
        r=gd.public_catalog(c,BONITA,gd.Aliases(b'x'*32))['links'][0]
        self.assertTrue(r['identity_confirmed']);self.assertFalse(r['payment_destination_verified']);self.assertIsNone(r['effective_code']);self.assertNotEqual(r['identity_gusto_id'],EMP)
    def test_main_entry_uses_complete_csv_and_compatibility_redirect(self):
        root=Path(__file__).parent; main=(root/'app.py').read_text();alias=(root/'app_expert.py').read_text()
        self.assertIn('def person_panel(',main);self.assertIn('complete_csv=True',main);self.assertIn('guided.job_options(d,linked)',main);self.assertIn("with_name('app.py')",alias)

if __name__=='__main__': unittest.main()
