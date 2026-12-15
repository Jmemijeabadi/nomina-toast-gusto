"""Offline release-gate regression: no production access or real worker data."""
import csv
from io import StringIO
import unittest
import payroll_workspace as w
from test_payroll_workspace import A,B,P,raw_report,result,release

NAME='EmployeeTipTotals-2026_11_14-2026_11_27.csv'

class ReleaseReadiness(unittest.TestCase):
    def test_valid_file_totals(self):
        self.assertFalse(w.output_reasons(result()))
    def test_actual_csv_hours_change(self):
        r=result(); r['by_company'][A][0]['regular_hours']='9'
        self.assertTrue(w.final_reasons(r))
    def test_actual_csv_tips_change(self):
        r=result(); r['by_company'][B][0]['paycheck_tips']='9'
        self.assertTrue(w.final_reasons(r))
    def test_premium_change(self):
        r=result(); r['by_company'][A][0]['missed_break_hours']='1'
        self.assertTrue(w.final_reasons(r))
    def test_duplicate_destinations(self):
        r=result(); r['by_company'][A].append(dict(gusto_employee_id='a',title='server'))
        self.assertTrue(w.output_reasons(r))
    def test_empty_company_file(self):
        r=result(); r['by_company'][B]=[]
        self.assertTrue(w.output_reasons(r))
    def test_invalid_or_negative_hours(self):
        for value in ('NaN','Infinity','-1','junk'):
            r=result();r['by_company'][A][0]['regular_hours']=value
            self.assertTrue(w.output_reasons(r))
    def test_manual_destination_and_double_payment(self):
        r=result(); r['tips_a_mano_por_renglon'][0]['gusto_employee_id']='other';self.assertTrue(w.output_reasons(r))
        r=result(); r['by_company'][A][0]['cash_tips']='10'; self.assertTrue(w.output_reasons(r))
        r=result(); r['tips_a_mano_por_renglon']*=2;self.assertTrue(w.output_reasons(r))
    def test_manual_export(self):
        r=result(); r['tips_a_mano_por_renglon'][0]['nombre']='=SUM(1)'
        row=next(csv.DictReader(StringIO(w.manual_csv(r))))
        self.assertEqual(row['cheque'],'10');self.assertEqual(row['nombre'],"'=SUM(1)")
    def test_header_only_or_ragged_report(self):
        raw=raw_report(); header=raw.splitlines()[0]+b'\n'
        for invalid in (header,header+b'Ana Perez,Server,8,10\n',raw.rstrip()+b',999\n'):
            with self.assertRaises(ValueError):w.report(NAME,invalid,P,A,{},True)
    def test_negative_hours_and_malformed_number(self):
        for raw in (raw_report().replace(b',8,',b',-8,'),raw_report(cash='1,00',total='100')):
            with self.assertRaises(ValueError):w.report(NAME,raw,P,A,{},True)
    def test_negative_tips_valid(self):
        self.assertEqual(w.report(NAME,raw_report(cash='-10',total='-10'),P,A,{},True)['total'],-10)
    def test_report_duplicate_different_encoding_and_order(self):
        raw=raw_report(); a=w.saved_report(NAME,raw,P,A,True);b=w.saved_report(NAME,b'\xef\xbb\xbf'+raw.replace(b'\r\n',b'\n'),P,B,True)
        self.assertIn('duplicate',w.validate_saved_reports({A:a,B:b},P,{})[1])
        lines=raw.splitlines(); extra=raw_report('Other Employee').splitlines()[1]; one=b'\n'.join([*lines,extra]); two=b'\n'.join([lines[0],extra,lines[1]])
        self.assertTrue(w.duplicate_reports({A:w.report(NAME,one,P,A,{},True),B:w.report(NAME,two,P,B,{},True)}))
    def test_report_amount_diff_blocks_release(self):
        self.assertTrue(release(reports={A:{'digest':'a','total':5},B:{'digest':'b','total':5}}))
        self.assertFalse(release(reports={A:{'digest':'a','total':10},B:{'digest':'b','total':10}}))
    def test_signature_includes_review_evidence(self):
        for key,value in [('avisos',[{'nivel':'accion','texto':'nuevo'}]),('warnings',['nuevo']),('revisar',['nuevo']),('mapping_v4',{'cross':[['A','B']]}),('turnos_tocados_despues_del_cierre',[{'horas':2}])]:
            r=result();before=w.content_signature(r);r[key]=value;self.assertNotEqual(before,w.content_signature(r))
    def test_blocking_warning_never_releases(self):
        for a in ({'nivel':'bloquea'},{'tipo':'semana_sin_confirmar'}):
            r=result();r['avisos']=[a];self.assertTrue(w.final_reasons(r))

if __name__=='__main__':unittest.main()
