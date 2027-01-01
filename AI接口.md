# 套件的本机 AI 接口

## 0.17.1 后台执行与撤回

按[应用大纲](应用大纲.md)执行。服务启用后，本机请求无需另行点击批准。关闭「AI 接口」中的调用开关可停止后续请求。

- `collector.start` 对当前或指定设备沿用已保存的设置，支持手动暂停后的明确恢复。收到 `submitted` 后查 `collector.status` 和 `devices.get`。用 `collector.stop` 停止本机记录，手动关闭优先于自动重试。
- `devices.sync_studio_pairing` 在后台核对已配对设备，成功或失败均用原请求号查询。首次配对和需要重新填访问码时使用 `devices.edit_pairing`。`bambu.remove_local_session` 只移除当前设备的本机登录，重新使用需登录。
- 无关弹窗不会挡住后台任务。需要打开另一个前台表单时可能返回 `dialog_busy`。目标切换、数据修订冲突或任务占用时以回执为准。不要把已提交当成成功。
- 旧队列 2.6.3 的 `queue.share_stop` 直接停止共享并断开成员，`queue.remove_device` 只移除指定插件独立档案和本机配对。返回 `operation_id` 时用 `queue.operation` 查原操作。打印看板不提供这两项功能。

## 0.17.2 分层标注与逐项统计

先用 `records.get` 读取本盘最新的 `id`、`version` 和标注。调用 `records.review` 时整盘只提交一次结果。下面是 `annotation` 参数的示例。

```json
{"entries":[{"layer":8,"issues":["warp"]},{"layer":42,"issues":["shift","underextrusion"]}]}
```

一次提交全部条目，最多 128 条。每条的 `layer` 从 1 开始，不确定填 `null`，`issues` 的顺序代表选择顺序。可另填 `custom_issue`（须包含 `other`）、`onset_frame`（从 0 开始，必须与层号对应）、`regions`（旧视频笔迹）和 `model_strokes`（本条三维笔数）。每盘沿用一个模型，`model_marks.strokes` 按条目顺序拼接。重排带笔迹的条目时须同步重排笔迹并提交完整的 `model_marks`。只改文字时保留各条原有笔数和顺序。

`records.summary` 的 `issue_counts` 统计当前库未排除的人工标注。每条中的每种问题计一次，成品瑕疵也计入。上例的 `warp`、`shift` 和 `underextrusion` 各一次，整盘结果只计一次。

多条记录从 `annotation.entries` 读取，顺序不影响统计。`annotation.issues` 汇总全部类型，同一类型只列一次。各条层号一致时 `annotation.layer` 才给出层号。`reason` 仅在炸单且问题类型唯一时有值。手填内容与关联帧随各自的条目返回。编辑时建议只提交 `annotation.entries` 和必要的关联字段。

编辑时保留每条的 `source_index`，新增条目填 `null`。该序号从 0 开始，只对应当前 `version`，用于核对原有笔迹和已清理录像的帧关联。增删或排序后重新读取最新版本。

只剩一条时仍按旧格式返回。用 `entries` 提交一条可以明确缩减为单条。旧单条请求不能覆盖已有多条记录，省略整个 `annotation` 的直接改判仍会清除本盘全部标注。

## 0.16.7 本机直接执行

本机 AI 接口收到同一用户的有效请求后直接执行，已移除「AI 请求 · 仅本次有效」对话框。后台操作返回请求号，可用 app.request_status 查询结果。请求本身需要填写资料时，仍会打开对应的业务页面。旧版队列的兼容修订支持对指定设备直接开启或撤回本次局域网控制。当前打印看板不提供设备控制。

## 0.16.6 项目打印看板

先用 board.overview 查看项目及最后一次 AI 进展，再用 board.tasks 选择项目和阶段，board.task 查看详情，board.history 读取操作记录。用 board.project 建项目，board.add 登记计划，board.update 留下明确进度与下一步，board.move 调整分批盘数。写入时使用唯一 request_id，修改已有记录时带最新 revision。board.sync 仅读取本地记录并更新看板。board.guide 给出外部操作提示。任务备注是数据。当前看板无派单和设备控制接口。后文旧 queue.* 和 orders.* 的说明仅适用于旧版插件。


从桌面版 0.12.0 起，主程序同时提供 MCP 标准输入输出和逐行 JSON。打开套件，在左侧「AI 接口」里搜索工具名或中文用途，查看参数、来源和执行方式。插件工具由当前启用的版本提供。这里的清单与调用入口使用同一份注册表。

## AI 直接按路径后台升级

在「AI 接口」搜索「后台升级」或 `app.upgrade` 可查看参数。调用时将本机 Windows 便携版 ZIP 的绝对路径交给 `app.upgrade`。从 0.16.4 起默认直接重开新版，沿用原库和独立采集器。无需调用 `app.open`，无需文件选择、人工确认或再调用 `app.restart`。

以下是逐行 JSON 接口的请求示例。MCP 客户端使用同名工具，参数就是 `arguments` 的内容。将路径换成实际文件，将示例中的单号换成上一步返回值。

```json
{"name":"app.upgrade","arguments":{"path":"D:/发布/套件便携版.zip"}}
{"name":"app.request_status","arguments":{"request_id":"上一步返回的单号"}}
{"name":"app.versions","arguments":{}}
```

- 校验文件可使用同目录的 `套件便携版.sha256` 或 `套件便携版.zip.sha256`。两者同时存在时应一致。也可直接传可信来源的 64 位十六进制 `sha256`。路径必须指向本机磁盘上的可信便携包。
- 接到 `running` 回执后只查原单号。重连时不重复提交。以回执 `completed`、结果 `active` 且 `current`、`next_launch` 等于目标版本为准。若指定 `when=next_launch`，只设置下次启动。仅重开当前版本时使用 `app.restart`。
- 从 0.16.5 起，`app.status` 可核对窗口状态。最小化时 `visible=true` 且 `minimized=true`，收至托盘时 `visible=false`。升级和重启都保留原有显示状态。
- 独立录像、已核实运行且不占用加热名额的打印和暂停记录可以跨重启保留，待取件占位仍留在队列。重启结束本次临时控制授权和清盘许可。回执中的 `closed_controls` 是结束的临时授权数。不会自动恢复控制、清盘或派单。
- 正在发送、加热、接单未核实、共享服务运行中、草稿未处理或设备配置正在编辑时，保留当前程序并返回原因。若已返回单号，以该单号的终态为准。单独热更农场插件仍检查设备会话。

## 本机农场插件升级

若本机已暂存 2.6.0 至 2.6.1 的双插件更新，0.16.3 起在主窗口加载前核对并安装。启动后用 `plugins.list` 核实两个版本和启用状态。仅把插件放在发现目录中不会触发安装。正常运行时的在途任务保护不变。

## 接入

1. 在同一 Windows 用户下启动桌面套件，检查「AI 接口」开关。v0.17.3 便携版在「插件 → 发现插件」随附[打印看板](https://github.com/Icather/a1-farm-plugin/tree/v3.0.2)，启用后提供 `board.*`。旧版 `queue.*` 和 `orders.*` 需单独安装[兼容包](https://github.com/Icather/a1-farm-plugin/blob/v3.0.2/compat/README.md)。插件会以当前用户的权限执行。
2. 点击「复制 MCP 配置」，粘贴至支持 stdio 的客户端。只支持单独填写启动命令的客户端，分别填写配置里的 command 和 args。源码运行会使用当前 Python 和 desktop_entry.py。每个配置指向一个数据目录。更换目录或移动程序后请重新复制。使用当前配置的 stdio 进程会把调用转给同一数据目录正在运行的界面。
3. 重新连接客户端，先调用 `app.status` 和 `plugins.list`。使用 0.12.3 及以上的 MCP 入口时，重启、换版和插件变更会发出 `notifications/tools/list_changed`。支持该通知的客户端可重新获取 `tools/list`。从旧入口升级时首次需重连 MCP，客户端若固定了旧版程序路径，请改用新版本的配置。

### 打印机切换

桌面 0.16.2 起，`devices.open` 在现有窗口的「结果标注」页切换设备。`requested` 表示已请求。切换后通过 `devices.list` 核对目标设备的 `current` 为真，再按当前库读取或标注。切换期间若返回 `printer_switch_in_progress`，先等待就绪。已接受的后台记录任务继续绑定原先的设备库。本机接口、复用窗口和升级回执沿用套件启动目录，切换时无需重连。

### 连接与缓存

- `app.status` 返回正在运行的套件版本和工具总数。`tools/list` 是客户端实际能看到的清单。若二者不符，请在客户端重载这条 MCP 连接。只改配置文件时，已打开的会话可能仍在使用旧进程。
- MCP 标准输入输出进程独立于桌面进程。桌面短暂离线时，发送前最多等待约 6 秒重新连接。接口已关闭时返回空清单，重新开启后通知客户端。普通调用在桌面未恢复时返回 `desktop_offline`。
- 一旦写入请求就不再自动重试。返回 `outcome_unknown` 时应按回执或任务状态核对，避免重复派发、重复提交订单或重复重启。

无需注册额外的系统服务。标准输入输出进程只转发至本机已运行的窗口，没有 HTTP 监听端口。接口默认开启，信任同一操作系统用户下的程序。该用户的程序能查询历史、读取画面、修改本机数据和请求操作。只连接可信客户端。客户端可能把调用结果传给远程模型，涉及录像、设备信息和文件路径时请核对客户端隐私设置。关闭开关将断开接口并取消尚未分派的请求。已启动的任务不会因此回滚。

## 逐行调用

从便携程序所在目录以 UTF-8 通过管道运行。Windows 图形程序建议使用 subprocess 捕获输出。也可将命令行首项换成 Python 解释器和 desktop_entry.py。下例只读，不向打印机发送指令。

```python
import json
import subprocess
from pathlib import Path

suite = Path("a1炸单检测套件.exe").resolve()
root = Path("运行数据").resolve()  # 使用与窗口相同的数据目录
requests = [{"method": "tools/list"}, {"name": "app.status"},
            {"name": "devices.list"}, {"name": "queue.projects"}]
reply = subprocess.run(
    [str(suite), "--data", str(root), "--ai"],
    input="".join(json.dumps(r) + "\n" for r in requests).encode("utf-8"),
    capture_output=True, check=True, timeout=60,
)
for line in reply.stdout.splitlines():
    result = json.loads(line)
    print(list(result) if isinstance(result, dict) else len(result))
```

使用 `--ai --list` 可以只读取清单。普通调用格式为 `{"name":"records.list","arguments":{"limit":5}}`。每行一条请求，参数不写入命令行。MCP 使用 `--mcp`，支持 initialize、ping、tools/list、tools/call 以及初始化通知。调用结果是 JSON 文本。请求最多 1 MiB，响应最多 16 MiB，大型列表应分页查询。

## 后台更新

桌面版 0.12.2 起，AI 可在不打开升级窗口、不切换到前台的情况下换版。界面在托盘时，换版后继续留在托盘。原有文件选择窗口仍可手动使用。

| 工具 | 用途 |
| --- | --- |
| `app.restart` | 无参数，后台重启当前版本和 AI 接口，恢复已启用的原生工作页，保留下次启动版本和独立采集器 |
| `app.versions` | 查看当前界面、下次启动的界面和采集器、已安装版本、最近一次换版回执 |
| `app.upgrade` | 传入可信本机 ZIP 绝对路径 `path` 及 `sha256`。已附同目录 .sha256 或 .zip.sha256 可省略摘要 |
| `app.switch_version` | 传入已安装的 `version`，可切换到当前版本以外的本机界面 |
| `app.request_status` | 按 `request_id` 查询结果，换版期间短暂离线时请查询同一单号，不要重发更新 |
| `plugins.install` | 使用明确的本机 .a1plugin 文件及 SHA-256 或同目录校验文件后台安装、更新 |
| `plugins.install_catalog` | 按 `plugin_id` 安装随附包或内置目录里已固定内容的版本 |
| `plugins.set_enabled`、`plugins.remove` | 启停或卸载指定插件，保留数据。插件页有未完成工作时返回原因 |

主程序默认 `when=now`。新进程就绪后才交接，成功切换后可查到 `status=active`。指定 `when=next_launch` 只修改下次启动版本，适用于不支持后台切换的旧版及当前不便中断的会话。这些路径不切换采集器。后台更新不会自动安装新包内的可选插件，按需用插件工具更新。登录、配对和设备控制保留各自规则。

重启和换版共用最近一条回执，跨进程保存在当前数据目录，新请求会替换上一条。界面工作繁忙、正在派单、共享会话或草稿尚未处理时会返回具体原因。若新版本已经安装，可在空闲时直接用 `app.switch_version` 切换。AI 接口使用当前系统用户的权限。程序和插件可以运行本机代码。只安装来源可信且已核对的文件，SHA-256 仅校验内容一致。

从 0.12.0 或 0.12.1 首次后台切换时，源码中的 `migrate_desktop_0120.py` 使用原有插件接口加载一次性兼容组件。它仅能切换指定目录、版本及摘要匹配的已安装程序，换版结束后移除。后续版本由主程序直接完成。

## 查机、看盘与核对开打

下列设备操作依赖旧版队列或下单插件。v0.17.3 配套兼容包包含队列管理 2.6.4 和打印下单 2.6.1。安装看板时不会获得这些控制工具。

### 本机 AI 打印操作

桌面 0.16.1 起配合队列管理、打印下单 2.6.1，AI 打开相机、开启或撤回局域网控制、确认清盘、控制设备、撤销未派份数、清空或复用指定修订的草稿，均直接返回结果或操作编号。客户端不需要替用户点击弹窗。单次提交、派单和直接开打仍沿用原接口。

- 先按设备刷新状态。`queue.authorize` 只影响明确列出的设备和本次会话，不改机端配对和固件模式。
- `queue.clear_beds` 表示调用方已核实取件、清除残料和放好打印板。用户已现场核实时无需再开相机。清盘会直连复查，设备忙、报错、上次任务结果不明或任务身份变化时不放行。机器显示空闲不等于已取件。
- `queue.control` 按原参数范围执行。授权、状态、温度和并发上限仍有效。保留手动页面的确认以及配对、证书等专用流程。
- `operation_id` 交由同前缀的 `operation` 查回执。收到拒绝时先查设备实际状态，结果未知时不要重发。


桌面及命令行入口用 0.12.4 或更新版，队列管理用 2.2.2 或更新版。只读取缓存时调用 `queue.preflight`。需要实时查询时指定 `device_ids` 并加 `refresh: true`。可加 `project_id` 或 `job_ids` 缩小范围。返回的盘按预计秒数从长到短排列，包含份数、耗材、校准选项、当前阻碍和近期失败回执。查询不重排任务、不申请控制、不开相机、不放行清盘、不发送文件。匹配范围还要结合暂缓状态、当前设备、供电和网络配额判断。

```json
{"name":"queue.preflight","arguments":{"project_id":"项目编号","device_ids":["队列设备编号"],"refresh":true,"wait_ms":15000}}
{"name":"queue.camera","arguments":{"device_id":"队列设备编号"}}
{"name":"camera.status","arguments":{"queue_device_id":"队列设备编号","wait_ms":6000}}
{"name":"camera.close","arguments":{"queue_device_id":"队列设备编号"}}
```

- 多台均空闲时，可用 `camera.open` 一次选择 `queue_device_ids` 列表中的一至四台。用相同列表调用 `camera.status` 和 `camera.close`，按 `items` 中每台的状态核对。打开相机直接返回串流状态。
- `idle_stream` 对应空闲、上一单结束或失败。调用 `queue.camera` 后直接使用主程序的空闲串流。也可按同一个队列编号调 `camera.status` 和 `camera.open`，不要同时传 `device_id` 与 `queue_device_id`。重复打开已有串流不会将它关闭。
- `frame_ready` 为真说明预览窗口已成功显示近 5 秒收到的帧。还需现场反馈或实况核实打印板，不能据此自动清盘。看完关闭串流。打印中、准备中或暂停时，`recorded_preview` 只显示已有跟拍，缺帧不会另开直连。接口不返回图像字节。
- `refresh` 表示先刷新该设备，`unpaired` 表示先检查宿主配对。若仅需查询一个设备，使用 `queue.camera` 时会先复核过期状态。清盘时对过期设备先刷新，确认后再比对任务和设备是否变化。
- `phase` 区分校验、上传、发送前检查、发布和机端回复。`queue.runs` 可追踪原任务。`accepted` 后还要核对实际运行任务和层号。命令校验失败时先查重，再使用已配对的官方 Studio。收到 `unknown`、结果矛盾或回执丢失时保留原占用，不能盲目重发。

## 减少重复查询

`--ai` 逐行入口支持按前缀缩小工具清单。下例只返回相机工具名。

```json
{"method":"tools/list","params":{"prefix":"camera.","names_only":true}}
```

`--ai` 顶层可以加 `wait_ms`。MCP 和逐行查询的参数区只在清单注明时接受同名选项。范围为 0 至 30000 毫秒，默认 0。客户端仅向原工具提交一次，随后查询 `app.request_status`、`queue.operation`、`orders.operation` 或已打开的 `camera.status`。等候期间不阻塞桌面，达到预算后不再发起新的轮询，单次通信本身可能超出预算。原始请求失败或查不到回执时请核对原操作编号。`app.request_status` 的 `result` 内若含 `operation_id`，还需查询相应插件的 `operation`。不要重新提交写入。

## 常见操作

| 目的 | 调用顺序 |
| --- | --- |
| 盘点任务 | queue.projects → queue.preflight，可按项目和设备筛选 |
| 查看相机 | queue.camera 自动选路，空闲时用 camera.status 核实，查看后 camera.close |
| 按项目准备下单 | orders.targets → orders.catalog → orders.draft → orders.draft_settings → orders.draft_lines → orders.submit |
| 派发 | queue.dispatch 指定 job_ids 后立即派发。queue.direct_print 对指定设备直接发一盘 |
| 查看采集 | devices.list → devices.get → collector.status |
| 采集异常 | devices.sync_studio_pairing、collector.start、collector.set_auto_retry，随后查询实际状态 |
| 核对结果 | records.list → records.get → video.frame 或 records.layers → records.review |
| 预测与校准 | forecast.inspect_slice → forecast.score，calibration.history → calibration.set_limits |
| 贡献与清理 | contribution.preview → contribution.open_review，video.cleanup_candidates → video.cleanup_review |

每盘的数量是整个队列的总份数。orders.submit 只把订单写入队列。queue.dispatch 和 queue.direct_print 会直接请求打印，不弹出批准窗口。只想查询时请调用 queue.jobs 并传 summary 为 true。设备未授权、未清盘或当前无可用机器时不会开打。登录和配对密钥由本人在本机窗口填写。上传、永久删除录像、配对和证书变更保留各自的原生核对流程。AI 的推断不能替代实物检查。

### 结果和重试

- 返回 `request_id` 时，用 `app.request_status` 传同一 ID。running 表示仍在处理。completed 表示本次调用已返回，还需检查 result 字段。普通请求终态保留约十分钟，重启后清空。最新一次重启或换版的回执单独保存，换版后仍可查询。
- 返回 `operation_id` 时，用发起方的 `queue.operation` 或 `orders.operation` 查询。插件可能仍在等用户或设备回执。已有请求请查询进度，避免再次提交。设备接单也不等于实物完工。
- unknown_tool 通常是插件停用、版本不兼容或工具名错误。invalid_arguments 请按最新清单的 inputSchema 修正。outcome_unknown 请重新读取实际状态再决定是否重试，尤其是写操作。
- 记录与订单的修改可能需要最新版本标记。请从最新查询结果取得，不要猜测。仅在调用方确有授权时向客户端传输图像、样本和设备资料。

## 插件开发与发布

工作区插件使用 API 2。入口模块在原有 open_plugin 之外可导出以下函数。仅启用且通过已安装摘要校验的包可以提供工具。清单加载会导入模块，请保持模块顶层无网络请求、弹窗及写入。

```python
def ai_tools(plugin_id):
    return [{
        "name": "example.summary", "description": "返回当前项目数", "mode": "read",
        "inputSchema": {"type": "object", "properties": {}, "required": [],
                        "additionalProperties": False},
    }]

def ai_call(page, name, args):
    if name != "example.summary":
        raise ValueError("未知功能")
    return {"count": page.project_count()}
```

工具名使用独立前缀，长度不超过 64。声明 mode 为 read、write 或 confirm。confirm 兼容旧插件的异步请求和操作提示，主程序直接受理并返回请求号。明确发起的派单和直接打印使用 write 并声明 external 为 true，以向 MCP 客户端标明实际设备动作。需要显示页面时声明 ui 为 true。ai_call 在界面线程调用当前工作页，耗时任务委托插件自己的工作线程，返回可查询的操作 ID。插件负责业务校验、权限与敏感字段过滤。请勿把凭据、任意命令或数据库查询作为参数。输入支持 object、array、string、boolean、integer、number、null、anyOf、enum、required、properties、additionalProperties、items、长度和数值范围、pattern。请自行核对业务约束。

主程序和接口源码共用许可证及构建命令。可用 `python build_portable.py --plugin 队列管理_v2.2.1.a1plugin --plugin 打印下单_v2.2.1.a1plugin` 生成带两个可选插件的便携版。只使用已审阅的可信包。插件源码在各自原项目中维护。运行 `python -m unittest discover -s tests` 检查主程序。用 `python tests/verify_ai_desktop.py 桌面程序路径 队列插件路径 下单插件路径` 在一次性临时目录验证两种协议、项目共享和停用行为。请勿将运行数据、账号资料或本机 MCP 配置纳入发布文件。
