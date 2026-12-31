"""Non-blocking handoff to existing desktop review and approval dialogs."""

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import Qt, QTimer

from . import ai_records_io as files
from . import video_cleanup


def run_job(window, function, callback):
    executor = ThreadPoolExecutor(1)
    future = executor.submit(function)
    executor.shutdown(wait=False)
    timer = QTimer(window)

    def finish():
        if not future.done():
            return
        timer.stop()
        timer.deleteLater()
        try:
            result = future.result()
        except (OSError, ValueError):
            callback(None, '本机录像库读取或清理失败，请检查数据文件。')
        except Exception:
            callback(None, '本机录像操作未完成，请检查数据目录。')
        else:
            callback(result, '')

    timer.timeout.connect(finish)
    timer.start(100)


def cleanup_review(window, args):
    from .video_cleanup_ui import Cleanup

    previous = getattr(window, '_ai_cleanup_status', {}).get('status')
    if previous in ('scanning', 'waiting_for_user', 'releasing'):
        raise ValueError('已有录像清理操作，请先完成或取消。')
    root = window.root
    selected = set(args.get('ids', []))
    window._ai_cleanup_status = {'status': 'scanning'}

    def scanned(videos, error):
        if error:
            window._ai_cleanup_status = {'status': 'failed', 'message': error}
            return
        if not videos:
            window._ai_cleanup_status = {'status': 'no_candidates'}
            return
        if selected and not selected <= {files.cleanup_key(item) for item in videos}:
            window._ai_cleanup_status = {'status': 'stale_selection', 'message': '候选已变化，请刷新后重新选择。'}
            return
        dialog = Cleanup(window, videos)
        window.replay.reset()
        window.frame_key = None
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.table.blockSignals(True)
        for index, item in enumerate(dialog.rows):
            if files.cleanup_key(item) in selected:
                dialog.table.item(index, 0).setCheckState(Qt.Checked)
        dialog.table.blockSignals(False)
        dialog.update_total()

        def released(result, error):
            if error:
                window._ai_cleanup_status = {'status': 'failed', 'message': error}
            else:
                removed, skipped = result
                window._ai_cleanup_status = {'status': 'finished', 'removed': [files.cleanup_key(v) for v in removed],
                                             'skipped': [files.cleanup_key(v) for v, _ in skipped],
                                             'released_bytes': sum(v.size for v in removed)}
            window.refresh()

        def accepted():
            chosen = list(dialog.chosen)
            window._ai_cleanup_status = {'status': 'releasing', 'count': len(chosen)}
            run_job(window, lambda: video_cleanup.release(root, chosen), released)

        def rejected():
            window._ai_cleanup_status = {'status': 'cancelled'}
            window.refresh()

        dialog.accepted.connect(accepted)
        dialog.rejected.connect(rejected)
        window._ai_cleanup_status = {'status': 'waiting_for_user', 'preselected': len(dialog.chosen)}
        dialog.open()

    run_job(window, lambda: files.cleanup_items(root), scanned)
    return window._ai_cleanup_status.copy()


def contribution_review(window, args):
    from .github_ui import GitHubDialog

    current = getattr(window, '_ai_github_dialog', None)
    if current is not None:
        current.raise_()
        return {'status': 'waiting_for_user', 'message': '已有贡献审阅窗口，请先完成或关闭。'}
    current = GitHubDialog(window, window.root, args.get('id'))
    window._ai_github_dialog = current

    def finished(_):
        window._ai_github_dialog = None
        window.refresh()

    current.finished.connect(finished)
    current.select_mode(args.get('kind', 'public'))
    current.open()
    return {'status': 'waiting_for_user', 'kind': args.get('kind', 'public'), 'id': args.get('id')}


def show_record(window, args):
    records = (window.info or {}).get('records', [])
    if not any(row['id'] == args['id'] for row in records):
        window.refresh()
        return {'status': 'not_in_current_view', 'id': args['id']}
    window.switch(False)
    window.show_rows(0)
    index = next(i for i, row in enumerate(window.rows) if row['id'] == args['id'])
    window.jobs.setCurrentRow(index)
    return {'status': 'selected', 'id': args['id'], 'video': window.row['video']}


def playback(window, args):
    player = window.replay
    if not player.decoder:
        return {'status': 'loading' if window.row and window.row['video'] else 'no_video'}
    action = args['action']
    if action == 'play' and not player.timer.isActive():
        player.toggle()
    elif action == 'pause':
        player.pause()
    elif action == 'seek':
        if ('index' in args) == ('layer' in args):
            raise ValueError('定位时请指定帧序号或层号之一。')
        index = args.get('index')
        if index is None:
            index = player.first.get(args['layer'])
            if index is None:
                return {'status': 'layer_missing', 'layer': args['layer']}
        if not 0 <= index < player.decoder.count:
            raise ValueError('帧序号超出录像范围。')
        player.seek(index)
    state = 'seeking' if player.pending else 'playing' if player.timer.isActive() else 'paused'
    return {'status': state, 'index': player.index, 'requested_index': player.wanted, 'layer': player.layer}


def call_ui(window, name, args):
    if name == 'records.show':
        return show_record(window, args)
    if name == 'video.control':
        return playback(window, args)
    if name == 'video.cleanup_status':
        return getattr(window, '_ai_cleanup_status', {'status': 'idle'}).copy()
    if name == 'video.cleanup_review':
        return cleanup_review(window, args)
    if name == 'contribution.open_review':
        return contribution_review(window, args)
    raise ValueError('未知的 A1 记录审阅工具。')
