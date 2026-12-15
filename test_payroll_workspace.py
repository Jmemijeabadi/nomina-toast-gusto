"""Offline controls for the new payroll workbench."""
from datetime import date
from copy import deepcopy
from io import StringIO
import csv
import unittest
from unittest.mock import Mock
import payroll_workspace as w
import gusto_export as ge

A,B=w.COMPANIES
P=(date(2026,11,14),date(2026,11,27))
CHECK=date(2026,12,4)

def states(): return {c:dict(state='pending',check=CHECK,payroll_id=c) for c in w.COMPANIES}
def result():
    return dict(by_company={A:[dict(gusto_employee_id='a',title='Server (Primary)',regular_hours='10')],B:[dict(gusto_employee_id='b',title='Server (Primary)',paycheck_tips='10')]},version=ge.VERSION_DEL_RESULTADO,
        tips_a_mano_por_renglon=[dict(company=A,gusto_employee_id='a',puesto='Server (Primary)',cheque=10,efectivo=0,gratuity=0)],
        gusto_shift_snapshot={c:[] for c in w.COMPANIES},gusto_run_audit={c:{'salary':[]} for c in w.COMPANIES},
        problems=[],hours_reported=10,hours_placed=10,tips_reported=20,tips_placed=10,tips_a_mano=10)
def release(**kwargs):
    return w.release_reasons(**{**dict(states=states(),reports={A:{'digest':'a'},B:{'digest':'b'}},current=True,result=result(),approved=True,checks=True,closed=True,fresh=True),**kwargs})
def raw_report(name='Ana Perez', cash='10.00', total='10.00'):
    s=StringIO(); writer=csv.writer(s);writer.writerow(['Employee','Job','Hours worked','Cash tips after pooling','Non-cash tips after pooling','Cash gratuity after pooling','Non-cash gratuity after pooling','Tips and gratuity after pooling']);writer.writerow([name,'Server','8',cash,'0','0','0',total]);return s.getvalue().encode()

class Workspace(unittest.TestCase):
    def test_historical_never_pending(self):
        st=states();st[A]['state']='processed';self.assertFalse(w.pending_period(st));self.assertTrue(release(states=st))
    def test_absent_payroll_is_unknown(self):
        c=Mock();c.pay_periods.return_value=[{'start_date':str(P[0]),'end_date':str(P[1])}];c.payrolls.return_value=[];self.assertEqual(w.calendar_rows(c,*P)[P]['state'],'unknown')
    def test_regular_payroll_and_duplicate(self):
        c=Mock();c.pay_periods.return_value=[{'start_date':str(P[0]),'end_date':str(P[1])}];p={'uuid':'id','processed':False,'check_date':str(CHECK),'pay_period':{'start_date':str(P[0]),'end_date':str(P[1])}};c.payrolls.return_value=[p];self.assertEqual(w.calendar_rows(c,*P)[P]['state'],'pending');c.payrolls.return_value=[p,p];self.assertEqual(w.calendar_rows(c,*P)[P]['state'],'unknown')
    def test_offcycle_is_not_regular(self):
        c=Mock();c.pay_periods.return_value=[{'start_date':str(P[0]),'end_date':str(P[1])}];c.payrolls.return_value=[dict(off_cycle=True,processed=False,pay_period={'start_date':str(P[0]),'end_date':str(P[1])})];self.assertEqual(w.calendar_rows(c,*P)[P]['state'],'unknown')
    def test_report_wrong_date(self):
        with self.assertRaises(ValueError): w.report('wrong.csv',raw_report(),P,A,{})
    def test_crossed_report_cannot_be_overridden(self):
        with self.assertRaises(ValueError):w.report('EmployeeTipTotals-2026_11_14-2026_11_27.csv',raw_report(),P,A,{A:set(),B:{ge.tokens_de_nombre('Ana Perez')}},True)
    def test_ambiguous_origin_requires_confirmation(self):
        name='EmployeeTipTotals-2026_11_14-2026_11_27.csv'
        with self.assertRaises(ValueError):w.report(name,raw_report(),P,A,{})
        self.assertEqual(w.report(name,raw_report(),P,A,{},True)['total'],10)
    def test_malformed_money_and_total_block(self):
        name='EmployeeTipTotals-2026_11_14-2026_11_27.csv'
        for raw in (raw_report(cash='oops'),raw_report(total='11')):
            with self.assertRaises(ValueError):w.report(name,raw,P,A,{},True)
    def test_missing_duplicate_reports(self):
        self.assertTrue(release(reports={A:{'digest':'a'}}));self.assertTrue(release(reports={A:{'digest':'a'},B:{'digest':'a'}}))
    def test_release_requires_every_control(self):
        self.assertFalse(release())
        for k in ('current','approved','checks','closed','fresh'): self.assertTrue(release(**{k:False}))
    def test_held_or_unbalanced_blocks(self):
        for k in ('hours_held','premium_held','hours_excluded','hours_placed'):
            r=result();r[k]=1;self.assertTrue(release(result=r))
    def test_missing_company_and_audit_block(self):
        r=result();r['by_company'].pop(B);self.assertTrue(release(result=r))
        r=result();r['gusto_run_audit'].pop(A);self.assertTrue(release(result=r))
    def test_manual_amount_explained_not_missing(self):
        self.assertFalse(w.final_reasons(result()));r=result();r['tips_a_mano']=0;self.assertTrue(w.final_reasons(r))
    def test_content_hash_changes_for_manual_tips_and_rates(self):
        r=result();old=w.content_signature(r);r['tips_a_mano_por_renglon']=[{'cheque':1}];self.assertNotEqual(old,w.content_signature(r));r=result();r['gusto_shift_snapshot'][A]=[{'rate':15}];self.assertNotEqual(old,w.content_signature(r))
    def test_group_by_employee_not_case(self):
        rows=[dict(person='a',category='identity',hours=10,name='A'),dict(person='a',category='wages',hours=10,name='A'),dict(person='b',category='jobs',hours=1,name='B')];self.assertEqual(len(w.case_people({'rows':rows})),2)
if __name__=='__main__': unittest.main()
