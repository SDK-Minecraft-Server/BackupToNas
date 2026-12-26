import sys
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch


with patch.dict(sys.modules, paramiko=Mock()):
    import backup_to_nas as plugin


class BackupCleanupTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.temp = root / 'temp'
        self.temp.mkdir()
        self.world = root / 'server' / 'world'
        self.world.mkdir(parents=True)
        (self.world / 'level.dat').write_bytes(b'world data')
        (self.world / 'session.lock').touch()

        self.config = plugin.Config()
        self.config.temp = str(self.temp)
        self.config.server_path = str(self.world.parent)
        self.config.world_names = ['world']
        self.source = Mock(is_player=False)
        self.server = self.source.get_server.return_value
        self.server.get_plugin_command_source.return_value = self.source
        self.server.execute.side_effect = self.execute
        self.server.rtr.side_effect = lambda key, **values: key
        self.real_upload = plugin.upload_sftp
        self.upload = Mock()
        state = patch.multiple(
            plugin, config=self.config, plugin_server=self.server, plugin_unloaded=False,
            upload_sftp=self.upload, upload_status=plugin.upload_status.copy(),
        )
        state.start()
        self.addCleanup(state.stop)
        self.addCleanup(plugin.game_saved.clear)

    def execute(self, command):
        if command == 'save-all flush':
            plugin.game_saved.set()

    def backup(self):
        plugin.make_backup.original(self.source)
        self.assertFalse(plugin.creating_backup.locked())
        self.assertEqual(self.server.execute.call_args.args, ('save-on',))

    def test_copy_failure_cleans_already_copied_world(self):
        self.config.world_names.append('missing')
        self.backup()
        self.server.logger.exception.assert_called_once()
        self.upload.assert_not_called()
        self.assertEqual(list(self.temp.iterdir()), [])
        self.assertEqual((self.world / 'level.dat').read_bytes(), b'world data')

    def test_compression_failure_cleans_copies_and_partial_archive(self):
        with patch.object(plugin, 'add_file', side_effect=OSError('disk full')):
            self.backup()
        self.server.logger.exception.assert_called_once()
        self.upload.assert_not_called()
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_publish_failure_does_not_leave_partial_archive(self):
        with patch.object(plugin.os, 'replace', side_effect=OSError('cannot publish')):
            self.backup()
        self.server.logger.exception.assert_called_once()
        self.upload.assert_not_called()
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_success_preserves_unrelated_files(self):
        other = self.temp / 'world'
        other.mkdir()
        (other / 'keep').touch()
        (self.temp / 'other.zip').touch()
        (self.temp / 'other.zip.part').touch()
        self.backup()
        self.upload.assert_called_once()
        self.assertTrue((other / 'keep').exists())
        self.assertTrue((self.temp / 'other.zip').exists())
        self.assertTrue((self.temp / 'other.zip.part').exists())
        self.assertEqual(len(list(self.temp.iterdir())), 3)

    def test_failed_upload_keeps_complete_zip_until_next_success(self):
        self.upload.side_effect = OSError('NAS offline')
        self.backup()
        archive, = self.temp.iterdir()
        self.assertEqual(archive.suffix, '.zip')
        with zipfile.ZipFile(archive) as backup:
            self.assertEqual(backup.namelist(), ['world/level.dat'])
            self.assertEqual(backup.read('world/level.dat'), b'world data')

        self.upload.reset_mock()
        self.upload.side_effect = None
        self.backup()
        self.assertEqual(self.upload.call_count, 2)
        self.upload.assert_any_call(str(archive))
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_cleanup_failure_is_retried_on_next_backup(self):
        with patch.object(Path, 'unlink', side_effect=PermissionError('file busy')):
            self.backup()
        self.server.logger.warning.assert_called_once()
        self.upload.assert_called_once()
        archive, = self.temp.iterdir()
        self.assertTrue(zipfile.is_zipfile(archive))
        self.backup()
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_unload_after_copy_cleans_world_and_restores_saving(self):
        copytree = plugin.shutil.copytree

        def copy_and_unload(*args, **kwargs):
            copytree(*args, **kwargs)
            plugin.on_unload(self.server)

        with patch.object(plugin.shutil, 'copytree', side_effect=copy_and_unload):
            self.backup()
        self.upload.assert_not_called()
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_recovery_waits_for_previous_task_before_scanning(self):
        with plugin.creating_backup:
            recovery = plugin.start_pending_upload_recovery(self.server)
            archive = self.temp / '2026-01-01_01-02-03.zip'
            archive.touch()
        recovery.join(timeout=2)
        self.assertFalse(recovery.is_alive())
        self.upload.assert_called_once_with(str(archive))
        self.assertFalse(archive.exists())

    def test_recovery_only_cleans_inactive_marked_workspaces(self):
        stale = self.temp / (plugin.WORK_PREFIX + 'stale')
        stale.mkdir()
        (stale / plugin.WORK_MARKER).write_bytes(plugin.WORK_SIGNATURE)
        (stale / '0').mkdir()
        (stale / 'backup.zip.part').touch()
        unrelated = self.temp / (plugin.WORK_PREFIX + 'unrelated')
        unrelated.mkdir()
        (unrelated / plugin.WORK_MARKER).write_bytes(b'someone else')
        with plugin._workspace(self.temp) as active:
            plugin.start_pending_upload_recovery.original(self.server)
            self.assertTrue(Path(active).exists())
            self.assertFalse(stale.exists())
            self.assertTrue(unrelated.exists())
        self.upload.assert_not_called()

    def test_manual_retry_removes_only_successful_archives(self):
        for name in ('a.zip', 'b.zip', 'c.zip.part'):
            (self.temp / name).touch()
        self.upload.side_effect = [OSError('offline'), None]
        plugin.upload_temp.original(self.source)
        self.assertEqual(self.upload.call_count, 2)
        self.assertEqual({p.name for p in self.temp.iterdir()}, {'a.zip', 'c.zip.part'})
        self.assertFalse(plugin.creating_backup.locked())

    def test_short_remote_file_is_kept_locally_until_resume_is_confirmed(self):
        archive = self.temp / 'pending.zip'
        archive.write_bytes(b'123456')
        self.config.sftp.host = 'nas.invalid'
        self.config.sftp.username = 'test'
        self.config.sftp.remote_dir = '/'
        self.config.sftp.private_key_file = str(self.world / 'level.dat')
        self.upload.side_effect = self.real_upload
        with patch.object(plugin.paramiko, 'SSHClient', MagicMock()) as ssh:
            sftp = ssh.return_value.open_sftp.return_value.__enter__.return_value
            sftp.stat.side_effect = [FileNotFoundError(), Mock(st_size=3), Mock(st_size=3), Mock(st_size=6)]
            plugin.upload_temp.original(self.source)
            self.assertTrue(archive.is_file())
            self.assertEqual(plugin._get_upload_status()['phase'], 'failed')
            plugin.upload_temp.original(self.source)
            sftp.open.assert_called_with('/pending.zip', 'r+')
            sftp.open.return_value.__enter__.return_value.write.assert_called_with(b'456')
            self.assertEqual(plugin._get_upload_status()['phase'], 'completed')
            self.assertFalse(archive.exists())
