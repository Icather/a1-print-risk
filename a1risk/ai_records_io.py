"""Worker functions for the A1 local AI records interface."""

import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from . import contributions, layer_stats, originals, timelapse, training, video_cleanup
from .slices import PLATE

LAYER_COLUMNS = (
    'layer', 'received_ms', 'speed_pct', 'speed_level', 'state', 'nozzle_c',
    'nozzle_target_c', 'bed_c', 'bed_target_c', 'progress_pct', 'remaining_min',
)
MAX_FILE_BYTES = 1024 ** 3


def local_path(value, *, extensions=(), directory=False):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError('请提供本机绝对路径。')
    if os.name == 'nt' and (not re.fullmatch(r'[A-Za-z]:', path.drive) or ':' in str(path)[2:]):
        raise ValueError('请使用本机磁盘路径。')
    try:
        path = path.resolve(strict=True)
    except OSError:
        raise ValueError('本机路径不存在或不可读。') from None
    if os.name == 'nt':
        from ctypes import windll

        if not re.fullmatch(r'[A-Za-z]:', path.drive) or windll.kernel32.GetDriveTypeW(str(path.anchor)) not in (2, 3, 6):
            raise ValueError('请使用本机磁盘路径。')
    if directory:
        if not path.is_dir():
            raise ValueError('请选择本机目录。')
    elif not path.is_file() or path.suffix.lower() not in extensions or not 0 < path.stat().st_size <= MAX_FILE_BYTES:
        raise ValueError('文件类型不匹配、为空或超过 1 GiB。')
    return path


def slice_path(value, *, extensions=('.gcode', '.3mf')):
    path = local_path(value, extensions=extensions)
    if path.suffix.lower() == '.3mf':
        with ZipFile(path) as archive:
            entries = [item for item in archive.infolist() if PLATE.fullmatch(item.filename)]
            if not entries or len(entries) > 100 or sum(e.file_size for e in entries) > MAX_FILE_BYTES:
                raise ValueError('切片包需要包含 1 至 100 盘刀路，解包后的刀路总计最多 1 GiB。')
    return path


def export_folder(root):
    parent = local_path(root, directory=True)
    out = parent / 'AI本机导出'
    if out.is_symlink() or out.resolve() != out:
        raise ValueError('AI 本机导出目录不能指向其他位置。')
    out.mkdir(exist_ok=True)
    return out


def export_file(root, title, suffix, write, *, encoding='utf-8'):
    folder = export_folder(root)
    output = folder / f'{title}_{uuid4().hex[:12]}.{suffix}'
    with tempfile.NamedTemporaryFile(mode='w', dir=folder, encoding=encoding, newline='', delete=False) as handle:
        tmp = Path(handle.name)
        try:
            count = write(handle)
            handle.close()
            os.link(tmp, output)
        finally:
            handle.close()
            tmp.unlink(missing_ok=True)
    return {'file': str(output), 'count': count}


def layers(store, args):
    rows = layer_stats.history(store, args['id'])
    return [row for row in rows if row['layer'] == args['layer']] if args.get('layer') else rows


def export_layers(store, args):
    def write(handle):
        writer = csv.writer(handle)
        writer.writerow(LAYER_COLUMNS)
        rows = layers(store, args)
        for row in rows:
            stamp = datetime.fromtimestamp(row['received_ms'] / 1000, timezone.utc).astimezone()
            writer.writerow([row['layer'], stamp.isoformat(timespec='milliseconds'),
                             *[row[key] for key in LAYER_COLUMNS[2:]]])
        return len(rows)

    return export_file(store.root, '逐层打印记录', 'csv', write, encoding='utf-8-sig')


def export_dataset(store, args):
    def write(handle):
        count = 0
        for row in store.dataset(args.get('include_vision', False)):
            item = {key: row[key] for key in ('plate', 'group_gcode_sha256', 'target', 'label_origin',
                                               'issue_entries')}
            item['id'] = contributions.rid(dict(zip(('source', 'run'), row['id'])))
            item['features'] = contributions.features(row['features'])
            handle.write(contributions.canonical(item).decode() + '\n')
            count += 1
        return count

    return export_file(store.root, '模型训练样本', 'jsonl', write)


def archive_plan(store, args):
    mode = args.get('kind', 'originals')
    if mode == 'training':
        return training.preview(store, args.get('id'))
    return originals.preview(store, args.get('id'))


def backup(store, args):
    plan = archive_plan(store, args)
    kind = originals.TRAINING if args.get('kind') == 'training' else originals.FORMAT
    folder = export_folder(store.root)
    output = folder / ('离线加密备份_' + uuid4().hex[:12])
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / '密文'
        stage.mkdir()
        originals._seal(store, plan, stage, kind=kind)
        stage.rename(output)
    return {'folder': str(output), 'kind': kind, 'batch': plan.batch,
            'records': len(json.loads(plan.index)['records'])}


def restore(root, args):
    from . import restore_originals

    source = local_path(args['folder'], directory=True)
    folder = export_folder(root)
    is_training = args.get('kind') == 'training'
    output = folder / (('已校验训练表_' if is_training else '已校验原件_') + uuid4().hex[:12] + '.zip')
    kind = originals.TRAINING if is_training else originals.FORMAT
    manifest_file = source / 'manifest.json'
    if (manifest_file.resolve() != manifest_file or not manifest_file.is_file() or
            manifest_file.stat().st_size > 128 * 1024):
        raise ValueError('缺少有效的本机加密清单。')
    with manifest_file.open('rb') as handle:
        manifest = originals.verify_manifest(handle.read(128 * 1024 + 1), kind=kind)
    for entry in manifest['parts']:
        part = source / entry['name']
        if part.resolve() != part or not part.is_file() or part.stat().st_size != entry['size']:
            raise ValueError('本机密文分块缺失或已损坏。')
    try:
        private = restore_originals.receiver_key()
    except (FileNotFoundError, ImportError):
        raise ValueError('当前 Windows 用户没有可用的项目接收密钥。') from None
    if is_training:
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            checked = Path(tmp) / '训练表.zip'
            manifest = restore_originals._decrypt(source, checked, private, kind=originals.TRAINING)
            with ZipFile(checked) as archive:
                if archive.namelist() != ['训练表.json'] or archive.getinfo('训练表.json').file_size > 16 * 1024 ** 2:
                    raise ValueError('训练包结构无效。')
                count = len(training.decode(archive.read('训练表.json'), manifest['author']))
            os.link(checked, output)
    else:
        count = restore_originals.restore(source, output, private)
    return {'file': str(output), 'records': count}


def cleanup_key(item):
    identity = [str(item.root).casefold(), item.source, item.run, item.digest, item.review, list(item.stamp)]
    return hashlib.sha256(contributions.canonical(identity)).hexdigest()[:24]


def cleanup_items(root):
    root = Path(root).resolve()
    if not any((path / 'index.sqlite3').is_file() for path in video_cleanup.desktop.profiles(root)):
        return []
    return video_cleanup.scan(root)


def cleanup_record(item):
    return {'id': cleanup_key(item), 'record_id': contributions.rid({'source': item.source, 'run': item.run}),
            'size_bytes': item.size, 'date': item.date, 'state': item.state,
            'verdict': item.verdict, 'contributed': item.contributed, 'drive': item.path.drive}


def clip(store, row):
    from .recording import RATE
    import av

    if not row['video'] or row['released']:
        raise ValueError('此盘没有可用的归档录像。')
    path = store.object_path(row['video'])
    if not path.is_file():
        raise ValueError('本地录像文件缺失。')
    frames, _ = timelapse.playback_map(store, row)
    video = av.open(str(path))
    try:
        stream = video.streams.video[0]
        inferred = bool(frames and frames[0].get('basis') == 'gcode')
        rate = RATE if frames and not inferred else float(stream.average_rate or 25)
        rate = max(.1, min(120, rate))
        duration = float(stream.duration * stream.time_base if stream.duration else
                         (video.duration or 0) / av.time_base)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError('录像时长无效。')
        if frames and (stream.frames != len(frames) or abs(duration - len(frames) / rate) > .001):
            frames = []
            rate = max(.1, min(120, float(stream.average_rate or 25)))
        count = len(frames) or max(1, round(duration * rate))
        return video, stream, frames, rate, duration, count
    except BaseException:
        video.close()
        raise


def frame_record(frames, index, rate):
    raw = frames[index] if frames else {}
    item = {key: raw[key] for key in ('layer', 'total', 'time', 'until', 'basis', 'speed_pct', 'gap', 'tail') if key in raw}
    item.setdefault('basis', 'direct' if raw else 'unknown')
    return {'index': index, 'second': round(index / rate, 4), **item}


def play(store, row, args, action):
    video, stream, frames, rate, duration, count = clip(store, row)
    with video:
        info = {'frame_count': count, 'duration_seconds': duration, 'fps': rate,
                'layer_index_available': bool(frames)}
        if action == 'video.info':
            return info
        if action == 'video.timeline':
            values = (frame_record(frames, i, rate) for i in range(len(frames)))
            layer = args.get('layer')
            return {**info, **page((v for v in values if not layer or v.get('layer') == layer), args)}
        if action == 'video.thumbnails':
            from .desktop import sample_video

            return {**info, 'frames': [{'second': stamp, 'jpeg_base64': base64.b64encode(image).decode()}
                                     for stamp, image in sample_video(store.object_path(row['video'])) if image]}
        layer = args.get('layer')
        if layer is not None:
            index = next((i for i, frame in enumerate(frames) if frame.get('layer') == layer), None)
            if index is None:
                return {**info, 'status': 'layer_missing', 'layer': layer}
        else:
            index = args.get('index', 0)
        if not 0 <= index < count:
            raise ValueError('帧序号超出录像范围。')
        target = index / rate
        offset = int(target / float(stream.time_base) + .00001)
        video.seek(offset + (stream.start_time or 0), stream=stream)
        for picture in video.decode(stream):
            stamp = (float((picture.pts - (stream.start_time or 0)) * stream.time_base)
                     if picture.pts is not None else None)
            if stamp is not None and stamp + .0005 < target:
                continue
            if frames and (stamp is None or abs(stamp - target) > .0005):
                raise ValueError('解码时间与帧索引不一致。')
            image = picture.to_image()
            image.thumbnail((800, 500))
            with io.BytesIO() as buf:
                image.save(buf, 'JPEG', quality=85)
                return {**info, **frame_record(frames, index, rate), 'decoded_second': stamp,
                        'jpeg_base64': base64.b64encode(buf.getvalue()).decode()}
        raise ValueError('该时刻没有可解码画面。')


def page(items, args):
    from itertools import islice

    offset = args.get('offset', 0)
    limit = args.get('limit', 50)
    rows = list(islice(items, offset, offset + limit + 1))
    return {'items': rows[:limit], 'next_offset': offset + limit if len(rows) > limit else None}
