import csv
import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from a1risk import ai_records, contributions, originals
from a1risk.store import open_store

GCODE = b'''\n; printer_model = Bambu Lab A1\n; filament_type = PETG\n; max_z_height = 0.20\n; total layer number = 1\n; layer_height = 0.20\n; total filament weight [g] = 2\n; layer number: 1\n; Z_HEIGHT: 0.20\nG90\nM82\nG92 E0\nG1 X0 Y0 Z0.20\nG1 X20 Y20 E2\n'''


class RecordToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.window = SimpleNamespace(root=self.root)
        self.source = 'local-secret-source'
        self.key = contributions.rid({'source': self.source, 'run': 1})
        with open_store(self.root) as store:
            contributions.init(store)
            store.record_run(self.source, {'id': 1, 'status': 'completed',
                                            'completed_at': '2026-12-01T00:00:00+00:00'})
            with store.db:
                store.db.execute("INSERT INTO preferences VALUES ('secret-fixture','private-fixture')")
                store.db.execute('INSERT INTO layer_events(source,run,received_ms,layer,state,speed_pct) VALUES(?,?,?,?,?,?)',
                                 (self.source, 1, 1760000000000, 1, 'RUNNING', 100))
        self.gcode = self.root / '本机切片.gcode'
        self.gcode.write_bytes(GCODE)

    def call(self, name, **args):
        value = ai_records.ai_call(self.window, name, args)
        rendered = json.dumps(value, ensure_ascii=False, allow_nan=False)
        self.assertNotIn(self.source, rendered)
        self.assertNotIn('private-fixture', rendered)
        return value

    def current(self):
        return self.call('records.get', id=self.key)

    def attach(self):
        path = str(self.gcode)
        plate = self.call('forecast.inspect_slice', path=path)['plates'][0]
        return self.call('forecast.attach_slice', id=self.key, version=self.current()['version'],
                         path=path, plate=plate['plate'], toolpath=plate['gcode_sha256'])

    def test_history_review_exclusion_and_exports(self):
        self.assertEqual(self.call('records.summary')['pending'], 1)
        self.assertEqual(self.call('records.list', group='pending')['items'][0]['id'], self.key)
        self.assertEqual(self.call('records.layers', id=self.key, layer=1)['items'][0]['speed_pct'], 100)
        self.assertEqual(self.call('records.layers', id=self.key, layer=2)['items'], [])
        current = self.current()
        self.assertTrue(current['has_layer_history'])
        self.assertFalse(current['has_slice'])
        self.assertTrue(self.attach()['saved'])
        new = self.current()
        with self.assertRaisesRegex(ValueError, '更新'):
            self.call('records.review', id=self.key, version=current['version'], label='visible_failure')
        self.assertTrue(self.call('records.review', id=self.key, version=new['version'], label='visible_failure',
                                  annotation={'issues': ['warp'], 'layer': 1, 'regions': []})['saved'])
        reviewed = self.current()
        self.assertEqual(reviewed['annotation']['issues'], ['warp'])
        self.assertTrue(reviewed['confirmed_without_video'])
        self.assertEqual(self.call('records.summary')['ready'], 1)
        layer_out = Path(self.call('records.export_layers', id=self.key)['file'])
        with layer_out.open(encoding='utf-8-sig') as handle:
            self.assertEqual(len(list(csv.reader(handle))), 2)
        data_out = Path(self.call('records.export_dataset')['file'])
        line = data_out.read_text(encoding='utf-8')
        self.assertEqual(json.loads(line)['id'], self.key)
        self.assertEqual(json.loads(line)['issue_entries'], [{'issues': ['warp'], 'layer': 1}])
        self.assertNotIn(self.source, line)
        self.assertNotIn('private-fixture', line)
        self.call('records.exclude', id=self.key, version=reviewed['version'], value=True)
        self.assertEqual(self.call('records.export_dataset')['count'], 0)
        self.assertEqual(self.call('records.summary')['issue_counts'], {})

    def test_forecast_and_model_round_trip(self):
        self.attach()
        self.assertEqual(self.call('forecast.score', path=str(self.gcode), plate=1)['plates'][0]['plate'], 1)
        geo = self.call('forecast.inspect_model', id=self.key, layer=1, coordinates=True, limit=1)
        self.assertEqual(geo['layers'], 1)
        self.assertEqual(len(geo['coordinates_mm']['items']), 1)
        marks = {'ref': geo['ref'], 'strokes': [{'layer': 1, 'diameter': 2, 'points': [[10, 10, .2]]}]}
        self.call('records.review', id=self.key, version=self.current()['version'], label='visible_failure',
                  annotation={'issues': ['warp'], 'layer': 1, 'regions': []}, model_marks=marks)
        self.assertEqual(self.current()['model_marks'], marks)
        with self.assertRaisesRegex(ValueError, '摘要'):
            marks['ref'] = {**geo['ref'], 'blob': '0' * 64}
            self.call('records.review', id=self.key, version=self.current()['version'], label='visible_failure',
                      annotation={'issues': ['warp'], 'layer': 1, 'regions': []}, model_marks=marks)

    def test_layered_annotation_schema_and_readback(self):
        from a1risk.ai_protocol import validate

        schema = next(t['inputSchema'] for t in ai_records.ai_tools() if t['name'] == 'records.review')
        values = dict(id=self.key, version=self.current()['version'], label='visible_failure',
                      annotation={'entries': [{'layer': 8, 'issues': ['warp']},
                                             {'layer': 42, 'issues': ['other'], 'custom_issue': '边沿错位'}]})
        validate(values, schema)
        self.call('records.review', **values)
        current = self.current()
        self.assertEqual(current['annotation']['entries'][1]['custom_issue'], '边沿错位')
        self.assertEqual(current['annotation']['entries'][0]['layer'], 8)
        self.assertIsNone(current['reason'])
        self.assertEqual(self.call('records.summary')['issue_counts'], {'warp': 1, 'other': 1})
        self.assertNotIn('annotation', self.call('records.list')['items'][0])
        values.update(version=current['version'], annotation=current['annotation'])
        validate(values, schema)
        self.call('records.review', **values)
        self.assertEqual(self.current()['annotation'], current['annotation'])
        values['annotation']['entries'][1]['layer'] = False
        with self.assertRaises(ValueError):
            validate(values, schema)

    def test_video_access_and_cleanup_candidates(self):
        import av
        from PIL import Image

        path = self.root / '测试.avi'
        with av.open(str(path), 'w') as container:
            stream = container.add_stream('mjpeg', rate=10)
            stream.codec_context.width = 32
            stream.codec_context.height = 24
            stream.codec_context.pix_fmt = 'yuvj420p'
            for number in range(5):
                frame = av.VideoFrame.from_image(Image.new('RGB', (32, 24), (number * 35, 30, 20)))
                for packet in stream.encode(frame):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)
        with open_store(self.root) as store:
            blob = store.put(io.BytesIO(path.read_bytes()))
            with store.db:
                store.db.execute('UPDATE runs SET video=? WHERE run=1', (blob,))
                frames = [{'layer': i + 1, 'time': f'2026-12-01T00:00:0{i}+00:00'} for i in range(5)]
                store.db.execute('INSERT INTO camera_timelines VALUES(?,?,?,?)',
                                 (self.source, 1, blob, json.dumps(frames)))
        info = self.call('video.info', id=self.key)
        self.assertTrue(info['layer_index_available'])
        self.assertEqual(info['frame_count'], 5)
        self.assertEqual(self.call('video.timeline', id=self.key, layer=3)['items'][0]['index'], 2)
        frame = self.call('video.frame', id=self.key, layer=3)
        self.assertTrue(frame['jpeg_base64'].startswith('/9j/'))
        self.assertEqual(frame['index'], 2)
        self.assertEqual(self.call('video.frame', id=self.key, layer=6)['status'], 'layer_missing')
        candidates = self.call('video.cleanup_candidates')['items']
        self.assertEqual(candidates[0]['record_id'], self.key)
        self.assertEqual(candidates[0]['size_bytes'], path.stat().st_size)
        self.assertNotIn(blob, json.dumps(candidates))

    @unittest.skipUnless(importlib.util.find_spec("PySide6"), "the cleanup dialog requires the desktop extra")
    def test_desktop_video_cleanup_initial_state(self):
        self.assertEqual(self.call('video.cleanup_status')['status'], 'idle')

    def test_offline_backup_restore_and_summary(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from a1risk import restore_originals

        self.attach()
        private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        public = private.public_key().public_bytes(serialization.Encoding.DER,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo)
        with patch.object(originals, 'PUBLIC_DER', public), patch.object(originals, 'RECIPIENT', hashlib.sha256(public).hexdigest()), \
                patch.object(restore_originals, 'receiver_key', return_value=private):
            preview = self.call('contribution.preview', kind='originals', id=self.key)
            self.assertEqual(preview['record_count'], 1)
            self.assertEqual(preview['attachment_count'], 1)
            backup = Path(self.call('contribution.backup', kind='originals', id=self.key)['folder'])
            self.assertTrue((backup / 'manifest.json').is_file())
            result = self.call('contribution.restore', kind='originals', folder=str(backup))
            self.assertEqual(result['records'], 1)
            with ZipFile(result['file']) as restored:
                expected = hashlib.sha256(GCODE).hexdigest() + '.gcode'
                self.assertEqual(restored.read(expected), GCODE)
                self.assertNotIn(b'private-fixture', restored.read('打印记录.json'))
            chunk = next(backup.glob('*.bin'))
            chunk.write_bytes(b'damaged')
            with self.assertRaisesRegex(ValueError, '损坏'):
                self.call('contribution.restore', kind='originals', folder=str(backup))

    def test_local_vision_keeps_candidate_separate_from_review(self):
        from a1risk import ai_records_vision, dashboard, privacy

        with open_store(self.root) as store:
            blob = store.put(io.BytesIO(b'video bytes are stubbed in this test'))
            with store.db:
                store.db.execute('UPDATE runs SET video=? WHERE run=1', (blob,))
            dashboard.configure(store, model='fixture-local')
        detector = SimpleNamespace(method='ollama:local/frames-v1',
                                   classify=lambda _: {'state': 'spaghetti', 'reason': '观察到散开的挤出丝'})
        with patch.object(ai_records_vision, 'LocalDetector', return_value=detector), \
                patch.object(ai_records_vision.vision, 'sample_frames', return_value=[(0, b'A'), (1, b'B')]):
            self.assertEqual(self.call('vision.analyze', id=self.key)['label'], 'visible_failure')
            self.assertEqual(self.call('vision.analyze', id=self.key)['status'], 'already_analyzed')
            self.assertEqual(self.call('vision.candidates', id=self.key)['items'][0]['frames'][0]['second'], 0)
            self.assertEqual(self.current()['origin'], 'vision')
            self.call('records.review', id=self.key, version=self.current()['version'], label='unknown')
            self.assertEqual(self.current()['origin'], 'human')
            privacy.pause(self.root)
            with self.assertRaises(InterruptedError):
                self.call('vision.analyze', id=self.key)
        with self.assertRaisesRegex(ValueError, '本机安装'):
            ai_records_vision.LocalDetector('service:cloud')

    def test_settings_calibration_and_schema(self):
        self.assertFalse(self.call('calibration.history')['due'])
        self.call('calibration.set_limits', days=14, jobs=20)
        self.assertEqual(self.call('calibration.history')['limits'], [14, 20])
        self.assertEqual(self.call('vision.settings')['model'], '')
        self.assertEqual(self.call('vision.configure', model='')['model'], '')
        entries = ai_records.ai_tools()
        self.assertEqual(len(entries), len({entry['name'] for entry in entries}))
        by_name = {entry['name']: entry for entry in entries}
        self.assertEqual(by_name['records.review']['mode'], 'confirm')
        self.assertFalse(by_name['video.cleanup_review']['worker'])
        self.assertEqual(by_name['video.cleanup_review']['mode'], 'write')
        self.assertEqual(by_name['records.show']['mode'], 'write')
        for entry in entries:
            self.assertFalse(entry['inputSchema']['additionalProperties'])
            self.assertIn(entry['mode'], {'read', 'write', 'confirm'})
        with self.assertRaisesRegex(ValueError, '绝对路径'):
            self.call('forecast.inspect_slice', path='relative.gcode')


if __name__ == '__main__':
    unittest.main()
