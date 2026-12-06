import json
from pathlib import Path
import tempfile
import unittest
from get_control.wordpress_export import publish

class ExportTests(unittest.TestCase):
    def test_existing_file_preserved_and_own_refresh_not_split(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);target=root/'wordpress.txt';state=root/'state.json';source=root/'new.txt'
            target.write_text('legacy.example\n');source.write_text('https://a.org/\n')
            first=publish(source,target,state)
            self.assertEqual(target.read_text(),'https://a.org/\n')
            backup=Path(first['preserved_files'][0]);self.assertEqual(backup.read_text(),'legacy.example\n')
            source.write_text('https://a.org/\nhttps://b.org/\n');second=publish(source,target,state)
            self.assertEqual(len(second['preserved_files']),1);self.assertEqual(second['domains'],2)
            source.write_text(target.read_text());self.assertTrue(publish(source,target,state)['unchanged'])
            self.assertEqual(len(list(root.glob('wordpress.previous-*.txt'))),1)

    def test_external_replacement_is_also_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);target=root/'wordpress.txt';state=root/'state.json';source=root/'new.txt'
            source.write_text('https://a.org/\n');publish(source,target,state)
            target.write_text('external.example\n');source.write_text('https://a.org/\nhttps://b.org/\n')
            result=publish(source,target,state)
            self.assertEqual(Path(result['preserved_files'][0]).read_text(),'external.example\n')
