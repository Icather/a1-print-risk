"""Structured, local AI operations for recorded A1 jobs and their supporting tools."""

import hashlib
import json
import re
from pathlib import Path

from . import ai_records_io as files
from . import calibration, contributions as c, dashboard, desktop, manual_slice
from .annotations import ISSUES, MAX_ENTRIES, MAX_MARKS, issue_counts, issue_entries, validate_model
from .forecast import forecast
from .store import LABELS, open_store


def obj(properties, *required):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


def integer(low, high):
    return {'type': 'integer', 'minimum': low, 'maximum': high}


def choices(*values):
    return {'type': 'string', 'enum': list(values)}


def array(items, limit):
    return {'type': 'array', 'items': items, 'maxItems': limit}


def nullable(schema):
    return {'anyOf': [schema, {'type': 'null'}]}


ID = {'type': 'string', 'pattern': '^[0-9a-f]{24}$', 'description': '本机不透明记录 ID'}
DIGEST = {'type': 'string', 'pattern': '^[0-9a-f]{64}$'}
VERSION = {**DIGEST, 'description': '由 records.get 或 records.list 返回的当前版本'}
PATH = {'type': 'string', 'maxLength': 1024, 'description': '本机绝对路径'}
LAYER = integer(1, 50000)
PAGE = {'offset': integer(0, 10000000), 'limit': integer(1, 200)}
FLAG = {'type': 'boolean'}
MODEL = {'type': 'string', 'maxLength': 128, 'description': '本机已安装的 Ollama 模型，留空关闭'}
ATTACHMENT = choices('training', 'originals')
MODEL_REF = obj({'blob': DIGEST, 'kind': choices('3mf', 'gcode', 'stl'), 'plate': LAYER}, 'blob', 'kind', 'plate')
POINT_2D = {**array(integer(0, 10000), 2), 'minItems': 2}
POINT_3D = {**array({'type': 'number', 'minimum': -100000, 'maximum': 100000}, 3), 'minItems': 3}
VIDEO_STROKE = array({'anyOf': [
    obj({'frame_index': integer(0, 10000000), 'width': integer(10, 1500), 'points': array(POINT_2D, 2048)},
        'frame_index', 'width', 'points'),
    obj({'frame_pct': {'type': 'integer', 'enum': [12, 35, 60, 82, 95]},
         'width': integer(10, 1500), 'points': array(POINT_2D, 2048)}, 'frame_pct', 'width', 'points'),
]}, 64)
NOTE_FIELDS = {'issues': array(choices(*ISSUES), len(ISSUES)), 'layer': nullable(LAYER), 'regions': VIDEO_STROKE}
ENTRY = obj({**NOTE_FIELDS, 'custom_issue': nullable({'type': 'string', 'maxLength': 80}),
             'onset_frame': nullable(integer(0, 10000000)), 'onset_basis': choices('gcode', 'ipcam'),
             'model_strokes': integer(0, MAX_MARKS),
             'source_index': nullable(integer(0, MAX_ENTRIES - 1))}, 'issues', 'layer')
ENTRIES = {**array(ENTRY, MAX_ENTRIES), 'minItems': 1,
           'description': '同层或不同层的每个问题都计入统计。model_strokes 指按条目顺序分配的三维笔数。'}
ANNOTATION = {'anyOf': [obj(NOTE_FIELDS, *NOTE_FIELDS), obj({'entries': ENTRIES}, 'entries'),
                        obj({**NOTE_FIELDS, 'entries': ENTRIES}, *NOTE_FIELDS, 'entries')]}
MODEL_MARKS = obj({'ref': MODEL_REF,
                   'strokes': array(obj({'layer': nullable(LAYER), 'diameter': {
                       'type': 'number', 'minimum': .1, 'maximum': 20}, 'points': array(POINT_3D, 8192)},
                                        'layer', 'diameter', 'points'), 128)}, 'ref', 'strokes')


def tool(name, description, schema, mode='read', *, worker=True):
    return dict(name=name, description=description, inputSchema=schema, mode=mode, worker=worker)


def ai_tools():
    return [
        tool('records.summary', '读取打印、录像和复核计数。issue_counts 按类型统计未排除的人工标注次数，含成品瑕疵。', obj({})),
        tool('records.list', '分页列出当前设备库历史，可按待复核、可贡献、已贡献分组。',
             obj({**PAGE, 'group': choices('pending', 'ready', 'contributed')})),
        tool('records.show', '在桌面结果标注界面选中指定盘。', obj({'id': ID}, 'id'), 'write', worker=False),
        tool('records.get', '查看指定盘的记录、结果、版本、逐层/录像可用性和标注。', obj({'id': ID}, 'id')),
        tool('records.issues', '列出套件支持的人工作品结果与问题分类。', obj({})),
        tool('records.review', '保存或改判一盘的人工结果。多层请提交 annotation.entries 全部条目，每条单独填 layer 和 issues。无录像时只提交已核对的实物结论，提交确定标签即记录为已核对。未核实用 unknown。省略 annotation 将清除原问题和标注。',
             obj({'id': ID, 'version': VERSION, 'label': choices(*LABELS), 'reason': choices(*ISSUES),
                  'annotation': ANNOTATION, 'custom_issue': {'type': 'string', 'maxLength': 80},
                  'onset_frame': integer(0, 10000000), 'model_marks': nullable(MODEL_MARKS),
                  'model_file': PATH}, 'id', 'version', 'label'), 'confirm'),
        tool('records.exclude', '排除或重新纳入当前盘，使预测和训练按套件原规则使用它。',
             obj({'id': ID, 'version': VERSION, 'value': FLAG}, 'id', 'version', 'value'), 'confirm'),
        tool('records.layers', '分页读取此盘的逐层设备快照。可按层筛选，缺字段保留空值。',
             obj({'id': ID, 'layer': LAYER, **PAGE}, 'id')),
        tool('records.export_layers', '将本盘逐层记录写为本机 CSV，可选限定一层。',
             obj({'id': ID, 'layer': LAYER}, 'id'), 'write'),
        tool('records.export_dataset', '将允许的预测输入和结果导出为本机 JSONL，可选纳入视觉候选。',
             obj({'include_vision': FLAG}), 'write'),
        tool('video.info', '读取指定盘归档录像的实际时长、帧数、帧率、层索引状态。', obj({'id': ID}, 'id')),
        tool('video.timeline', '读取并分页筛选录像的已核对帧映射，含直录、补录或刀路推算来源。',
             obj({'id': ID, 'layer': LAYER, **PAGE}, 'id')),
        tool('video.frame', '读取一个录像帧的 JPEG，可按零起算帧序号或一开始的层号定位。',
             obj({'id': ID, 'index': integer(0, 10000000), 'layer': LAYER}, 'id')),
        tool('video.control', '控制当前桌面回放，可播放、暂停、按帧定位或跳到已记录的层。',
             obj({'action': choices('play', 'pause', 'seek'), 'index': integer(0, 10000000), 'layer': LAYER},
                 'action'), 'write', worker=False),
        tool('video.thumbnails', '读取本盘归档录像与桌面相同的五个抽样画面（JPEG Base64）。', obj({'id': ID}, 'id')),
        tool('video.cleanup_candidates', '分页列出所有设备中可安全纳入清理审阅的归档录像及大小。', obj(PAGE)),
        tool('video.cleanup_review', '打开原释放空间界面，可按候选 ID 预选。永久删除仍需用户在该界面点击并最后确认。',
             obj({'ids': array(ID, 200)}), 'write', worker=False),
        tool('video.cleanup_status', '读取此次录像清理的审阅、执行或实际完成状态。', obj({}), worker=False),
        tool('vision.settings', '读取当前设备的本机视觉模型、暂停状态及错误状态。', obj({})),
        tool('vision.configure', '验证并设置本机 Ollama 视觉模型，留空关闭本机自动分析。',
             obj({'model': MODEL}, 'model'), 'confirm'),
        tool('vision.analyze', '用当前已配置的本机 Ollama 模型分析指定终态录像并保存视觉候选。',
             obj({'id': ID}, 'id'), 'write'),
        tool('vision.candidates', '读取指定盘当前录像的视觉候选与取样证据。', obj({'id': ID, **PAGE}, 'id')),
        tool('forecast.score', '对本机已切片的 3MF 或 G-code 按盘查询同刀路历史及相似刀路预测。',
             obj({'path': PATH, 'plate': LAYER}, 'path')),
        tool('forecast.inspect_slice', '检查本机切片，返回各盘的参数和核对刀路所需摘要。', obj({'path': PATH}, 'path')),
        tool('forecast.attach_slice', '把经核对的本机切片关联到一盘已结束且缺少刀路的记录。',
             obj({'id': ID, 'version': VERSION, 'path': PATH, 'plate': LAYER,
                  'toolpath': DIGEST}, 'id', 'version', 'path', 'plate', 'toolpath'), 'confirm'),
        tool('forecast.evaluate', '使用当前库已人工复核的样本按相同刀路分组留出评估探索性预测。', obj({})),
        tool('forecast.inspect_model', '读取本盘关联三维模型或本机 STL、切片的范围与层高。可按层查看。',
             obj({'id': ID, 'path': PATH, 'plate': LAYER, 'layer': LAYER, 'coordinates': FLAG, **PAGE})),
        tool('calibration.history', '获取本设备校准历史、距上次明确完成的天数、打印盘数和复查结果。',
             obj(PAGE)),
        tool('calibration.set_limits', '设置校准复查提醒的天数和已结束盘数。0 关闭对应条件。',
             obj({'days': integer(0, 9999), 'jobs': integer(0, 9999)}, 'days', 'jobs'), 'write'),
        tool('contribution.receipts', '列出当前设备库已有的贡献回执。', obj({'id': ID, **PAGE})),
        tool('contribution.preview', '在本机生成原件或训练表贡献预览，仅返回可核对的清单与统计。',
             obj({'id': ID, 'kind': ATTACHMENT, **PAGE}, 'kind')),
        tool('contribution.backup', '将已核对范围打包为本机接收方加密备份，需要既有项目接收密钥才能恢复。',
             obj({'id': ID, 'kind': ATTACHMENT}, 'kind'), 'confirm'),
        tool('contribution.restore', '用当前 Windows 用户已配置的接收密钥离线校验和恢复已授权的加密包为本机 ZIP。',
             obj({'folder': PATH, 'kind': ATTACHMENT}, 'folder', 'kind'), 'confirm'),
        tool('contribution.open_review', '打开原 GitHub 贡献审阅，可指定一盘及类型。登录、核对、双重许可和上传均由本人完成。',
             obj({'id': ID, 'kind': ATTACHMENT}), 'write', worker=False),
    ]


def library(store):
    return c.local_rows(store, live=desktop.state(store.root))


def record(store, args, *, verify=False):
    row = next((row for row in library(store) if c.rid(row) == args['id']), None)
    if row is None:
        raise ValueError('未找到此盘记录，请刷新列表。')
    if verify and dashboard.public_row(row)['version'] != args['version']:
        raise ValueError('该记录已更新，请刷新后重试。')
    return row


def summary(store):
    receipts = c.receipt_index(store.db)
    rows = [dashboard.public_row(row, receipts) for row in library(store)]
    counts = issue_counts(
        entry for row in rows
        if not row['excluded'] and row['origin'] == 'human' and row['state'] in c.FINISHED
        and row['label'] in ('visibly_complete', 'visible_failure')
        for entry in issue_entries(row, row['label'] == 'visible_failure')
    )
    return {'records': len(rows), 'videos': sum(row['video'] for row in rows),
            'pending': sum(row['review_group'] == 'pending' for row in rows),
            'ready': sum(row['review_group'] == 'ready' for row in rows),
            'contributed': sum(bool(row['contribution']) for row in rows),
            'excluded': sum(row['excluded'] for row in rows), 'issue_counts': dict(counts)}


def compact(row):
    return {key: value for key, value in row.items() if key not in ('observation', 'custom_issue', 'annotation')}


def display_fields(store, row):
    filename = store.db.execute("SELECT s.file FROM runs r JOIN archives a USING(source,archive) "
                                "JOIN studio_packages s ON s.package=a.package "
                                "WHERE r.source=? AND r.run=? ORDER BY s.captured DESC LIMIT 1",
                                (row['source'], row['run'])).fetchone()
    name = Path(filename[0].replace('\\', '/')).name[:240] if filename and filename[0] else None
    return {'started': row['started'], 'ended': row['ended'], 'filename': name}


def get_record(store, args):
    row = record(store, args)
    item = dashboard.public_row(row, c.receipt_index(store.db))
    item.pop('observation')
    for index, entry in enumerate((item.get('annotation') or {}).get('entries', [])):
        entry['source_index'] = index
    item.update(display_fields(store, row))
    item['has_layer_history'] = bool(store.db.execute('SELECT 1 FROM layer_events WHERE source=? AND run=? LIMIT 1',
                                                      (row['source'], row['run'])).fetchone())
    if item['model_strokes']:
        item['model_marks'] = validate_model(json.loads(row['evidence'])['model_marks'])
    return item


def bounded_model(store, args, row=None, *, marks=None):
    from . import geometry
    from zipfile import is_zipfile

    external = args.get('path') or args.get('model_file')
    if external:
        path = files.slice_path(external, extensions=('.3mf', '.gcode', '.stl'))
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        kind = path.suffix[1:].lower()
        number = args.get('plate') or (marks['ref']['plate'] if marks else None)
        if number is None and kind == '3mf':
            plates = geometry.plate_numbers(path)
            if len(plates) != 1:
                raise ValueError(f'多盘切片请指定盘号 {plates}。')
            number = plates[0]
        if kind != '3mf' and number not in (None, 1):
            raise ValueError('文本刀路和 STL 使用盘号 1。')
        ref = {'blob': digest, 'kind': kind, 'plate': number or 1}
        prior = []
    else:
        prior = []
        if not row:
            raise ValueError('请提供记录 ID 或本机模型文件。')
        published = dashboard.public_row(row)
        if published['model_strokes']:
            entry = validate_model(json.loads(row['evidence'])['model_marks'])
            ref, prior = entry['ref'], entry['strokes']
        else:
            package = store.db.execute('SELECT a.package FROM runs r JOIN archives a USING(source,archive) '
                                       'WHERE r.source=? AND r.run=?', (row['source'], row['run'])).fetchone()
            if not package or not row['toolpath'] or not row['plate']:
                raise ValueError('此盘缺少已关联模型，请提供已核对的本机文件。')
            path = store.object_path(package[0])
            ref = {'blob': package[0], 'plate': row['plate'], 'kind': '3mf' if is_zipfile(path) else 'gcode'}
        path = store.object_path(ref['blob'])
        if not path.is_file() or path.stat().st_size > files.MAX_FILE_BYTES:
            raise ValueError('本机模型缺失或超限。')
    validate_model({'ref': ref, 'strokes': prior})
    if marks and ref != marks['ref']:
        raise ValueError('提交的三维标注摘要与本盘模型或指定文件不一致。')
    geo = geometry.load(store.root, path, ref)
    if marks and any(stroke['layer'] and stroke['layer'] > geo.layers for stroke in marks['strokes']):
        raise ValueError('三维标注的层号超出刀路范围。')
    if marks and external:
        with path.open('rb') as stream:
            if store.put(stream, path.stat().st_size) != ref['blob']:
                raise ValueError('本机标注模型已更改，请重新核对。')
    return geo, prior


def model_info(store, args):
    row = record(store, args) if args.get('id') else None
    geo, marks = bounded_model(store, args, row)
    value = {'ref': geo.ref, 'bounds_mm': geo.bounds.tolist(), 'layers': int(geo.layers),
             'primitives': len(geo.data), 'model_strokes': len(marks)}
    layer = args.get('layer')
    if layer is not None:
        if not 1 <= layer <= geo.layers:
            raise ValueError('模型没有指定层号。')
        lower, upper = geo.span(layer)
        value.update(layer=layer, z_mm=geo.heights[layer - 1], layer_primitives=upper - lower)
    if args.get('coordinates'):
        if layer is None:
            lower, upper = 0, len(geo.data)
        value['coordinates_mm'] = files.page((geo.data[i].tolist() for i in range(lower, upper)), args)
    return value


def change_record(store, args, action):
    row = record(store, args, verify=True)
    data = {key: val for key, val in args.items() if key != 'model_file'}
    if action == 'review':
        live = desktop.state(store.root)
        if live.get('stage') == 'collecting' and (live.get('source'), live.get('run')) == (row['source'], row['run']):
            raise ValueError('此盘仍在归档，请等归档完成后复核。')
        if row['state'] not in c.FINISHED:
            raise ValueError('打印终态尚未确认。')
        if args.get('model_marks') is not None:
            if not args.get('annotation'):
                raise ValueError('三维笔迹需随问题标注保存。')
            bounded_model(store, args, row, marks=validate_model(args['model_marks']))
        elif args.get('model_file'):
            raise ValueError('请选择随该模型保存的标注笔迹。')
        if args['label'] != 'unknown' and (not row['video'] or row['released']):
            # The caller submits an explicit reviewed label. Unknown is never an attestation.
            data['confirmed_without_video'] = True
    return dashboard.api(store, action, data)


def calibration_data(store, args):
    live = desktop.state(store.root)
    events = []
    rows = c.local_rows(store, calibrations=events, live=live)
    records = [dashboard.public_row(row) for row in rows]
    info = calibration.summary(events, rows, records, live, dashboard.settings(store))
    return {**info, 'history': files.page(info['history'], args)}


def normalize_plates(plates, plate=None):
    if plate is not None and plate not in plates:
        raise ValueError('切片没有指定盘号。')
    return [{'plate': n, **{key: value for key, value in entry.items() if key not in ('preview', 'features')},
             'features': c.features(entry['features']),
             'is_a1': entry['features'].get('printer_model') == 'Bambu Lab A1'}
            for n, entry in plates.items() if plate is None or n == plate]


def contribution_preview(store, args):
    plan = files.archive_plan(store, args)
    raw = json.loads(plan.index)['records']
    if args['kind'] == 'training':
        rows = raw
    else:
        rows = [{'id': row['id'], 'plate': row['plate'], 'state': row['state'], 'started': row['started'],
                 'ended': row['ended'], 'label': row['label'], 'has_slice': bool(row['package']),
                 'has_model': bool(row['model']), 'layer_events': len(row['layer_events']),
                 'frame_timing': len(row['frame_timing'])} for row in raw]
    return {'batch': plan.batch, 'recipient_fingerprint': files.originals.RECIPIENT, 'record_count': len(rows),
            'attachment_count': len(plan.files), 'attachment_bytes': sum(size for _, _, size in plan.files),
            **files.page(rows, args)}


def ai_call(window, name, args):
    if name == 'records.issues':
        return {'labels': list(LABELS), 'issues': ISSUES.copy()}
    if name in ('records.show', 'video.control', 'video.cleanup_review', 'video.cleanup_status',
                'contribution.open_review'):
        from .ai_records_ui import call_ui

        return call_ui(window, name, args)
    if name == 'contribution.restore':
        return files.restore(window.root, args)
    if name == 'video.cleanup_candidates':
        return files.page((files.cleanup_record(v) for v in files.cleanup_items(window.root)), args)
    with open_store(window.root) as store:
        return call_store(store, name, args)


def call_store(store, name, args):
    if name == 'records.summary':
        return summary(store)
    if name == 'records.list':
        group, receipts = args.get('group'), c.receipt_index(store.db)
        rows = ((row, dashboard.public_row(row, receipts)) for row in library(store))
        page = files.page(((row, item) for row, item in rows if group is None or
                          (group == 'contributed' and item['contribution']) or item['review_group'] == group), args)
        page['items'] = [{**compact(item), **display_fields(store, row)} for row, item in page['items']]
        return page
    if name == 'records.get':
        return get_record(store, args)
    if name in ('records.review', 'records.exclude'):
        return change_record(store, args, name.split('.')[1])
    if name == 'records.layers':
        return files.page(files.layers(store, args), args)
    if name == 'records.export_layers':
        return files.export_layers(store, args)
    if name == 'records.export_dataset':
        return files.export_dataset(store, args)
    if name.startswith('video.'):
        if 'index' in args and 'layer' in args:
            raise ValueError('按帧号和按层号定位只能选一项。')
        return files.play(store, record(store, args), args, name)
    if name.startswith('vision.'):
        from .ai_records_vision import call_vision

        return call_vision(store, name, args, record)
    if name == 'forecast.inspect_slice':
        return {'plates': normalize_plates(manual_slice.inspect(files.slice_path(args['path'])))}
    if name == 'forecast.score':
        data = forecast(store, files.slice_path(args['path']))
        return {**data, 'plates': normalize_plates(data['plates'], args.get('plate'))}
    if name == 'forecast.attach_slice':
        path = files.slice_path(args['path'])
        row = record(store, args, verify=True)
        if row['state'] not in c.FINISHED or row['toolpath']:
            raise ValueError('此盘尚未结束或已有切片。')
        plates = manual_slice.inspect(path)
        if plates.get(args['plate'], {}).get('gcode_sha256') != args['toolpath']:
            raise ValueError('文件或盘号与核对过的刀路摘要不一致。')
        return manual_slice.attach(store, path=path, plate=args['plate'], toolpath=args['toolpath'],
                                   selected=args['id'], version=args['version'])
    if name == 'forecast.inspect_model':
        return model_info(store, args)
    if name == 'forecast.evaluate':
        from .baseline import evaluate, reference_groups

        return evaluate(reference_groups(c.reviewed_rows(store)))
    if name == 'calibration.history':
        return calibration_data(store, args)
    if name == 'calibration.set_limits':
        dashboard.configure(store, calibration_days=str(calibration.threshold(args['days'])),
                            calibration_jobs=str(calibration.threshold(args['jobs'])))
        return {'days': args['days'], 'jobs': args['jobs']}
    if name == 'contribution.receipts':
        receipts = c.receipt_index(store.db)
        return files.page(({'id': key, 'channels': value} for key, value in receipts.items()
                           if args.get('id') in (None, key)), args)
    if name == 'contribution.preview':
        return contribution_preview(store, args)
    if name == 'contribution.backup':
        return files.backup(store, args)
    raise ValueError('未知的 A1 记录工具。')
