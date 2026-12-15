from copy import deepcopy
import unittest
import payroll_workspace as w
from test_payroll_workspace import A,B,P,raw_report

class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.name='EmployeeTipTotals-2026_11_14-2026_11_27.csv'
        self.a=w.saved_report(self.name,raw_report(),P,A,True)
        self.b=w.saved_report(self.name,raw_report('Other Employee'),P,B,True)
    def test_menu_targets_exist(self):
        for item in w.next_steps([],{},[],False,[],False):self.assertIn(item[4],w.NAVIGATION)
    def test_reports_survive_navigation_without_widget(self):
        data={A:self.a,B:self.b}
        first=w.validate_saved_reports(data,P,{})
        second=w.validate_saved_reports(deepcopy(data),P,{})
        self.assertEqual(first,second);self.assertFalse(first[1]);self.assertEqual(set(first[0]),{A,B})
    def test_report_scoped_to_period_and_company(self):
        for data,period in [({B:self.a},P),({A:self.a},(P[1],P[1]))]:
            valid,errors=w.validate_saved_reports(data,period,{})
            self.assertFalse(valid);self.assertTrue(errors)
    def test_report_digest_mismatch(self):
        item={**self.a,'raw':raw_report(cash='20',total='20')}
        self.assertFalse(w.validate_saved_reports({A:item},P,{})[0])
    def test_duplicate_reports(self):
        b=w.saved_report(self.name,self.a['raw'],P,B,True)
        self.assertIn('duplicate',w.validate_saved_reports({A:self.a,B:b},P,{})[1])
    def test_removal_invalidates_readiness(self):
        self.assertEqual(set(w.validate_saved_reports({A:self.a},P,{})[0]),{A})
    def test_history_not_approval(self):
        self.assertEqual(w.next_steps([],{},[],True,[],False)[-1][2],'Solo revisión')
    def test_blockers_not_success(self):
        self.assertEqual(w.next_steps([],{},[],True,['hours'],True)[-1][3],'bad')
if __name__=='__main__':unittest.main()
