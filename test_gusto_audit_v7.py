import unittest
from copy import deepcopy
import gusto_audit_v7 as av
import gusto_mapping as gm
import gusto_preflight as pf
from test_gusto_preflight import analysis, entry, data
from test_gusto_mapping import E, EMP, JOB, EMP2, eff

class AuditV7(unittest.TestCase):
    def test_binding_is_individual(self):
        state=gm.apply_decision(gm.empty(),av.binding('toast-1','toast-job-1',EMP,JOB,'Reviewed'))
        individual=eff(state)['individual_jobs']
        self.assertEqual(individual[('toast-1','toast-job-1')],E['jobs'][0]['title'])
        self.assertEqual(av.resolve(individual,{},'toast-2','toast-job-1','loc','Server'),'')
    def test_wrong_employee_invalidates(self):
        state=gm.apply_decision(gm.empty(),av.binding('toast-1','toast-job-1',EMP2,JOB,'Reviewed'))
        self.assertEqual(eff(state)['individual_jobs'][('toast-1','toast-job-1')],'')
    def test_pending_does_not_fall_back(self):
        state=gm.apply_decision(gm.empty(),gm.decision('individual_job_pending',av.key('toast-1','toast-job-1'),'','Review'))
        self.assertEqual(av.resolve(eff(state)['individual_jobs'],{('loc','server'):'Server'},'toast-1','toast-job-1','loc','Server'),'')
    def test_salary_detected_before_run(self):
        e=deepcopy(E); e['jobs'][0].update(current_compensation_uuid='comp',compensations=[{'uuid':'comp','rate':'20.00','effective_date':'2026-10-03','payment_unit':'Hour'}])
        rows=av.salary_audit(data(roster=[e]),analysis({**entry(),'hourlyWage':1}))
        self.assertEqual(rows[0]['Estado'],'Diferencia salarial')
        self.assertEqual(av.grouped_rates(rows)[0]['Horas del turno'],5)
    def test_individual_resolves_preflight(self):
        d=data();d['effective']['job_status'][0]['Destino']='Unknown';d['effective']['individual_jobs']={('toast-1','toast-job-1'):E['jobs'][0]['title']}
        self.assertEqual(pf.period_issues(d,analysis(entry())),[])
    def test_tip_destination(self):
        self.assertEqual(av.tip_destination({('e','j'):'Host'},{},{('loc','j'):('loc','Server')},'e','loc','Server'),'Host')
    def test_held_blocks(self):
        for k in ('hours_held','premium_held','hours_excluded'):
            self.assertTrue(av.final_blockers({k:1},False))
        self.assertTrue(av.final_blockers({'tips_no_persona':{'x':1}},False))
        self.assertTrue(av.final_blockers({'tips_held':{'x':1}},False))
    def test_missing_final_audit_blocks(self):
        self.assertTrue(av.final_blockers({'by_company':{'c':[]}},True))
    def test_mismatch_blocks(self):
        r={'by_company':{'c':[]},'gusto_shift_snapshot':{'c':[{}]},'gusto_run_audit':{'c':{'salary':[{'Estado':'Diferencia salarial','Horas del turno':5}]}}}
        self.assertTrue(av.final_blockers(r,True))
        r['gusto_run_audit']['c']['salary'][0]['Estado']='OK'
        self.assertFalse(av.final_blockers(r,True))
if __name__=='__main__': unittest.main()
