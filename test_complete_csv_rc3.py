"""Complete CSV delivery, independent of legacy manual capture. Offline fixtures."""
import csv
import io
from datetime import date
from copy import deepcopy
import unittest
import gusto_export as ge
import gusto_debug as gd
import payroll_workspace as w
import toast_payroll as tp
import test_payroll_workspace as fixtures
from toast_falso import Escenario
from test_payroll import BONITA, GASLAMP

class CompleteCSV(unittest.TestCase):
    def setUp(self):
        self.esc=Escenario(); self.addCleanup(self.esc.limpiar)
        self.b=self.esc.empleado('National City','Example','Ana',gusto_id='PB123',job='Server')
        self.g=self.esc.empleado('Gaslamp Quarter','Other','Berta',gusto_id='GL123',job='Prep')
        self.esc.turno(self.b,'2026-09-21',horas=8,job='Server')
        self.esc.turno(self.g,'2026-09-21',horas=8,job='Prep')
        self.reports={BONITA:[dict(employee='Ana Example',job='Server',hours=8,cash=20,non_cash=100,gratuity=30)],GASLAMP:[dict(employee='Berta Other',job='Prep',hours=8,cash=0,non_cash=50,gratuity=0)]}
    def run_engine(self,complete):
        with self.esc.configuracion() as client:
            snap=dict(employees=tp.load_employee_map(),jobs=ge.load_job_map(),individual_jobs={},templates=self.esc._templates,verified={self.g,self.b})
            return ge.build(client,date(2026,9,19),date(2026,10,2),self.reports,mapping_snapshot=snap,complete_csv=complete)
    def test_all_money_on_original_components(self):
        r=self.run_engine(True); self.assertEqual(r['tip_delivery'],'csv_completo'); self.assertEqual(r['tips_placed'],200); self.assertEqual(r['tips_a_mano'],0); self.assertEqual(r['tips_a_mano_por_renglon'],[])
        b=next(x for x in r['by_company'][BONITA] if x['gusto_employee_id']=='PB123')
        self.assertEqual(tuple(float(b[k]) for k in ('cash_tips','paycheck_tips','custom_earning_distributed_service_charges')),(20,100,30)); self.assertEqual(w.output_reasons(r),[]); self.assertEqual(w.tip_trace_reasons(r),[])
        self.assertTrue(all(x['status']=='csv' for x in r['tip_trace']))
    def test_hours_and_premiums_unchanged(self):
        a,b=self.run_engine(False),self.run_engine(True)
        for k in ('hours_reported','hours_placed','hours_held','premium_reported','premium_placed','premium_held','gusto_shift_snapshot'):
            self.assertEqual(a[k],b[k])
        for c in a['by_company']:
            for x,y in zip(a['by_company'][c],b['by_company'][c]):
                for k in ('regular_hours','overtime_hours','double_overtime_hours','missed_break_hours','custom_earning_meal_break_violation'):
                    self.assertEqual(x[k],y[k])
        self.assertEqual(a['tips_a_mano'],150); self.assertEqual(b['tips_placed'],a['tips_placed']+a['tips_a_mano'])
    def test_exact_template_headers(self):
        r=self.run_engine(True)
        for c,f in [(BONITA,'gusto_template_bonita.csv'),(GASLAMP,'gusto_template_gaslamp.csv')]:
            with open(f,encoding='utf-8-sig',newline='') as stream: expected=next(csv.reader(stream))
            self.assertEqual(next(csv.reader(io.StringIO(ge.csv_de_gusto(r['by_company'][c])))),expected)
    def test_duplicate_manual_money_rejected(self):
        r=self.run_engine(True); r['tips_a_mano_por_renglon']=self.run_engine(False)['tips_a_mano_por_renglon']; self.assertTrue(w.output_reasons(r)); self.assertTrue(w.tip_trace_reasons(r))
    def test_component_mismatch_rejected(self):
        r=self.run_engine(True); b=r['by_company'][BONITA][0]; b['cash_tips']='21'; b['paycheck_tips']='99'; self.assertTrue(w.tip_trace_reasons(r))
    def test_full_release_gate(self):
        r=fixtures.result(); self.assertTrue(fixtures.release(result=r,complete_csv=True)); r['tip_delivery']='csv_completo'; r['by_company'][fixtures.A][0]['paycheck_tips']='10'; r['tips_a_mano_por_renglon']=[]; r['tips_a_mano']=0; r['tips_placed']=20
        r['tip_trace']=[dict(company=c,row=2,cash=0,non_cash=10,gratuity=0,total=10,status='csv',code=code,title='Server (Primary)') for c,code in [(fixtures.A,'a'),(fixtures.B,'b')]]
        self.assertEqual(fixtures.release(result=r,complete_csv=True),[])
        r['tip_trace']=[]; self.assertTrue(fixtures.release(result=r,complete_csv=True))
    def test_unresolved_money_still_blocks(self):
        r=self.run_engine(True); r['tip_trace'][0]['status']='identidad_pendiente'; self.assertTrue(w.final_reasons(r,complete_csv=True))
    def test_policy_in_debug_and_signature(self):
        r=self.run_engine(True); self.assertEqual(gd.report({},r,alias_key=b'x'*32)['run']['tip_delivery'],'csv_completo'); signature=w.content_signature(r); r['tip_delivery']='legacy'; self.assertNotEqual(signature,w.content_signature(r))
if __name__=='__main__': unittest.main()
