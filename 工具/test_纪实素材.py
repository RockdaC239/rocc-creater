from pathlib import Path
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest

TOOL = Path(__file__).with_name('纪实素材.py')


class SourceToolsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(TOOL), *map(str, args)],
                              capture_output=True, text=True)

    def test_scan_preserves_folders_and_leaves_loose_files_unclassified(self):
        for name in ('会议/片段10.MOV', '会议/片段2.MOV', '课堂/活动/全景.mp4',
                     '散放.MOV', '备注.txt', '.隐藏/视频.mov'):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        (self.root / '链接').symlink_to(self.root / '会议', target_is_directory=True)
        result = self.run_tool('scan', self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            'folders': {'会议': ['会议/片段2.MOV', '会议/片段10.MOV'],
                        '课堂': ['课堂/活动/全景.mp4']},
            'loose': ['散放.MOV'],
        })

    def test_fingerprint_and_verify_exist_unchanged_and_detect_tampering(self):
        media = self.root / '现场.MOV'
        media.write_bytes(b'original')
        fingerprint = {'bytes': 8, 'sha256': hashlib.sha256(b'original').hexdigest()}
        result = self.run_tool('fingerprint', media)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0], {'path': str(media), **fingerprint})
        manifest = self.root / '素材清单.json'
        record = {'id': 'B001-S001', 'path': media.name, **fingerprint}
        manifest.write_text(json.dumps({'batch_id': 'B001', 'sources': [record]}))
        self.assertEqual(self.run_tool('verify', manifest).returncode, 0)
        media.write_bytes(b'modified')
        result = self.run_tool('verify', manifest)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(record['id'], result.stderr)

    def test_verify_rejects_duplicate_source_ids_and_escaping_paths(self):
        manifest = self.root / '素材清单.json'
        data = b'a'
        (self.root / 'a.mov').write_bytes(data)
        record = {'id': 'B001-S001', 'path': 'a.mov', 'bytes': 1, 'sha256': hashlib.sha256(data).hexdigest()}
        for records in ([record, record], [{**record, 'path': '../outside.mov'}]):
            with self.subTest(records=records):
                manifest.write_text(json.dumps({'batch_id': 'B001', 'sources': records}))
                self.assertNotEqual(self.run_tool('verify', manifest).returncode, 0)


if __name__ == '__main__':
    unittest.main()
