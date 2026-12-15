"""Salario mínimo por empresa y año. Solo avisa: no cambia tarifas ni bloquea la descarga.

Plaza Bonita está en National City, que no tiene un mínimo propio: aplica el de
California. Gaslamp está dentro de la ciudad de San Diego, que tiene el suyo. No
incluye el mínimo de hospitalidad de San Diego (hoteles y centros de eventos).

Fuentes: dir.ca.gov (California: 16.50 en 2025, 16.90 en 2026, 17.40 en 2027) y
sandiego.gov (ciudad de San Diego: 17.25 en 2025, 17.75 en 2026, 18.35 en 2027).
Cada año hay que agregar el valor nuevo; sin él, la app avisa que falta en lugar
de comparar contra un mínimo viejo.

Se compara la tarifa de Gusto, que es la que se paga. Los turnos de asalariados
no se comparan: a ellos les aplica el umbral de salario de exentos.
"""
from decimal import Decimal, InvalidOperation

MINIMOS = {
    'tacos-franc-bonita-llc': {2025: Decimal('16.50'), 2026: Decimal('16.90'), 2027: Decimal('17.40')},
    'tacos-franc-gaslamp-llc': {2025: Decimal('17.25'), 2026: Decimal('17.75'), 2027: Decimal('18.35')},
}


def _money(value):
    try:
        x = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return x if x.is_finite() else None


def revisar(result):
    """Turnos con horas cuya tarifa de Gusto queda bajo el mínimo, y (empresa, año) sin mínimo registrado."""
    bajos, sin_minimo = [], set()
    for company, audit in sorted((result.get('gusto_run_audit') or {}).items()):
        for r in audit.get('salary') or []:
            horas = _money(r.get('Horas del turno'))
            if not horas or horas <= 0 or r.get('Salaried'):
                continue
            try:
                year = int(str(r.get('Fecha') or '')[:4])
            except ValueError:
                continue
            minimo = MINIMOS.get(company, {}).get(year)
            if minimo is None:
                sin_minimo.add((company, year))
                continue
            gusto = _money(r.get('Tarifa Gusto'))
            if gusto is not None and gusto < minimo:
                bajos.append({'Empresa': company, 'Empleado': r.get('Empleado Toast') or '', 'Fecha': r.get('Fecha'),
                              'Puesto Gusto': r.get('Puesto Gusto') or '', 'Horas': float(horas),
                              'Tarifa Gusto': str(gusto), 'Mínimo': str(minimo)})
    return bajos, sorted(sin_minimo)
