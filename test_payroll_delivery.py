"""Offline regression: complete delivery, advisory wage differences, no partial Smart Import."""
from copy import deepcopy
from io import BytesIO, StringIO
from decimal import Decimal
import csv
import unittest
import zipfile
import gusto_export as ge
import payroll_delivery as delivery
import payroll_workspace as w
from test_payroll_workspace import A,B,P,release,result
from toast_falso import Escenario
import toast_payroll as tp
from datetime import date


def fixture():
    r=result(); r.update(tip_delivery='csv_completo',tips_a_mano=0,tips_a_mano_por_renglon=[],hours_held=67.67,hours_excluded=0,premium_held=0,premium_reported=0,premium_placed=0,hours_reported=77.67,tips_reported=597.34,tips_placed=20)
    r['by_company'][A][0]['paycheck_tips']='10'
    reports={}
    trace=[]
    for c,code in [(A,'a'),(B,'b')]:
        trace.append(dict(company=c,row=2,employee='Verified '+code,job='Server',hours=10,cash=0,non_cash=10,gratuity=0,total=10,status='csv',code=code,title='Server (Primary)',reason='nombre_exacto',toast_guid=code,candidates=[code]))
    for c,g,amount,reason,status in [(A,'k',136.08,'vinculo_no_verificado','identidad_pendiente'),(B,'r',100.92,'vinculo_no_verificado','identidad_pendiente'),(A,None,302.12,'nombre_ambiguo','sin_destino'),(B,None,38.22,'cuenta_sistema','cuenta_no_persona')]:
        trace.append(dict(company=c,row=1+sum(x['company']==c for x in trace)+1,employee=g or reason,job='Server',hours=0,cash=0,non_cash=amount,gratuity=0,total=amount,status=status,code=None,title=None,reason=reason,toast_guid=g,candidates=[g] if g else ([] if status=='cuenta_no_persona' else ['a','other'])))
    for c in (A,B):
        reports[c]={'digest':c,'rows':[{k:t[k] for k in ('employee','job','hours','cash','non_cash','gratuity')} for t in trace if t['company']==c],'total':sum(Decimal(str(t['total'])) for t in trace if t['company']==c)}
    r.update(tip_trace=trace,held_back=[dict(clave=g,nombre=g,sucursal=c,toast_guid=g,horas=h,regular=h,overtime=0,doble=0,prima=0,tips=t,motivo='Perfil sin destino') for c,g,h,t in [(A,'k',50.26,136.08),(B,'r',17.41,100.92)]],tips_held={'k':136.08,'r':100.92},tips_no_persona={'system':38.22},avisos=[{'nivel':'bloquea','tipo':'cuadre_tips','texto':'Legacy gap 302.12'}],problems=['Legacy gap 302.12'])
    r['mapping_v4']={'templates':deepcopy(r['by_company'])}
    for c,code,g,h in [(A,'a','k',50.26),(B,'b','r',17.41)]:
        r['gusto_shift_snapshot'][c]=[dict(toast_guid=g,hours=h,open=False),dict(toast_guid=code,hours=10,open=False)]
        r['gusto_run_audit'][c]={'reports':[{'Código':code,'Puesto':'Server (Primary)','Estado':'OK'}],'salary':[{'Estado':'Identidad o puesto sin verificar'},{'Estado':'Diferencia salarial'}]}
    delivery.attach(r,{'identity_links':{k:'uuid-'+k for k in ('a','b','k','r')}})
    return r,reports

def complete_fixture():
    r,reports=fixture()
    r.update(hours_reported=20,hours_placed=20,hours_held=0,tips_reported=20,
             held_back=[],tips_held={},tips_no_persona={},avisos=[],problems=[])
    r['tip_trace']=r['tip_trace'][:2]
    for c,code in ((A,'a'),(B,'b')):
        reports[c]['rows']=reports[c]['rows'][:1]; reports[c]['total']=Decimal('10')
        r['by_company'][c][0]['regular_hours']='10'
        r['gusto_shift_snapshot'][c]=[dict(toast_guid=code,hours=10,open=False,code=code,gusto_title='Server',identity_verified=True)]
        r['gusto_run_audit'][c]['salary']=[{'Estado':'Diferencia salarial','Horas del turno':10,'UUID empleado Gusto':'uuid-'+code}]
    return r,reports

class DeliveryTests(unittest.TestCase):
    def test_prior_period_four_pending_cases_never_releasable(self):
        r,reports=fixture(); self.assertTrue(w.final_reasons(r,complete_csv=True,with_warnings=True))
        self.assertTrue(release(result=r,reports=reports,complete_csv=True,with_warnings=True))
        self.assertTrue(w.final_reasons(r,complete_csv=True))
        self.assertEqual(delivery.totals(r)['tips'],Decimal('577.34'));self.assertEqual(delivery.totals(r)['hours'],Decimal('67.67'))
        with self.assertRaises(ValueError): delivery.delivery_zip(r,P)

    def test_complete_bundle_original_headers_no_pending_report(self):
        r,reports=complete_fixture(); self.assertEqual(release(result=r,reports=reports,complete_csv=True,with_warnings=True),[])
        z=zipfile.ZipFile(BytesIO(delivery.delivery_zip(r,P))); self.assertIsNone(z.testzip()); names=[n for n in z.namelist() if n.startswith('gusto_import')];self.assertEqual(len(names),2)
        self.assertEqual(len(z.namelist()),3); self.assertNotIn('NO_IMPORTAR_partidas_pendientes.csv',z.namelist())
        for n in names:self.assertEqual(next(csv.reader(StringIO(z.read(n).decode()))),list(ge.GUSTO_COLUMNS))
        self.assertIn('Diferencia salarial',z.read('LEER_ANTES_DE_PROCESAR.txt').decode())

    def test_tip_notices_for_the_operator(self):
        r,_=complete_fixture()
        r['avisos']+=[dict(nivel='accion',tipo=t,texto=x) for t,x in (('propina_a_puesto_unico_revisar','uno'),('propina_a_puesto_unico_revisar','uno'),
            ('sin_tips_del_pool','dos'),('efectivo_en_puesto_inesperado','tres'),('descansos_no_tomados','otro'),('tips_sin_ubicar','retenido'))]
        r['avisos'].append(dict(nivel='bloquea',tipo='sin_tips_del_pool',texto='bloqueo'))
        self.assertEqual(delivery.tip_notices(r),['uno','dos','tres'])
        self.assertEqual(delivery.tip_notices(complete_fixture()[0]),[])
        # No bloquean la descarga.
        r,_=complete_fixture();r['avisos']+=[dict(nivel='accion',tipo=t,texto=t) for t in delivery.TIP_NOTICES]
        self.assertEqual(delivery.policy_reasons(r),[])

    def test_only_advisory_rates_do_not_block(self):
        r,reports=complete_fixture()
        for status in ('Diferencia salarial','Turno anterior a tarifa vigente: revisar historial','Tarifa Toast ausente / no positiva: revisar'):
            r['gusto_run_audit'][A]['salary'][0]['Estado']=status
            self.assertEqual(release(result=r,reports=reports,complete_csv=True,with_warnings=True),[])

    def test_wrong_identity_or_destination_blocks_even_if_totals_match(self):
        for mutate in (lambda r:r['gusto_run_audit'][A]['salary'][0].update({'UUID empleado Gusto':'wrong'}),lambda r:r['gusto_shift_snapshot'][A][0].update(gusto_title='Wrong'),lambda r:r['gusto_shift_snapshot'][A][0].update(identity_verified=False),lambda r:r['confirmed_identities'].pop('a')):
            r,_=complete_fixture(); mutate(r); self.assertTrue(delivery.policy_reasons(r))

    def test_hours_cannot_move_between_companies_while_grand_total_matches(self):
        r,_=complete_fixture();r['by_company'][A][0]['regular_hours']='9';r['by_company'][B][0]['regular_hours']='11'
        self.assertTrue(delivery.policy_reasons(r))

    def test_one_cent_shift_between_components_blocks(self):
        r,_=complete_fixture(); r['by_company'][A][0].update(paycheck_tips='9.99',cash_tips='.01')
        self.assertTrue(delivery.policy_reasons(r))

    def test_old_partial_policy_cannot_be_approved(self):
        r,_=complete_fixture();r['delivery_policy']='csv_con_pendientes_v1'
        self.assertTrue(delivery.policy_reasons(r))

    def test_no_documented_exception_can_waive_held_amounts(self):
        r,_=fixture();r['period_exceptions']={'k':{'status':'separate'}}
        self.assertTrue(delivery.policy_reasons(r))

    def test_zero_net_pending_components_block_without_other_pending_items(self):
        r,_=complete_fixture()
        r['tip_trace'].append(dict(company=A,row=3,employee='System',job='System',hours=0,cash=1,non_cash=-1,gratuity=0,total=0,status='cuenta_no_persona',code=None,title=None,reason='cuenta_sistema',toast_guid=None,candidates=[]))
        self.assertTrue(delivery.policy_reasons(r))
        self.assertEqual(delivery.totals(r)['tips'],0)

    def test_missing_identity_blocks_even_if_profile_is_pending(self):
        r,_=complete_fixture();r['confirmed_identities'].pop('a');self.assertTrue(delivery.policy_reasons(r))
    def test_tip_only_unlinked_identity_blocks(self):
        r,_=fixture();r['tip_trace'][2]['toast_guid']='unknown';r['tip_trace'][2]['candidates']=['unknown'];self.assertTrue(delivery.policy_reasons(r))
    def test_removed_or_changed_trace_cannot_release(self):
        r,reports=complete_fixture();r['tip_trace'].pop();self.assertTrue(release(result=r,reports=reports,with_warnings=True,complete_csv=True))
        r,reports=complete_fixture();r['tip_trace'][0]['employee']='Different';self.assertTrue(release(result=r,reports=reports,with_warnings=True,complete_csv=True))
    def test_duplicate_trace_and_held_cannot_release(self):
        for key in ('tip_trace','held_back'):
            r,_=fixture();r[key].append(deepcopy(r[key][0]));self.assertTrue(delivery.policy_reasons(r))
    def test_corrupt_hours_or_missing_destination_blocks(self):
        for mut in (lambda r:r['held_back'][0].update(regular=0),lambda r:r['by_company'][A][0].update(regular_hours='9'),lambda r:r['gusto_run_audit'][A]['reports'][0].update(Estado='No válido'),lambda r:r['by_company'][A][0].update(title='Unknown'),lambda r:r['gusto_run_audit'].pop(A),lambda r:r['gusto_shift_snapshot'][A][0].update(open=True)):
            r,_=fixture();mut(r);self.assertTrue(delivery.policy_reasons(r))
    def test_real_integrity_problem_not_waived(self):
        r,_=complete_fixture();r['problems'].append('Unknown issue');self.assertTrue(delivery.policy_reasons(r))
        r,_=complete_fixture();r['avisos'].append(dict(nivel='bloquea',tipo='cuadre_horas',texto='Missing hours'));self.assertTrue(delivery.policy_reasons(r))
    def test_tip_gap_explained_by_pending_rows_is_not_reported_as_unexplained(self):
        r,_=fixture(); reasons=delivery.policy_reasons(r)
        self.assertNotIn('Legacy gap 302.12',reasons); self.assertNotIn('El motor registró un aviso bloqueante de integridad.',reasons)
        self.assertTrue(any('propinas o cargos sin destino' in x for x in reasons))
        # Sin filas pendientes el mismo aviso es un problema real y se queda.
        r,_=complete_fixture(); r['avisos'].append(dict(nivel='bloquea',tipo='cuadre_tips',texto='Gap real')); r['problems'].append('Gap real')
        reasons=delivery.policy_reasons(r); self.assertIn('Gap real',reasons); self.assertIn('El motor registró un aviso bloqueante de integridad.',reasons)
    def test_unverifiable_gusto_compensation_blocks_unless_salaried(self):
        for status in sorted(delivery.UNVERIFIABLE_RATE):
            r,reports=complete_fixture(); r['gusto_run_audit'][A]['salary'][0]['Estado']=status
            self.assertTrue(any('no es por hora' in x for x in delivery.policy_reasons(r)),status)
            r['gusto_run_audit'][A]['salary'][0]['Salaried']=True
            self.assertEqual(release(result=r,reports=reports,complete_csv=True,with_warnings=True),[],status)
    def test_minimum_wage_is_noted_in_the_delivery_but_does_not_block(self):
        r,reports=complete_fixture()
        r['gusto_run_audit'][B]['salary'][0].update({'Fecha':'2026-12-01','Tarifa Gusto':'17.00','Empleado Toast':'Persona B','Puesto Gusto':'Server'})
        self.assertEqual(release(result=r,reports=reports,complete_csv=True,with_warnings=True),[])
        text=zipfile.ZipFile(BytesIO(delivery.delivery_zip(r,P))).read('LEER_ANTES_DE_PROCESAR.txt').decode()
        self.assertIn('BAJO EL SALARIO MÍNIMO',text); self.assertIn('Gusto 17.00 / mínimo 17.75',text)
    def test_unconfigured_location_blocks_only_with_shifts(self):
        r,reports=complete_fixture()
        r['avisos'].append(dict(nivel='informativo',tipo='sucursal_sin_empresa_sin_horas',texto='Nueva existe sin turnos'))
        self.assertEqual(release(result=r,reports=reports,complete_csv=True,with_warnings=True),[])
        r['avisos'].append(dict(nivel='accion',tipo='sucursal_sin_empresa_con_horas',texto='Nueva tiene 3 turno(s)'))
        reasons=delivery.policy_reasons(r)
        self.assertTrue(any('sin empresa de Gusto' in x and 'Nueva tiene 3 turno(s)' in x for x in reasons))
        with self.assertRaises(ValueError): delivery.delivery_zip(r,P)
    def test_calendar_and_approval_guards_remain(self):
        r,reports=complete_fixture()
        from test_payroll_workspace import states
        s=states();s[A]['state']='processed'
        self.assertTrue(release(result=r,reports=reports,states=s,with_warnings=True,complete_csv=True))
        for k in ('closed','fresh','approved','checks','current'):
            self.assertTrue(release(result=r,reports=reports,with_warnings=True,complete_csv=True,**{k:False}))
    def test_net_zero_components_still_reported(self):
        r,_=fixture();t=r['tip_trace'][-1];t.update(cash=38.22,non_cash=-38.22,total=0);r['tips_reported']-=38.22;r['tips_no_persona']={}
        self.assertTrue(delivery.policy_reasons(r));self.assertEqual(delivery.totals(r)['tip_rows'],4);self.assertEqual(delivery.pending_rows(r)[-1]['Cheque'],-38.22)
    def test_exclusions_with_hours_never_silent(self):
        r,_=complete_fixture();r['hours_excluded']=1;self.assertTrue(delivery.policy_reasons(r))
    def test_identity_and_policy_bound_to_approval_signature(self):
        r,_=fixture();sig=w.content_signature(r);r['confirmed_identities']['r']='other';self.assertNotEqual(sig,w.content_signature(r))

class SingleJobFallback(unittest.TestCase):
    def test_single_verified_hourly_job_not_persisted_or_guessed(self):
        esc=Escenario();self.addCleanup(esc.limpiar)
        g=esc.empleado('National City','Example','Ana',gusto_id='PB123',job='Runner');b=esc.empleado('Gaslamp Quarter','Other','Berta',gusto_id='GL123',job='Prep')
        esc.turno(g,'2026-09-21',horas=8,job='Expo');esc.turno(b,'2026-09-21',horas=8,job='Prep')
        reports={A:[dict(employee='Ana Example',job='Expo',hours=8,cash=0,non_cash=0,gratuity=0)],B:[dict(employee='Berta Other',job='Prep',hours=8,cash=0,non_cash=0,gratuity=0)]}
        with esc.configuracion() as client:
            snap=dict(employees=tp.load_employee_map(),jobs={},individual_jobs={},templates=esc._templates,verified={g,b},rosters={A:[dict(employee_code='PB123',jobs=[dict(title='Runner',payment_unit='Hour')])],B:[dict(employee_code='GL123',jobs=[dict(title='Prep',payment_unit='Hour')])]})
            old=ge.build(client,date(2026,9,19),date(2026,10,2),reports,mapping_snapshot=snap,complete_csv=True)
            new=ge.build(client,date(2026,9,19),date(2026,10,2),reports,mapping_snapshot={**snap,'single_job_fallback':True},complete_csv=True)
            self.assertEqual(old['hours_held'],16);self.assertEqual(new['hours_placed'],16);self.assertEqual(new['hours_held'],0);self.assertEqual(snap['individual_jobs'],{});self.assertEqual(w.output_reasons(new),[])
            snap['rosters'][A][0]['jobs'].append(dict(title='Other',payment_unit='Hour'))
            multi=ge.build(client,date(2026,9,19),date(2026,10,2),reports,mapping_snapshot={**snap,'single_job_fallback':True},complete_csv=True)
            self.assertEqual(multi['hours_held'],8)

    def test_unique_real_hourly_job_reuses_identity_for_all_components(self):
        esc=Escenario(); self.addCleanup(esc.limpiar)
        g=esc.empleado('National City','Example','Ana',gusto_id='PB123',job='Runner'); b=esc.empleado('Gaslamp Quarter','Other','Berta',gusto_id='GL123',job='Prep')
        esc.turno(g,'2026-09-21',horas=8,job='Expo'); esc.turno(b,'2026-09-21',horas=8,job='Prep')
        reports={A:[dict(employee='Ana Example',job='Expo',hours=8,cash=2,non_cash=10,gratuity=3)],B:[dict(employee='Berta Other',job='Prep',hours=8,cash=1,non_cash=5,gratuity=2)]}
        with esc.configuracion() as client:
            snap=dict(employees=tp.load_employee_map(),jobs={('National City','expo'):'Wrong global role'},individual_jobs={},templates=esc._templates,verified={g,b},rosters={A:[dict(employee_code='PB123',jobs=[dict(title='Runner',payment_unit='Hour')])],B:[dict(employee_code='GL123',jobs=[dict(title='Prep',payment_unit='Hour')])]},single_job_fallback=True)
            r=ge.build(client,date(2026,9,19),date(2026,10,2),reports,mapping_snapshot=snap,complete_csv=True)
            self.assertEqual(r['hours_placed'],16);self.assertEqual(r['hours_held'],0);self.assertEqual(r['tips_placed'],23);self.assertEqual(r['tips_a_mano'],0)
            self.assertTrue(all(t['status']=='csv' for t in r['tip_trace']))
            self.assertEqual(w.tip_trace_reasons(r),[])
            self.assertEqual(sum(float(x['custom_earning_distributed_service_charges'] or 0) for rs in r['by_company'].values() for x in rs),5)
            self.assertEqual(snap['individual_jobs'],{})
            self.assertFalse([a for a in r['avisos'] if a['tipo']=='propina_a_puesto_unico_revisar'])

    def test_unusual_rows_sent_to_the_only_job_are_reported(self):
        # La ruta del único puesto no aplica las salvaguardas de single_tip_capture_title:
        # un ajuste negativo o una fila sin horas van al puesto, pero se avisan.
        esc=Escenario(); self.addCleanup(esc.limpiar)
        g=esc.empleado('National City','Example','Ana',gusto_id='PB123',job='Runner'); b=esc.empleado('Gaslamp Quarter','Other','Berta',gusto_id='GL123',job='Prep')
        esc.turno(g,'2026-09-21',horas=8,job='Expo'); esc.turno(b,'2026-09-21',horas=8,job='Prep')
        reports={A:[dict(employee='Ana Example',job='Expo',hours=8,cash=2,non_cash=10,gratuity=3),dict(employee='Ana Example',job='Expo',hours=0,cash=0,non_cash=-2.5,gratuity=0)],B:[dict(employee='Berta Other',job='Prep',hours=8,cash=1,non_cash=5,gratuity=2)]}
        with esc.configuracion() as client:
            snap=dict(employees=tp.load_employee_map(),jobs={('National City','expo'):'Wrong global role'},individual_jobs={},templates=esc._templates,verified={g,b},rosters={A:[dict(employee_code='PB123',jobs=[dict(title='Runner',payment_unit='Hour')])],B:[dict(employee_code='GL123',jobs=[dict(title='Prep',payment_unit='Hour')])]},single_job_fallback=True)
            r=ge.build(client,date(2026,9,19),date(2026,10,2),reports,mapping_snapshot=snap,complete_csv=True)
            self.assertEqual(r['tips_placed'],20.5); self.assertTrue(all(t['status']=='csv' for t in r['tip_trace']))
            found=[a for a in r['avisos'] if a['tipo']=='propina_a_puesto_unico_revisar']
            self.assertEqual(len(found),1); self.assertEqual(found[0]['nivel'],'accion')
            self.assertIn('ajuste negativo',found[0]['texto']); self.assertIn('no trae horas',found[0]['texto']); self.assertIn("'Runner'",found[0]['texto'])
