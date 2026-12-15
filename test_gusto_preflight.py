"""V6 tests use synthetic data and the same Toast auditing logic as payroll."""
from copy import deepcopy
from datetime import date
import unittest
from test_gusto_debug import data
from test_gusto_mapping import E,T,J,M,LOC,EMP,EMP2,JOB2
from test_gusto_integration import BONITA
import gusto_mapping as gm
import gusto_preflight as pf
import gusto_debug as gd
from gusto_client import GustoError

PERIOD=(date(2026,11,28),date(2026,12,11))

def entry(g='toast-1', j='toast-job-1', **kw):
    return dict(guid='shift-1',businessDate='20261201',employeeReference={'guid':g},jobReference={'guid':j},
        inDate='2026-12-01T18:00:00.000+0000',outDate='2026-12-01T23:00:00.000+0000',regularHours=5,overtimeHours=0,hourlyWage=20,**kw)
class Toast:
    def __init__(self,entries): self.entries=entries
    def get_time_entries_by_business_date(self,loc,start,end): return self.entries

def analysis(*rows): return pf.read_period(Toast(rows),LOC,PERIOD)

class Preflight(unittest.TestCase):
    def test_period_filters_dedup_and_deleted(self):
        e=entry(); p=analysis(e,e,{**e,'guid':'deleted','deleted':True},{**e,'guid':'old','businessDate':'20261127'})
        self.assertEqual(p['people'],{'toast-1':5});self.assertEqual(p['duplicate_shifts'],1);self.assertEqual(p['deleted_shifts'],1)
    def test_open_zero_hour_archived_visible(self):
        p=analysis({**entry(),'regularHours':0,'outDate':None})
        self.assertIn('toast-1',p['people']);self.assertEqual(p['people']['toast-1'],0)
        d=data(people=[{**T,'deleted':True}],old={})
        self.assertEqual(len(gm.employee_queue(d,p['people'])),1)
        self.assertIn('open_shift',pf.period_issues(d,p)[0]['reasons'])
    def test_missing_employee_job_detected(self):
        p=analysis(entry(g=None,j=None));self.assertEqual(p['missing_employee'],1);self.assertEqual(p['missing_job'],1)
        self.assertIn('employee_missing_toast',pf.period_issues(data(),p)[0]['reasons'])
    def test_unknown_catalog_record_not_silenced(self):
        p=analysis(entry(g='unknown',j='unknown'));r=pf.period_issues(data(),p)[0]
        self.assertIn('employee_missing_toast',r['reasons']);self.assertIn('job_unlinked_or_missing',r['reasons'])
    def test_good_link_and_job(self): self.assertEqual(pf.period_issues(data(),analysis(entry())),[])
    def test_job_not_assigned_to_employee(self):
        d=data();d['effective']['job_status'][0]['Destino']='Host'
        self.assertIn('job_not_assigned_to_employee',pf.period_issues(d,analysis(entry()))[0]['reasons'])
    def test_reverse_existing(self): self.assertEqual(pf.reverse_queue(data(),M)[0]['status'],'linked')
    def test_reverse_unlinked_and_strong(self):
        d=data(roster=[{**E,'email':T['email']}],old={});r=pf.reverse_queue(d,{},analysis(entry()))[0]
        self.assertEqual(r['status'],'recommended');self.assertEqual(r['suggested']['toast_id'],'toast-1')
        self.assertTrue(d['effective']['employees']['toast-1']['pendiente'])
    def test_reverse_historical_requires_activity(self):
        d=data(roster=[{**E,'email':T['email']}],people=[{**T,'deleted':True}],old={})
        self.assertEqual(pf.reverse_queue(d,{})[0]['status'],'missing')
        self.assertEqual(pf.reverse_queue(d,{},analysis(entry()))[0]['status'],'recommended')
    def test_reverse_tied_candidates_not_recommended(self):
        d=data(roster=[{**E,'email':T['email']}],people=[T,{**T,'guid':'toast-2'}],old={})
        self.assertEqual(pf.reverse_queue(d,{})[0]['status'],'manual')
    def test_reverse_blank_code_not_linked(self):
        d=data(roster=[{**E,'employee_code':''}],old={})
        self.assertEqual(pf.reverse_queue(d,{})[0]['status'],'catalog_issue')
    def test_reverse_catalog_issue(self):
        e=deepcopy(E);e['jobs'][0]['title']='';d=data(roster=[e],old={})
        self.assertEqual(pf.reverse_queue(d,{})[0]['status'],'catalog_issue')
        self.assertIn('Puesto sin título',d['effective']['issues'][0]['Motivos'])
    def test_batch_explicit_only(self):
        d=data(old={});state,changes=pf.batch_state(d,[('toast-1',EMP)])
        self.assertEqual(len(changes),1);self.assertFalse(d['state']['employees']);self.assertEqual(state['employees']['toast-1']['target'],EMP)
    def test_batch_duplicate_rejected(self):
        d=data(people=[T,{**T,'guid':'toast-2'}],old={})
        with self.assertRaises(GustoError): pf.batch_state(d,[('toast-1',EMP),('toast-2',EMP)])
    def test_batch_existing_occupancy(self):
        d=data(people=[T,{**T,'guid':'toast-2'}]);
        with self.assertRaises(GustoError): pf.batch_state(d,[('toast-2',EMP)])
    def test_debug_preflight_alias_and_privacy(self):
        d=data(old={});p=analysis(entry());p['issues']=pf.period_issues(d,p);p['review']=pf.reverse_queue(d,{},p)
        c=gd.capture_catalog(d,{});r=gd.report({BONITA:c},period=PERIOD,analysis={BONITA:p},alias_key=b'a'*32)
        self.assertEqual(r['stage'],'period_analyzed');self.assertNotIn('run',r)
        f=r['preflight'][BONITA];self.assertEqual(f['people'][0]['toast_id'],r['catalogs'][BONITA]['links'][0]['toast_id'])
        self.assertTrue(f['current_period']);self.assertFalse(f['tips_manager_loaded'])
        text=gd.dumps({BONITA:c},period=PERIOD,analysis={BONITA:p},alias_key=b'a'*32)
        for secret in ('toast-1','test@example.org','Test Person',EMP):self.assertNotIn(secret,text)

if __name__=='__main__': unittest.main()
