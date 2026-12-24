"""将局部配图和全屏插图映射到成片时间并准备视频合成。"""
import math


# 已确认的局部配图最大容器（1080×1920 画布）。
PICTURE_X, PICTURE_Y = 80, 376
PICTURE_SIZE = 920


def picture_windows(plan, *, include_source=False):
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
                window = (elapsed + start - clip['start'], elapsed + end - clip['start'],
                          item['image'], item.get('style', 'local'))
                if include_source:
                    window += (clip['source'], start)
                windows.append(window)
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
