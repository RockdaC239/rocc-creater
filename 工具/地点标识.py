"""生成地点标识 ASS，按实际渲染字形的像素边界居中。"""
from io import BytesIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import imageio_ffmpeg
from PIL import Image

def location_events(text, font, ass_header):
    if not text.strip() or any(c in text for c in '{}\\\n\r'):
        raise ValueError('地点标识须为单行纯文字')

    # 量取相同 libass 字体与字幕样式的可见笔画，避免行框中心偏离字形中心。
    anchor_x, anchor_y = 540, 960
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        fonts = root / 'fonts'
        fonts.mkdir()
        (fonts / font.name).symlink_to(font)
        sample = (ass_header +
                  f'Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,'
                  rf'{{\an5\pos({anchor_x},{anchor_y})\bord0\shad0}}{text}'
                  '\n')
        (root / 'sample.ass').write_text(sample)
        image = subprocess.check_output([
            imageio_ffmpeg.get_ffmpeg_exe(), '-v', 'error',
            '-f', 'lavfi', '-i', 'color=black:s=1080x1920:r=30',
            '-vf', 'ass=sample.ass:fontsdir=fonts', '-frames:v', '1',
            '-c:v', 'png', '-threads:v', '1', '-f', 'image2pipe', 'pipe:1',
        ], cwd=root)
    ink = Image.open(BytesIO(image)).convert('L').point(lambda value: 255 if value >= 32 else 0)
    bounds = ink.getbbox()
    if bounds is None:
        raise ValueError('地点标识没有可见字形')
    left, top, right, bottom = bounds

    x, y = 124, 216
    pad_x, pad_y = 18, 14
    width = right - left + 2 * pad_x
    height = bottom - top + 2 * pad_y
    if x + width > 880 or left == 0 or right == 1080:
        raise ValueError('地点标识超出右侧可视范围，请缩短地点文字')
    text_x = x + pad_x + anchor_x - left
    text_y = y + pad_y + anchor_y - top

    timing = '00:00:00.25,00:00:11.35'
    effects = r'\bord0\shad0\fad(650,650)'
    rect = (rf'{{\an7\pos({x},{y}){effects}\1c&H000000&\1a&H59&\p1}}'
            f'm 0 0 l {width} 0 {width} {height} 0 {height}')
    title = rf'{{\an5\pos({text_x},{text_y}){effects}}}{text}'
    return [
        f'Dialogue: {layer},{timing},Default,,0,0,0,,{overlay}\n'
        for layer, overlay in ((2, rect), (3, title))
    ]
