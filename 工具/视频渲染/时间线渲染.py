"""按 JSON 时间线剪接 HDR 视频、重算字幕并导出审片版；原件只读。"""
import json
import math
from pathlib import Path
import subprocess
import sys
import argparse


def timeline(plan):
    elapsed, cues = 0, []
    if not plan['clips']:
        raise ValueError('剪辑清单不能为空')
    for clip in plan['clips']:
        start, end = clip['start'], clip['end']
        if not all(math.isfinite(t) for t in (start, end)) or not 0 <= start < end:
            raise ValueError('无效的片段时间')
        local = []
        for cue in plan['captions']:
            if not all(math.isfinite(cue[k]) for k in ('start', 'end')) or not 0 <= cue['start'] < cue['end']:
                raise ValueError('无效的字幕时间')
            if cue['source'] == clip['source']:
                a, b = max(start, cue['start']), min(end, cue['end'])
                if a < b:
                    local.append((elapsed + a - start, elapsed + b - start, cue['text']))
        cues.extend(sorted(local))
        elapsed += end - start
    for i, (a, b, text) in enumerate(cues):
        if not text.strip() or len(text) > 22 or any(c in text for c in '{}\\\n\r'):
            raise ValueError('字幕须为不超过 22 字的单行纯文字')
        if i and a < cues[i - 1][1] - 0.001:
            raise ValueError('字幕时间重叠')
    return elapsed, cues



# 已确认的局部配图最大容器（1080×1920 口播画布）。
PICTURE_X, PICTURE_Y = 80, 376
PICTURE_SIZE = 920


def picture_windows(plan):
    """把配图的原片时间映射到剪接后的时间线；预览可省略未选中的源片。"""
    items = plan.get('picture_overlays', [])
    for item in items:
        start, end = item['start'], item['end']
        if not all(math.isfinite(value) for value in (start, end)) or not 0 <= start < end:
            raise ValueError('无效的配图时间')
        if not item['source'] or not item['image']:
            raise ValueError('配图须指定原片和图片路径')
        if item.get('style', 'local') not in ('local', 'full_screen'):
            raise ValueError('配图 style 须为 local 或 full_screen')

    elapsed, windows = 0, []
    for clip in plan['clips']:
        for item in items:
            if item['source'] != clip['source']:
                continue
            start = max(clip['start'], item['start'])
            end = min(clip['end'], item['end'])
            if start < end:
                windows.append((elapsed + start - clip['start'],
                                elapsed + end - clip['start'], item['image'], item.get('style', 'local')))
        elapsed += clip['end'] - clip['start']
    windows.sort()
    for previous, current in zip(windows, windows[1:]):
        if current[0] < previous[1] - 1e-6:
            raise ValueError('同一时间只能显示一张配图')
    return windows



def prepare_picture(image, style):
    """返回实际合成图像和左上角。局部等比完整显示，全屏居中填满画幅。"""
    from PIL import Image, ImageOps

    image = ImageOps.exif_transpose(image).convert('RGB')
    if style == 'full_screen':
        return ImageOps.fit(image, (1080, 1920), Image.Resampling.LANCZOS), 0, 0
    scale = min(PICTURE_SIZE / image.width, PICTURE_SIZE / image.height)
    # YUV420 的边长和叠加坐标取偶数；误差不超过一个像素。
    width, height = (max(2, min(PICTURE_SIZE, round(value * scale / 2) * 2))
                     for value in image.size)
    x = (PICTURE_X + (PICTURE_SIZE - width) // 2) // 2 * 2
    y = (PICTURE_Y + (PICTURE_SIZE - height) // 2) // 2 * 2
    return image.resize((width, height), Image.Resampling.LANCZOS), x, y


def add_picture_filters(root, windows, filters, inputs, input_count, hdr):
    """使用配图组件合成正片或全屏插图，再统一叠加字幕。"""
    from PIL import Image

    pixels = 'yuv420p10le' if hdr else 'yuv420p'
    overlay_format = 'yuv420p10' if hdr else 'yuv420'
    color_filter = (
        'zscale=pin=709:tin=iec61966-2-1:min=gbr:rin=full:'
        'p=2020:t=arib-std-b67:m=2020_ncl:r=limited:npl=203'
        if hdr else
        'zscale=pin=709:tin=iec61966-2-1:min=gbr:rin=full:'
        'p=709:t=709:m=709:r=limited'
    )
    asset_dir = root / '配图'
    asset_dir.mkdir(exist_ok=True)
    filters.append(f'[vcat]scale=1080:1920,format={pixels}[camera]')
    previous = 'camera'
    by_image = {}
    for start, end, image, style in windows:
        by_image.setdefault((image, style), []).append((start, end))
    for index, ((image, style), spans) in enumerate(by_image.items(), start=input_count):
        source = (root / image).resolve()
        png = asset_dir / f'picture-{index}.png'
        if source == png.resolve():
            raise ValueError('配图原件不能使用渲染缓存路径')
        with Image.open(source) as im:
            prepared, x, y = prepare_picture(im, style)
            prepared.save(png)
        inputs.extend(['-i', str(png)])
        when = '+'.join(f'gte(t,{start:.6f})*lt(t,{end:.6f})' for start, end in spans)
        filters.extend([
            f'[{index}:v]format=gbrp16le,{color_filter},format={pixels}[image{index}]',
            f"[{previous}][image{index}]overlay=x={x}:y={y}:"
            f"format={overlay_format}:repeatlast=1:enable='{when}'[mix{index}]",
        ])
        previous = f'mix{index}'
    return previous


def stamp(t, srt=False):
    n = round(t * (1000 if srt else 100))
    rate = 1000 if srt else 100
    return f'{n // (3600*rate):02}:{n // (60*rate) % 60:02}:{n // rate % 60:02}{"," if srt else "."}{n % rate:0{3 if srt else 2}}'


def make_ass(cues, style=None):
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
        ass += f'Dialogue: 0,{stamp(a)},{stamp(b)},Default,,0,0,0,,{{\\pos({x+7.1},{y+7.1})\\c&H000000&\\alpha&H8C&\\blur9}}{text}\n'
        ass += f'Dialogue: 1,{stamp(a)},{stamp(b)},Default,,0,0,0,,{{\\pos({x},{y})}}{text}\n'
    return ass


def main():
    import imageio_ffmpeg
    parser = argparse.ArgumentParser()
    parser.add_argument('plan')
    parser.add_argument('--prepare', action='store_true', help='只编译工程和渲染命令，不编码视频')
    args = parser.parse_args()
    plan_path = Path(args.plan).resolve()
    root = plan_path.parent
    plan = json.loads(plan_path.read_text())
    duration, cues = timeline(plan)
    pictures = picture_windows(plan)
    output = (root / plan['output']).resolve()
    if output.exists():
        raise FileExistsError(f'成片已存在，请使用新版本文件名：{output}')
    font = Path(plan.get('font', '~/.cache/rocc-edit/SourceHanSerifCN-Heavy.otf')).expanduser().resolve()
    if not font.is_file():
        raise FileNotFoundError(font)
    from PIL import ImageFont
    if ImageFont.truetype(str(font), 72).getname() != ('Source Han Serif CN', 'Heavy'):
        raise ValueError('当前默认使用思源宋体 Heavy，请更新工程 font 为 SourceHanSerifCN-Heavy.otf')
    sources = list(dict.fromkeys(c['source'] for c in plan['clips']))
    profiles = set()
    media = []
    for source in sources:
        info = json.loads(subprocess.check_output(['ffprobe', '-v', 'quiet', '-show_streams', '-show_format', '-of', 'json', str(root/source)]))
        if not {'video', 'audio'} <= {s['codec_type'] for s in info['streams']}:
            raise ValueError(f'缺少视频或音轨：{source}')
        video = next(s for s in info['streams'] if s['codec_type'] == 'video')
        profile = (video.get('color_transfer'), video.get('color_primaries'), video.get('color_space'))
        if profile not in {('bt709', 'bt709', 'bt709'), ('arib-std-b67', 'bt2020', 'bt2020nc')}:
            raise ValueError(f'尚未验证的色彩格式：{profile}，不能静默转换')
        profiles.add(profile)
        media.append({'source': source, 'video': video, 'duration': info['format']['duration']})
        width, height = video['width'], video['height']
        rotation = next((s.get('rotation', 0) for s in video.get('side_data_list', []) if s['side_data_type'] == 'Display Matrix'), 0)
        if round(rotation) % 180:
            width, height = height, width
        if width * 16 != height * 9:
            raise ValueError('本渲染方案只支持显示方向为 9:16 的竖屏素材')
        for clip in plan['clips']:
            if clip['source'] == source and clip['end'] > float(info['format']['duration']) + 0.03:
                raise ValueError(f'出点超出素材：{source}')
    if len(profiles) != 1:
        raise ValueError('HDR/SDR 混合工程需要明确色彩方案，不能自动套用')
    transfer, primaries, matrix = profiles.pop()
    hdr = transfer == 'arib-std-b67'
    pixels = 'yuv420p10le' if hdr else 'yuv420p'
    (root/'media.json').write_text(json.dumps(media, ensure_ascii=False, indent=2))
    ass = make_ass(cues, plan.get('subtitle'))
    label = plan.get('opening_label')
    if label and label.get('style') == 'location':
        from 地点标识 import location_events
        ass += ''.join(location_events(label['text'], font, make_ass([], plan.get('subtitle'))))
    (root/'captions.ass').write_text(ass)
    (root/'captions.srt').write_text(''.join(f'{i}\n{stamp(a, True)} --> {stamp(b, True)}\n{text}\n\n' for i, (a, b, text) in enumerate(cues, 1)))
    filters, inputs = [], []
    for source in sources:
        inputs += ['-i', str(root/source)]
    for i, clip in enumerate(plan['clips']):
        k, a, b = sources.index(clip['source']), clip['start'], clip['end']
        filters += [f'[{k}:v]trim=start={a}:end={b},setpts=PTS-STARTPTS,setsar=1[v{i}]',
                    f'[{k}:a]atrim=start={a}:end={b},asetpts=PTS-STARTPTS[a{i}]']
    chain = ''.join(f'[v{i}][a{i}]' for i in range(len(plan['clips'])))
    filters += [f'{chain}concat=n={len(plan["clips"])}:v=1:a=1[vcat][acat]']
    # 直接合成原片，保留 HLG/SDR 色彩解释；不预转整段素材，不做隐式 tone-map。
    fade_start = max(0, duration - 0.65)
    fade_duration = min(0.5, max(0.01, duration - 0.15))
    if pictures:
        base = add_picture_filters(root, pictures, filters, inputs, len(sources), hdr)
        filters.append(f"[{base}]ass=filename=captions.ass:fontsdir='{font.parent}'[captioned]")
    else:
        filters.append(f"[vcat]scale=1080:1920,format={pixels},ass=filename=captions.ass:fontsdir='{font.parent}'[captioned]")
    if hdr and fade_start > 0:
        # 仅对片尾转入 BT.2020 线性 RGB 等比例减光，再恢复 HLG。
        # 正常画面走原有 YUV 路径，避免整片 RGB 往返转换。
        filters += [
            '[captioned]split=2[body][ending]',
            f'[body]trim=end={fade_start}[body_done]',
            f'[ending]trim=start={fade_start},setpts=PTS-STARTPTS,'
            'zscale=matrixin=bt2020nc:transferin=arib-std-b67:primariesin=bt2020:'
            'rangein=limited:transfer=linear:npl=1000,format=gbrp16le,'
            f'fade=t=out:st=0:d={fade_duration},'
            'zscale=transferin=linear:primariesin=bt2020:transfer=arib-std-b67:'
            'matrix=bt2020nc:primaries=bt2020:range=limited:npl=1000,'
            f'format={pixels}[ending_done]',
            '[body_done][ending_done]concat=n=2:v=1:a=0[vout]'
        ]
    else:
        filters.append(f'[captioned]fade=t=out:st={fade_start}:d={fade_duration}[vout]')
    filters.append(f'[acat]afade=t=out:st={max(0, duration-0.12)}:d=0.12[aout]')
    (root/'render.ffgraph').write_text(';\n'.join(filters))
    output.parent.mkdir(parents=True, exist_ok=True)
    encoded = root / f'{output.stem}.encoded.mp4'
    if encoded.exists():
        raise FileExistsError(f'编码中间文件已存在，请使用新版本：{encoded}')
    codec = ['-c:v', 'libx265', '-tag:v', 'hvc1', '-x265-params', 'log-level=error'] if hdr else ['-c:v', 'libx264']
    command = [imageio_ffmpeg.get_ffmpeg_exe(), '-n', '-hide_banner', *inputs, '-filter_complex_script', 'render.ffgraph',
               '-map', '[vout]', '-map', '[aout]', '-r', '30', *codec, '-preset', 'fast', '-crf', '18',
               '-pix_fmt', pixels, '-color_primaries', primaries, '-color_trc', transfer, '-colorspace', matrix,
               '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', '-map_metadata', '-1', str(encoded)]
    # 编码器可能沿用源片 Display Matrix，清除标记避免播放器再次旋转；不重新压缩。
    remux = ['ffmpeg', '-n', '-hide_banner', '-loglevel', 'error', '-display_rotation:v:0', '0', '-i', str(encoded),
             '-map', '0', '-c', 'copy', '-movflags', '+faststart', str(output)]
    (root/'render-command.json').write_text(json.dumps([command, remux], ensure_ascii=False, indent=2))
    if args.prepare:
        print(f'工程已编译，未编码视频：{root}；{duration:.3f} 秒，{len(cues)} 条字幕，{transfer}')
        return
    with (root/'render.log').open('w') as log:
        subprocess.run(command, cwd=root, stdout=log, stderr=log, check=True)
        subprocess.run(remux, cwd=root, stdout=log, stderr=log, check=True)
    print(f'导出完成：{output}；计划时长 {duration:.3f} 秒，字幕 {len(cues)} 条')


if __name__ == '__main__':
    main()
