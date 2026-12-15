"""Adaptador Gusto CLI v0.5.0. No ejecuta pagos ni escribe en producción."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.request import urlopen
from uuid import UUID

CLI_VERSION = 'v0.5.0'


class GustoError(RuntimeError):
    pass


def uuid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise GustoError('UUID de Gusto inválido o ausente.') from None


def cli_binary(configured='', checksum=''):
    """En Community Cloud no hace falta Docker: descarga opt-in y verificada.

    El checksum se fija en Secrets, desde el manifiesto del release oficial.
    No se ejecuta ningún script remoto ni se descarga una versión latest.
    """
    if configured:
        path = shutil.which(configured)
        if not path:
            raise GustoError('GUSTO_CLI_PATH no apunta a un ejecutable.')
        return path
    if not checksum:
        path = shutil.which('gusto') or str(Path.home() / '.gusto/bin/gusto')
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        raise GustoError('Instala Gusto CLI o configura GUSTO_CLI_SHA256 para Streamlit Cloud.')
    if not re.fullmatch(r'[a-fA-F0-9]{64}', checksum):
        raise GustoError('GUSTO_CLI_SHA256 debe contener 64 caracteres hexadecimales.')
    if platform.system() != 'Linux' or platform.machine() not in ('x86_64', 'amd64'):
        raise GustoError('La instalación automática requiere Linux x64; usa GUSTO_CLI_PATH.')
    folder = Path.home() / '.cache' / 'payroll-gusto' / CLI_VERSION
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / 'gusto'
    def digest(p):
        with p.open('rb') as handle:
            h = hashlib.sha256()
            while chunk := handle.read(1024 * 1024):
                h.update(chunk)
            return h.hexdigest()
    if path.is_file() and digest(path) == checksum.lower():
        return str(path)
    url = f'https://github.com/Gusto/gusto-cli/releases/download/{CLI_VERSION}/gusto-linux-x64'
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as output:
            tmp = Path(output.name)
            with urlopen(url, timeout=45) as response:
                if not response.geturl().startswith('https://'):
                    raise GustoError('Descarga no HTTPS.')
                remaining = 150 * 1024 * 1024
                while chunk := response.read(1024 * 1024):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise GustoError('Binario inesperadamente grande.')
                    output.write(chunk)
        if digest(tmp) != checksum.lower():
            raise GustoError('SHA-256 de Gusto CLI no coincide. No se ejecutó el binario.')
        tmp.chmod(0o700)
        os.replace(tmp, path)
        return str(path)
    except OSError:
        raise GustoError('No se pudo instalar Gusto CLI. Revisa red y configuración.') from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


class GustoClient:
    def __init__(self, binary, company_uuid, token=None, environment='sandbox', vault=None):
        self.binary = binary
        self.company_uuid = uuid(company_uuid)
        self.token = str(token or '').strip()
        self.vault = vault
        if vault is None and (not self.token or '\n' in self.token or '\r' in self.token):
            raise GustoError('Falta un access token válido para esta empresa y ambiente.')
        if environment not in ('sandbox', 'production'):
            raise GustoError('Ambiente Gusto inválido.')
        self.environment = environment

    def _env(self):
        # No heredar secretos de Toast, overrides de URL ni tokens de otra empresa.
        allowed = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'SYSTEMROOT')
        return {**{k: os.environ[k] for k in allowed if k in os.environ},
                'NO_COLOR': '1', 'GUSTO_CLI_VERSION': CLI_VERSION, 'GUSTO_CLI_AUTO_UPDATE': 'off', 'GUSTO_CLI_FEEDBACK_NUDGE': 'off'}

    def _run(self, *args, company=True, write=False, allow_pagination=False):
        if write and self.environment != 'sandbox':
            raise GustoError('Esta versión bloquea escrituras en producción.')
        cmd = [self.binary, '--json', '--env', self.environment, *args]
        if company:
            cmd += ['--company-uuid', self.company_uuid]
        if self.vault is None:
            cmd += ['--token-stdin']
        if write:
            cmd += ['--confirm']
        try:
            if self.vault is None:
                result, raw = self._capture(cmd, self._env(), self.token + '\n')
            else:
                with self.vault.session(self.environment, self.company_uuid) as root:
                    env = self._env()
                    # Isolate all CLI configuration and caches; never inherit auth overrides.
                    env.update(HOME=str(root), XDG_CONFIG_HOME=str(root),
                               XDG_CACHE_HOME=str(root / 'cache'), XDG_DATA_HOME=str(root / 'data'),
                               XDG_STATE_HOME=str(root / 'state'))
                    result, raw = self._capture(cmd, env)
        except (OSError, subprocess.TimeoutExpired):
            raise GustoError('CLI no disponible o timeout. Si era una escritura, verifica el borrador antes de repetir.') from None
        try:
            envelope = json.loads(raw)
        except ValueError:
            raise GustoError('La CLI no devolvió JSON válido. Revisa su versión.') from None
        if not isinstance(envelope, dict) or result.returncode != 0 or envelope.get('ok') is not True:
            error = envelope.get('error', {}) if isinstance(envelope, dict) else {}
            code = str(error.get('code', 'unknown')) if isinstance(error, dict) else 'unknown'
            code = code if re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', code) else 'unknown'
            # No mostrar stdout, stderr ni el body de Gusto (PII).
            raise GustoError(f'Gusto CLI: {code} (exit {result.returncode}). Revisa token, permisos y versión; no reintentes escrituras a ciegas.')
        if envelope.get('next') and not allow_pagination:
            raise GustoError('Respuesta paginada incompleta; no se permite utilizarla.')
        if 'data' not in envelope:
            raise GustoError('Respuesta de Gusto sin data.')
        data=envelope['data']
        if allow_pagination and isinstance(data,dict) and envelope.get('next'):
            data={**data,'_history_has_next':True}
        return data

    @staticmethod
    def _capture(cmd, env, token=None):
        # Gusto v0.5.0 truncó JSON de >64 KB con pipes en la prueba real de Bonita.
        with tempfile.TemporaryFile(mode='w+b') as output:
            kwargs = {'stdout': output, 'stderr': subprocess.DEVNULL, 'env': env,
                      'timeout': 180, 'check': False}
            if token is not None:
                kwargs.update(input=token.encode())
            else:
                kwargs['stdin'] = subprocess.DEVNULL
            result = subprocess.run(cmd, **kwargs)
            output.seek(0)
            raw = output.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                raise GustoError('Respuesta Gusto demasiado grande.')
            return result, raw

    def pay_periods(self, start, end):
        data = self._run('pay-schedule', 'periods', '--start-date', str(start), '--end-date', str(end))
        if not isinstance(data, list):
            raise GustoError('Formato inesperado de periodos.')
        return data

    def payroll_show(self, payroll_uuid):
        data = self._run('payroll', 'show', uuid(payroll_uuid), '--include', 'totals')
        if not isinstance(data, dict):
            raise GustoError('Formato inesperado de nómina.')
        return data

    def payroll_show_all(self, payroll_uuid):
        from gusto_history_pages import retrieve
        return retrieve(self, payroll_uuid)

    def employees(self, *, include_identity_hints=False, status='active'):
        if status not in ('active','all'): raise GustoError('Filtro de empleados inválido.')
        data = self._run('employee', 'list', '--all', *(['--status','all'] if status=='all' else []))
        if not isinstance(data, dict) or not isinstance(data.get('employees'), list):
            raise GustoError('Formato inesperado del listado de empleados.')
        if not isinstance(data.get('summary'), dict) or data['summary'].get('filter_applied') != status or data['summary'].get('total' if status=='all' else 'active') != len(data['employees']):
            raise GustoError('Listado de empleados incompleto.')
        if status=='all':
            buckets={'active':0,'onboarding':0,'terminated':0}
            for e in data['employees']:
                k='terminated' if e.get('terminated') is True else 'active' if e.get('onboarding_status')=='onboarding_completed' else 'onboarding'
                buckets[k]+=1
            if any(data['summary'].get(k)!=v for k,v in buckets.items()):
                raise GustoError('Conteos del catálogo histórico de Gusto no coinciden.')
        if any(uuid(e.get('company_uuid')) != self.company_uuid for e in data['employees']):
            raise GustoError('La respuesta contiene empleados de otra empresa.')
        if len({uuid(e.get('uuid')) for e in data['employees']}) != len(data['employees']):
            raise GustoError('Empleados duplicados en la respuesta.')
        # No conservar SSN, DOB, datos bancarios, retenciones u otros campos ajenos.
        return [{**{k:e.get(k) for k in ('uuid','company_uuid','employee_code','first_name','last_name','terminated','onboarding_status','preferred_first_name') + (('email','work_email') if include_identity_hints else ())},
                 'jobs': [{**{k:j.get(k) for k in ('uuid','title','rate','payment_unit','primary','current_compensation_uuid')},
                           'compensations': [{k:c.get(k) for k in ('uuid','effective_date','rate','payment_unit')}
                                             for c in (j.get('compensations') or [])]}
                          for j in (e.get('jobs') or [])]} for e in data['employees']]

    def jobs(self, employee_uuid):
        data = self._run('api', 'request', 'GET', f'/v1/employees/{uuid(employee_uuid)}/jobs', company=False)
        if not isinstance(data, list):
            raise GustoError('Formato inesperado de puestos.')
        return data

    def payrolls(self, start, end, status='unprocessed'):
        if status not in ('processed', 'unprocessed', 'processed,unprocessed'):
            raise GustoError('Filtro de nómina inválido.')
        data = self._run('payroll', 'list', '--processing-status', status, '--payroll-type', 'regular',
                         '--start-date', str(start), '--end-date', str(end))
        if not isinstance(data, list):
            raise GustoError('Formato inesperado de nóminas.')
        if any(uuid(p.get('company_uuid')) != self.company_uuid for p in data):
            raise GustoError('La respuesta de nóminas no corresponde a la empresa.')
        return data

    def prepare(self, payroll_uuid):
        data = self._run('payroll', 'prepare', uuid(payroll_uuid), write=True)
        if not isinstance(data, dict):
            raise GustoError('Respuesta inesperada al preparar nómina.')
        return data

    def update(self, payroll_uuid, rows):
        if self.environment != 'sandbox':
            raise GustoError('Esta versión bloquea escrituras en producción.')
        if not rows:
            raise GustoError('No hay cambios aprobados.')
        # Campos explícitos; no se incluyen compensaciones ajenas al plan.
        fields = ['employee_uuid', 'job_uuid', 'version', 'paycheck_tips', 'cash_tips']
        with tempfile.TemporaryDirectory(prefix='gusto_draft_') as directory:
            path = Path(directory) / 'update.csv'
            with path.open('w', newline='', encoding='utf-8') as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            return self._run('payroll', 'update', uuid(payroll_uuid), '--input', str(path), write=True)
