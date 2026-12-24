"""按成片时间生成对白字幕的 ASS 样式及 SRT 文件内容。"""
import math


def stamp(t, srt=False):
    n = round(t * (1000 if srt else 100))
    rate = 1000 if srt else 100
    return f'{n // (3600*rate):02}:{n // (60*rate) % 60:02}:{n // rate % 60:02}{"," if srt else "."}{n % rate:0{3 if srt else 2}}'


def make_ass(cues, style=None, white_windows=()):
    style = {'font_size': 72, 'scale_y': 96, 'x': 540, 'y': 1494} | (style or {})
    limits = {'font_size': (1, 200), 'scale_y': (20, 200), 'x': (0, 1080), 'y': (0, 1920)}
    if set(style) != set(limits) or any(not math.isfinite(style[k]) or not a <= style[k] <= b for k, (a, b) in limits.items()):
        raise ValueError('无效字幕样式参数')
    ass = '''[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,SourceHanSerifCN-Heavy,72,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,96,0,0,1,0,0,5,50,50,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
'''
    ass = ass.replace('SourceHanSerifCN-Heavy,72,', f'SourceHanSerifCN-Heavy,{style["font_size"]},').replace('100,96,', f'100,{style["scale_y"]},')
    x, y = style['x'], style['y']
    # shortcut: 字身按参考片像素校准；阴影滑块无通用像素定义，仍为视觉近似。
    for a, b, text in cues:
        cuts = sorted({a, b} | {t for window in white_windows for t in window[:2] if a < t < b})
        for left, right in zip(cuts, cuts[1:]):
            if any(start <= left < end for start, end, *_ in white_windows):
                ass += f'Dialogue: 1,{stamp(left)},{stamp(right)},Default,,0,0,0,,{{\\pos({x},{y})\\c&H000000&}}{text}\n'
                continue
            ass += f'Dialogue: 0,{stamp(left)},{stamp(right)},Default,,0,0,0,,{{\\pos({x+7.1},{y+7.1})\\c&H000000&\\alpha&H8C&\\blur9}}{text}\n'
            ass += f'Dialogue: 1,{stamp(left)},{stamp(right)},Default,,0,0,0,,{{\\pos({x},{y})}}{text}\n'
    return ass


def make_srt(cues):
    return ''.join(
        f'{index}\n{stamp(start, True)} --> {stamp(end, True)}\n{text}\n\n'
        for index, (start, end, text) in enumerate(cues, 1)
    )
