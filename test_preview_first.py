"""Execute the review page with synthetic data and a recording Streamlit stand-in.
No live UI server, payroll credentials, or database needed.
"""
import ast
import csv
from datetime import datetime, timezone
from io import StringIO
from zoneinfo import ZoneInfo
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import unittest
import pandas as pd
import gusto_export as ge
import payroll_delivery as delivery
import payroll_workspace as w
import workspace_ui_state as ux
from test_payroll_workspace import P, states
from test_payroll_delivery import fixture, complete_fixture

SOURCE = Path(__file__).with_name('app.py').read_text(encoding='utf-8')
TREE = ast.parse(SOURCE)
NS = dict(pd=pd, ge=ge, StringIO=StringIO)
func = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name=='smart_import_preview')
exec(compile(ast.Module(body=[func], type_ignores=[]), 'app.py', 'exec'), NS)
preview = NS['smart_import_preview']
PAGE = compile(SOURCE[SOURCE.index('# Preview and release are deliberately independent'):], 'app.py:review', 'exec')
# Funciones de app.py que la página llama y que se prueban de verdad (no simuladas).
HELPERS = [n for n in TREE.body if (isinstance(n, ast.FunctionDef) and n.name=='tips_confirmation')
           or (isinstance(n, ast.Assign) and any(getattr(t,'id',None)=='TIP_COLUMNS' for t in n.targets))]
def with_helpers(env):
    exec(compile(ast.Module(body=HELPERS, type_ignores=[]), 'app.py', 'exec'), env); return env
INVALIDATE = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name=='invalidate')
def with_real_invalidate(env):
    # El invalidate() de app.py, sobre el S de la prueba.
    exec(compile(ast.Module(body=[INVALIDATE], type_ignores=[]), 'app.py', 'exec'), env); return env

class Stop(Exception): pass

class Screen:
    def __init__(self): self.events=[]
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def container(self,**kwargs): return self
    def tabs(self,labels): self.events.append(('tabs', labels)); return [self for _ in labels]
    def dataframe(self,data,**kwargs): self.events.append(('dataframe',data))
    def table(self,data,**kwargs): self.events.append(('table',data))
    def button(self,label,**kwargs): self.events.append(('button',label,kwargs)); return False
    def radio(self,label,options,**kwargs): self.events.append(('radio',label)); return options[0]
    def checkbox(self,*args,**kwargs): return False
    def text_input(self,*args,**kwargs): return ''
    def expander(self,label,**kwargs): self.events.append(('expander',label)); return self
    def spinner(self,*args,**kwargs): return self
    def stop(self): raise Stop()
    def download_button(self,*args,**kwargs): self.events.append(('download',args[0]))
    def __getattr__(self,name): return lambda *args,**kwargs: self.events.append((name,*args))


def setup(data, *, processed=False, loaded=True, cached=True, technical=False):
    r,reports=data
    if not loaded: reports={}
    stamp=datetime(2026,12,15,18,tzinfo=timezone.utc)
    rev={c:1 for c in w.COMPANIES}; identity='test'; hashes={c:v['digest'] for c,v in reports.items()}
    ss=states()
    if processed:
        for v in ss.values(): v['state']='processed'
    S={'expert_calendars':{c:{P:v} for c,v in ss.items()},'expert_locations':[]}
    if cached: S['expert_run']=dict(period=P,result=r,revisions=rev,identity=identity,reports=hashes,created=stamp,sig='test',rosters={})
    st=Screen(); engine=SimpleNamespace(build=Mock(return_value=r),csv_de_gusto=ge.csv_de_gusto)
    snap={k:{} for k in ('templates','issues','cross','rosters')};snap.update(revisions=rev,identity=identity,identity_links=r['confirmed_identities']);snap['templates']=r['mapping_v4']['templates']
    ui=SimpleNamespace(snapshot=Mock(return_value=snap),current_revisions=Mock(return_value=rev))
    def invalidate():
        S.pop('expert_run',None);S.pop('expert_approval',None)
    return with_helpers(dict(NS, salario_minimo=__import__('salario_minimo'),technical=technical,actor="Test",compact_pending=Mock(),confirmed_tip_rows=Mock(),save_tip_decision=lambda found:Mock(),ZoneInfo=ZoneInfo,ux=ux,record_run_connections=Mock(),render_connection_status=Mock(), st=st,S=S,C=w.COMPANIES,LABEL=w.LABEL,w=w,delivery=delivery,ge=engine,ui=ui,gs=SimpleNamespace(connection_identity=lambda:identity,compare_run=lambda *x:r['gusto_run_audit']),
                now=lambda:stamp,closed=lambda _:True,period=P,states=ss,reports=reports,issues=[],found={c:(None,{'revision':1,'time':stamp},None,None,None) for c in w.COMPANIES},
                current=cached,fmt=lambda x:f'{float(x):.2f}',usd=lambda x:f'${float(x):.2f}',flag=lambda *x:None,go=lambda *x:None,invalidate=invalidate,toast=lambda:None,
                error=Mock(),historical_panel=Mock(),timedelta=__import__('datetime').timedelta))


def run(env):
    try: exec(PAGE, env)
    except Stop: pass
    return env['st'].events

class PreviewFirstTests(unittest.TestCase):
    def test_exact_serialized_headers_rows_and_blanks(self):
        rows=[dict(first_name='Ana, María',last_name='NA',gusto_employee_id='000123',title='Server (Primary)',regular_hours='0.00',paycheck_tips='12.34')]
        frame=preview(rows)
        self.assertEqual(list(frame.columns),list(ge.GUSTO_COLUMNS))
        self.assertEqual(frame.to_dict('records'),list(csv.DictReader(StringIO(ge.csv_de_gusto(rows)))))
        self.assertEqual(frame.iloc[0]['gusto_employee_id'],'000123')
        self.assertEqual(frame.iloc[0]['cash_tips'],'')
        self.assertEqual(list(preview([]).columns),list(ge.GUSTO_COLUMNS))

    def test_blockers_do_not_hide_preview_or_open_analysis(self):
        env=setup(fixture()); events=run(env)
        tables=[e[1] for e in events if e[0]=='table'];self.assertEqual(len(tables),2)
        self.assertEqual(list(tables[0].columns),list(ge.GUSTO_COLUMNS))
        self.assertTrue(any(e[0]=='button' and e[2].get('disabled') and e[1].startswith('Descargar ambos') for e in events))
        self.assertFalse(any(e[0]=='download' for e in events))
        self.assertFalse(any(e[0]=='expander' and 'Cuadre' in e[1] for e in events))
        self.assertFalse(any(e[0]=='radio' for e in events)); env['compact_pending'].assert_called_once()
        self.assertFalse(env['ge'].build.called)

    def test_smart_import_rows_never_in_a_downloadable_grid(self):
        # st.dataframe trae "Download as CSV": con los encabezados exactos de Smart Import
        # sería una vía de importar sin pasar por Confirmar nómina.
        for data,kwargs in ((fixture(),{}),(complete_fixture(),{'processed':True}),(fixture(),{'technical':True})):
            events=run(setup(data,**kwargs))
            self.assertEqual(sum(e[0]=='table' for e in events),2)
            grids=[e[1] for e in events if e[0]=='dataframe']
            self.assertFalse(any(list(getattr(g,'columns',[]))==list(ge.GUSTO_COLUMNS) for g in grids))

    def test_technical_review_remains_available(self):
        env=setup(fixture(),technical=True); events=run(env)
        self.assertTrue(any(e[0]=='radio' for e in events)); env['compact_pending'].assert_not_called()
        self.assertLess(next(i for i,e in enumerate(events) if e[0]=='table'),next(i for i,e in enumerate(events) if e[0]=='radio'))

    def test_processed_period_still_displays_both_tables(self):
        env=setup(complete_fixture(),processed=True); events=run(env)
        self.assertEqual(sum(e[0]=='table' for e in events),2)
        self.assertTrue(any(e[0]=='info' and 'ya procesado' in e[1] for e in events))
        self.assertFalse(any(e[0]=='download' for e in events))
        env['historical_panel'].assert_not_called()

    def test_automatic_calculation_once_with_ready_inputs(self):
        env=setup(fixture(),cached=False); events=run(env)
        env['ge'].build.assert_called_once();env['error'].assert_not_called()
        self.assertEqual(sum(e[0]=='table' for e in events),2)
        run(env); env['ge'].build.assert_called_once()

    def test_failed_auto_calculation_does_not_loop(self):
        env=setup(fixture(),cached=False); env['ge'].build.side_effect=RuntimeError('synthetic')
        run(env);run(env);env['ge'].build.assert_called_once();env['error'].assert_called_once()

    def test_failed_calculation_not_retried_when_snapshot_refreshes_catalog_time(self):
        # ui.snapshot reescribe mapping_snapshot_* con otra hora; antes eso cambiaba la llave
        # del intento y cada rerun volvía a consultar Toast y Gusto.
        env=setup(fixture(),cached=False); env['ge'].build.side_effect=RuntimeError('synthetic')
        snap=env['ui'].snapshot.return_value
        def refreshed(*args):
            for c in w.COMPANIES: env['found'][c][1]['time']+=env['timedelta'](seconds=1)
            return snap
        env['ui'].snapshot.side_effect=refreshed
        run(env);run(env);run(env)
        env['ge'].build.assert_called_once();env['error'].assert_called_once()

    def test_deliberate_invalidation_allows_one_new_automatic_preview(self):
        # Quitar un reporte y volver a subir el mismo archivo, o un guardado que falla, no
        # cambia la llave del intento: invalidate() la borra para que se calcule solo otra vez.
        env=with_real_invalidate(setup(fixture(),cached=False)); env['ge'].build.side_effect=RuntimeError('synthetic')
        run(env);run(env);env['ge'].build.assert_called_once()
        env['invalidate']()
        run(env);run(env);self.assertEqual(env['ge'].build.call_count,2)
        # Limpiar una corrida que dejó de estar vigente no es un cambio: no se reintenta.
        env['invalidate'](retry=False)
        run(env);self.assertEqual(env['ge'].build.call_count,2)

    def test_stale_run_cleanup_does_not_allow_a_retry(self):
        # Esa limpieza corre en cada rerun mientras la corrida no esté vigente.
        cleanup=[n for n in TREE.body if isinstance(n,ast.If) and ast.unparse(n.test)=='run and (not current)']
        self.assertEqual(len(cleanup),1)
        calls=[c for c in ast.walk(cleanup[0]) if isinstance(c,ast.Call) and getattr(c.func,'id',None)=='invalidate']
        self.assertEqual([[(k.arg,ast.unparse(k.value)) for k in c.keywords] for c in calls],[[('retry','False')]])

    def test_tip_notices_shown_to_the_operator_before_confirming(self):
        env=setup(complete_fixture()); events=run(env)
        self.assertNotIn(('expander','Avisos de propinas'),events)
        env=setup(complete_fixture()); r=env['S']['expert_run']['result']
        r['avisos'].append(dict(nivel='accion',tipo='propina_a_puesto_unico_revisar',grupo='tips',
            texto="$0.23 de tips de 'Persona' (Prep, Gaslamp Quarter) no trae horas en el reporte; se pusieron en su unico puesto por hora de Gusto, 'Prep'."))
        events=run(env)
        warning=next(i for i,e in enumerate(events) if e[0]=='warning' and 'aviso(s) de propinas' in e[1])
        self.assertIn(('expander','Avisos de propinas'),events)
        self.assertTrue(any(e[0]=='write' and '\\$0.23' in e[1] and 'Persona' in e[1] for e in events))
        confirm=next(i for i,e in enumerate(events) if e[0]=='button' and e[1]=='Confirmar nómina')
        self.assertLess(warning,confirm)

    def test_tips_in_check_need_their_own_confirmation(self):
        # Bonita capturaba estas propinas como Cash Tips: si ya se entregaron en efectivo,
        # el CSV las pagaría otra vez en el cheque.
        def confirm_button(answer):
            env=setup(complete_fixture()); env['S']['expert_operator_saved']='Tany'
            env['st'].checkbox=lambda label,key='',**kw: answer(key)
            events=run(env)
            return events,next(e for e in events if e[0]=='button' and e[1]=='Confirmar nómina')
        events,button=confirm_button(lambda key: key.startswith('expert_check_'))
        self.assertTrue(button[2]['disabled'])
        self.assertTrue(any(e[0]=='caption' and 'paycheck_tips' in e[1] and '$10.00' in e[1] for e in events))
        _,button=confirm_button(lambda key: True)
        self.assertFalse(button[2]['disabled'])

    def test_no_tips_in_check_needs_no_extra_confirmation(self):
        env=setup(complete_fixture()); r=env['S']['expert_run']['result']
        for rows in r['by_company'].values():
            for x in rows: x['paycheck_tips']=''
        env['st'].checkbox=Mock(return_value=False)
        self.assertIs(env['tips_confirmation'](r,'sig'),True)
        env['st'].checkbox.assert_not_called()

    def test_no_false_preview_if_reports_missing(self):
        env=setup(fixture(),loaded=False,cached=False); events=run(env)
        self.assertFalse(any(e[0]=='table' for e in events));env['ge'].build.assert_not_called()
        self.assertTrue(any(e[0]=='caption' and 'Carga los reportes' in e[1] for e in events))

if __name__=='__main__': unittest.main()
