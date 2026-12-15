from unittest import TestCase
from unittest.mock import Mock,patch
from copy import deepcopy
from uuid import UUID
from gusto_client import GustoClient,GustoError
from gusto_history_pages import merge_pages,access_token,page_reader,retrieve
from gusto_history_compare import compare,evidence
from gusto_debug import Aliases
from test_gusto_integration import COMPANY,EMP,JOB,PAYROLL,BONITA,ROW,EMPLOYEE

class Pages(TestCase):
    def page(self,ids):
        return {'uuid':PAYROLL,'company_uuid':COMPANY,'processed':True,'pay_period':{'start_date':'2026-09-19','end_date':'2026-10-02'},'check_date':'2026-10-09','totals':{'gross_pay':'100'},'employee_compensations':[{'employee_uuid':str(UUID(int=i))} for i in ids]}
    def test_51_employees_three_pages(self):
        read=Mock(side_effect=[self.page(range(1,26)),self.page(range(26,51)),self.page([51])]); data=merge_pages(read,COMPANY,PAYROLL)
        self.assertEqual(len(data['employee_compensations']),51); self.assertEqual(data['_history_pagination']['pages'],3)
        self.assertEqual([x.args for x in read.call_args_list],[(1,25),(2,25),(3,25)])
    def test_exact_multiple_requires_empty_page(self):
        read=Mock(side_effect=[self.page(range(1,26)),self.page([])])
        self.assertEqual(merge_pages(read,COMPANY,PAYROLL)['_history_pagination']['pages'],2)
    def test_duplicate_pages_fail(self):
        read=Mock(return_value=self.page(range(1,26)))
        with self.assertRaises(GustoError): merge_pages(read,COMPANY,PAYROLL)
    def test_changed_totals_fail(self):
        second=self.page([26]); second['totals']['gross_pay']='200'
        with self.assertRaises(GustoError): merge_pages(Mock(side_effect=[self.page(range(1,26)),second]),COMPANY,PAYROLL)
    def test_wrong_company_fails(self):
        bad=self.page([1]);bad['company_uuid']=EMP
        with self.assertRaises(GustoError): merge_pages(Mock(return_value=bad),COMPANY,PAYROLL)
    def test_short_with_next_fails(self):
        bad=self.page([1]);bad['_history_has_next']=True
        with self.assertRaises(GustoError): merge_pages(Mock(return_value=bad),COMPANY,PAYROLL)
    def test_missing_rows_fails(self):
        bad=self.page([1]);del bad['employee_compensations']
        with self.assertRaises(GustoError): merge_pages(Mock(return_value=bad),COMPANY,PAYROLL)
    def test_access_token_environment_scope(self):
        raw=b'[sessions.production]\naccess_token="prod-fake"\n[sessions.sandbox]\naccess_token="sandbox-fake"'
        self.assertEqual(access_token(raw,'production'),'prod-fake')
        with self.assertRaises(GustoError): access_token(b'access_token="unscoped"','production')
    def test_cli_explicit_flags(self):
        c=Mock(company_uuid=COMPANY)
        with patch('gusto_history_pages.help_text',return_value='Options:\n --page <number>\n --per <number>'):
            page_reader(c,PAYROLL)(2,25)
        c._run.assert_called_once_with('payroll','show',PAYROLL,'--include','totals','--page','2','--per','25',allow_pagination=True)
    def test_raw_get_only(self):
        c=Mock(company_uuid=COMPANY)
        with patch('gusto_history_pages.help_text',side_effect=['','Usage: gusto api request <method> <path>']): page_reader(c,PAYROLL)(2,25)
        self.assertEqual(c._run.call_args.args[:3],('api','request','GET')); self.assertIn('page=2',c._run.call_args.args[3])
    def test_explicit_token_fallback(self):
        c=GustoClient('/fake',COMPANY,token='fake',environment='sandbox')
        with patch('gusto_history_pages.page_reader',return_value=None),patch('gusto_history_pages.direct_page',return_value=self.page([1])) as get:
            self.assertEqual(len(retrieve(c,PAYROLL)['employee_compensations']),1)
        get.assert_called_once_with(c,PAYROLL,'fake',1,25)

class Compare(TestCase):
    def setUp(self):
        self.a=Aliases(b't'*32); self.p=('2026-09-19','2026-10-02'); self.e=self.a.id(BONITA,'gusto',EMP); self.j=self.a.id(BONITA,'gusto_job',JOB)
        self.r={'mapping_v4':{'period':self.p},'by_company':{BONITA:[deepcopy(ROW)]},'tips_a_mano_por_renglon':[{'company':BONITA,'gusto_employee_id':'X123AB','puesto':'Server (Primary)','cheque':100,'efectivo':20,'gratuity':30}]}
        self.h={'company':BONITA,'period':list(self.p),'employee_count':1,'employees':[{'employee':self.e,'excluded':False}],'concepts':[self.record('hourly_compensations','Regular Hours',hours='20',amount='400'),self.record('fixed_compensations','Cash Tips',amount='150'),self.record('fixed_compensations','Meal Break Violation',amount='20')],'totals':{'gross_pay':'570'},'completeness':'pages_traversed','pagination':{'pages':1}}
    def record(self,g,n,**v): return dict(employee=self.e,job=self.j,group=g,concept=n,excluded=False,**v)
    def calc(self): return compare(self.r,{BONITA:self.h},{BONITA:[EMPLOYEE]},self.a,self.p)[BONITA]
    def test_manual_total_matches_not_classification(self):
        rs=self.calc()['rows']; self.assertTrue(any(r['concept']=='Tips + cargos' and r['status']=='Coincide' for r in rs));self.assertTrue(any(r['concept']=='Cash Tips' and r['status']=='Revisar clasificación manual de propinas' for r in rs))
    def test_tip_total_variation_not_engine_error(self):
        self.h['concepts'][1]['amount']='120'
        r=next(r for r in self.calc()['rows'] if r['concept']=='Tips + cargos')
        self.assertEqual(r['status'],'Variación histórica; verificar ajuste de propinas');self.assertEqual(r['delta'],'30.00')
    def test_hours_match(self): self.assertTrue(any(r['concept']=='Regular Hours' and r['status']=='Coincide' for r in self.calc()['rows']))
    def test_meal_units_not_mixed(self):
        rows=[r for r in self.calc()['rows'] if r['concept'].startswith('Meal Premium')];self.assertEqual({r['unit'] for r in rows},{'h','USD'});self.assertTrue(all(r['delta'] is None for r in rows))
    def test_partial_never_matches(self):
        self.h['completeness']='not_certified';self.assertNotIn('Coincide',self.calc()['counts'])
    def test_missing_employee_not_zero(self):
        self.h['employees']=[]; self.h['concepts']=[]
        self.assertTrue(any(r['concept']=='Regular Hours' and r['gusto'] is None for r in self.calc()['rows']))
    def test_duplicate_destination(self):
        self.r['by_company'][BONITA].append(deepcopy(ROW))
        with self.assertRaises(GustoError): self.calc()
    def test_period_mismatch(self):
        self.h['period']=['2026-10-03','2026-10-16']
        with self.assertRaises(GustoError): self.calc()
    def test_evidence_gap(self): self.assertEqual(evidence(self.h)['gross_minus_detail'],'0'); self.h['totals']['gross_pay']='600'; self.assertEqual(evidence(self.h)['gross_minus_detail'],'30')
    def test_rate_history_no_current_rate_guess(self):
        r=next(r for r in self.calc()['rows'] if r['concept']=='Tarifa regular efectiva histórica'); self.assertIsNone(r['calculated']); self.assertEqual(r['gusto'],'20.00')
    def test_rate_verified_single_rate(self):
        self.r['gusto_run_audit']={BONITA:{'salary':[{'UUID empleado Gusto':EMP,'UUID puesto Gusto':JOB,'Horas del turno':20,'Tarifa Gusto':'20','Estado':'OK'}]}}
        r=next(r for r in self.calc()['rows'] if r['concept']=='Tarifa regular efectiva histórica'); self.assertEqual(r['status'],'Coincide')

class VaultFallback(TestCase):
    def test_read_failure_releases_lease_without_rotation(self):
        from contextlib import contextmanager
        from tempfile import TemporaryDirectory
        from pathlib import Path
        events=[]
        class Vault:
            @contextmanager
            def session(self,env,company):
                with TemporaryDirectory() as tmp:
                    p=Path(tmp); (p/'gusto').mkdir(); (p/'gusto'/'credentials.toml').write_text('[production]\naccess_token="fake"')
                    events.append('acquire'); yield p; events.append('release')
        c=GustoClient('/fake',COMPANY,environment='production',vault=Vault())
        with patch('gusto_history_pages.page_reader',return_value=None),patch.object(c,'payroll_show',return_value=Pages().page([1])),patch('gusto_history_pages.direct_page',side_effect=GustoError('HTTP 403')):
            with self.assertRaises(GustoError): retrieve(c,PAYROLL)
        self.assertEqual(events,['acquire','release'])
    def test_ambiguous_slot_rejected(self):
        with self.assertRaises(GustoError): access_token(b'[production]\naccess_token="one"\n[sessions.production]\naccess_token="two"','production')
