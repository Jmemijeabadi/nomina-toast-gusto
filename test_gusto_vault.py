"""Offline tests with synthetic sessions; DB operations use a fake adapter."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from cryptography.fernet import Fernet
from gusto_vault import Vault
from gusto_client import GustoClient, GustoError
from test_gusto_integration import COMPANY, EMP, JOB, EMPLOYEE, PAYROLL
OTHER = '77777777-7777-4777-8777-777777777777'

class MemoryVault(Vault):
    def __init__(self):
        super().__init__('fake',Fernet.generate_key().decode())
        self.rows = {}
        self.lock = threading.Lock()
    def sql(self, statement, params=(), returning=False):
        with self.lock:
            if 'INSERT INTO' in statement:
                env,company,blob = params
                k = (env,company)
                if k in self.rows and 'DO NOTHING' in statement: return 0
                self.rows[k] = (blob,None)
                return 1
            if 'RETURNING ciphertext' in statement:
                lease,env,company = params
                k = (env,company)
                if k not in self.rows or self.rows[k][1]: return None
                blob = self.rows[k][0]
                self.rows[k] = (blob,lease)
                return (blob,)
            if 'SET ciphertext=' in statement:
                blob,env,company,lease = params
                k = (env,company)
                if self.rows[k][1] != lease: return 0
                self.rows[k] = (blob,None)
                return 1
            raise AssertionError('Unexpected SQL')

class TestVault(unittest.TestCase):
    def setUp(self):
        self.v = MemoryVault()
        self.v.import_session('production',COMPANY,b'synthetic initial')
    def test_encrypted_and_bound(self):
        blob = self.v.rows['production',COMPANY][0]
        self.assertNotIn(b'synthetic initial',blob)
        with self.assertRaises(GustoError): self.v.unseal('production',OTHER,blob)
        with self.assertRaises(GustoError): self.v.unseal('sandbox',COMPANY,blob)
        with self.assertRaises(GustoError): self.v.unseal('production',COMPANY,blob[:-5])
    def test_rotation_and_permissions(self):
        with self.v.session('production',COMPANY) as root:
            path = root/'gusto'/'credentials.toml'
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            path.write_bytes(b'rotated')
        self.assertFalse(root.exists())
        with self.v.session('production',COMPANY) as root:
            self.assertEqual((root/'gusto'/'credentials.toml').read_bytes(),b'rotated')
    def test_concurrent_block_and_other_company(self):
        self.v.import_session('production',OTHER,b'second')
        with self.v.session('production',COMPANY):
            with ThreadPoolExecutor(2) as pool:
                def blocked():
                    with self.assertRaises(GustoError): self.v.acquire('production',COMPANY)
                def other():
                    with self.v.session('production',OTHER) as root:
                        self.assertEqual((root/'gusto'/'credentials.toml').read_bytes(),b'second')
                pool.submit(blocked).result(); pool.submit(other).result()
    def test_crash_fails_closed(self):
        with self.assertRaises(TimeoutError):
            with self.v.session('production',COMPANY): raise TimeoutError()
        with self.assertRaises(GustoError): self.v.acquire('production',COMPANY)
        self.v.import_session('production',COMPANY,b'new login',replace=True)
        with self.v.session('production',COMPANY) as root:
            self.assertEqual((root/'gusto'/'credentials.toml').read_bytes(),b'new login')
    def test_no_overwrite(self):
        with self.assertRaises(GustoError): self.v.import_session('production',COMPANY,b'other')
    def test_real_large_stdout_file(self):
        proc,raw = GustoClient._capture([sys.executable,'-c','import json; print(json.dumps({"large":"x"*106086}))'],os.environ.copy())
        self.assertEqual(proc.returncode,0)
        self.assertEqual(len(json.loads(raw)['large']),106086)
    @patch('gusto_client.subprocess.run')
    def test_stored_session_and_minimum_data(self, run):
        def fake(cmd,**kwargs):
            env = kwargs['env']; self.assertNotIn('--token-stdin',cmd); self.assertNotIn('GUSTO_ACCESS_TOKEN',env)
            path = Path(env['XDG_CONFIG_HOME'])/'gusto'/'credentials.toml'; self.assertEqual(path.read_bytes(),b'synthetic initial')
            path.write_bytes(b'renewed')
            employee = {**EMPLOYEE,'date_of_birth':'synthetic','garnishments':[{'description':'private'}]}
            kwargs['stdout'].write(json.dumps({'ok':True,'data':{'summary':{'total':205,'active':1,'filter_applied':'active'},'employees':[employee]}}).encode())
            return subprocess.CompletedProcess(cmd,0)
        run.side_effect = fake
        with patch.dict(os.environ,{'GUSTO_ACCESS_TOKEN':'never inherit','GUSTO_DATABASE_URL':'private'}):
            data = GustoClient('/fake',COMPANY,environment='production',vault=self.v).employees()
        self.assertNotIn('garnishments',data[0]); self.assertNotIn('date_of_birth',data[0])
        self.assertEqual(self.v.unseal('production',COMPANY,self.v.rows['production',COMPANY][0]),b'renewed')
    @patch('gusto_client.subprocess.run')
    def test_api_error_preserves_rotation(self,run):
        def fake(cmd,**kwargs):
            (Path(kwargs['env']['XDG_CONFIG_HOME'])/'gusto'/'credentials.toml').write_bytes(b'rotated despite api error')
            kwargs['stdout'].write(b'{"ok":false,"error":{"code":"forbidden","message":"private"}}')
            return subprocess.CompletedProcess(cmd,4)
        run.side_effect = fake
        with self.assertRaisesRegex(GustoError,'forbidden'):
            GustoClient('/fake',COMPANY,environment='production',vault=self.v).employees()
        self.assertEqual(self.v.unseal('production',COMPANY,self.v.rows['production',COMPANY][0]),b'rotated despite api error')
        self.assertIsNone(self.v.rows['production',COMPANY][1])
    @patch('gusto_client.subprocess.run')
    def test_write_denied_before_vault(self,run):
        with self.assertRaises(GustoError): GustoClient('/fake',COMPANY,environment='production',vault=self.v).prepare(PAYROLL)
        run.assert_not_called(); self.assertIsNone(self.v.rows['production',COMPANY][1])

if __name__ == '__main__': unittest.main()
