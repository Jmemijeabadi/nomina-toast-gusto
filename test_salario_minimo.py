"""Aviso de salario mínimo: compara la tarifa de Gusto por empresa y año (sin red)."""
import unittest
import salario_minimo as sm

BO, GL = 'tacos-franc-bonita-llc', 'tacos-franc-gaslamp-llc'


def shift(**kw):
    base = {'Empleado Toast': 'Persona', 'Fecha': '2026-12-01', 'Puesto Gusto': 'Server', 'Horas del turno': 6,
            'Tarifa Gusto': '20.00', 'Tarifa Toast': '20.00', 'Estado': 'OK'}
    base.update(kw); return base


def result(company, *rows):
    return {'gusto_run_audit': {company: {'salary': list(rows)}}}


class SalarioMinimo(unittest.TestCase):
    def test_city_of_san_diego_and_california(self):
        # 17.00 cumple el mínimo de California (Bonita) pero no el de la ciudad de San Diego (Gaslamp).
        low, missing = sm.revisar(result(BO, shift(**{'Tarifa Gusto': '17.00'})))
        self.assertEqual((low, missing), ([], []))
        low, _ = sm.revisar(result(GL, shift(**{'Tarifa Gusto': '17.00'})))
        self.assertEqual([(r['Tarifa Gusto'], r['Mínimo']) for r in low], [('17.00', '17.75')])

    def test_exact_minimum_is_not_flagged(self):
        self.assertEqual(sm.revisar(result(BO, shift(**{'Tarifa Gusto': '16.90'})))[0], [])
        self.assertEqual(len(sm.revisar(result(BO, shift(**{'Tarifa Gusto': '16.89'})))[0]), 1)

    def test_year_of_the_shift_decides(self):
        self.assertEqual(sm.revisar(result(GL, shift(Fecha='2025-12-30', **{'Tarifa Gusto': '17.50'})))[0], [])
        self.assertEqual(len(sm.revisar(result(GL, shift(Fecha='2027-01-02', **{'Tarifa Gusto': '17.75'})))[0]), 1)

    def test_missing_year_or_company_is_reported_not_guessed(self):
        low, missing = sm.revisar(result(BO, shift(Fecha='2028-01-05', **{'Tarifa Gusto': '1.00'})))
        self.assertEqual((low, missing), ([], [(BO, 2028)]))
        self.assertEqual(sm.revisar(result('otra-llc', shift()))[1], [('otra-llc', 2026)])

    def test_shift_without_toast_rate_is_compared_with_gusto(self):
        # Toast con tarifa 0 (no asalariado): la auditoría ya trae la tarifa de Gusto y se compara.
        from copy import deepcopy
        from gusto_reconcile import shift_rates
        from test_gusto_reconcile import E, SHIFT, ROW
        e = deepcopy(E); e['jobs'][0]['rate'] = '15.00'; e['jobs'][0]['compensations'][0]['rate'] = '15.00'
        rows = shift_rates([{**SHIFT, 'rate': 0, 'date': '2026-12-01'}], [e], [ROW])
        self.assertEqual(rows[0]['Estado'], 'Tarifa Toast ausente / no positiva: revisar')
        low, missing = sm.revisar(result(GL, *rows))
        self.assertEqual(([(r['Tarifa Gusto'], r['Mínimo']) for r in low], missing), ([('15.00', '17.75')], []))

    def test_salaried_zero_hours_and_unknown_rates_are_skipped(self):
        rows = (shift(Salaried=True, **{'Tarifa Gusto': '5'}), shift(**{'Horas del turno': 0, 'Tarifa Gusto': '5'}),
                shift(**{'Tarifa Gusto': None}), shift(Fecha=None), shift(**{'Tarifa Gusto': 'abc'}))
        self.assertEqual(sm.revisar(result(BO, *rows)), ([], []))


if __name__ == '__main__': unittest.main()
