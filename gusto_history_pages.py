"""Read-only paginated payroll retrieval; uses the existing isolated OAuth vault."""
from urllib.parse import urlencode
from decimal import Decimal
import re
import subprocess
import tempfile
import json
from gusto_client import GustoError, uuid

PAGE_SIZE=25
MAX_PAGES=100

def merge_pages(read, company, payroll):
    """Explicit pages, stable metadata, unique employees; never return a partial result."""
    first=None; seen=set(); all_rows=[]
    for page in range(1,MAX_PAGES+1):
        data=read(page,PAGE_SIZE)
        if not isinstance(data,dict) or uuid(data.get('uuid') or data.get('payroll_uuid'))!=payroll or uuid(data.get('company_uuid'))!=company:
            raise GustoError('Página histórica de otra nómina o empresa.')
        if data.get('processed') is not True or data.get('off_cycle') is True or data.get('external') is True:
            raise GustoError('La consulta histórica requiere nómina regular procesada.')
        meta={k:data.get(k) for k in ('pay_period','check_date','processed','off_cycle','external','version','totals')}
        if first is None: first=data; baseline=meta
        elif meta!=baseline: raise GustoError('La nómina cambió entre páginas; consulta nuevamente.')
        rows=data.get('employee_compensations')
        if not isinstance(rows,list) or len(rows)>PAGE_SIZE: raise GustoError('La paginación histórica devolvió un tamaño inesperado.')
        for row in rows:
            if not isinstance(row,dict): raise GustoError('Registro histórico inválido.')
            eid=uuid(row.get('employee_uuid'))
            if eid in seen: raise GustoError('Página repetida o empleado duplicado; histórico no utilizable.')
            seen.add(eid); all_rows.append(row)
        if len(rows)<PAGE_SIZE:
            if data.get('_history_has_next'): raise GustoError('Página corta con continuación: histórico no verificable.')
            if not all_rows: raise GustoError('Nómina histórica sin compensaciones.')
            return {**first,'employee_compensations':all_rows,'_history_pagination':{'pages':page,'page_size':PAGE_SIZE,'employees':len(all_rows),'termination':'short_page'}}
    raise GustoError('Se alcanzó el límite de páginas; no se utiliza información parcial.')

def help_text(client,*args):
    try:
        with tempfile.TemporaryDirectory() as root:
            env=client._env(); env.update(HOME=root,XDG_CONFIG_HOME=root,XDG_CACHE_HOME=root,XDG_DATA_HOME=root,XDG_STATE_HOME=root)
            p=subprocess.run([client.binary,*args,'--help'],env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=15,check=False)
            return p.stdout.decode(errors='replace') if p.returncode==0 else ''
    except (OSError,subprocess.TimeoutExpired): return ''

def has_flag(text,flag):
    return bool(re.search(r'(?<![\w-])'+re.escape(flag)+r'(?![\w-])',text))

def page_reader(client,pid):
    """Prefer explicit CLI flags, then its documented raw GET surface if advertised."""
    h=help_text(client,'payroll','show')
    per=next((f for f in ('--per','--per-page','--page-size') if has_flag(h,f)),None)
    if per and has_flag(h,'--page'):
        return lambda p,n:client._run('payroll','show',pid,'--include','totals','--page',str(p),per,str(n),allow_pagination=True)
    h=help_text(client,'api','request')
    # Only use a syntax actually advertised by the installed CLI.
    usage=next((line.lower() for line in h.splitlines() if line.lower().startswith('usage:')), '')
    if re.search(r'<method>\s+<(?:path|endpoint|url)>',usage):
        return lambda p,n:client._run('api','request','GET',f'/v1/companies/{client.company_uuid}/payrolls/{pid}?'+urlencode({'include':'totals','page':p,'per':n}),company=False,allow_pagination=True)
    if re.search(r'<(?:path|endpoint|url)>',usage) and has_flag(h,'--method'):
        return lambda p,n:client._run('api','request',f'/v1/companies/{client.company_uuid}/payrolls/{pid}?'+urlencode({'include':'totals','page':p,'per':n}),'--method','GET',company=False,allow_pagination=True)
    return None

def access_token(raw,environment):
    """Require one explicitly environment-scoped token; never search other slots."""
    import tomllib
    try: tree=tomllib.loads(raw.decode('utf-8'))
    except (ValueError,UnicodeError): raise GustoError('Formato OAuth no reconocido para lectura paginada.') from None
    slots=[]
    def visit(node):
        if not isinstance(node,dict): return
        for k,v in node.items():
            if k==environment and isinstance(v,dict): slots.append(v)
            elif k not in ('production','sandbox'): visit(v)
    visit(tree)
    if len(slots)!=1: raise GustoError('No se identificó una única sesión OAuth del ambiente solicitado.')
    tokens=[]
    def find(node):
        for k,v in node.items():
            if k in ('access_token','accessToken') and isinstance(v,str): tokens.append(v)
            elif isinstance(v,dict) and k not in ('production','sandbox'): find(v)
    find(slots[0])
    if len(tokens)!=1 or not re.fullmatch(r'[\x21-\x7e]+',tokens[0]): raise GustoError('No se identificó un token OAuth inequívoco.')
    return tokens[0]

def direct_page(client,pid,token,page,per):
    import requests
    host='https://api.gusto.com' if client.environment=='production' else 'https://api.gusto-demo.com'
    url=f'{host}/v1/companies/{client.company_uuid}/payrolls/{pid}'
    try:
        with requests.Session() as s:
            s.trust_env=False
            with s.get(url,params={'include':'totals','page':page,'per':per},headers={'Authorization':'Bearer '+token,'Accept':'application/json','X-Gusto-API-Version':'2025-06-15'},timeout=(10,60),allow_redirects=False,stream=True) as r:
                if r.status_code!=200: raise GustoError(f'Consulta histórica GET: HTTP {r.status_code}. No se usa información parcial.')
                raw=bytearray()
                for chunk in r.iter_content(65536):
                    raw.extend(chunk)
                    if len(raw)>32*1024*1024: raise GustoError('Página histórica demasiado grande.')
                data=json.loads(raw)
                if not isinstance(data,dict): raise GustoError('Formato histórico GET inesperado.')
                total_pages=r.headers.get('X-Total-Pages')
                if total_pages is not None:
                    if not total_pages.isdigit(): raise GustoError('Metadato de paginación inválido.')
                    if int(total_pages)>page: data['_history_has_next']=True
                return data
    except (requests.RequestException,ValueError): raise GustoError('No se pudo recuperar una página histórica de Gusto.') from None

def retrieve(client,payroll):
    pid=uuid(payroll)
    read=page_reader(client,pid)
    if read is not None: return merge_pages(read,client.company_uuid,pid)
    # CLI owns refresh; do not implement a second refresh flow or modify credentials.
    if client.vault is None:
        return merge_pages(lambda p,n:direct_page(client,pid,client.token,p,n),client.company_uuid,pid)
    first=client.payroll_show(pid)  # existing proven CLI path, refresh persisted before direct GET
    if first.get('processed') is not True or first.get('off_cycle') is True or first.get('external') is True or uuid(first.get('company_uuid'))!=client.company_uuid or uuid(first.get('uuid') or first.get('payroll_uuid'))!=pid:
        raise GustoError('Nómina histórica no válida para lectura paginada.')
    failure=None; result=None
    with client.vault.session(client.environment,client.company_uuid) as root:
        # Expected read-only failures must release the lease; no direct call rotates OAuth.
        try:
            token=access_token((root/'gusto'/'credentials.toml').read_bytes(),client.environment)
            result=merge_pages(lambda p,n:direct_page(client,pid,token,p,n),client.company_uuid,pid)
        except (GustoError,OSError) as e:
            failure=e if isinstance(e,GustoError) else GustoError('No se pudo leer la sesión OAuth aislada.')
    if failure: raise failure
    return result
