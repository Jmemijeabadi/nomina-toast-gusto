"""Offline UX contracts and dashboard state tests; not browser rendering tests."""
import ast
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock
import gusto_dashboard as dash
from test_gusto_preflight import analysis, entry, data
from test_gusto_dashboard import paid_roster

ROOT=Path(__file__).parent

class WorkflowV9Tests(TestCase):
    def status(self, **kw):
        base=dict(analyzed=True,tips_count=2,missing_reports=False,invalid_reports=False,result_current=False,blocked=False)
        return dash.workflow_status(**{**base,**kw})

    def test_empty_analysis_has_one_next_action(self):
        self.assertEqual(self.status(analyzed=False,tips_count=0)[0],'info')
        st=MagicMock(); dash.overview(st,{},2); st.columns.assert_not_called()

    def test_invalid_report_takes_precedence_over_stored_result(self):
        self.assertEqual(self.status(invalid_reports=True,result_current=True)[0],'warning')

    def test_blocked_result_cannot_be_presented_as_ready(self):
        self.assertEqual(self.status(result_current=True,blocked=True)[0],'error')

    def test_partial_result_never_looks_complete(self):
        lvl,message=self.status(result_current=True,tips_count=1,missing_reports=True)
        self.assertEqual(lvl,'warning');self.assertIn('parcial',message)

    def test_three_kpis_not_five(self):
        summary=dash.summarize(data(roster=paid_roster()),analysis(entry()))
        st=MagicMock(); st.columns.return_value=[MagicMock() for _ in range(3)]
        dash.overview(st,{'Bonita':summary},2)
        st.columns.assert_called_once_with(3)
        st.warning.assert_called_once()  # partial, not success

    def test_review_counts_route_missing_catalog_to_other(self):
        cases={'rows':[{'category':'identity','flags':[]}, {'category':'jobs','flags':['job_missing_catalog']}, {'category':'wages','flags':[]},{'category':'identity','flags':['employee_missing_toast']}, {'category':'salaried','flags':[]}]}
        self.assertEqual(dash.issue_counts(cases),dict(identity=1,jobs=0,wages=1,other=3))
        self.assertEqual(sum(dash.issue_counts(cases).values()),len(cases['rows']))

    def test_missing_job_is_reported_without_double_counting_hours(self):
        summary=dash.summarize(data(roster=paid_roster()),analysis(entry(j='missing')))
        self.assertEqual(summary['flagged'],5)
        self.assertEqual(dash.issue_counts(summary)['other'],1)

    def test_three_work_tabs_and_upload_retained(self):
        tree=ast.parse((ROOT/'app_legacy.py').read_text())
        assigned=next(n for n in tree.body if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Tuple) and [getattr(e,'id','') for e in n.targets[0].elts]==['review_tab','tips_tab','result_tab'])
        self.assertEqual(len(assigned.value.args[0].elts),3)
        def body(name):
            return next(n for n in tree.body if isinstance(n,ast.With) and isinstance(n.items[0].context_expr,ast.Name) and n.items[0].context_expr.id==name)
        def calls(node,method):
            return [n for n in ast.walk(node) if isinstance(n,ast.Call) and getattr(n.func,'attr','')==method]
        self.assertTrue(calls(body('review_tab'),'panel'))
        self.assertTrue(calls(body('tips_tab'),'file_uploader'))
        self.assertTrue(calls(body('result_tab'),'download_button'))
        self.assertFalse(calls(body('review_tab'),'file_uploader'))

    def test_analysis_is_not_a_hidden_technical_action(self):
        source=(ROOT/'gusto_mapping_ui.py').read_text()
        self.assertIn("button_host.button('Analizar periodo'",source)
        self.assertNotIn('Bandeja prioritaria',source)

    def test_existing_export_guard_remains(self):
        source=(ROOT/'app_legacy.py').read_text()
        self.assertIn('if not bloqueado and filas_por_empresa:',source)
        self.assertIn('if resultado and con_problema:',source)
        self.assertIn('gusto_audit_v7.final_blockers(resultado, managed_mapping)',source)
