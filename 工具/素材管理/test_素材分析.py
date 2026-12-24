import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import 素材分析 as tool


class MaterialAnalysisTest(unittest.TestCase):
    def test_speaker_mapping_preserves_overlap_and_unknown(self):
        turns = [{'start_ms': 0, 'end_ms': 1000, 'speaker': 'A'},
                 {'start_ms': 900, 'end_ms': 1500, 'speaker': 'B'}]
        phrases = [{'start_ms': a, 'end_ms': b} for a, b in [(0, 900), (900, 1000), (1000, 1500), (1500, 1700)]]
        rows = tool.speaker_lines(phrases, turns)
        self.assertEqual([r['speaker'] for r in rows], ['A', '讲话者待核验', 'B', '讲话者待核验'])
        self.assertEqual(rows[1]['candidates'], ['A', 'B'])
        self.assertEqual(rows[-1]['candidates'], [])

    def test_vad_gap_partition_keeps_borderline_pause(self):
        vad = tool.parse_vad('Detected 3 speech segments:\n'
                             'Speech segment 0: start = 100.00, end = 200.00\n'
                             'Speech segment 1: start = 240.00, end = 300.00\n'
                             'Speech segment 2: start = 350.00, end = 400.00')
        rows = tool.speech_draft(4500, vad, [])
        self.assertEqual([(r['start_ms'], r['end_ms'], r['type']) for r in rows], [
            (0, 1000, '无讲话'), (1000, 3000, '待核验'), (3000, 3500, '无讲话'),
            (3500, 4000, '待核验'), (4000, 4500, '无讲话'),
        ])

    def test_asr_only_credit_is_not_promoted_to_dialogue(self):
        phrase = {'start_ms': 0, 'end_ms': 3000, 'text': '字幕制作', 'anchors_ms': []}
        rows = tool.speech_draft(3100, [], [phrase])
        self.assertEqual([(r['type'], r['text']) for r in rows],
                         [('待核验', '有转写但未检出匹配人声，核验原声'), ('无讲话', '未检出讲话，底声待核验')])

    def test_confirmable_anchors_split_inside_vad_without_copying_asr_segment_bounds(self):
        sentences = [
            {'start_ms': 0, 'end_ms': 710, 'text': '第一句', 'anchors_ms': [420, 680]},
            {'start_ms': 710, 'end_ms': 1200, 'text': '第二句', 'anchors_ms': [850, 1110]},
        ]
        rows = tool.speech_draft(1400, [(400, 1180)], sentences)
        self.assertEqual([(r['start_ms'], r['end_ms'], r['type']) for r in rows],
                         [(0, 400, '无讲话'), (400, 850, '有讲话'),
                          (850, 1180, '有讲话'), (1180, 1400, '无讲话')])

    def test_partial_alignment_preserves_unaligned_dialogue_as_review_candidate(self):
        sentences = [
            {'start_ms': 400, 'end_ms': 750, 'text': '第一句', 'anchors_ms': [420, 680]},
            {'start_ms': 750, 'end_ms': 1000, 'text': '语义不清', 'anchors_ms': []},
            {'start_ms': 1000, 'end_ms': 1280, 'text': '第三句', 'anchors_ms': [1030, 1220]},
        ]
        rows = tool.speech_draft(1500, [(400, 1300)], sentences)
        self.assertEqual(rows[1]['type'], '待核验')
        self.assertEqual(rows[1]['asr_candidates'], sentences)

    def test_bad_vad_log_is_not_silence(self):
        with self.assertRaises(ValueError):
            tool.parse_vad('failed to load model')
        with self.assertRaises(ValueError):
            tool.parse_vad('Detected 1 speech segments:')

    def test_render_requires_review_and_complete_speech_coverage(self):
        review = {'reviewed': False}
        with self.assertRaises(ValueError):
            tool.render_source({'id': 'S001'}, review, 'notion', {})
        review = self.review()
        review['speech'][0]['start_ms'] = 10
        with self.assertRaises(ValueError):
            tool.render_source(self.base(), review, 'notion', {})

    def test_render_notion_includes_media_or_timecoded_fallback(self):
        base, review = self.base(), self.review()
        fallback = tool.render_source(base, review, 'notion', {})
        self.assertIn('0.800', fallback)
        self.assertIn('1.400', fallback)
        self.assertIn('1.900', fallback)
        self.assertIn('未嵌入', fallback)
        self.assertNotIn('shadow_param', fallback)
        self.assertNotIn('候选区间', fallback)
        attachment = 'file-upload://01234567-89ab-cdef-0123-456789abcdef'
        embedded = tool.render_source(base, review, 'notion', {'S001': attachment})
        self.assertIn(f'<image source="{attachment}">', embedded)
        self.assertNotIn('未嵌入', embedded)
        with self.assertRaises(ValueError):
            tool.render_source(base, review, 'notion', {'S001': 'https://example.test/image.jpg'})

    def test_repeat_video_only_prepare_uses_local_artifacts_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / 'fixture.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            'color=size=120x160:rate=10:duration=2',
                            '-c:v', 'mpeg4', str(video)], check=True)
            original = video.read_bytes()
            digest = hashlib.sha256(original).hexdigest()
            record = {'id': 'S001', 'path': video.name, 'original_name': video.name,
                      'event_id': 'E01', 'kind': '口播', 'bytes': len(original), 'sha256': digest}
            manifest = root / '素材清单.json'
            manifest.write_text(json.dumps({'batch_id': 'B1', 'sources': [record]}))
            command = [sys.executable, str(Path(tool.__file__)), 'prepare', str(manifest), '--id', 'S001']
            results = [subprocess.run(command, check=True, capture_output=True, text=True) for _ in range(2)]
            self.assertEqual(video.read_bytes(), original)
            out = root / '素材分析' / 'S001'
            evidence = json.loads((out / '证据.json').read_text())
            self.assertEqual(evidence['duration_ms'], 2000)
            self.assertEqual(len(evidence['frames']), 1)
            self.assertEqual(evidence['frames'][0]['time_ms'], 1000)
            self.assertEqual(evidence['speech_draft'][0]['text'], '原片无音轨')
            self.assertTrue(json.loads(results[1].stdout)[0]['cache_reused'])
            subprocess.run([*command, '--at', '1.051'], check=True, capture_output=True, text=True)
            frames = json.loads((out / '证据.json').read_text())['frames']
            self.assertEqual([(f['requested_ms'], f['time_ms']) for f in frames],
                             [(1000, 1000), (1051, 1100)])
            review = json.loads((out / '分析.json').read_text())
            review.update(reviewed=True, overview='固定画面测试',
                          visual=[{'start_ms': 0, 'end_ms': 2000, 'event': '固定画面',
                                   'text': '合成测试画面', 'timing': '检测'}])
            (out / '分析.json').write_text(json.dumps(review))
            render = subprocess.run([sys.executable, str(Path(tool.__file__)), 'render', str(manifest)],
                                    check=True, capture_output=True, text=True)
            self.assertIn('素材分析/S001/故事板.jpg', render.stdout)
            self.assertTrue((out / '故事板.jpg').is_file())

    @staticmethod
    def base():
        return {'id': 'S001', 'filename': 'test.mov', 'duration_ms': 1900, 'event': 'E01', 'source_key': 'test',
                'kind': '互动', 'has_video': True, 'shadow_param': 'secret',
                'frames': [{'time_ms': 800}, {'time_ms': 1400}]}

    @staticmethod
    def review():
        return {'reviewed': True, 'overview': '人物持手机', 'source_key': 'test',
                'speech': [{'start_ms': 0, 'end_ms': 1900, 'type': '无讲话', 'speaker': '',
                            'text': '室内底声', 'timing': '检测'}],
                'visual': [{'start_ms': 0, 'end_ms': 1900, 'event': '室内', 'text': '人物持手机',
                            'timing': '约略'}],
                'storyboard_ms': [800, 1400]}


if __name__ == '__main__':
    unittest.main()
