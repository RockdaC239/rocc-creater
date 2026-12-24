"""读取既有剪辑工程，生成与剪辑渲染器匹配的网页预览资源。"""
import argparse
from io import BytesIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import imageio_ffmpeg
from PIL import Image, ImageCms, ImageChops

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
PAGE = REPO / '视频组件预览.html'
ASSETS = ROOT / 'assets'
FONT = Path.home() / '.cache/rocc-edit/SourceHanSerifCN-Heavy.otf'
PROJECT = REPO / '内容项目/2026-12-16_使用AI的三个阶段'
sys.path.insert(0, str(ROOT.parent / '视频渲染'))
from 时间线渲染 import make_ass
from 地点标识 import location_events

DEFAULTS = {'location': '伊德欣厨业', 'caption': '瑞士军刀大家都见过吧'}


def render_overlay(kind, text):
    """以原工具生成 ASS，利用黑白底两次合成反求独立 RGBA 图层。"""
    if not text.strip() or any(c in text for c in '{}\\\n\r'):
        raise ValueError('请输入单行纯文字')
    if kind == 'location':
        header = make_ass([])
        ass = header + ''.join(location_events(text, FONT, header))
    elif kind == 'caption':
        if len(text) > 22:
            raise ValueError('对白字幕不得超过 22 字')
        ass = make_ass([(0, 10, text)])
    else:
        raise ValueError('未知组件')
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / 'preview.ass').write_text(ass)
        images = []
        for color in ('black', 'white'):
            data = subprocess.check_output([
                imageio_ffmpeg.get_ffmpeg_exe(), '-v', 'error',
                '-f', 'lavfi', '-i', f'color={color}:s=1080x1920:r=1,format=rgb24',
                '-ss', '2', '-vf', f'ass=preview.ass:fontsdir={FONT.parent}',
                '-frames:v', '1', '-threads:v', '1', '-c:v', 'png',
                '-f', 'image2pipe', 'pipe:1',
            ], cwd=folder)
            images.append(Image.open(BytesIO(data)).convert('L'))
    black, white = images
    alpha = ImageChops.invert(ImageChops.subtract(white, black))
    rgba = Image.new('RGBA', black.size)
    bounds = alpha.getbbox()
    if bounds:
        grayscale = black.crop(bounds)
        opacity = alpha.crop(bounds)
        pixels = []
        for value, a in zip(grayscale.getdata(), opacity.getdata()):
            color = min(255, round(value * 255 / a)) if a else 0
            pixels.append((color, color, color, a))
        crop = Image.new('RGBA', grayscale.size)
        crop.putdata(pixels)
        rgba.paste(crop, bounds[:2])
    output = BytesIO()
    rgba.save(output, format='PNG')
    return output.getvalue()


def build():
    ASSETS.mkdir(exist_ok=True)
    grab = Path.home() / '.cache/rocc-edit/原生抽帧'
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        path = folder / 'source.png'
        subprocess.run([str(grab), str(PROJECT / '素材/IMG_3759.MOV'), '3.93', str(path)], check=True)
        with Image.open(path) as image:
            if profile := image.info.get('icc_profile'):
                image = ImageCms.profileToProfile(
                    image, ImageCms.ImageCmsProfile(BytesIO(profile)),
                    ImageCms.createProfile('sRGB'), outputMode='RGB')
            image.resize((1080, 1920), Image.Resampling.LANCZOS).save(
                ASSETS / 'source-frame.jpg', quality=95)
    for kind, text in DEFAULTS.items():
        (ASSETS / f'{kind}.png').write_bytes(render_overlay(kind, text))


def serve(port):
    import json
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import quote, urlsplit

    class Handler(SimpleHTTPRequestHandler):
        def send_head(self):
            if urlsplit(self.path).path == '/':
                self.path = '/' + quote(PAGE.name)
            target = Path(self.translate_path(self.path)).resolve()
            if target != PAGE and not (target.is_relative_to(ASSETS) and target.is_file()):
                self.send_error(404)
                return None
            return super().send_head()

        def do_POST(self):
            if self.path != '/api/overlay':
                self.send_error(404)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2048:
                    raise ValueError('请求长度无效')
                request = json.loads(self.rfile.read(length))
                data = render_overlay(request['kind'], request['text'])
                self.send_response(200)
                self.send_header('Content-Type', 'image/png')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
                self.send_error(400, str(error).encode('ascii', 'replace').decode())

    handler = partial(Handler, directory=str(REPO))
    with ThreadingHTTPServer(('127.0.0.1', port), handler) as server:
        print(f'http://127.0.0.1:{port}', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', action='store_true')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    if args.serve:
        serve(args.port)
    else:
        build()
