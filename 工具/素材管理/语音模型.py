"""仅由素材分析的显式语音命令在独立环境中调用。"""
import json
from pathlib import Path
import sys


def transcribe(model, wav):
    from mlx_audio.stt.utils import load_model

    result = load_model(model).generate(str(wav), language='Chinese', chunk_duration=20)
    return [{'start_ms': round(item['start'] * 1000), 'end_ms': round(item['end'] * 1000),
             'text': item['text'].strip()} for item in result.segments if item['text'].strip()]


def diarize(model, wav):
    import soundfile
    import torch
    from pyannote.audio import Pipeline

    pipeline = Pipeline.from_pretrained(model)
    samples, rate = soundfile.read(wav, dtype='float32', always_2d=True)
    result = pipeline({'waveform': torch.from_numpy(samples.T.copy()), 'sample_rate': rate})
    # 保留同时讲话的轨道，避免把重叠对白强制归给一个人。
    return [{'start_ms': round(turn.start * 1000), 'end_ms': round(turn.end * 1000),
             'speaker': label} for turn, _, label in result.speaker_diarization.itertracks(yield_label=True)
            if round(turn.end * 1000) > round(turn.start * 1000)]


if __name__ == '__main__':
    command, model, wav, output = sys.argv[1:]
    run = {'qwen': transcribe, 'speakers': diarize}[command]
    Path(output).write_text(json.dumps(run(Path(model), Path(wav)), ensure_ascii=False), encoding='utf-8')
