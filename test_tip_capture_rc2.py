from datetime import date
from unittest import TestCase
from unittest.mock import patch
import gusto_export as ge
import toast_payroll as tp
from toast_falso import Escenario
from test_payroll import GASLAMP,BONITA,reporte_de_tips
import payroll_workspace as w

class SingleCapture(TestCase):
    def setUp(self):
        self.esc=Escenario();self.addCleanup(self.esc.limpiar)
        self.g=self.esc.empleado('Gaslamp Quarter','Example','Ana',gusto_id='EX123',job='Prep')
        self.b=self.esc.empleado('National City','Other','Berta',gusto_id='EX456',job='Prep')
        self.esc.turno(self.g,'2026-09-21',horas=8,job='Taquero');self.esc.turno(self.b,'2026-09-21',horas=8,job='Taquero')
        self.reports={GASLAMP:reporte_de_tips(('Ana Example','Taquero',100)),BONITA:reporte_de_tips(('Berta Other','Taquero',50))}
    def run_engine(self, verified=True, individual=None):
        with self.esc.configuracion() as client:
            snap=dict(employees=tp.load_employee_map(),jobs=ge.load_job_map(),individual_jobs=individual or {},templates=self.esc._templates,verified={self.g,self.b} if verified else {self.b})
            return ge.build(client,date(2026,9,19),date(2026,10,2),self.reports,mapping_snapshot=snap)
    def gas(self,r):return next(t for t in r['tip_trace'] if t['company']==GASLAMP)
    def test_unique_verified_capture_both_companies(self):
        r=self.run_engine();self.assertEqual(self.gas(r)['reason'],'captura_propina_puesto_unico');self.assertEqual(r['tips_placed'],100);self.assertEqual(r['tips_a_mano'],50);self.assertEqual(w.tip_trace_reasons(r),[])
        # The fallback is not a mapping for working hours or premiums.
        with patch('gusto_export.single_tip_capture_title',return_value=''):
            baseline=self.run_engine()
        for k in ('hours_placed','hours_held','premium_placed','premium_held','gusto_shift_snapshot'):
            self.assertEqual(r[k],baseline[k])
        for company,rows in r['by_company'].items():
            for new,old in zip(rows,baseline['by_company'][company]):
                for field in ('regular_hours','overtime_hours','double_overtime_hours','missed_break_hours'):
                    self.assertEqual(new[field],old[field])
    def test_multiple_jobs_not_guessed(self):
        self.esc.renglon_de_gusto('Gaslamp Quarter','Example','Ana','EX123',job='Busser');self.assertEqual(self.gas(self.run_engine())['status'],'sin_destino')
    def test_service_charges_not_rerouted(self):
        self.reports[GASLAMP][0]['gratuity']=5;self.assertEqual(self.gas(self.run_engine())['status'],'sin_destino')
    def test_hours_mismatch(self):
        self.reports[GASLAMP][0]['hours']=7;self.assertEqual(self.gas(self.run_engine())['status'],'sin_destino')
    def test_unverified_identity(self):self.assertEqual(self.gas(self.run_engine(False))['status'],'identidad_pendiente')
    def test_explicit_invalid_override(self):
        j=self.esc._jobs_vistos['Taquero'];self.assertEqual(self.gas(self.run_engine(individual={(self.g,j):''}))['status'],'sin_destino')
    def test_signed_adjustment(self):
        self.reports[GASLAMP][0]['cash']=-5;self.assertEqual(self.gas(self.run_engine())['status'],'sin_destino')
    def test_duplicate_capture_rows(self):
        self.esc.renglon_de_gusto('Gaslamp Quarter','Example','Ana','EX123',job='Prep');self.assertEqual(self.gas(self.run_engine())['status'],'sin_destino')
