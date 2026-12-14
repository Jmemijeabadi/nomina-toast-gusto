"""Pruebas sin credenciales, ni red, ni datos reales."""
import copy
import json
import os
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from gusto_client import GustoClient, GustoError
from gusto_sync import amount, audit, target_rows, select_payroll, plan, verify
import toast_payroll

COMPANY = '11111111-1111-4111-8111-111111111111'
EMP = '22222222-2222-4222-8222-222222222222'
JOB = '33333333-3333-4333-8333-333333333333'
PAYROLL = '44444444-4444-4444-8444-444444444444'
START, END = '2026-10-03', '2026-10-16'
BONITA = 'tacos-franc-bonita-llc'
ROW = {'gusto_employee_id': 'X123AB', 'first_name': 'Test', 'last_name': 'Person',
       'title': 'Server (Primary)', 'regular_hours': '20.00', 'missed_break_hours': '1.00',
       'paycheck_tips': '', 'cash_tips': '', 'custom_earning_distributed_service_charges': ''}
EMPLOYEE = {'uuid': EMP, 'company_uuid': COMPANY, 'employee_code': 'X123AB', 'first_name': 'Test', 'last_name': 'Person',
            'terminated': False, 'onboarding_status': 'onboarding_completed',
            'jobs': [{'uuid': JOB, 'title': 'Server', 'rate': '20.00', 'payment_unit': 'Hour'}]}
DRAFT = {'uuid': PAYROLL, 'processed': False, 'pay_period': {'start_date': START, 'end_date': END},
         'employee_compensations': [{'employee_uuid': EMP, 'version': 'v1', 'excluded': False,
                                    'fixed_compensations': [{'name':'Cash Tips','amount':'0.00','job_uuid': JOB},
                                                            {'name':'Paycheck Tips','amount':'12.00','job_uuid':JOB}],
                                    'hourly_compensations': []}]}
RESULT = {'by_company': {BONITA: [ROW]}, 'tips_a_mano_por_renglon': [
    {'company': BONITA, 'gusto_employee_id':'X123AB','puesto':'Server (Primary)',
     'cheque':100, 'efectivo':20, 'gratuity':30}]}

class TestGustoSync(unittest.TestCase):
    def mapped(self):
        return audit(target_rows(RESULT, BONITA), [EMPLOYEE])[1]

    def test_bonita_manual_into_separate_concepts(self):
        row = target_rows(RESULT, BONITA)[0]
        self.assertEqual((row['paycheck_tips'],row['cash_tips'],row['custom_earning_distributed_service_charges']), ('100.00','20.00','30.00'))
        self.assertEqual(ROW['paycheck_tips'], '')

    def test_manual_duplicate_rejected(self):
        result = copy.deepcopy(RESULT)
        result['by_company'][BONITA][0]['cash_tips'] = '20'
        with self.assertRaises(GustoError): target_rows(result, BONITA)

    def test_manual_without_row_rejected(self):
        result = copy.deepcopy(RESULT)
        result['by_company'][BONITA] = []
        with self.assertRaises(GustoError): target_rows(result, BONITA)

    def test_mapping_exact_code_job_and_identity(self):
        reports, mapped, extras = audit([ROW], [EMPLOYEE])
        self.assertEqual(reports[0]['Estado'], 'OK')
        self.assertEqual((mapped[0]['employee_uuid'],mapped[0]['job_uuid']), (EMP,JOB))
        self.assertEqual(extras, [])

    def test_name_only_not_used(self):
        e = {**EMPLOYEE, 'employee_code':'DIFFERENT'}
        self.assertFalse(audit([ROW], [e])[1])

    def test_name_mismatch_not_mapped(self):
        self.assertFalse(audit([ROW], [{**EMPLOYEE, 'last_name':'Other'}])[1])

    def test_duplicate_code_not_mapped(self):
        self.assertFalse(audit([ROW], [EMPLOYEE,EMPLOYEE])[1])

    def test_duplicate_job_not_mapped(self):
        e = {**EMPLOYEE,'jobs':EMPLOYEE['jobs']*2}
        self.assertFalse(audit([ROW], [e])[1])

    def test_terminated_not_mapped(self):
        self.assertFalse(audit([ROW], [{**EMPLOYEE,'terminated':True}])[1])

    def test_duplicate_template_row_flagged(self):
        reports,_,_ = audit([ROW,ROW],[EMPLOYEE])
        self.assertNotEqual(reports[-1]['Estado'],'OK')

    def test_period_exact_and_pending(self):
        self.assertEqual(select_payroll([DRAFT],START,END), PAYROLL)
        for candidates in ([DRAFT,DRAFT], [{**DRAFT,'processed':True}], []):
            with self.assertRaises(GustoError): select_payroll(candidates,START,END)
        with self.assertRaises(GustoError): select_payroll([DRAFT],START,'2026-10-15')

    def test_tips_only_and_gratuity_pending(self):
        p = plan(self.mapped(),DRAFT,PAYROLL,START,END)
        self.assertEqual(p['rows'], [{'employee_uuid':EMP,'job_uuid':JOB,'version':'v1','cash_tips':'20.00','paycheck_tips':'100.00'}])
        self.assertEqual({r['Concepto manual'] for r in p['pending']}, {'regular_hours','missed_break_hours','custom_earning_distributed_service_charges'})

    def test_missing_compensation_fails(self):
        draft = copy.deepcopy(DRAFT)
        draft['employee_compensations'][0]['fixed_compensations'] = []
        with self.assertRaises(GustoError): plan(self.mapped(),draft,PAYROLL,START,END)

    def test_missing_version_fails(self):
        draft = copy.deepcopy(DRAFT)
        draft['employee_compensations'][0]['version'] = ''
        with self.assertRaises(GustoError): plan(self.mapped(),draft,PAYROLL,START,END)

    def test_excluded_employee_fails(self):
        draft = copy.deepcopy(DRAFT)
        draft['employee_compensations'][0]['excluded'] = True
        with self.assertRaises(GustoError): plan(self.mapped(),draft,PAYROLL,START,END)

    def test_readback_mismatch_fails(self):
        p = plan(self.mapped(),DRAFT,PAYROLL,START,END)
        with self.assertRaises(GustoError): verify(p['rows'],DRAFT,PAYROLL,START,END)
        draft = copy.deepcopy(DRAFT)
        draft['employee_compensations'][0]['fixed_compensations'][0]['amount']='20.00'
        draft['employee_compensations'][0]['fixed_compensations'][1]['amount']='100.00'
        verify(p['rows'],draft,PAYROLL,START,END)
        self.assertFalse(plan(self.mapped(),draft,PAYROLL,START,END)['rows'])

    def test_numeric_parser(self):
        for value in ('nan','inf','abc','-3','0.001'):
            with self.assertRaises(GustoError): amount(value)
        self.assertEqual(str(amount('12.50')), '12.50')

class TestCli(unittest.TestCase):
    def client(self, env='sandbox'):
        return GustoClient('/fake/gusto',COMPANY,'fake-token',env)

    @staticmethod
    def output(run, data, code=0):
        def fake(args, **kwargs):
            kwargs['stdout'].write(json.dumps(data).encode())
            return subprocess.CompletedProcess(args,code)
        run.side_effect = fake

    @patch('gusto_client.subprocess.run')
    def test_token_stdin_and_no_inherited_secrets(self, run):
        self.output(run, {'ok':True,'data':{'employees':[EMPLOYEE],'summary':{'total':205,'active':1,'filter_applied':'active'}}})
        with patch.dict(os.environ, {'TOAST_CLIENT_SECRET':'private','GUSTO_API_BASE_URL':'wrong'}):
            self.assertEqual(self.client().employees()[0]['uuid'], EMP)
        args, kwargs = run.call_args
        self.assertNotIn('fake-token',args[0])
        self.assertEqual(kwargs['input'],b'fake-token\n')
        self.assertNotIn('TOAST_CLIENT_SECRET',kwargs['env'])
        self.assertNotIn('GUSTO_API_BASE_URL',kwargs['env'])
        self.assertIn('--all',args[0])

    @patch('gusto_client.subprocess.run')
    def test_production_write_never_runs(self, run):
        with self.assertRaises(GustoError): self.client('production').prepare(PAYROLL)
        with self.assertRaises(GustoError): self.client('production').update(PAYROLL,[{}])
        run.assert_not_called()

    @patch('gusto_client.subprocess.run')
    def test_error_is_redacted(self, run):
        self.output(run, {'ok':False,'error':{'code':'version_conflict','message':'private'}},8)
        with self.assertRaisesRegex(GustoError, 'version_conflict') as exc: self.client().prepare(PAYROLL)
        self.assertNotIn('private',str(exc.exception))

    @patch('gusto_client.subprocess.run')
    def test_pagination_incomplete_rejected(self,run):
        self.output(run, {'ok':True,'data':{'employees':[]},'next':'cursor'})
        with self.assertRaises(GustoError): self.client().employees()

    @patch('gusto_client.subprocess.run')
    def test_temporary_csv_removed(self, run):
        def fake(args, **kwargs):
            self.path = args[args.index('--input')+1]
            with open(self.path) as f: text=f.read()
            self.assertIn('paycheck_tips',text)
            self.assertIn('--confirm',args)
            kwargs['stdout'].write(b'{"ok":true,"data":{}}')
            return subprocess.CompletedProcess(args,0)
        run.side_effect=fake
        self.client().update(PAYROLL,[{'employee_uuid':EMP,'job_uuid':JOB,'version':'v1','cash_tips':'20.00'}])
        self.assertFalse(os.path.exists(self.path))

    def test_session_paths_isolated(self):
        def path(directory):
            toast_payroll.set_session_data_dir(directory)
            return toast_payroll.data_path('employee_map.csv')
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(path,['/tmp/a','/tmp/b'])), ['/tmp/a/employee_map.csv','/tmp/b/employee_map.csv'])

if __name__ == '__main__': unittest.main(verbosity=2)
