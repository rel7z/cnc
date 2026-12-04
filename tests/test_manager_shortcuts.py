"""Manager navigation only: no services, collectors, network or credentials."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('imap_manager_shortcuts',Path(__file__).resolve().parents[1]/'infra/internet_map_manager.py')
manager=importlib.util.module_from_spec(spec);spec.loader.exec_module(manager)


class ShortcutTests(unittest.TestCase):
    def test_cnc_shortcut_uses_same_saved_manager_profile(self):
        cfg={'cnc_repo':str(Path(__file__).resolve().parents[1]),'cnc_manager_config':'/private/example/cnc.json'}
        with patch.object(Path,'is_file',return_value=True),patch.object(manager.subprocess,'run') as run:
            manager.cnc_shortcut(cfg,True)
            command=run.call_args.args[0]
            self.assertIn('/private/example/cnc.json',command);self.assertIn('--no-browser',command)
            self.assertTrue(command[1].endswith('infra/cnc_manager.py'))

    def test_menu_ten_switches_to_cnc(self):
        cfg={}
        with patch('builtins.input',side_effect=['10','0']),patch.object(manager,'cnc_shortcut') as shortcut,patch('builtins.print'):
            manager.menu(cfg,Path('/fake/profile.json'),True)
            shortcut.assert_called_once_with(cfg,True)


if __name__=='__main__':unittest.main()
