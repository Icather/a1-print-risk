"""Optional local Ollama vision operations for a selected archived print."""

import json
import re
from urllib.request import ProxyHandler, build_opener, getproxies, proxy_bypass

from . import ai_records_io as files
from . import contributions as c, dashboard, privacy, vision
from .bambuddy import NoRedirect


class LocalDetector(vision.Ollama):
    def __init__(self, name):
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,127}', name) or 'cloud' in name.lower():
            raise ValueError('请选择一个已在本机安装的视觉模型。')
        self.model = name
        self.base = 'http://127.0.0.1:11434/api/'
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        with self.opener.open(self.base + 'tags', timeout=10) as response:
            models = json.loads(response.read(1024 * 1024 + 1)).get('models', [])
        model = next((m for m in models if m.get('name') in {name, name + ':latest'}), None)
        if (not model or model.get('remote_host') or model.get('remote_model') or
                not re.fullmatch(r'(sha256:)?[a-f0-9]{64}', str(model.get('digest', '')))):
            raise ValueError('本机 Ollama 缺少指定的已安装本地模型。')
        self.method = f"ollama:{model['name']}@{model['digest']}/frames-v1"


def model_status(store):
    config = dashboard.settings(store)
    error = config.get('vision_error')
    return {'model': config.get('model', ''), 'paused': privacy.paused(store.root), 'has_error': bool(error)}


def candidates(store, row, args):
    rows = store.db.execute("SELECT label,method,evidence,recorded_at FROM observations WHERE source=? AND run=? "
                            "AND origin='vision' AND video=? AND substr(method,-length(?)-1)='/'||lower(?) "
                            "ORDER BY id DESC", (row['source'], row['run'], row['video'], row['state'], row['state']))
    return files.page(({'label': item['label'], 'method': item['method'][:256], 'recorded_at': item['recorded_at'],
                        'frames': [{'second': frame.get('second'), 'state': frame.get('state'),
                                    'reason': str(frame.get('reason', ''))[:500]}
                                   for frame in json.loads(item['evidence'] or '[]')[:5]]} for item in rows), args)


def analyze(store, row):
    if row['state'] not in c.FINISHED or not row['video'] or row['released']:
        raise ValueError('需要一段已归档且仍可用的终态录像。')
    name = model_status(store)['model']
    if not name:
        raise ValueError('请先配置已安装的本机 Ollama 模型。')
    privacy.guard(store.root)
    detector = LocalDetector(name)
    method = detector.method + '/' + row['state']
    prior = store.db.execute("SELECT label FROM observations WHERE source=? AND run=? AND origin='vision' "
                             "AND method=? AND video=?", (row['source'], row['run'], method, row['video'])).fetchone()
    if prior:
        return {'status': 'already_analyzed', 'label': prior['label']}
    evidence = []
    path = store.object_path(row['video'])
    for second, image in vision.sample_frames(path):
        privacy.guard(store.root)
        frame = detector.classify(image) if image else {'state': 'unclear', 'reason': '无可解码画面'}
        evidence.append({'second': second, 'state': frame['state'], 'reason': frame['reason'][:500]})
    privacy.guard(store.root)
    latest = store.db.execute('SELECT video,state FROM runs WHERE source=? AND run=?',
                              (row['source'], row['run'])).fetchone()
    if (not latest or tuple(latest) != (row['video'], row['state']) or
            store.released(row['source'], row['run'])):
        raise ValueError('录像或打印终态已更新，请刷新后重试。')
    label = vision.verdict(evidence, row['state'])
    store.observe(row['source'], row['run'], 'vision', method, label, row['video'], evidence)
    return {'status': 'analyzed', 'label': label, 'frames': evidence}


def call_vision(store, name, args, record):
    if name == 'vision.settings':
        return model_status(store)
    if name == 'vision.configure':
        model = args['model'].strip()
        if model:
            # The desktop's automatic vision worker also needs a direct loopback connection.
            if getproxies().get('http') and not proxy_bypass('127.0.0.1'):
                raise ValueError('系统 HTTP 代理需放行本机 127.0.0.1，才能开启自动视觉。')
            LocalDetector(model)
        dashboard.configure(store, model=model, vision_error='')
        return model_status(store)
    row = record(store, args)
    if name == 'vision.analyze':
        return analyze(store, row)
    if name == 'vision.candidates':
        return candidates(store, row, args)
    raise ValueError('未知的本机视觉工具。')
