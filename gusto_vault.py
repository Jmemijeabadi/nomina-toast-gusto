"""External encrypted storage for CLI OAuth sessions. No tokens in UI or logs."""
from __future__ import annotations
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import json
import os
import base64
from cryptography.fernet import Fernet, InvalidToken
from gusto_client import GustoError, uuid

SCHEMA = '''CREATE TABLE IF NOT EXISTS public.gusto_oauth_sessions (
 environment text NOT NULL CHECK (environment IN ('production','sandbox')),
 company_uuid uuid NOT NULL,
 ciphertext bytea NOT NULL,
 lease uuid,
 updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY (environment, company_uuid)
)'''

class Vault:
    def __init__(self, dsn, key):
        self.dsn = str(dsn)
        try:
            self.cipher = Fernet(str(key).encode())
        except (ValueError, TypeError):
            raise GustoError('GUSTO_VAULT_KEY inválida.') from None
        if not self.dsn:
            raise GustoError('Falta GUSTO_DATABASE_URL.')

    def connect(self):
        try:
            import psycopg
            # Force certificate and host validation, even if DSN supplies weaker settings.
            # Use system CA file (Ubuntu / Debian / Community Cloud).
            return psycopg.connect(self.dsn, sslmode='verify-full',
                                   sslrootcert='/etc/ssl/certs/ca-certificates.crt',
                                   connect_timeout=15, options='-c statement_timeout=15000 -c lock_timeout=5000')
        except Exception:
            raise GustoError('No se pudo conectar a PostgreSQL con TLS verificado. Revisa DSN, red y certificados.') from None

    def seal(self, environment, company, raw):
        if not raw or len(raw) > 1024 * 1024:
            raise GustoError('Archivo OAuth vacío o demasiado grande.')
        return self.cipher.encrypt(json.dumps({'environment':environment, 'company':uuid(company),
            'file':base64.b64encode(raw).decode()}).encode())

    def unseal(self, environment, company, blob):
        try:
            data = json.loads(self.cipher.decrypt(bytes(blob)))
            if data['environment'] != environment or data['company'] != uuid(company):
                raise ValueError
            return base64.b64decode(data['file'], validate=True)
        except (InvalidToken, ValueError, TypeError, KeyError):
            raise GustoError('No se pudo validar la sesión cifrada de esta empresa.') from None

    def initialize(self):
        self.sql(SCHEMA)

    def sql(self, statement, params=(), returning=False):
        try:
            with self.connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(statement, params)
                    return cur.fetchone() if returning else cur.rowcount
        except GustoError:
            raise
        except Exception:
            raise GustoError('Error de persistencia OAuth en PostgreSQL; revisa permisos y estado de la sesión.') from None

    def import_session(self, environment, company, raw, replace=False):
        blob = self.seal(environment, company, raw)
        company = uuid(company)
        if replace:
            # Administrative recovery only, after stopping all application instances.
            self.sql('''INSERT INTO public.gusto_oauth_sessions (environment,company_uuid,ciphertext)
                VALUES (%s,%s,%s) ON CONFLICT (environment,company_uuid) DO UPDATE
                SET ciphertext=EXCLUDED.ciphertext, lease=NULL, updated_at=now()''', (environment,company,blob))
        else:
            changed = self.sql('''INSERT INTO public.gusto_oauth_sessions (environment,company_uuid,ciphertext)
                VALUES (%s,%s,%s) ON CONFLICT DO NOTHING''', (environment,company,blob))
            if changed != 1:
                raise GustoError('Ya existe una sesión. No se sobrescribió. Para recuperar, detén la app y usa --replace.')

    def acquire(self, environment, company):
        lease = str(uuid4())
        # Commit before calling CLI. Other processes cannot use this token while leased.
        # A crash leaves a durable block, NOT a time-based retry with possibly stale refresh tokens.
        row = self.sql('''UPDATE public.gusto_oauth_sessions SET lease=%s, updated_at=now()
            WHERE environment=%s AND company_uuid=%s AND lease IS NULL RETURNING ciphertext''',
            (lease,environment,uuid(company)), returning=True)
        if row is None:
            raise GustoError('Sesión no importada, ocupada o bloqueada por una interrupción. No se reintenta automáticamente.')
        return lease, self.unseal(environment,company,row[0])

    def release(self, environment, company, lease, raw):
        blob = self.seal(environment,company,raw)
        count = self.sql('''UPDATE public.gusto_oauth_sessions SET ciphertext=%s, lease=NULL, updated_at=now()
            WHERE environment=%s AND company_uuid=%s AND lease=%s''',
            (blob,environment,uuid(company),lease))
        if count != 1:
            raise GustoError('No se pudo guardar la sesión renovada. Detén las consultas y recupera OAuth.')

    @contextmanager
    def session(self, environment, company):
        lease, raw = self.acquire(environment, company)
        with TemporaryDirectory(prefix='gusto_oauth_') as temp:
            root = Path(temp)
            folder = root / 'gusto'
            folder.mkdir(mode=0o700)
            path = folder / 'credentials.toml'
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd,'wb') as handle:
                handle.write(raw)
            try:
                yield root
            except BaseException:
                # Interrupted subprocess or uncertain rotation: retain durable lease.
                raise
            else:
                # Even on normal command/API errors, CLI may have refreshed already.
                # On process/DB crash lease stays blocked; never reuse stale credentials.
                if not path.is_file():
                    raise GustoError('La sesión OAuth desapareció; requiere recuperación administrativa.')
                self.release(environment,company,lease,path.read_bytes())
