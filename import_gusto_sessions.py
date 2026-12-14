"""Run only on admin Ubuntu/WSL, not in Streamlit. No credential output."""
import argparse
import getpass
import json
import os
from pathlib import Path
import shutil
import subprocess
from gusto_client import GustoClient, GustoError, uuid
from gusto_vault import Vault

COMPANIES = {'bonita':'525d1510-05be-432c-b5a2-1fc2a1ac2de8',
             'gaslamp':'5ec45e98-8184-4c07-81f0-7af91d9e19db'}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--company', choices=COMPANIES, required=True)
    parser.add_argument('--environment', choices=['production','sandbox'], default='production')
    parser.add_argument('--company-uuid', help='UUID esperado (obligatorio para sandbox)')
    parser.add_argument('--profile', help='Ruta XDG_CONFIG_HOME del perfil')
    parser.add_argument('--replace', action='store_true', help='Recuperación: detener TODAS las instancias primero y autorizar un perfil nuevo')
    parser.add_argument('--init', action='store_true', help='Crear tabla con usuario autorizado para DDL')
    args = parser.parse_args()
    try:
        if args.environment == 'sandbox' and (not args.company_uuid or not args.profile):
            raise GustoError('Sandbox requiere UUID y perfil propios.')
        company = uuid(args.company_uuid or COMPANIES[args.company])
        if args.environment == 'production' and company != COMPANIES[args.company]:
            raise GustoError('UUID no coincide con la empresa de producción elegida.')
        profile = Path(args.profile or f'~/.config/gusto-{args.company}').expanduser().resolve()
        source = profile / 'gusto' / 'credentials.toml'
        if not source.is_file() or source.is_symlink() or source.stat().st_mode & 0o077:
            raise GustoError('Perfil ausente o permisos inseguros. Usa chmod 600 en credentials.toml.')
        if args.replace and input('¿App detenida y perfil recién autorizado? Escribe RECUPERAR: ') != 'RECUPERAR':
            raise GustoError('Recuperación cancelada.')
        binary = shutil.which('gusto') or str(Path.home()/'.gusto/bin/gusto')
        env = GustoClient(binary, company, 'not-used', args.environment)._env()
        env['XDG_CONFIG_HOME'] = str(profile)
        # Check identity on original profile (if whoami rotates, import new file).
        result, raw = GustoClient._capture([binary,'--version'],env)
        if result.returncode or raw.strip() != b'0.5.0':
            raise GustoError('Se requiere Gusto CLI v0.5.0.')
        vault = Vault(getpass.getpass('URL PostgreSQL (oculta): '), getpass.getpass('Clave Fernet (oculta): '))
        if args.init:
            vault.initialize()
        if not args.replace and vault.sql('SELECT 1 FROM public.gusto_oauth_sessions WHERE environment=%s AND company_uuid=%s', (args.environment, company), returning=True):
            raise GustoError('La sesión ya existe. No se consultó el perfil local ni se sobrescribió.')
        result, raw = GustoClient._capture([binary,'auth','whoami','--env',args.environment,'--json'],env)
        if result.returncode:
            raise GustoError('No se pudo verificar identidad OAuth. Reautoriza el perfil.')
        info = json.loads(raw)
        if info.get('ok') is False:
            raise GustoError('Sesión OAuth inválida.')
        info = info.get('data',info)
        if (info.get('environment') != args.environment or info.get('credential_source') != 'stored session'
            or info.get('resource',{}).get('type') != 'Company'
            or uuid(info.get('resource',{}).get('uuid')) != company):
            raise GustoError('Sesión no corresponde a empresa/ambiente solicitados.')
        # No stdout of whoami, credentials or database URL.
        vault.import_session(args.environment, company, source.read_bytes(), replace=args.replace)
        print(f'Sesión de {args.company} ({args.environment}) guardada cifrada. No vuelvas a usar este perfil local ni copias de sus tokens.')
    except Exception as exc:
        print(str(exc) if isinstance(exc,GustoError) else 'Importación fallida. Revisa perfil, CLI y configuración sin compartir secretos.')
        return 1
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
