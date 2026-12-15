"""Regression of the managed tip route; only synthetic employees and no API calls."""
from copy import deepcopy
import unittest
from datetime import date
import gusto_export as ge
import gusto_audit_v7 as av
import gusto_debug as gd
import payroll_workspace as w
import toast_payroll as tp
from toast_falso import Escenario
from test_payroll import reporte_de_tips, GASLAMP, BONITA

class TipTrace(unittest.TestCase):
    def setUp(self):
        self.esc=Escenario();self.addCleanup(self.esc.limpiar)
        self.active=self.esc.empleado('Gaslamp Quarter','Example','Ana',gusto_id='EX123')
        self.archived=self.esc.empleado('Gaslamp Quarter','Example','Ana',borrado=True,en_el_mapeo=False)
        self.esc.turno(self.active,'2026-09-21',horas=8)
        self.esc.empleado('National City','Other','Berta',gusto_id='EX456')
        self.rows={GASLAMP:reporte_de_tips(('Ana Example','Taquero',100)),BONITA:reporte_de_tips(('Berta Other','Taquero',10))}
    def run_engine(self, verified=True, job=True):
        with self.esc.configuracion() as client:
            snap=dict(employees=tp.load_employee_map(),jobs=ge.load_job_map() if job else {},individual_jobs={},templates=self.esc._templates,verified={self.active} if verified else set())
            for k in snap['employees']:
                if snap['employees'][k].get('gusto_employee_id')=='EX456':snap['verified'].add(k)
            return ge.build(client,date(2026,9,19),date(2026,10,2),self.rows,mapping_snapshot=snap)
    def gas(self,r):return next(x for x in r['tip_trace'] if x['company']==GASLAMP)
    def test_archived_no_activity_verified_exact_hours(self):
        r=self.run_engine();t=self.gas(r);self.assertEqual(t['status'],'csv');self.assertEqual(t['reason'],'nombre_legal_y_horas_puesto');self.assertEqual(t['toast_guid'],self.active);self.assertEqual(r['tips_placed'],100)
        self.assertEqual(t['total'],100)
    def test_archived_with_activity_is_not_guessed(self):
        self.esc.turno(self.archived,'2026-09-21',horas=4)
        r=self.run_engine();self.assertEqual(self.gas(r)['reason'],'nombre_ambiguo');self.assertEqual(r['tips_placed'],0);self.assertTrue(av.final_blockers(r,True))
    def test_hours_mismatch_not_guessed(self):
        self.rows[GASLAMP][0]['hours']=7
        r=self.run_engine();self.assertEqual(self.gas(r)['status'],'sin_destino');self.assertEqual(r['tips_placed'],0)
    def test_unverified_duplicate_not_guessed(self):
        r=self.run_engine(verified=False);self.assertEqual(self.gas(r)['status'],'sin_destino');self.assertEqual(r['tips_placed'],0)
    def test_no_job_not_guessed(self):
        r=self.run_engine(job=False);self.assertEqual(self.gas(r)['reason'],'puesto_sin_equivalencia');self.assertEqual(r['tips_placed'],0)
    def test_zero_hours_or_signed_adjustment_not_guessed(self):
        self.rows[GASLAMP][0]['hours']=0;self.assertEqual(self.gas(self.run_engine())['status'],'sin_destino')
        self.rows[GASLAMP][0].update(hours=8,non_cash=-100);self.assertEqual(self.gas(self.run_engine())['status'],'sin_destino')
    def test_trace_privacy(self):
        r=self.run_engine();d=gd.report({},r,alias_key=b'x'*32)['run']['tip_trace'];t=next(x for x in d if x['company']==GASLAMP)
        self.assertEqual(t['toast_id'],gd.Aliases(b'x'*32).id(GASLAMP,'toast',self.active));self.assertNotIn('Ana Example',str(d));self.assertNotIn('EX123',str(d));self.assertEqual(t['amounts']['total'],'100.0')
    def test_trace_matches_actual_destinations(self):
        r=self.run_engine(); self.assertEqual(w.tip_trace_reasons(r),[])
        row=next(x for x in r['by_company'][GASLAMP] if x['gusto_employee_id']=='EX123')
        row['paycheck_tips']='90';row['cash_tips']='10'
        self.assertTrue(w.tip_trace_reasons(r))
    def test_trace_missing_source_or_duplicate_row(self):
        r=self.run_engine(); r['tip_trace'].append(deepcopy(r['tip_trace'][0]));self.assertTrue(w.tip_trace_reasons(r))
        r=self.run_engine();r['tip_trace'].pop();self.assertTrue(w.tip_trace_reasons(r))
    def test_signature_covers_trace(self):
        r=self.run_engine();before=w.content_signature(r);r['tip_trace'][0]['reason']='changed';self.assertNotEqual(before,w.content_signature(r))
    def test_duplicate_roles_only_when_all_destinations_agree(self):
        jobs={('loc','a'):('loc','Server'),('loc','b'):('loc','Server')}
        self.assertEqual(av.tip_destination({('e','a'):'Host',('e','b'):'Host'},{},jobs,'e','loc','Server'),'Host')
        self.assertEqual(av.tip_destination({('e','a'):'Host',('e','b'):''},{},jobs,'e','loc','Server'),'')
    def test_net_zero_does_not_hide_unresolved_components(self):
        self.assertTrue(av.final_blockers({'tip_trace':[dict(status='sin_destino',cash=-5,non_cash=5,gratuity=0)]},False))

if __name__=='__main__':unittest.main()
