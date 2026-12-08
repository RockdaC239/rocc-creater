"""只读盘点收件箱，登记文件指纹并核验素材批次。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


MEDIA_SUFFIXES = {
    '.mov', '.mp4', '.m4v', '.mkv', '.avi', '.webm', '.mts', '.m2ts', '.ts',
    '.wav', '.m4a', '.mp3', '.aac', '.aif', '.aiff', '.flac', '.ogg', '.opus',
}


def natural_key(name):
    return [int(part) if index % 2 else part.casefold()
            for index, part in enumerate(re.split(r'([0-9]+)', name))], name


def scan(root):
    if not root.is_dir():
        raise ValueError(f'盘点位置不是目录：{root}')
    result = {'folders': {}, 'loose': []}
    for folder, dirs, files in os.walk(root, onerror=raise_walk_error):
        base = Path(folder)
        dirs[:] = sorted((d for d in dirs if not d.startswith('.') and not (base / d).is_symlink()),
                         key=natural_key)
        for name in sorted(files, key=natural_key):
            media = base / name
            if (name.startswith('.') or media.suffix.lower() not in MEDIA_SUFFIXES
                    or media.is_symlink() or not media.is_file()):
                continue
            rel = media.relative_to(root)
            group = (result['folders'].setdefault(rel.parts[0], [])
                     if len(rel.parts) > 1 else result['loose'])
            group.append(rel.as_posix())
    return result


def raise_walk_error(error):
    raise error


def fingerprint(path):
    before = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f'素材须为普通文件：{path}')
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = os.fstat(stream.fileno())
    # 忽略读取操作更新的 atime。
    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    if identity(before) != identity(after) or identity(after) != identity(path.stat(follow_symlinks=False)):
        raise ValueError(f'校验时素材发生变化：{path}')
    return {'bytes': after.st_size, 'sha256': digest}


def verify(manifest):
    data = json.loads(manifest.read_text(encoding='utf-8'))
    batch_id = data['batch_id']
    records = data['sources']
    if not isinstance(batch_id, str) or not batch_id.strip() or not isinstance(records, list) or not records:
        raise ValueError('清单须有批次 ID 及非空的 sources 列表')
    root = manifest.resolve().parent
    seen_ids, seen_paths = set(), set()
    for record in records:
        source_id = record['id']
        path = Path(record['path'])
        resolved = (root / path).resolve()
        if (not isinstance(source_id, str) or not source_id.strip() or source_id in seen_ids
                or path.is_absolute() or '..' in path.parts or not resolved.is_relative_to(root)
                or resolved in seen_paths):
            raise ValueError(f'无效或重复的素材 ID 或路径：{source_id}，{path}')
        seen_ids.add(source_id)
        seen_paths.add(resolved)
        if fingerprint(root / path) != {'bytes': record['bytes'], 'sha256': record['sha256']}:
            raise ValueError(f'文件大小或 SHA-256 不符：{source_id}，{path}')
    return {'batch_id': batch_id, 'verified': len(records)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('scan', help='只列文件名及目录分组').add_argument('root', type=Path)
    commands.add_parser('fingerprint', help='计算文件大小和 SHA-256').add_argument('files', type=Path, nargs='+')
    commands.add_parser('verify', help='核对清单中全部文件').add_argument('manifest', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'scan':
            result = scan(args.root)
        elif args.command == 'fingerprint':
            result = [{'path': str(path), **fingerprint(path)} for path in args.files]
        else:
            result = verify(args.manifest)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
