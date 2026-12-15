"""Production workbench. streamlit run app.py.
Read-only Gusto; mapping decisions stored using the existing encrypted store.
Single supported entry point.
"""
from datetime import datetime, timedelta, timezone
from html import escape
import hmac
import os
import json
import pandas as pd
import streamlit as st
import gusto_streamlit as gs
import gusto_mapping_ui as ui
import gusto_mapping as gm
import gusto_preflight as pf
import gusto_dashboard as dash
import gusto_audit_v7 as av
import gusto_export as ge
import toast_payroll as tp
import payroll_workspace as w
import payroll_resolution as guided
import gusto_history as gh
import gusto_history_compare as hc
from gusto_debug import Aliases, report as debug_report

st.set_page_config(page_title='Nómina · Tacos El Franc',page_icon='💳',layout='wide',initial_sidebar_state='expanded')
S=st.session_state
C=w.COMPANIES
LABEL=w.LABEL

def now(): return datetime.now(timezone.utc)
def secret(k): return str(gs.setting(k,''))
def fmt(x): return f'{float(x):,.2f}'
def usd(x): return '$'+fmt(x)
def closed(end): return end<tp.dia_de_negocio()

def access():
    password=secret('APP_PASSWORD')
    if not password: st.error('Acceso no configurado. Contacta al administrador.'); st.stop()
    if S.get('expert_access'): return
    st.title('Nómina · Tacos El Franc')
    with st.form('expert_login'):
        value=st.text_input('Contraseña',type='password')
        if st.form_submit_button('Entrar',type='primary'):
            if hmac.compare_digest(value.encode(),password.encode()): S['expert_access']=True; st.rerun()
            else: st.error('Contraseña incorrecta.')
    st.stop()
access()
st.markdown('''<style>
.block-container{max-width:1440px;padding-top:2rem;padding-bottom:3rem} [data-testid="stSidebar"]{background:#f3f6fb} .navbrand{background:#172b4d;color:white;padding:18px;border-radius:12px;margin-bottom:12px} .navbrand strong{display:block;font-size:1.25rem} .navbrand small{color:#cbd5e1} .workspace-note{color:#475569;font-size:.9rem}
h1{font-size:2.15rem!important;letter-spacing:-.05em;margin-bottom:0!important}h2{font-size:1.4rem!important;letter-spacing:-.025em}h3{font-size:1.1rem!important}
[data-testid="stVerticalBlock"]{gap:.65rem}[data-testid="stMetric"]{border:1px solid #e2e8f0;padding:14px;border-radius:10px;background:white}
[data-testid="stSidebar"]{border-right:1px solid #e2e8f0}.eyebrow{font-size:.73rem;letter-spacing:.12em;text-transform:uppercase;color:#64748b;font-weight:700}
.state{font-size:.78rem;font-weight:700;padding:4px 9px;border-radius:5px;display:inline-block}.good{color:#166534;background:#dcfce7}.warn{color:#92400e;background:#fef3c7}.bad{color:#991b1b;background:#fee2e2}.neutral{color:#475569;background:#f1f5f9}
[data-testid="stVerticalBlockBorderWrapper"]{border-radius:12px!important} @media(max-width:700px){.block-container{padding-left:1rem;padding-right:1rem}}
</style>''',unsafe_allow_html=True)

def flag(text,style='neutral'):
    st.markdown(f'<span class="state {style}">{escape(text)}</span>',unsafe_allow_html=True)
def invalidate():
    for k in ('expert_run','expert_approval','expert_approval_at','expert_release_states','expert_release_at'): S.pop(k,None)

def error(stage,exc):
    ui.record_error(stage,exc); st.error('No se pudo completar la operación. Vuelve a consultar; si persiste, descarga el diagnóstico en Configuración.')

def toast():
    for key in ('TOAST_CLIENT_ID','TOAST_CLIENT_SECRET'):
        if not os.environ.get(key): os.environ[key]=secret(key)
    return tp.ToastClient.from_env()

def refresh_calendar():
    calendars={}; errors=[]; today=tp.dia_de_negocio()
    for c in C:
        try: calendars[c]=w.calendar_rows(gs.client(c),today-timedelta(days=120),today+timedelta(days=30))
        except Exception as e: ui.record_error('calendar:'+c,e); errors.append(LABEL[c])
    S['expert_calendars']=calendars; S['expert_calendar_at']=now(); S['expert_identity']=gs.connection_identity(); S['expert_calendar_errors']=errors
    return errors

def refresh_analysis(period):
    invalidate(); S['mapping_analysis_v6']={}; S['debug_catalogs_v5']={}; S['v8_verified_analysis']=[]
    for c in C: S.pop('mapping_snapshot_'+c,None)
    t=toast(); tp.set_session_data_dir(None)
    locations=tp.resolve_locations(t); configured=[l for l in locations if l['configured']]
    if sorted(l['company'] for l in configured)!=sorted(C): raise RuntimeError('La configuración de empresas no coincide.')
    S['expert_locations']=locations
    for l in configured:
        c=l['company']
        try:
            with st.spinner('Analizando '+LABEL[c]+'…'):
                S['mapping_snapshot_'+c]=ui.fetch(t,l)
                S['mapping_analysis_v6'][c]={**pf.read_period(t,l,period),'identity':gs.connection_identity()}
                S.setdefault('debug_errors_v5',{}).pop('period:'+c,None)
        except Exception as e: error('period:'+c,e)


def verified(period):
