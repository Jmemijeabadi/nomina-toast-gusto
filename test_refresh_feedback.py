"""Run actual refresh functions without credentials or a Streamlit server."""
import ast
from datetime import datetime,timezone,timedelta,date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import unittest
import payroll_workspace as w

SRC=Path(__file__).with_name('app.py').read_text(encoding='utf-8')
TREE=ast.parse(SRC)
P=(date(2026,11,28),date(2026,12,11))
NOW=datetime(2026,12,15,tzinfo=timezone.utc)
A,B=w.COMPANIES

def make(**overrides):
    S={'expert_run':{'old':True},'mapping_analysis_v6':{A:'old',B:'old'}}
    def invalidate(): S.pop('expert_run',None)
    def record(stage,exc): S.setdefault('debug_errors_v5',{})[stage]={'type':type(exc).__name__,'category':'other'}
    ns=dict(S=S,C=w.COMPANIES,LABEL=w.LABEL,now=lambda:NOW,st=Mock(),ui=SimpleNamespace(record_error=Mock(side_effect=record)),invalidate=invalidate,refresh_calendar=Mock(return_value=[]),refresh_analysis=Mock(),verified=Mock(return_value={A:1,B:1}))
    ns.update(overrides)
    for name in ('refresh_period_once','show_refresh_feedback'):
        f=next(n for n in TREE.body if isinstance(n,ast.FunctionDef) and n.name==name)
        exec(compile(ast.Module(body=[f],type_ignores=[]),'app.py','exec'),ns)
    return ns

class RefreshTests(unittest.TestCase):
    def test_click_runs_once_and_persists_success(self):
        n=make(); self.assertTrue(n['refresh_period_once'](P,calendar=True)); n['refresh_calendar'].assert_called_once(); n['refresh_analysis'].assert_called_once_with(P)
        self.assertEqual(n['S']['auto_analysis_period'],P); self.assertNotIn('expert_run',n['S']); self.assertTrue(n['S']['expert_refresh_feedback']['ok'])
        n['show_refresh_feedback'](P,{A:1,B:1}); n['st'].success.assert_called_once()
    def test_calendar_failure_clears_old_data_and_survives_rerun(self):
        n=make(refresh_calendar=Mock(return_value=['Gaslamp'])); self.assertFalse(n['refresh_period_once'](P,calendar=True)); n['refresh_analysis'].assert_not_called(); self.assertEqual(n['S']['mapping_analysis_v6'],{}); self.assertEqual(n['S']['auto_analysis_period'],P)
        n['show_refresh_feedback'](P,{}); self.assertIn('calendario',n['st'].warning.call_args.args[0])
    def test_top_level_exception_safe_and_visible(self):
        n=make(refresh_analysis=Mock(side_effect=RuntimeError('secret test')));self.assertFalse(n['refresh_period_once'](P)); n['show_refresh_feedback'](P,{})
        self.assertIn('interrumpió',n['st'].warning.call_args.args[0]); self.assertNotIn('secret test',str(n['st'].mock_calls)); self.assertEqual(n['S']['auto_analysis_period'],P)
    def test_partial_read_not_success(self):
        n=make(verified=Mock(return_value={A:1})); self.assertFalse(n['refresh_period_once'](P));n['S']['expert_analysis_stages'][B]='Consultar turnos de Toast';n['show_refresh_feedback'](P,{A:1});n['st'].success.assert_not_called();self.assertIn('Consultar turnos de Toast',n['st'].caption.call_args.args[0])
    def test_no_automatic_retry_after_explicit_click(self):
        self.assertIn('refresh_period_once(period,calendar=True)',SRC);self.assertIn("S['auto_analysis_period']=period",SRC);self.assertIn("S.get('auto_analysis_period')!=period",SRC)
    def test_expired_data_not_reported_as_success(self):
        n=make();n['refresh_period_once'](P);n['show_refresh_feedback'](P,{});n['st'].success.assert_not_called();self.assertIn('ya no están vigentes',n['st'].warning.call_args.args[0])
    def test_explicit_refresh_allows_one_new_preview_attempt(self):
        n=make();n['S']['expert_preview_attempt']=('anterior',);n['refresh_period_once'](P,calendar=True);self.assertNotIn('expert_preview_attempt',n['S'])
    def test_other_period_no_stale_feedback(self):
        n=make();n['refresh_period_once'](P);n['show_refresh_feedback']((P[0]+timedelta(days=14),P[1]+timedelta(days=14)),{});n['st'].warning.assert_not_called();n['st'].success.assert_not_called()
