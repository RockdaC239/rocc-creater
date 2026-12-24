"""按源片语音驱动白屏 Logo，保留时间线原声。"""
from array import array
from pathlib import Path
import math
import subprocess
from tempfile import mkdtemp

from PIL import Image, ImageOps

from 配图 import picture_windows


def white_windows(plan):
    items = plan.get('dynamic_white', [])
    windows = picture_windows({
        'clips': plan['clips'],
        'picture_overlays': [dict(item, image=item['logo'], style='full_screen') for item in items],
    }, include_source=True)
    return [(round(a, 6), round(b, 6), logo, source, offset)
            for a, b, logo, _, source, offset in windows]


def logo_sizes(source, start, duration):
    # 30 fps，每帧 1600 个采样。静音保持原尺寸，响度下降时平缓回落。
    samples = array('f', subprocess.check_output([
        'ffmpeg', '-v', 'error', '-ss', str(start), '-t', str(duration), '-i', str(source),
        '-map', '0:a:0', '-ac', '1', '-ar', '48000', '-f', 'f32le', '-',
    ]))
    level = 0
    for i in range(math.ceil(duration * 30)):
        frame = samples[i * 1600:(i + 1) * 1600]
        rms = math.sqrt(sum(x*x for x in frame) / 1600)
        level = max(min(1, rms / 0.15), level * 0.8)
        yield round(390 + 39 * level)


def add_white_filters(root, windows, filters, inputs, base, hdr):
    """白屏覆盖画面，字幕在合成后单独绘制。"""
    fmt = 'yuv420p10' if hdr else 'yuv420'
    for index, (start, end, logo, source, offset) in enumerate(windows):
        with Image.open(root / logo) as image:
            mark = image.convert('RGBA')
        if not mark.getbbox():
            raise ValueError('Logo 不能完全透明')
        folder = Path(mkdtemp(prefix='动态白屏-', dir=root))
        for frame, size in enumerate(logo_sizes(root / source, offset, end - start)):
            canvas = Image.new('RGB', (432, 432), 'white')
            scaled = ImageOps.contain(mark, (size, size), Image.Resampling.LANCZOS)
            canvas.paste(scaled, ((432-scaled.width)//2, (432-scaled.height)//2), scaled)
            canvas.save(folder / f'{frame:06}.png', compress_level=1)
        number = inputs.count('-i')
        inputs.extend(['-framerate', '30', '-i', str(folder / '%06d.png')])
        active = f'gte(t,{start})*lt(t,{end})'
        filters.extend([
            f"[{base}]settb=1/1000,drawbox=c=white:t=fill:enable='{active}'[white{index}]",
            f'[{number}:v]settb=1/1000,setpts=PTS+{start}/TB[logo{index}]',
            f"[white{index}][logo{index}]overlay=324:744:format={fmt}:enable='{active}'[card{index}]",
        ])
        base = f'card{index}'
    return base
