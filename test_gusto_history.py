from datetime import date
from unittest import TestCase
from unittest.mock import Mock
from copy import deepcopy
from gusto_history import read_processed
from gusto_client import GustoError
from gusto_debug import Aliases
from test_gusto_integration import COMPANY, EMP, JOB, PAYROLL

class HistoryTests(TestCase):
    def setUp(self):
        self.p=(date(2026,10,3),date(2026,10,16)); self.s={'state':'processed','payroll_id':PAYROLL,'check':date(2026,10,20)}
        self.client=Mock(company_uuid=COMPANY)
        self.data={'uuid':PAYROLL,'company_uuid':COMPANY,'processed':True,'check_date':'2026-10-20','pay_period':{'start_date':'2026-10-03','end_date':'2026-10-16'},'employee_compensations':[{'employee_uuid':EMP,'excluded':False,'first_name':'PRIVATE','ssn':'PRIVATE','hourly_compensations':[{'job_uuid':JOB,'name':'Regular Hours','hours':'10.000'}],'fixed_compensations':[{'job_uuid':JOB,'name':'Paycheck Tips','amount':'20.00'}]}], 'totals':{'gross_pay':'200.00','bank_account':'PRIVATE'}}
        self.client.payroll_show_all.return_value=self.data; self.a=Aliases(b'x'*32)
    def read(self): return read_processed(self.client,self.p,self.s,'bonita',self.a)
    def test_read_only_alias(self):
        r=self.read(); self.assertEqual(r['employee_count'],1); self.assertEqual(r['concepts'][0]['employee'],self.a.id('bonita','gusto',EMP)); self.assertNotIn('PRIVATE',str(r)); self.assertNotIn(EMP,str(r)); self.assertEqual(r['completeness'],'not_certified'); self.client.payroll_show_all.assert_called_once_with(PAYROLL)
        self.assertEqual(len(self.client.method_calls),1)
    def test_pending_rejected_without_query(self):
        self.s['state']='pending'
        with self.assertRaises(GustoError): self.read()
        self.client.payroll_show_all.assert_not_called()
    def test_mismatch(self):
        for key,val in [('processed',False),('company_uuid',EMP),('uuid',JOB),('check_date','2026-10-21'),('external',True)]:
            self.client.payroll_show_all.return_value={**self.data,key:val}
            with self.assertRaises(GustoError): self.read()
    def test_wrong_period(self):
        self.data['pay_period']['start_date']='2026-10-04'
        with self.assertRaises(GustoError): self.read()
    def test_missing_entries(self):
        self.data['employee_compensations']=[]
        with self.assertRaises(GustoError): self.read()
    def test_duplicate_employee(self):
        self.data['employee_compensations']*=2
        with self.assertRaises(GustoError): self.read()
    def test_invalid_number(self):
        self.data['employee_compensations'][0]['hourly_compensations'][0]['hours']='NaN'
        with self.assertRaises(GustoError): self.read()
    def test_missing_group(self):
        del self.data['employee_compensations'][0]['fixed_compensations']
        with self.assertRaises(GustoError): self.read()
