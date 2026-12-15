"""Synthetic test cases. No live data, credentials or network."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from gusto_reconcile import catalog, toast_roster, job_catalog, rate_for_day, shift_rates, common_periods
from gusto_client import GustoClient
from gusto_export import confirmed_job_map
from test_gusto_integration import COMPANY, EMP, JOB, ROW, EMPLOYEE

JOB2='55555555-5555-4555-8555-555555555555'
COMP='66666666-6666-4666-8666-666666666666'
E = {**EMPLOYEE, 'jobs':[{**EMPLOYEE['jobs'][0], 'primary':True,
    'current_compensation_uuid':COMP, 'compensations':[{'uuid':COMP,'rate':'20.00','effective_date':'2026-10-03','payment_unit':'Hour'}]}]}
SHIFT = {'code':'X123AB','gusto_title':'Server','toast_title':'Server','date':'2026-10-04',
         'rate':20, 'hours':8, 'employee':'Test Person','first_name':'Test','last_name':'Person'}
T = {'guid':'toast1','firstName':'Test','lastName':'Person','deleted':False}
M = {'toast1':{'gusto_employee_id':'X123AB','toast_location':'NC','pendiente':False}}
CAL=[{'Empresa':c,'Inicio':'2026-10-03','Fin':'2026-10-16','Cheque':'2026-10-23','Estado':'Procesada'} for c in ('BONITA','GASLAMP')]

class TestReconciliation(unittest.TestCase):
    def test_exact_salary(self):
        self.assertEqual(shift_rates([SHIFT],[E],[ROW])[0]['Estado'],'OK')
    def test_difference(self):
        r=shift_rates([{**SHIFT,'rate':19}],[E],[ROW])[0]
        self.assertEqual(r['Estado'],'Diferencia salarial')
        self.assertEqual(Decimal(r['Diferencia USD/h']),Decimal('1'))
    def test_before_current_effective_date(self):
        self.assertIsNone(rate_for_day(E['jobs'][0],'2026-10-02')[0])
        self.assertIsNone(shift_rates([{**SHIFT,'date':'2026-10-02'}],[E],[ROW])[0]['Tarifa Gusto'])
    def test_missing_effective_date(self):
        e=deepcopy(E);e['jobs'][0]['compensations'][0]['effective_date']=None
        self.assertIsNone(rate_for_day(e['jobs'][0],SHIFT['date'])[0])
    def test_no_current_comp(self):
        e=deepcopy(E);e['jobs'][0]['current_compensation_uuid']=None
        self.assertIsNone(rate_for_day(e['jobs'][0],SHIFT['date'])[0])
    def test_inconsistent_rate(self):
        e=deepcopy(E);e['jobs'][0]['rate']='22'
        self.assertIsNone(rate_for_day(e['jobs'][0],SHIFT['date'])[0])
    def test_non_hourly(self):
        e=deepcopy(E);e['jobs'][0]['payment_unit']='Year'
        self.assertIsNone(rate_for_day(e['jobs'][0],SHIFT['date'])[0])
    def test_duplicate_template(self):
        self.assertTrue(all(r['Estado']!='OK' for r in catalog([ROW,ROW],[E])[0]))
        self.assertNotEqual(shift_rates([SHIFT],[E],[ROW,ROW])[0]['Estado'],'OK')
    def test_primary_mismatch(self):
        self.assertNotEqual(catalog([{**ROW,'title':'Server'}],[E])[0][0]['Estado'],'OK')
    def test_new_secondary_job_detected(self):
        e=deepcopy(E);e['jobs'].append({'uuid':JOB2,'title':'Host','primary':False,'rate':'19'})
        self.assertEqual(catalog([ROW],[e])[1][0]['Puesto'],'Host')
    def test_not_in_active_roster(self):
        self.assertNotEqual(catalog([ROW],[])[0][0]['Estado'],'OK')
    def test_no_implicit_name_mapping(self):
        self.assertNotEqual(toast_roster([T],{},'NC',[E])[0][0]['Estado'],'OK')
    def test_valid_existing_map(self):
        self.assertEqual(toast_roster([T],M,'NC',[E])[0][0]['Estado'],'OK')
    def test_cross_location_rejected(self):
        self.assertNotEqual(toast_roster([T],M,'OTHER',[E])[0][0]['Estado'],'OK')
    def test_duplicate_toast_records(self):
        rows,missing=toast_roster([T,{**T,'guid':'toast2'}],{**M,'toast2':M['toast1']},'NC',[E])
        self.assertTrue(all(r['Estado']!='OK' for r in rows));self.assertEqual(len(missing),1)
    def test_name_mismatch_on_shift(self):
        self.assertNotEqual(shift_rates([{**SHIFT,'last_name':'Other'}],[E],[ROW])[0]['Estado'],'OK')
    def test_missing_toast_rate_still_checks_gusto_compensation(self):
        # Toast con tarifa 0, negativa o inválida (no asalariado) y puesto anual en Gusto:
        # el estado de Gusto no se esconde detrás de 'Tarifa Toast ausente'.
        e=deepcopy(E);e['jobs'][0]['payment_unit']='Year'
        for rate in (0,-5,'abc',None):
            r=shift_rates([{**SHIFT,'rate':rate}],[e],[ROW])[0]
            self.assertEqual(r['Estado'],'Puesto no horario o unidad no verificable',rate);self.assertIsNone(r['Tarifa Gusto'])
        e=deepcopy(E);e['jobs'][0]['current_compensation_uuid']=None
        self.assertEqual(shift_rates([{**SHIFT,'rate':0}],[e],[ROW])[0]['Estado'],'Compensación vigente no verificable')
        # Puesto por hora: sigue el aviso de Toast, ahora con la tarifa de Gusto a la vista.
        r=shift_rates([{**SHIFT,'rate':0}],[E],[ROW])[0]
        self.assertEqual(r['Estado'],'Tarifa Toast ausente / no positiva: revisar')
        self.assertEqual(r['Tarifa Gusto'],'20.00');self.assertIsNone(r['Diferencia USD/h']);self.assertIsNone(r['Tarifa Toast'])
        # La falta de historial no reemplaza el aviso de Toast.
        r=shift_rates([{**SHIFT,'rate':0,'date':'2026-10-02'}],[E],[ROW])[0]
        self.assertEqual(r['Estado'],'Tarifa Toast ausente / no positiva: revisar');self.assertIsNone(r['Tarifa Gusto'])
    def test_pending_and_open(self):
        for patch in ({'pending':True},{'excluded':True},{'open':True},{'gusto_title':''},{'rate':None},{'rate':0}):
            self.assertNotEqual(shift_rates([{**SHIFT,**patch}],[E],[ROW])[0]['Estado'],'OK')
    def test_confirmed_job_map_excludes_pending_duplicates(self):
        with TemporaryDirectory() as d:
            path=Path(d)/'job_map.csv'
            path.write_text('toast_location,toast_job,gusto_title,accion\nNC,Server,Server,\nNC,Host,Host,CONFIRMAR\nNC,Cook,Cook,\nNC,Cook,Cook,\n')
            self.assertEqual(confirmed_job_map(str(path)),{('NC','server'):'Server'})
    def test_job_catalog_checks_mapping(self):
        r=job_catalog([{'title':'Server'},{'title':'Host'}],{('NC','server'):'Server'},'NC',[E],str.lower)
        self.assertEqual([x['Estado']=='OK' for x in r],[True,False])
    def test_common_closed_periods(self):
        self.assertEqual(common_periods(CAL,['BONITA','GASLAMP'],lambda _:True),[(date(2026,10,3),date(2026,10,16),date(2026,10,23))])
        self.assertEqual(common_periods(CAL,['BONITA','GASLAMP'],lambda _:False),[])
    def test_calendar_missing_ambiguous_and_mismatch(self):
        for rows in (CAL[:1], CAL+[CAL[0]], [CAL[0],{**CAL[1],'Cheque':'2026-10-24'}], [CAL[0],{**CAL[1],'Estado':'No identificada / ambigua'}]):
            self.assertEqual(common_periods(rows,['BONITA','GASLAMP'],lambda _:True),[])
    def test_calendar_rejects_unsupported_window(self):
        self.assertEqual(common_periods([{**r,'Inicio':'2026-10-04'} for r in CAL],['BONITA','GASLAMP'],lambda _:True),[])
    def test_client_minimizes_compensation_fields(self):
        e=deepcopy(E);e['date_of_birth']='private';e['jobs'][0]['compensations'][0]['private']='private'
        c=GustoClient('/fake',COMPANY,'token',environment='production')
        with patch.object(c,'_run',return_value={'summary':{'active':1,'filter_applied':'active'},'employees':[e]}):
            filtered=c.employees()[0]
        self.assertNotIn('date_of_birth',filtered)
        self.assertNotIn('private',filtered['jobs'][0]['compensations'][0])
        self.assertEqual(filtered['jobs'][0]['compensations'][0]['effective_date'],'2026-10-03')

if __name__=='__main__':unittest.main(verbosity=2)
