"""Maintenance must not restart PostgreSQL for unchanged/reloadable settings."""
import contextlib,importlib.util,io,unittest
from pathlib import Path
from unittest.mock import MagicMock,mock_open,patch

spec=importlib.util.spec_from_file_location('tuning',Path(__file__).parents[1]/'infra/tune-pipeline-postgres.py')
tuning=importlib.util.module_from_spec(spec);spec.loader.exec_module(tuning)

class TuningTests(unittest.TestCase):
 def exercise(self,unchanged=False,pending=False,invalid=False,unexpected=False):
  config=MagicMock();config.__str__.return_value='/etc/postgresql/16/main/postgresql.conf'
  config.parent.parent.name='16';config.parent.name='main'
  config.read_text.return_value="include_dir = 'conf.d'"
  profile=config.parent.__truediv__.return_value.__truediv__.return_value
  profile.exists.return_value=True;profile.read_bytes.return_value=tuning.PROFILE.encode() if unchanged else b'# previous'
  memory=MagicMock();memory.read_text.return_value='MemTotal: 8388608 kB\n'
  def sql(query):
   if 'SELECT datname' in query:return 'unrelated_database' if unexpected else ''
   if query=='SHOW config_file':return str(config)
   if query=='SHOW shared_buffers':return '2GB'
   if query=='SHOW max_wal_size':return '4GB'
   if 'pg_file_settings' in query:return '[{"error":"invalid setting"}]' if invalid else '[]'
   if 'pending_restart' in query:return '1' if pending else '0'
   return 't'
  with patch.object(tuning.os,'geteuid',return_value=0),patch.object(tuning,'Path',side_effect=lambda value:memory if str(value)=='/proc/meminfo' else config),patch.object(tuning,'sql',side_effect=sql),patch.object(tuning.fcntl,'flock'),patch('builtins.open',mock_open()),patch.object(tuning.subprocess,'run') as run,patch.object(tuning.time,'sleep'),patch('sys.argv',['tuning','--apply']),contextlib.redirect_stdout(io.StringIO()):
   if invalid or unexpected:
    with self.assertRaises(RuntimeError):tuning.main()
   else:tuning.main()
  return run,profile
 def test_unchanged_profile_never_restarts(self):
  run,profile=self.exercise(unchanged=True);run.assert_not_called();profile.write_text.assert_not_called()
 def test_reloadable_profile_never_restarts(self):
  run,_=self.exercise();run.assert_not_called()
 def test_postmaster_change_restarts_actual_cluster_once(self):
  run,_=self.exercise(pending=True);run.assert_called_once_with(['systemctl','restart','postgresql@16-main'],check=True)
 def test_invalid_profile_restores_previous_without_restart(self):
  run,profile=self.exercise(invalid=True);run.assert_not_called();profile.write_bytes.assert_called_once_with(b'# previous')
 def test_shared_cluster_is_rejected_before_changes(self):
  run,profile=self.exercise(unexpected=True);run.assert_not_called();profile.write_text.assert_not_called()

if __name__=='__main__':unittest.main()
