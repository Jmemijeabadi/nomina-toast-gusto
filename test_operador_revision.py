"""Pantalla del operador (Preparar nómina): propinas ambiguas con evidencia, confirmaciones
que se pueden retirar, motivos de bloqueo visibles y motivo de cada partida retenida.
Sin servidor de Streamlit, credenciales ni base de datos."""
import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
import unittest
import gusto_mapping as gm
import payroll_delivery as delivery
import pandas as pd
import payroll_casos as casos
import payroll_exceptions as ex
import payroll_workspace as w
import workspace_ui_state as ux

SRC=Path(__file__).with_name('app.py').read_text(encoding='utf-8')
TREE=ast.parse(SRC)
A,B=w.COMPANIES
P=('2026-11-28','2026-12-11')


def load(names,ns):
    for name in names:
        f=next(n for n in TREE.body if isinstance(n,ast.FunctionDef) and n.name==name)
        exec(compile(ast.Module(body=[f],type_ignores=[]),'app.py','exec'),ns)
    return ns


def row(**kw):
    base=dict(company=A,row=2,employee='Ana',job='Server',hours=5,cash=0,non_cash=12.5,gratuity=0,total=12.5,status='sin_destino',reason='nombre_ambiguo',toast_guid=None,candidates=['g1','g2'])
    base.update(kw); return base


class TipCards(unittest.TestCase):
    def env(self,tip_rows=None):
        reports={A:{'digest':'d'*64,'rows':[{'employee':'Ana','job':'Server','hours':5,'cash':0,'non_cash':12.5,'gratuity':0}]}}
        found={A:(None,{'state':{'tip_rows':tip_rows or {}},'revision':1},None,None,None)}
        ns=dict(st=MagicMock(),exui=SimpleNamespace(tip_panel=Mock()),ex=ex,usd=lambda x:f'${x}',save_resolution=Mock(),casos=casos)
        load(('save_tip_decision','compact_tip','confirmed_tip_rows'),ns)
        return ns,found,reports

    def test_ambiguous_row_uses_the_evidence_card(self):
        ns,found,reports=self.env()
        for reason in ('nombre_ambiguo','confirmacion_propina_no_vigente'):
            ns['exui'].tip_panel.reset_mock()
            ns['compact_tip'](row(reason=reason),found,reports,P,'Tany')
            ns['exui'].tip_panel.assert_called_once()
        ns['exui'].tip_panel.reset_mock()
        cuenta=row(reason='cuenta_sistema',status='cuenta_no_persona',employee='Online Ordering')
        ns['compact_tip'](cuenta,found,reports,P,'Tany')
        ns['exui'].tip_panel.assert_not_called()
        ns['st'].info.assert_called_once_with(casos.md(casos.accion_propina(cuenta)))
        # En la tarjeta de un pendiente, el qué hacer ya está arriba: no se repite.
        ns['st'].info.reset_mock()
        ns['compact_tip'](cuenta,found,reports,P,'Tany',advice=False)
        ns['st'].info.assert_not_called()

    def test_confirmed_rows_can_be_reviewed_and_withdrawn(self):
        reports={A:{'digest':'d'*64,'rows':[{'employee':'Ana','job':'Server','hours':5,'cash':0,'non_cash':12.5,'gratuity':0}]}}
        key=ex.row_key(P,reports[A]['digest'],2,reports[A]['rows'][0])
        ns,found,reports=self.env({key:{'target':'["g1","u1"]','reason':'x'}})
        confirmed=row(status='csv',reason='nombre_confirmado_por_operador',toast_guid='g1')
        ns['confirmed_tip_rows'](found,{'tip_trace':[confirmed]},reports,P,'Tany')
        ns['exui'].tip_panel.assert_called_once()
        # Una fila pendiente (aunque tenga confirmación vencida) va en su tarjeta, no aquí:
        # mostrarla dos veces repetiría las llaves de los widgets.
        ns['exui'].tip_panel.reset_mock()
        ns['confirmed_tip_rows'](found,{'tip_trace':[row(reason='confirmacion_propina_no_vigente')]},reports,P,'Tany')
        ns['exui'].tip_panel.assert_not_called()

    def test_save_callback_keeps_the_signature(self):
        ns,found,reports=self.env()
        ns['save_tip_decision'](found)(A,'tip_row','src','tgt','motivo','Tany')
        ns['save_resolution'].assert_called_once_with(A,found,'tip_row','src','tgt','motivo','Tany')


class BlockedWithoutCards(unittest.TestCase):
    def test_blockers_without_a_case_get_their_own_row(self):
        st=MagicMock(); S={}
        ns=load(('pending_table','show_case_table','compact_pending'),dict(st=st,S=S,ux=SimpleNamespace(action_cases=Mock(return_value={})),gm=gm,delivery=delivery,casos=casos,pd=pd,tp=SimpleNamespace(load_employee_map=lambda:{}),C=w.COMPANIES,LABEL=w.LABEL,fmt=str,usd=str,compact_person=Mock(),compact_tip=Mock()))
        ns['compact_pending']({},{},{},P,'Tany',[A+': turnos abiertos.','Faltan $5.00 en el cuadre.'])
        st.subheader.assert_called_once_with('Qué falta para poder descargar')
        frame=st.table.call_args.args[0]
        self.assertEqual(list(frame['Caso']),['Turnos abiertos','Control de la app'])
        self.assertEqual(list(frame['Sucursal']),[w.LABEL[A],'—'])
        self.assertEqual(frame['Qué está pendiente'][1],'Faltan \\$5.00 en el cuadre.')
        self.assertEqual(frame['Qué hacer'][1],casos.DESARROLLO)
        st.selectbox.assert_not_called()
        # Los mensajes técnicos siguen a la mano, pero cerrados y debajo de la tabla.
        st.expander.assert_called_once_with('Mensajes técnicos del control de descarga',expanded=False)
        written=[c.args[0] for c in st.write.call_args_list]
        self.assertIn('• '+w.LABEL[A]+': turnos abiertos.',written)
        self.assertIn('• Faltan \\$5.00 en el cuadre.',written)


class HeldReasons(unittest.TestCase):
    def test_card_carries_the_engine_reason_and_a_neutral_label(self):
        d={'people':[{'guid':'p','firstName':'Persona'}],'jobs':[],'effective':{'identity_links':{'p':'uuid-p'},'employees':{'p':{'gusto_employee_id':'cod-p'}}}}
        a={'shifts':[{'toast_id':'p','toast_job_id':'j','hours':8}],'people':{'p':8}}
        found={A:(None,d,a,None,{'rows':[]})}
        r={'held_back':[{'toast_guid':'p','horas':8,'prima':0,'motivo':'su id de Gusto no aparece en la plantilla'}],'gusto_shift_snapshot':{A:[{'toast_guid':'p'}]},'tip_trace':[]}
        case=ux.action_cases(found,r,gm,delivery)['person',A,'p']
        self.assertEqual(case['reasons'],['Su id de Gusto no aparece en la plantilla'])
        self.assertTrue(case['label'].startswith('Revisar destino'))


if __name__=='__main__': unittest.main()
