import unittest
from copy import deepcopy
from test_gusto_preflight import data, analysis, entry
from test_gusto_mapping import E,T,EMP,EMP2
import payroll_resolution as r
import payroll_workspace as w

class GuidedReview(unittest.TestCase):
    def test_order_across_companies(self):
        q=[('a','x',[dict(category='wages',hours=100,name='X')]),('b','y',[dict(category='identity',hours=10,name='Y')]),('a','z',[dict(category='jobs',hours=30,name='Z')])]
        self.assertEqual([x[1] for x in r.ordered(q)],['y','z','x'])
    def test_recommended_first_without_skipping_identity(self):
        q=[('a','x',[dict(category='identity',hours=100,name='X')]),('b','y',[dict(category='identity',hours=10,name='Y')]),('a','z',[dict(category='jobs',hours=30,name='Z')])]
        self.assertEqual([x[1] for x in r.ordered(q,{('b','y')})],['y','x','z'])
    def test_primary_does_not_double_count(self):
        self.assertEqual(r.primary([dict(category='wages'),dict(category='identity')]),'identity')
    def test_recommendation_requires_explicit_save(self):
        d=data(roster=[{**E,'email':T['email']}],old={}); before=deepcopy(d)
        targets,ranks,options,preferred,invalid=r.identity_options(d,'toast-1',{},analysis(entry()))
        self.assertEqual(preferred,EMP);self.assertEqual(options[0],None);self.assertIn(EMP,targets);self.assertFalse(invalid);self.assertEqual(d,before)
    def test_ambiguous_sources_not_preselected(self):
        d=data(roster=[{**E,'email':T['email']}],people=[T,{**T,'guid':'toast-2'}],old={})
        self.assertIsNone(r.identity_options(d,'toast-1',{},analysis(entry(),{**entry(g='toast-2'),'guid':'other'}))[3])
    def test_blank_title_explained(self):
        e=deepcopy(E);e['jobs'][0]['title']='';e['email']=T['email']; d=data(roster=[e],old={})
        targets,_,_,preferred,invalid=r.identity_options(d,'toast-1',{},analysis(entry()))
        self.assertIn(EMP,targets); self.assertEqual(preferred,EMP); self.assertFalse(invalid)
        self.assertEqual(r.gusto_roles(targets[EMP])[0]['Puesto Gusto'],'Sin título'); self.assertFalse(r.job_options(d,targets[EMP]))
    def test_occupied_target_not_offered(self):
        d=data(people=[T,{**T,'guid':'toast-2'}]); targets,_,_,preferred,invalid=r.identity_options(d,'toast-2',{},analysis(entry(g='toast-2')))
        self.assertNotIn(EMP,targets);self.assertIsNone(preferred);self.assertIn('vinculado',invalid[0][2])
    def test_missing_name_not_guessed(self):
        d=data(old={}); self.assertIsNone(r.identity_options(d,'unknown',{},analysis(entry(g='unknown')))[3])
    def test_tip_actions_do_not_authorize_payment(self):
        self.assertIn('No asignar',r.tip_action('cuenta_sistema')); self.assertIn('no elijas',r.tip_action('nombre_ambiguo'))
    def test_release_gate_unchanged(self):
        self.assertTrue(w.final_reasons({'hours_held':10},complete_csv=True))

if __name__=='__main__': unittest.main()
