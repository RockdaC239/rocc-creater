"""生成纪实素材的本地证据、故事板及导演阅读稿。"""
import argparse
from collections import defaultdict
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import fcntl
from fractions import Fraction
import hashlib
import html
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from 素材清单 import fingerprint


VERSION = 1
CACHE_HOME = Path.home() / '.cache' / 'rocc-edit'
DEFAULT_ASR = CACHE_HOME / 'ggml-large-v3-turbo-q5_0.bin'
DEFAULT_VAD = CACHE_HOME / 'ggml-silero-v6.2.0.bin'
SAFE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]*')
NOTION_UPLOAD = re.compile(r'file-upload://[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}')
SPEECH_TYPES = {'有讲话', '无讲话', '待核验'}
TIMING = {'检测', '约略', '待核验'}


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save_json(path, value):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     delete=False) as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    Path(handle.name).replace(path)


def key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


def to_ms(seconds):
    return int((Decimal(str(seconds)) * 1000).to_integral_value(rounding=ROUND_HALF_UP))


def seconds(ms):
    return f'{"-" if ms < 0 else ""}{abs(ms) // 1000}.{abs(ms) % 1000:03d}'


def sources(manifest, identifiers):
    data = read_json(manifest)
    root = manifest.resolve().parent
    records = data['sources']
    ids = [record['id'] for record in records]
    if (not data['batch_id'] or not ids or len(set(ids)) != len(ids)
            or not all(SAFE_ID.fullmatch(value) for value in ids)):
        raise ValueError('清单须有批次 ID 与非空、唯一的素材 ID')
    if identifiers and set(identifiers) - set(ids):
        raise ValueError(f'清单无这些素材 ID：{", ".join(sorted(set(identifiers) - set(ids)))}')
    for record in records:
        if identifiers and record['id'] not in identifiers:
            continue
        relative = Path(record['path'])
        source = root / relative
        if relative.is_absolute() or '..' in relative.parts or not source.resolve().is_relative_to(root):
            raise ValueError(f'素材路径超出批次：{relative}')
        out = root / '素材分析' / record['id']
        if not out.resolve().is_relative_to(root / '素材分析') or out.is_symlink():
            raise ValueError(f'分析目录超出批次：{out}')
        yield data['batch_id'], record, source, out


@contextmanager
def locked(out):
    out.mkdir(parents=True, exist_ok=True)
    with (out / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def invoke(command, folder, *, log='运行.log'):
    result = subprocess.run([str(part) for part in command], capture_output=True,
                            text=True, errors='replace')
    (folder / log).write_text(result.stderr + '\n' + result.stdout, encoding='utf-8')
    if result.returncode:
        raise ValueError(f'{command[0]} 执行失败（{result.returncode}），见 {folder / log}')
    return result.stdout, result.stderr


def file_identity(path):
    item = path.expanduser().resolve()
    try:
        stat = item.stat()
    except FileNotFoundError:
        raise ValueError(f'所需文件不可用：{item}') from None
    return [str(item), stat.st_size, stat.st_mtime_ns]


def executable(name):
    path = shutil.which(name)
    if path is None:
        raise ValueError(f'未找到本地命令：{name}')
    return file_identity(Path(path))


def stage(out, name, config, inputs, required, generate, resources):
    cache = out / '缓存' / name
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / key([VERSION, config, inputs])
    hit = target.is_dir() and all((target / item).is_file() for item in required)
    start = time.monotonic()
    if not hit:
        if target.exists():
            target.rename(Path(tempfile.mkdtemp(prefix='不完整-', dir=cache)) / target.name)
        pending = Path(tempfile.mkdtemp(prefix='处理中-', dir=cache))
        generate(pending)
        save_json(pending / '参数.json', {'version': VERSION, 'config': config, 'inputs': inputs,
                                       'elapsed_s': round(time.monotonic() - start, 3)})
        pending.rename(target)
    resources.append({'stage': name, 'cache_hit': hit, 'path': str(target.relative_to(out)),
                      'elapsed_s': round(time.monotonic() - start, 3)})
    return target


def media_probe(source, folder):
    stdout, _ = invoke(['ffprobe', '-v', 'error', '-show_format', '-show_streams',
                        '-of', 'json', source], folder)
    probe = json.loads(stdout)
    if to_ms(probe['format']['duration']) <= 0:
        raise ValueError('原片时长不可用')
    save_json(folder / '媒体.json', probe)


def default_audio(streams):
    audio = [s for s in streams if s['codec_type'] == 'audio']
    return next(((index, s) for index, s in enumerate(audio)
                 if s.get('disposition', {}).get('default')), (0, audio[0]) if audio else (None, None))


def audio_wav(source, track, path, folder):
    invoke(['ffmpeg', '-v', 'error', '-copyts', '-start_at_zero', '-i', source,
            '-map', f'0:a:{track}', '-af', 'aresample=async=1:first_pts=0',
            '-ac', 1, '-ar', 16000, '-c:a', 'pcm_s16le', path], folder)


def parse_vad(log):
    counts = re.findall(r'Detected (\d+) speech segments?:', log)
    ranges = re.findall(r'Speech segment \d+: start = ([\d.]+), end = ([\d.]+)', log)
    if len(counts) != 1 or int(counts[0]) != len(ranges):
        raise ValueError('VAD 日志缺失或不完整')
    return [(to_ms(Decimal(a) / 100), to_ms(Decimal(b) / 100)) for a, b in ranges]


def vad_run(wav, model, threshold, folder):
    stdout, stderr = invoke(['whisper-vad-speech-segments', '-vm', model, '-f', wav,
                             '-vt', threshold, '-vp', 0, '-vsd', 200, '-vspd', 100, '-np'], folder)
    save_json(folder / '区间.json', parse_vad(stdout + '\n' + stderr))


def asr_run(wav, model, language, folder, dtw):
    options = ['-nfa', '-dtw', dtw] if dtw else []
    invoke(['whisper-cli', '-m', model, '-l', language, '-f', wav, '-ml', 24,
            '-ojf', '-otxt', '-osrt', *options, '-of', folder / '原始转写'], folder)
    asr_sentences(folder / '原始转写.json')


def asr_sentences(path):
    rows = []
    for segment in read_json(path)['transcription']:
        message = segment['text'].strip()
        if not message:
            continue
        tokens = [token for token in segment.get('tokens', []) if token['text'].strip()
                  and not token['text'].startswith('[_')]
        anchors = [token.get('t_dtw', -1) * 10 for token in tokens]
        if any(anchor < 0 for anchor in anchors) or anchors != sorted(anchors):
            anchors = []
        rows.append({'start_ms': segment['offsets']['from'], 'end_ms': segment['offsets']['to'],
                     'text': message, 'anchors_ms': anchors})
    return rows


def legacy_audio(root, source_id, digest, track, audio_stream, media_start, language, resources):
    folder = root / '转写' / source_id
    record = folder / '识别记录.json'
    if not record.is_file() or to_ms(audio_stream.get('start_time', media_start)) != to_ms(media_start):
        return None, None
    info = read_json(record)
    if (info.get('source_sha256'), info.get('audio_track')) != (digest, track):
        return None, None
    wav = folder / '原始音频.wav'
    asr = folder / '原始转写.json'
    if wav.is_file():
        resources.append({'stage': '音轨', 'cache_hit': True, 'path': str(wav), 'elapsed_s': 0})
    else:
        wav = None
    if info.get('exit_code') == 0 and info.get('language') == language and asr.is_file():
        resources.append({'stage': '转写', 'cache_hit': True, 'path': str(asr), 'elapsed_s': 0})
    else:
        asr = None
    return wav, asr


def clamp(start, end, duration):
    return max(0, min(start, duration)), max(0, min(end, duration))


def merged_intervals(intervals, duration, gap):
    result = []
    for start, end in sorted(intervals):
        start, end = clamp(start, end, duration)
        if start >= end:
            continue
        if result and start - result[-1][1] < gap:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def speech_row(start, end, flag, text, timing='检测'):
    return {'start_ms': start, 'end_ms': end, 'type': flag, 'speaker': '',
            'text': text, 'timing': timing}


def speech_draft(duration, vad, sentences):
    spoken = merged_intervals(vad, duration, 500)
    unmatched = []
    aligned = defaultdict(list)
    candidates = defaultdict(list)
    ambiguous = set()
    for sentence in sentences:
        start, end = sentence['start_ms'], sentence['end_ms']
        anchors = sentence['anchors_ms']
        hits = [window for window in spoken if window[0] < end and start < window[1]]
        for window in hits:
            candidates[window].append(sentence)
        anchored = [window for window in spoken
                    if anchors and window[0] - 150 <= anchors[0] <= anchors[-1] <= window[1] + 150]
        if len(anchored) == 1:
            aligned[anchored[0]].append(sentence)
        elif hits:
            ambiguous.update(hits)
        else:
            unmatched.append((start, end))
    conflicts = merged_intervals(unmatched, duration, 1)
    ranges = []
    for start, end in spoken:
        phrases = sorted(aligned[(start, end)], key=lambda item: item['anchors_ms'][0])
        if not phrases or (start, end) in ambiguous:
            ranges.append({**speech_row(start, end, '待核验', 'VAD 检出疑似讲话，核验文字和讲话者', '待核验'),
                           'asr_candidates': candidates[(start, end)]})
            continue
        boundaries = [start, *(max(start, min(end, p['anchors_ms'][0])) for p in phrases[1:]), end]
        if (any(a >= b for a, b in zip(boundaries, boundaries[1:]))
                or phrases[0]['anchors_ms'][0] - start > 500
                or end - phrases[-1]['anchors_ms'][-1] > 500):
            ranges.append({**speech_row(start, end, '待核验', '词元未覆盖完整人声区间，局部核验', '待核验'),
                           'asr_candidates': candidates[(start, end)]})
            continue
        ranges.extend(speech_row(a, b, '有讲话', p['text'], '约略')
                      for a, b, p in zip(boundaries, boundaries[1:], phrases))
    ranges.extend(speech_row(a, b, '待核验', '有转写但未检出匹配人声，核验原声', '待核验')
                  for a, b in conflicts)
    rows, cursor = [], 0
    for row in sorted(ranges, key=lambda item: item['start_ms']):
        if cursor < row['start_ms']:
            rows.append(speech_row(cursor, row['start_ms'], '无讲话', '未检出讲话，底声待核验'))
        rows.append(row)
        cursor = row['end_ms']
    if cursor < duration:
        rows.append(speech_row(cursor, duration, '无讲话', '未检出讲话，底声待核验'))
    return rows


def frame_times(kind, duration):
    if kind == '口播' or duration <= 2000:
        fractions = (0.50,)
    elif duration <= 5000:
        fractions = (0.24, 0.72)
    else:
        fractions = (0.15, 0.50, 0.85)
    return [int(duration * ratio) for ratio in fractions]


def extract_frame(source, time_ms, folder):
    _, stderr = invoke(['ffmpeg', '-hide_banner', '-nostats', '-ss', seconds(time_ms),
                        '-copyts', '-start_at_zero', '-i', source, '-map', '0:V:0',
                        '-vf', "scale=w='min(768,iw)':h='min(768,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,showinfo",
                        '-frames:v', 1, '-q:v', 4, '-update', 1, folder / '画面.jpg'], folder)
    pts = re.search(r'\bpts:\s*(-?\d+)', stderr)
    scale = re.search(r'config in time_base: (\d+/\d+)', stderr)
    if not pts or not scale or not (folder / '画面.jpg').is_file():
        raise ValueError(f'在请求点 {seconds(time_ms)} 秒之后未解码到画面，见 {folder / "运行.log"}')
    timestamp = int(pts[1]) * Fraction(scale[1])
    actual = to_ms(Decimal(timestamp.numerator) / Decimal(timestamp.denominator))
    save_json(folder / '帧.json', {'requested_ms': time_ms, 'time_ms': actual, 'pts': int(pts[1]),
                                 'time_base': scale[1], 'time_basis': 'source_pts'})


def legacy_frames(root, source_id, digest, duration):
    folder = root / '画面索引' / source_id
    record = folder / '分析记录.json'
    if not record.is_file():
        return {}
    meta = read_json(record)
    if meta.get('source_sha256') != digest:
        return {}
    frames = {}
    for value in meta.get('sample_times_s', []):
        stamp = to_ms(value)
        image = folder / f'{seconds(stamp)}.jpg'
        if image.is_file() and 0 <= stamp < duration:
            frames[stamp] = {'time_ms': stamp, 'time_basis': 'sample_reference',
                             'file': str(Path('../..') / image.relative_to(root))}
    return frames


def checked_source(record, source):
    expected = {'bytes': record['bytes'], 'sha256': record['sha256']}
    if fingerprint(source) != expected:
        raise ValueError(f'素材与清单指纹不符：{source}')
    return expected['sha256']


def prepare(batch, record, source, out, args):
    start = time.monotonic()
    root = out.parent.parent
    with locked(out):
        resources = []
        digest = checked_source(record, source)
        source_stat = file_identity(source)
        probe = stage(out, '探测', executable('ffprobe'), digest, ['媒体.json'],
                      lambda dest: media_probe(source, dest), resources)
        media = read_json(probe / '媒体.json')
        duration = to_ms(media['format']['duration'])
        stream_start = media['format'].get('start_time', '0')
        streams = media['streams']
        videos = [s for s in streams if s['codec_type'] == 'video'
                  and not s.get('disposition', {}).get('attached_pic')]
        track, stream = default_audio(streams)
        audio_data, sentences, audio_path = [], [], None
        asr = None
        if stream is not None:
            wav, asr = legacy_audio(root, record['id'], digest, track, stream, stream_start,
                                    args.language, resources)
            if wav is None:
                audio = stage(out, '音轨', [executable('ffmpeg'), track, 'mono16k'], digest, ['音频.wav'],
                              lambda dest: audio_wav(source, track, dest / '音频.wav', dest), resources)
                wav = audio / '音频.wav'
            audio_path = str(wav.relative_to(root))
            vad_input = file_identity(wav)
            vad = stage(out, 'VAD', [executable('whisper-vad-speech-segments'),
                                    file_identity(args.vad_model), 0.50, 200, 100, 0], vad_input,
                        ['区间.json'], lambda dest: vad_run(wav, args.vad_model, 0.50, dest), resources)
            audio_data = read_json(vad / '区间.json')
            if asr is None and audio_data:
                result = stage(out, '转写', [executable('whisper-cli'), file_identity(args.asr_model),
                                             args.language, args.dtw, 24], vad_input, ['原始转写.json'],
                               lambda dest: asr_run(wav, args.asr_model, args.language, dest, args.dtw),
                               resources)
                asr = result / '原始转写.json'
            if asr is not None:
                sentences = asr_sentences(asr)
        source_key = key([digest, track, duration, args.language, audio_data, sentences])
        evidence_path = out / '证据.json'
        existing = read_json(evidence_path) if evidence_path.exists() else {}
        frames = legacy_frames(root, record['id'], digest, duration) if videos else {}
        previous = existing.get('frames', []) if existing.get('sha256') == digest else []
        missing = []
        for frame in previous:
            if (out / frame['file']).is_file():
                frames[frame['time_ms']] = frame
            elif frame.get('time_basis') == 'source_pts':
                missing.append(frame['requested_ms'])
        if videos:
            times = [to_ms(value) for value in args.at] if args.at else (
                [] if frames else frame_times(record.get('kind', ''), duration))
            for point in sorted(set(times + missing)):
                if not 0 <= point < duration:
                    raise ValueError(f'抽帧点超出素材时长：{seconds(point)}')
                frame_dir = stage(out, '抽帧', [executable('ffmpeg'), point, 768], digest,
                                  ['画面.jpg', '帧.json'], lambda dest: extract_frame(source, point, dest),
                                  resources)
                item = read_json(frame_dir / '帧.json')
                frames[item['time_ms']] = {**item, 'file': str((frame_dir / '画面.jpg').relative_to(out))}
        if file_identity(source) != source_stat:
            raise ValueError(f'处理期间原片发生变化：{source}')
        draft = (speech_draft(duration, audio_data, sentences) if stream is not None else
                 [speech_row(0, duration, '无讲话', '原片无音轨')])
        evidence = {'version': VERSION, 'batch': batch, 'id': record['id'],
                    'filename': record['original_name'], 'event_id': record.get('event_id'),
                    'event': record.get('event_name', record.get('event_id', '待核验')),
                    'kind': record.get('kind', '待核验'), 'duration_ms': duration, 'sha256': digest,
                    'source_key': source_key, 'has_video': bool(videos), 'audio_track': track,
                    'wav': audio_path, 'asr': str(asr.relative_to(root)) if asr else None,
                    'asr_suggestions': sentences, 'vad_ms': audio_data, 'speech_draft': draft,
                    'frames': [frames[stamp] for stamp in sorted(frames)]}
        save_json(evidence_path, evidence)
        review = out / '分析.json'
        if not review.exists():
            save_json(review, {'version': VERSION, 'source_key': source_key, 'reviewed': False,
                               'overview': '', 'speech': draft, 'visual': [],
                               'storyboard_ms': sorted(frames), 'anomalies': [], 'semantic_cost': {}})
        log_run(out, '准备', resources, start)
        return {'id': record['id'], 'evidence': str(evidence_path), 'review': str(review),
                'cache_reused': all(entry['cache_hit'] for entry in resources)}


def log_run(out, operation, resources, started):
    path = out / '处理记录.jsonl'
    data = {'operation': operation, 'stages': resources, 'elapsed_s': round(time.monotonic() - started, 3)}
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(data, ensure_ascii=False) + '\n')


def speaker_lines(sentences, turns):
    lines = []
    for row in sentences:
        labels = sorted({turn['speaker'] for turn in turns
                         if turn['start_ms'] < row['end_ms'] and turn['end_ms'] > row['start_ms']})
        speaker = labels[0] if len(labels) == 1 else '讲话者待核验'
        lines.append({**row, 'speaker': speaker, 'candidates': labels})
    return lines


def local_speech(record, source, out, args):
    with locked(out):
        base = read_json(out / '证据.json')
        if checked_source(record, source) != base['sha256'] or not base['wav']:
            raise ValueError('需要与原片匹配的音轨，请先执行 prepare')
        wav = out.parent.parent / base['wav']
        home = CACHE_HOME / 'speech'
        worker = Path(__file__).with_name('语音模型.py')
        speakers = args.command == 'speakers'
        model = home / ('community-1' if speakers else 'qwen')
        if speakers and not (model / 'config.yaml').is_file():
            raise ValueError('缺少 Community-1 权重。请先完成 Hugging Face 授权与本地下载')
        if not speakers and not (model / 'model.safetensors').is_file():
            raise ValueError('缺少 Qwen3-ASR 本地权重')
        files = [file_identity(path) for path in sorted(model.rglob('*'))
                 if path.is_file() and '.cache' not in path.parts]
        config = [file_identity(worker), files]
        resources = []
        start = time.monotonic()
        name = '说话人分离' if speakers else 'Qwen转写'
        result = stage(out, name, config, file_identity(wav), ['结果.json'],
                       lambda dest: invoke([home / 'bin/python', worker, args.command, model, wav,
                                            dest / '结果.json'], dest), resources)
        rows = read_json(result / '结果.json')
        output = result / '结果.json'
        if speakers:
            output = result / f"说话人时间线-{base['source_key']}.json"
            save_json(output, {'id': record['id'], 'source_key': base['source_key'], 'turns': rows,
                               'speech': speaker_lines(base['asr_suggestions'], rows)})
        log_run(out, name, resources, start)
        return {'id': record['id'], 'output': str(output), 'cache_reused': resources[0]['cache_hit']}


def supplement(record, source, out, args):
    start = time.monotonic()
    with locked(out):
        base = read_json(out / '证据.json')
        if checked_source(record, source) != base['sha256']:
            raise ValueError('原片与现有证据不符，先重新准备')
        a, b = map(to_ms, args.window)
        if not 0 <= a < b <= base['duration_ms'] or not base['wav'] or not args.reason.strip():
            raise ValueError('局部检测需要现有音轨、有效源区间和原因')
        wav = out.parent.parent / base['wav']
        resources = []

        def run(dest):
            part = dest / '局部.wav'
            invoke(['ffmpeg', '-v', 'error', '-ss', seconds(a), '-i', wav,
                    '-t', seconds(b - a), '-c:a', 'pcm_s16le', part], dest, log='提取.log')
            vad_run(part, args.vad_model, args.threshold, dest)
            ranges = [list(clamp(x + a, y + a, b)) for x, y in read_json(dest / '区间.json')]
            sentences = []
            if args.transcribe:
                asr_run(part, args.asr_model, args.language, dest, args.dtw)
                for row in asr_sentences(dest / '原始转写.json'):
                    first, last = clamp(row['start_ms'] + a, row['end_ms'] + a, b)
                    sentences.append({**row, 'start_ms': first, 'end_ms': last,
                                      'anchors_ms': [stamp + a for stamp in row['anchors_ms']
                                                     if stamp + a < b]})
            save_json(dest / '源区间.json', {'window_ms': [a, b], 'vad_ms': ranges, 'asr': sentences})

        config = [a, b, args.threshold, executable('ffmpeg'), executable('whisper-vad-speech-segments'),
                  file_identity(args.vad_model)]
        if args.transcribe:
            config += [executable('whisper-cli'), file_identity(args.asr_model), args.language, args.dtw]
        data = stage(out, '补查', config, file_identity(wav), ['源区间.json'], run, resources)
        log_run(out, args.reason, resources, start)
        return {'id': record['id'], 'local_result': str(data / '源区间.json'), 'reason': args.reason}


def validate_review(base, review):
    if not review.get('reviewed') or not review.get('overview', '').strip():
        raise ValueError('分析须有概述并完成语义复核（reviewed: true）')
    if review.get('source_key') != base.get('source_key'):
        raise ValueError('分析与证据版本不符')
    duration = base['duration_ms']
    cursor = 0
    for row in review['speech']:
        a, b = row['start_ms'], row['end_ms']
        if (type(a) is not int or type(b) is not int or a != cursor or not a < b <= duration
                or row['type'] not in SPEECH_TYPES or row['timing'] not in TIMING
                or not row['text'].strip() or (row['type'] == '有讲话' and not row['speaker'].strip())):
            raise ValueError(f'语音时间线缺口或字段无效：{base["id"]} {row}')
        cursor = b
    if cursor != duration:
        raise ValueError(f'语音时间线未覆盖到素材末端：{base["id"]}')
    for row in review['visual'] + review.get('event_index', []):
        a, b = row['start_ms'], row['end_ms']
        if (type(a) is not int or type(b) is not int or not 0 <= a < b <= duration
                or row['timing'] not in TIMING or not row['event'].strip() or not row['text'].strip()):
            raise ValueError(f'视觉或事件时间线字段无效：{base["id"]} {row}')
    stamps = review['storyboard_ms']
    if (any(type(t) is not int for t in stamps) or stamps != sorted(set(stamps))
            or set(stamps) - {frame['time_ms'] for frame in base['frames']}):
        raise ValueError(f'故事板帧未在源帧记录中匹配：{base["id"]}')
    if (not review['visual'] or not stamps) and base['has_video'] and not review.get('visual_note', '').strip():
        raise ValueError('含视频素材缺少视觉事件或故事板，须注明实际缺口')


def storyboard(base, review, out):
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    validate_review(base, review)
    selected = set(review['storyboard_ms'])
    frames = [frame for frame in base['frames'] if frame['time_ms'] in selected]
    if not frames:
        return None
    path = out / '故事板.jpg'
    with locked(out):
        # 文件名或像素变化都会使故事板重建，选中帧在本次生成中只读取一次。
        frames_key = key([VERSION, base['id'], [[f, file_identity(out / f['file'])] for f in frames]])
        state = out / '故事板记录.json'
        if state.is_file() and path.is_file() and read_json(state).get('key') == frames_key:
            return path
        columns = min(4, len(frames))
        width, height = 234, 294
        board = Image.new('RGB', (columns * width, ((len(frames) + columns - 1) // columns) * height),
                          '#111923')
        draw = ImageDraw.Draw(board)
        font = ImageFont.load_default(size=16)
        for index, frame in enumerate(frames):
            with Image.open(out / frame['file']) as original:
                image = ImageOps.contain(original.convert('RGB'), (width - 20, height - 36))
            x, y = index % columns * width, index // columns * height
            board.paste(image, (x + (width - image.width) // 2, y + (height - 36 - image.height) // 2))
            time_tag = ' ~' if frame.get('time_basis') != 'source_pts' else ' '
            draw.text((x + 10, y + height - 27), f'{base["id"]}{time_tag}{seconds(frame["time_ms"])} s',
                      font=font, fill='#f3f6fa')
        with tempfile.NamedTemporaryFile(dir=out, delete=False) as file:
            board.save(file, format='JPEG', quality=86, optimize=True)
        Path(file.name).replace(path)
        save_json(state, {'key': frames_key, 'frames': frames, 'bytes': path.stat().st_size})
    return path


def cell(value):
    return html.escape(str(value), quote=False).replace('|', '\\|').replace('\n', ' ')


def table(headers, rows):
    return '\n'.join(['| ' + ' | '.join(headers) + ' |',
                      '| ' + ' | '.join('---' for _ in headers) + ' |',
                      *('| ' + ' | '.join(map(cell, row)) + ' |' for row in rows)])


def visual_table(rows):
    return table(('开始', '结束', '事件', '观察', '定位'),
                 [(seconds(r['start_ms']), seconds(r['end_ms']), r['event'], r['text'], r['timing'])
                  for r in rows])


def render_source(base, review, mode, attachments, local_image=''):
    validate_review(base, review)
    source_id = base['id']
    lines = [f'### {source_id} · {cell(base["filename"])}',
             '**基础信息**',
             f'{cell(base["event"])} · {cell(base["kind"])} · {seconds(base["duration_ms"])} 秒',
             cell(review['overview']),
             '**语音时间线**',
             table(('开始', '结束', '类型', '讲话者', '对白或声音描述', '定位'),
                   [(seconds(r['start_ms']), seconds(r['end_ms']), r['type'], r['speaker'] or '—',
                     r['text'], r['timing']) for r in review['speech']]),
             '**视觉时间线**']
    if review['visual']:
        lines.append(visual_table(review['visual']))
    if not base['has_video'] or review.get('visual_note'):
        lines.append(cell(review.get('visual_note') or '原片无视频轨。'))
    lines.append('**关键帧故事板**')
    frame_labels = [seconds(t) for t in review['storyboard_ms']]
    if frame_labels:
        caption = f'{source_id} · ' + '、'.join(frame_labels) + ' 秒'
        if any(frame['time_ms'] in review['storyboard_ms'] and frame.get('time_basis') == 'sample_reference'
               for frame in base['frames']):
            caption += '（含约略抽样时点，见图中 ~ 标记）'
        image = attachments.get(source_id)
        if mode == 'notion' and image:
            if not NOTION_UPLOAD.fullmatch(image):
                raise ValueError(f'故事板需要同一 Notion 集成的 file-upload 引用：{source_id}')
            lines.append(f'<image source="{image}">{caption}</image>')
        elif mode == 'local' and local_image:
            lines.append(f'![{caption}]({local_image})')
        else:
            lines.append(f'{caption}。故事板未嵌入，请向分析 Agent 获取已生成的 JPEG。')
    else:
        lines.append(cell(review.get('visual_note') or '原片无视频轨。'))
    if review.get('event_index'):
        lines += ['**事件索引**', visual_table(review['event_index'])]
    return '\n\n'.join(lines)


def media_options(parser):
    parser.add_argument('--asr-model', type=Path, default=DEFAULT_ASR)
    parser.add_argument('--vad-model', type=Path, default=DEFAULT_VAD)
    parser.add_argument('--language', default='zh')
    parser.add_argument('--dtw', default='large.v3.turbo', help='匹配 ASR 模型；传入空串关闭词元对齐')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prepare_cmd = commands.add_parser('prepare', help='复用缓存并准备技术证据')
    prepare_cmd.add_argument('--at', action='append', default=[], help='补充抽帧源秒数，可重复')
    media_options(prepare_cmd)
    supplement_cmd = commands.add_parser('supplement', help='对指定源区间补查')
    supplement_cmd.add_argument('--window', nargs=2, required=True, metavar=('开始', '结束'))
    supplement_cmd.add_argument('--reason', required=True)
    supplement_cmd.add_argument('--threshold', type=float, default=0.25)
    supplement_cmd.add_argument('--transcribe', action='store_true')
    media_options(supplement_cmd)
    render_cmd = commands.add_parser('render', help='生成故事板并输出导演层 Markdown')
    render_cmd.add_argument('--mode', choices=['local', 'notion'], default='local')
    render_cmd.add_argument('--attachments', type=Path, help='素材 ID 到 Notion file-upload 引用的 JSON')
    qwen_cmd = commands.add_parser('qwen', help='用 Qwen3-ASR 单独转写已有音轨')
    speakers_cmd = commands.add_parser('speakers', help='仅对指定素材运行说话人分离')
    for sub in (prepare_cmd, supplement_cmd, render_cmd, qwen_cmd, speakers_cmd):
        sub.add_argument('manifest', type=Path)
        sub.add_argument('--id', action='append', default=[], help='仅处理指定素材，可重复')
    args = parser.parse_args()
    if args.command in ('qwen', 'speakers') and not args.id:
        parser.error('请用 --id 指定素材')
    if (args.command == 'supplement' or (args.command == 'prepare' and args.at)) and len(args.id) != 1:
        parser.error('局部补查或补抽帧须指定单条素材')
    if args.command == 'supplement' and not 0 < args.threshold < 1:
        parser.error('VAD 阈值须位于 0 和 1 之间')
    try:
        selected = list(sources(args.manifest, args.id))
        if args.command == 'render':
            attachments = read_json(args.attachments) if args.attachments else {}
            if not isinstance(attachments, dict) or set(attachments) - {r['id'] for _, r, _, _ in selected}:
                raise ValueError('故事板引用须按当前输出的素材 ID 提供')
            events = {}
            for batch, record, _, out in selected:
                base, review = read_json(out / '证据.json'), read_json(out / '分析.json')
                if base['id'] != record['id'] or base['sha256'] != record['sha256']:
                    raise ValueError(f'证据与清单素材不符：{record["id"]}')
                image = storyboard(base, review, out)
                local_image = f'素材分析/{record["id"]}/故事板.jpg' if image else ''
                label = ' '.join(dict.fromkeys(item for item in (base.get('event_id'), base['event']) if item))
                events.setdefault(label, []).append(render_source(base, review, args.mode, attachments, local_image))
            intro = f'素材批次 {cell(selected[0][0])}。时间以单条原片起点为零，单位为秒。'
            content = ['\n\n'.join([f'## {cell(event)}', *sections]) for event, sections in events.items()]
            print('\n\n'.join([intro, *content]))
        else:
            if args.command in ('prepare', 'supplement'):
                for name in ('asr_model', 'vad_model'):
                    setattr(args, name, getattr(args, name).expanduser().resolve())
            results, failures = [], []
            for batch, record, source, out in selected:
                try:
                    if args.command == 'prepare':
                        result = prepare(batch, record, source, out, args)
                    elif args.command == 'supplement':
                        result = supplement(record, source, out, args)
                    else:
                        result = local_speech(record, source, out, args)
                    results.append(result)
                except (OSError, ValueError, InvalidOperation, KeyError, TypeError) as error:
                    failures.append(f'{record["id"]}：{error}')
            print(json.dumps(results, ensure_ascii=False))
            if failures:
                parser.exit(1, '\n'.join(failures) + '\n')
    except (OSError, ValueError, InvalidOperation, ImportError, KeyError, TypeError, IndexError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
