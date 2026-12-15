import unittest
from unittest.mock import patch
from copy import deepcopy
from test_gusto_preflight import analysis,entry,data,PERIOD
from test_gusto_mapping import E,T,EMP,EMP2
from test_gusto_integration import BONITA,EMPLOYEE
import test_gusto_integration as cli_tests
import gusto_dashboard as dash
import gusto_debug as gd
import gusto_mapping as gm
from gusto_client import GustoError


def paid_roster():
    e=deepcopy(E)
    e['jobs'][0].update(current_compensation_uuid='comp',compensations=[{'uuid':'comp','rate':'20.00','effective_date':'2026-10-03','payment_unit':'Hour'}])
    return [e]

class DashboardTests(unittest.TestCase):
    def test_verified_hours(self):
        s=dash.summarize(data(roster=paid_roster()),analysis(entry()))
        self.assertEqual(s['clear'],5); self.assertEqual(s['flagged'],0); self.assertEqual(s['rows'],[])
    def test_identity_and_job_not_double_counted(self):
        p=analysis(entry(j='missing')); s=dash.summarize(data(old={}),p)
        self.assertEqual(s['total'],5);self.assertEqual(s['flagged'],5);self.assertEqual(s['hours']['identity'],5);self.assertEqual(s['hours']['jobs'],0)
        self.assertIn('job_unlinked_or_missing',s['rows'][0]['flags'])
    def test_salary_signed_net_and_absolute(self):
        p=analysis({**entry(),'hourlyWage':19},{**entry(),'guid':'shift-2','hourlyWage':22})
        s=dash.summarize(data(roster=paid_roster()),p)
        self.assertEqual(s['hours']['wages'],10);self.assertEqual(s['net'],-5);self.assertEqual(s['absolute'],15)
    def test_zero_open_shift_not_suppressed(self):
        p=analysis({**entry(),'outDate':None,'regularHours':0})
        s=dash.summarize(data(),p)
        self.assertTrue(any(r['category']=='time' for r in s['rows']))
    def test_salaried_is_not_verified_hourly(self):
        p=analysis(entry());p['shifts'][0]['salaried']=True
        s=dash.summarize(data(roster=paid_roster()),p)
        self.assertEqual(s['unverified'],5); self.assertEqual(s['clear'],0)
    def test_two_companies_aggregate(self):
        p=analysis(entry());a=dash.summarize(data(old={}),p);b=dash.summarize(data(roster=paid_roster()),p)
        s=dash.combine([a,b]);self.assertEqual(s['total'],10);self.assertEqual(s['flagged'],5);self.assertEqual(s['clear'],5)
    def test_historical_candidates_not_eligible(self):
        inactive={**E,'uuid':EMP2,'terminated':True,'email':T['email']}
        self.assertEqual(gm.suggestions(T,[inactive]),[])
        ranked=dash.historical_candidates(T,[inactive]);self.assertEqual(ranked[0][1]['uuid'],EMP2);self.assertTrue(ranked[0][1]['terminated'])
    def test_active_not_historical(self):
        self.assertEqual(dash.historical_candidates(T,[E]),[])
    def test_debug_no_names_or_raw_ids(self):
        d=data(old={});p=analysis(entry());p['dashboard']=dash.summarize(d,p);p['historical_count']=1;p['tips_manager_loaded']=True
        out=gd.report({BONITA:gd.capture_catalog(d,{})},period=PERIOD,analysis={BONITA:p})
        self.assertEqual(out['app_version'],'V9');self.assertTrue(out['preflight'][BONITA]['tips_manager_loaded']);self.assertEqual(out['preflight'][BONITA]['dashboard']['flagged'],'5.0')
        raw=gd.dumps({},period=PERIOD,analysis={BONITA:p});self.assertNotIn('toast-1',raw);self.assertNotIn('Test Person',raw)
    def test_catalog_changes_session_scope(self):
        before={'scope':['production','company','location'],'roster':[E],'historical':[]}
        after={**before,'roster':[],'historical':[{**E,'terminated':True}]}
        self.assertEqual(dash.catalog_changes(before,after)['no_longer_active'],1)
        self.assertIsNone(dash.catalog_changes(before,{**after,'scope':['sandbox','company','location']}))

    @patch('gusto_client.subprocess.run')
    def test_cli_history_all_verified(self,run):
        helper=cli_tests.TestCli();active={**EMPLOYEE,'terminated':False,'onboarding_status':'onboarding_completed'};inactive={**active,'uuid':EMP2,'terminated':True}
        helper.output(run,{'ok':True,'data':{'employees':[active,inactive],'summary':{'total':2,'active':1,'terminated':1,'onboarding':0,'filter_applied':'all'}}})
        self.assertEqual(len(helper.client().employees(status='all')),2);self.assertIn('--status',run.call_args.args[0]);self.assertIn('all',run.call_args.args[0])
    @patch('gusto_client.subprocess.run')
    def test_cli_history_rejects_incomplete(self,run):
        helper=cli_tests.TestCli();helper.output(run,{'ok':True,'data':{'employees':[],'summary':{'total':1,'active':0,'terminated':1,'onboarding':0,'filter_applied':'all'}}})
        with self.assertRaises(GustoError): helper.client().employees(status='all')
    @patch('gusto_client.subprocess.run')
    def test_cli_history_rejects_bad_buckets(self,run):
        helper=cli_tests.TestCli();helper.output(run,{'ok':True,'data':{'employees':[EMPLOYEE],'summary':{'total':1,'active':0,'terminated':1,'onboarding':0,'filter_applied':'all'}}})
        with self.assertRaises(GustoError): helper.client().employees(status='all')

# Avoid unittest discovering the imported helper class a second time.
