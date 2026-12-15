"""Offline tests for scoped exceptions; no Toast/Gusto/Neon network access."""
from copy import deepcopy
from datetime import date
from io import BytesIO, StringIO
import csv
import json
import unittest
import zipfile

import gusto_export as ge
import gusto_mapping as gm
import gusto_audit_v7 as av
import payroll_exceptions as ex
import payroll_workspace as w
import toast_payroll as tp
import test_gusto_mapping as fixture
from toast_falso import Escenario
from test_payroll import GASLAMP,BONITA,reporte_de_tips

P=(date(2026,9,19),date(2026,10,2)); NEXT=(date(2026,10,3),date(2026,10,16)); DIGEST='a'*64

class ExceptionStoreTests(unittest.TestCase):
    def setUp(self):
        self.v=fixture.FakeVault();self.s=gm.MappingStore(self.v,'production',fixture.COMPANY,fixture.LOC['guid'])
        self.link=gm.decision('employee','toast-1',fixture.EMP,'Verified')
        self.job=av.binding('toast-1','toast-job-1',fixture.EMP,fixture.JOB,'Verified')
        self.s.save(0,[self.link,self.job],'Operator')
        self.key=ex.case_key(P,'employee','toast-1')
    def test_save_and_read_new_instance_preserve_mappings(self):
        old=self.s.read()[1]
        d=gm.decision('period_exception',self.key,ex.note_target('separate',{'source_hours':17.41,'held_tips':100.92}),'Separate payroll requires evidence')
        self.assertEqual(self.s.save(1,[d],'Operator'),2)
        new=gm.MappingStore(self.v,'production',fixture.COMPANY,fixture.LOC['guid'])
        rev,state=new.read();self.assertEqual(rev,2);self.assertEqual(state['employees'],old['employees']);self.assertEqual(state['individual_jobs'],old['individual_jobs']);self.assertEqual(state['period_exceptions'][self.key],d)
        self.assertNotIn(b'Separate payroll',self.v.rows[self.s.scope][1]);self.assertEqual(ex.period_records(state,'period_exceptions',NEXT),{})
        event=next(x for x in new.history() if x['Tipo']=='period_exception');self.assertEqual(event['Operador (declarado)'],'Operator')
        clear=gm.decision('period_exception_clear',self.key,'','Withdraw')
        self.s.save(2,[clear],'Operator');state=self.s.read()[1];self.assertFalse(state['period_exceptions']);self.assertEqual(state['employees'],old['employees']);self.assertEqual(state['individual_jobs'],old['individual_jobs']);self.assertTrue(any(x['Tipo']=='period_exception_clear' for x in self.s.history()))
    def test_note_never_waives_obligation(self):
        r={'hours_held':17.41,'tips_held':{'x':100.92},'held_back':[{'horas':17.41,'tips':100.92}]}
        before=av.final_blockers(r,False)
        r['period_exceptions']={self.key:gm.decision('period_exception',self.key,ex.note_target('separate',{'source_hours':17.41}),'Receipt reported')}
        self.assertEqual(before,av.final_blockers(r,False));self.assertTrue(before)
    def test_invalid_period_and_amounts(self):
        for target in ('paid',ex.note_target('separate',{'source_hours':'NaN'}),ex.note_target('separate',{'source_hours':-2}),ex.note_target('separate',{'other':1})):
            with self.assertRaises(ValueError):gm.decision('period_exception',self.key,target,'Note')
        with self.assertRaises(ValueError):gm.decision('period_exception','not a key',ex.note_target('review',{}),'Note')
    def test_tip_choice_scope_persistence_and_revoke(self):
        raw={'employee':'Test Person','job':'Server','hours':8,'cash':1,'non_cash':2,'gratuity':3}
        key=ex.row_key(P,DIGEST,2,raw);d=gm.decision('tip_row',key,ex.canonical(['toast-1',fixture.EMP]),'Verified original distribution')
        self.s.save(1,[d],'Operator');rev,state=self.s.read();self.assertEqual(state['tip_rows'][key],d)
        self.assertFalse(ex.period_records(state,'tip_rows',NEXT))
        self.assertEqual(gm.MappingStore(self.v,'production',fixture.OTHER,fixture.LOC['guid']).read(),(0,gm.empty()))
        self.s.save(rev,[gm.decision('tip_row_clear',key,'','Withdraw')],'Operator');self.assertFalse(self.s.read()[1]['tip_rows'])
    def test_concurrent_revision_conflict(self):
        d=gm.decision('period_exception',self.key,ex.note_target('review',{}),'Note')
        self.s.save(1,[d],'Operator')
        with self.assertRaises(fixture.GustoError):self.s.save(1,[d],'Other')

class EngineChoiceTests(unittest.TestCase):
    def setUp(self):
        self.esc=Escenario();self.addCleanup(self.esc.limpiar)
        self.g=self.esc.empleado('Gaslamp Quarter','Example','Ana',gusto_id='EX123',job='Taquero')
        self.other=self.esc.empleado('Gaslamp Quarter','Example','Ana',borrado=True,en_el_mapeo=False)
        self.b=self.esc.empleado('National City','Other','Berta',gusto_id='EX456')
        self.esc.turno(self.g,'2026-09-21',horas=8)
        self.rows={GASLAMP:reporte_de_tips(('Ana Example','Taquero',100)),BONITA:reporte_de_tips(('Berta Other','Taquero',10))}
        self.rows[GASLAMP][0].update(hours=7,cash=2,gratuity=3)
        self.key=ex.row_key(P,DIGEST,2,self.rows[GASLAMP][0]);self.decision=gm.decision('tip_row',self.key,ex.canonical([self.g,fixture.EMP]),'Verified original distribution')
    def run_engine(self, *, saved=True, digest=DIGEST, identity=fixture.EMP, job=True, target=None, verified=True, company=GASLAMP):
        with self.esc.configuracion() as client:
            decision=deepcopy(self.decision)
            if target: decision['target']=ex.canonical([target,fixture.EMP])
            snap=dict(employees=tp.load_employee_map(),jobs=ge.load_job_map() if job else {},individual_jobs={},templates=self.esc._templates,verified={self.b,self.g} if verified else {self.b},identity_links={self.g:identity},tip_rows={company:{self.key:decision}} if saved else {},tip_report_digests={GASLAMP:digest,BONITA:'b'*64})
            return ge.build(client,*P,self.rows,mapping_snapshot=snap,complete_csv=True)
    def gas(self,r): return next(t for t in r['tip_trace'] if t['company']==GASLAMP)
    def test_real_engine_recovers_components_without_changing_hours(self):
        a=self.run_engine(saved=False);b=self.run_engine()
        self.assertEqual(self.gas(a)['reason'],'nombre_ambiguo');self.assertEqual(self.gas(b)['reason'],'nombre_confirmado_por_operador');self.assertEqual(self.gas(b)['status'],'csv');self.assertAlmostEqual(b['tips_placed']-a['tips_placed'],105)
        self.assertEqual(w.tip_trace_reasons(b),[]);self.assertEqual(w.output_reasons(b),[])
        for k in ('hours_reported','hours_placed','hours_held','premium_reported','premium_placed','premium_held','gusto_shift_snapshot'):self.assertEqual(a[k],b[k])
        row=next(x for x in b['by_company'][GASLAMP] if x['gusto_employee_id']=='EX123');self.assertEqual(tuple(float(row[k]) for k in ('cash_tips','paycheck_tips','custom_earning_distributed_service_charges')),(2,100,3))
    def test_changed_report_digest_does_not_reuse(self):self.assertEqual(self.gas(self.run_engine(digest='c'*64))['reason'],'nombre_ambiguo')
    def test_changed_row_content_does_not_reuse(self):
        self.rows[GASLAMP][0]['non_cash']=101;self.assertEqual(self.gas(self.run_engine())['reason'],'nombre_ambiguo')
    def test_identity_changed_holds(self):self.assertEqual(self.gas(self.run_engine(identity=fixture.EMP2))['reason'],'confirmacion_propina_no_vigente')
    def test_unverified_candidate_holds(self):self.assertEqual(self.gas(self.run_engine(verified=False))['reason'],'confirmacion_propina_no_vigente')
    def test_unrelated_candidate_holds(self):self.assertEqual(self.gas(self.run_engine(target=self.b))['reason'],'confirmacion_propina_no_vigente')
    def test_wrong_company_ignored(self):self.assertEqual(self.gas(self.run_engine(company=BONITA))['reason'],'nombre_ambiguo')
    def test_job_still_required(self):self.assertEqual(self.gas(self.run_engine(job=False))['status'],'sin_destino')
    def test_system_account_never_assigned(self):
        self.rows[GASLAMP][0]['employee']='Online Ordering';self.key=ex.row_key(P,DIGEST,2,self.rows[GASLAMP][0]);self.decision['source']=self.key
        self.assertEqual(self.gas(self.run_engine())['status'],'cuenta_no_persona')
    def test_review_archive_intentionally_not_importable_header(self):
        r=self.run_engine();original=deepcopy(r)
        with zipfile.ZipFile(BytesIO(ex.review_zip(r,P))) as z:
            self.assertIn('NO IMPORTAR',z.read('LEER_NO_IMPORTAR.txt').decode())
            for company in (GASLAMP,BONITA):
                rows=list(csv.DictReader(StringIO(z.read('NO_IMPORTAR_'+company+'.csv').decode('utf-8-sig'))));self.assertEqual(len(rows),len(r['by_company'][company]));self.assertIn('NO_IMPORTAR',rows[0]);self.assertNotIn('gusto_employee_id',rows[0]);self.assertEqual(rows[0]['NO_IMPORTAR'],'SIMULACION')
                self.assertEqual(rows[0]['revision_regular_hours'],r['by_company'][company][0]['regular_hours'])
        self.assertEqual(r,original)

if __name__=='__main__': unittest.main()
