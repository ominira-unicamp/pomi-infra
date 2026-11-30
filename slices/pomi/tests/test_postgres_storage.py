import argparse
import importlib.util
import json
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('postgres_storage', pathlib.Path(__file__).parents[1] / 'scripts/postgres-storage.py')
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


class PostgresStorageTests(unittest.TestCase):
    def test_missing_uuid_prevents_container_operations(self):
        with patch.object(storage.pathlib.Path, 'exists', return_value=False), patch.object(storage, 'run') as command:
            with self.assertRaisesRegex(RuntimeError, 'UUID ausente'):
                storage.check({'uuid': 'missing', 'phase': 'active'})
            command.assert_not_called()

    def test_incomplete_migration_blocks_deploy(self):
        with patch.object(storage.pathlib.Path, 'exists', return_value=True), patch.object(storage, 'run', return_value='ext4'):
            with self.assertRaisesRegex(RuntimeError, 'Migração incompleta'):
                storage.check({'uuid': 'existing', 'phase': 'copying'})

    def test_volume_using_root_directory_is_rejected(self):
        volume = {'Options': {'type': 'none', 'device': '/opt/pomi/postgres-data', 'o': 'bind'}}
        with patch.object(storage.pathlib.Path, 'exists', return_value=True), patch.object(storage, 'run', side_effect=['ext4', 'expected', json.dumps([volume])]):
            with self.assertRaisesRegex(RuntimeError, 'Opções do volume divergentes'):
                storage.check({'uuid': 'expected', 'phase': 'active'})

    def test_formatting_existing_filesystem_is_rejected(self):
        args = argparse.Namespace(device='/dev/test', disk_name='pomi-test', size_gb=8)
        root = json.dumps({'signatures': [{'type': 'ext4'}]})
        with tempfile.TemporaryDirectory() as temporary, patch.object(storage, 'STATE', pathlib.Path(temporary) / 'state.json'), patch.object(storage.pathlib.Path, 'is_block_device', return_value=True), patch.object(storage, 'run', side_effect=['disk', str(8 * 1024**3), 'test', '', root]) as command:
            with self.assertRaisesRegex(RuntimeError, 'assinaturas'):
                storage.prepare(args)
            self.assertFalse(any(call.args[0] == 'mkfs.ext4' for call in command.call_args_list))

    def test_reconcile_does_not_hide_existing_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            data = root / 'postgres-data'
            data.mkdir()
            (data / 'PG_VERSION').write_text('18')
            with patch.object(storage, 'DATA', data), patch.object(storage, 'check'), patch.object(storage.pathlib.Path, 'read_text', return_value=f'UUID=expected {data} ext4 defaults,noatime,nofail,x-systemd.device-timeout=10s 0 2\n'), patch.object(storage.subprocess, 'run') as command:
                command.return_value.returncode = 1
                with self.assertRaisesRegex(RuntimeError, 'não vazio'):
                    storage.reconcile({'phase': 'active', 'uuid': 'expected'})

    def test_readonly_protection_does_not_prevent_admin_recovery(self):
        with patch.object(storage, 'run') as command:
            storage.sql('ALTER SYSTEM RESET default_transaction_read_only')
            self.assertIn('PGOPTIONS=-c default_transaction_read_only=off', command.call_args.args)

    def test_capacity_thresholds_include_inode_exhaustion(self):
        for free_blocks, free_inodes, expected in [(31, 100, 0), (30, 100, 1), (15, 100, 2), (100, 15, 2)]:
            with self.subTest(free_blocks=free_blocks, free_inodes=free_inodes):
                stats = SimpleNamespace(f_blocks=100, f_bfree=free_blocks, f_files=100, f_ffree=free_inodes)
                with patch.object(storage, 'check'), patch.object(storage.os, 'statvfs', return_value=stats), patch('builtins.print'):
                    self.assertEqual(storage.monitor({'phase': 'active'}), expected)


if __name__ == '__main__':
    unittest.main()
