# A1 打印风险预测

给定一盘 Bambu Lab A1 的 `.gcode.3mf`，在开打前查同刀路的历史结果，并逐步验证能否提前识别容易炸单的任务。第一版可以独立用于积累样本。每一次实打都有自己的 ID，同一个文件重打十次会留下十次结果。

## 第一次运行

需要 Python 3.11 或更高版本。在仓库目录执行以下命令。切片检查、数据归档、导出和基线只依赖 Python 标准库。

```powershell
python -m a1risk --help
python -m a1risk inspect "D:\切片\样件.gcode.3mf"
python -m a1risk import "D:\切片\样件.gcode.3mf"
python -m a1risk status
python -m a1risk score "D:\切片\样件.gcode.3mf"
```

`inspect` 直接读取文件。`import` 会保留原包、校验包内提供的 G-code MD5，并按真实盘号提取材料、层高、温度设置、填充、支撑、速度、层数、预计用时和用料。缺失字段保留为 null。多盘包用 `score 文件 --plate 16` 选择具体盘号。单独导入旧文件只增加切片数量，实打次数来自运行记录。

## 持续采集

### Windows 首单直连验收

可在同一局域网内直接读取一台 A1。需要有效的打印机访问码、Bambu Studio 所带的打印机 CA 证书和位于 PATH 的 ffprobe。在仓库目录用 `python -m pip install ".[windows-recorder]"` 安装可选依赖。配对窗口将访问码保存到当前 Windows 用户的凭据管理器。

以下命令分别在同一工作目录运行。将参数替换为目标地址、Studio 当前工程备份内实际含隐藏 G-code 的 Metadata 目录，以及已安装 Studio 的证书路径。保持采集端在线。

```powershell
python -m a1risk.pair <A1地址>
python -m a1risk.studio_capture "<当前工程的Metadata目录>"
python -m a1risk.acceptance --host <A1地址> --ca "<Studio安装目录>\resources\cert\printer.cer" --metadata "<当前工程的Metadata目录>"
python -m a1risk.acceptance_status
```

看到“可以发送”后，在 Studio 选择已配对的设备并勾选延时摄影。采集器保留发送包，将卡上 3MF 内的盘号和刀路摘要与本机捕获的包核对，并在运行结束后检查新增录像。验收通过需同时满足实打状态已结束、刀路一致、录像唯一且大小稳定、ffprobe 可读取视频流和时长。读取过程中保留 SD 卡原件。连续监控 AVI 与本次验收使用的延时摄影是两种录像来源。

进度写入数据目录中的 `首单验收.json`。此入口跟踪一单，中断后可用相同参数继续；换任务请使用独立的 `--data` 目录。仅有本机切片、缺少卡上任务包、录制未开启或视频有多个候选时，实机验收保持待核对。命令行采集器可用 Ctrl+C 结束，后台运行时可通过对应进程管理。

### Bambuddy 同步

直连采集命令 `python -m a1risk.acceptance` 加 `--live` 后使用独立的 `连续采集.json`，可在开打后接手。此时保留观察时间，实际开始时间留空。设备报告的文件名与卡上唯一的单盘包精确对应时，可直接从打印机归档。录像成功关联后，每次结果保存在 `实打_运行ID.json`，随后等待下一单。另设附件盘时，在数据目录的 `附件存储位置.txt` 中写入新的绝对目录。备份时应同时复制该目录与原数据目录。

已有 Bambuddy 实例并能查看 A1 的打印日志时，先做一次同步。示例中的地址、打印机 ID 和来源名称应对应自己的实例。启用认证的实例通过当前进程环境变量 `BAMBUDDY_API_KEY` 提供有权读取目标打印机、日志及附件的 API Key。

```powershell
python -m a1risk sync --url http://127.0.0.1:8000 --source lab --printer 1
python -m a1risk runs --source lab
python -m a1risk show --source lab --run 42
```

追加 `--watch 300` 即可每五分钟重新同步，Ctrl+C 退出。程序按页读取打印日志，以服务名称和日志行 ID 标识一次实打。原包按归档 ID 获取，录像走该次运行专属的下载接口。首次会回填可见历史，后续扫描能补收迟到的录像。同一内容按 SHA-256 去重。断线后可重新执行相同命令。源端修复或替换已有附件后可单次加 `--refresh` 重新读取。

源端只有失败日志时，本地先保留这一次尝试和错误原因。源端从未记录的派单失败仍需要未来的发送端适配器。机型取自打印机接口，材料和温度取自切片预设。每次采集会报告附件错误数，`status` 可查看切片、运行、录像与可训练样本覆盖量。[Bambuddy 打印日志](https://wiki.bambuddy.cool/features/print-log/) · [归档说明](https://wiki.bambuddy.cool/features/archiving/) · [接口定义](https://github.com/maziggy/bambuddy/blob/main/backend/app/api/routes/archives.py)

## 用录像自动标记结果

可选依赖为 FFmpeg、ffprobe，以及监听本机默认端口的 Ollama 和已安装的视觉模型。将下面的模型名替换成本机实际名称。可以回填已有录像，也可以在每轮同步后自动处理新录像。

```powershell
python -m a1risk vision --source lab --model "本机视觉模型名"
python -m a1risk sync --url http://127.0.0.1:8000 --source lab --printer 1 --watch 300 --vision-model "本机视觉模型名"
```

每段终态录像取五个时间点。连续两个采样点看到炒面或脱板会产生可见失败候选；机器报告完成、最后两个采样点工件清晰且完好、其余采样点无可见故障时会产生可见完成候选。剩余情况记为未知。每次判断保留模型摘要、方法版本、录像哈希、秒数与逐帧描述，可用 `show` 复查。五帧抽样可能错过短时故障，视觉质量需要在真实 A1 录像上测量。[Ollama 视觉 API](https://docs.ollama.com/capabilities/vision) · [结构化输出](https://docs.ollama.com/capabilities/structured-outputs)

日常采集可以无人值守。抽查时只需为一次运行选一个结果。后续修正会追加记录，最新人工结论优先。用 `unknown` 可撤回无法确认的样本。

```powershell
python -m a1risk review --source lab --run 42 visible_failure
python -m a1risk export
python -m a1risk export --include-vision
python -m a1risk evaluate
```

`visible_failure` 表示画面或现场可确认的实质性打印失败，`visibly_complete` 表示工件外观可见且完成。取消、设备报错和单纯走完 G-code 都保留原状态，物理结果另行判断。外观判断无法验证内部强度。

## 数据如何进入预测

| 环节 | 可追溯输入与输出 |
| --- | --- |
| 切片解析 | 原包 SHA-256 → 盘号、该盘 G-code SHA-256、版本化打印前特征 |
| 实打与录像 | 服务及运行 ID → 机况、归档 ID、录像 SHA-256、证据 |
| 样本导出 | 运行 × 已定位的盘 × 有效标签 → JSONL。默认仅含人工抽查，另一个出口允许视觉候选并保留标签来源 |
| 打印前参考 | 使用已抽查样本，以高度和预计料重查找近邻。并列报告完全相同刀路的实打次数与失败次数 |
| 离线评估 | 按盘内 G-code 哈希整组留出，对比近邻和常数基线的 Brier 分数，每条刀路等权，越低越好 |

训练时只使用 JSONL 中的 `features` 作为模型输入。`target` 是训练目标，ID 和哈希用于追溯与分组。录像、机器终态和事后证据只参与标签制作。相同零件重新切片可能改变 G-code 哈希，正式实验还需按零件家族和时间留出。近邻给出的失败比例用于对照实验，尚待校准。两类结果均须至少出现在两组不同刀路中，且至少有三组刀路，基线才开始计算。这是留组测试的最低运行条件，部署可信度还要由后续数据验证。

## 维护与下一阶段

1. **先验收一次真实采集。** 核对正常完成、可见炸单、主动取消各一次已有记录的盘号、录像和归档。缺哪一种就保留待验，优先利用日常打印。
2. **检查自动标注的偏差。** 在正常、报警和未知三个来源中抽样复核，记录误报、漏报、看不清和录像缺失的比例。建立一批只供评估的人工样本。
3. **证明能减少试错。** 比较恒定失败率、近邻基线和新增的刀路特征模型。按后续实打检验每百单误报、拦截的失败单及其打印时长、耗材，再决定是否训练大模型。

默认数据目录为仓库下的 `运行数据`，也可在子命令前加 `--data 目录`。换机或备份时，结束采集后复制整个数据目录，包含 SQLite 索引和 `objects` 下的原始附件。私有切片、录像、数据库与 JSONL 已加入 Git 忽略。代码库与实打样本可以独立备份。

```powershell
python -m unittest discover -s tests -v
```
