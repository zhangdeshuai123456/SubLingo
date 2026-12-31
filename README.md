# SubLingo · 本地实时字幕引擎

完全离线的 Windows 实时字幕工具：捕获电脑正在播放的外语声音，本地语音识别 + 本地翻译，在悬浮字幕窗里实时显示中英双语字幕。所有处理都在本地完成，数据不上传云端。

**当前版本：v0.6.0** — 「音频采集 → VAD → 流式识别 → Ollama 本地翻译 → 悬浮字幕（中英双语）」全链路 + 白色主题 Web 控制台 + 托盘桌面入口 + 窗口式悬浮字幕窗（滚动字幕栈、内置控制条、边缘/右下角缩放、1%–100% 背景透明度），配置实时生效无需重启。

## 功能特性

- **完全离线**：运行时只连接 `127.0.0.1` 本地回环（模型缓存、Ollama、Web 控制台），不上传任何数据。
- **系统声音直采**：WASAPI 回环自动跟随系统默认输出，也可在控制台切换到其它扬声器或麦克风。
- **低延迟流式识别**：faster-whisper 滑动窗口草稿（灰色预览）先行上屏，句尾整句定稿后送翻译，兼顾响应速度与译文完整度。
- **本地大模型翻译**：通过 Ollama 调用本地翻译模型（默认 `hy-mt3:1.8b-q8`，可换成任意 Ollama 模型），支持 5 种目标语言、术语表、上下文与复述重试。
- **悬浮字幕窗**：浅色圆角卡片、最多保留 2 句历史译文、悬停展开控制条（语言 / 字号 / 不透明度 / 鼠标穿透）、拖拽移动与八向缩放。
- **Web 控制台**：`http://127.0.0.1:8761` 实时调参、查看指标与事件流、切换音频来源与翻译模型、编辑术语表。
- **桌面体验**：托盘常驻、单实例、启动失败弹窗与日志、可选安装桌面与开始菜单快捷方式。

## 环境要求

| 项目 | 要求 |
|---|---|
| 操作系统 | Windows 10 / 11（依赖 WASAPI 回环与 Win32 分层窗口） |
| Python | 3.10 及以上（开发与验证环境：Python 3.12） |
| 语音识别模型 | faster-whisper `small`（首次需下载约 460MB，之后离线使用） |
| 翻译（可选） | [Ollama](https://ollama.com/) 及至少一个本地模型；不启用翻译时仍可显示原文识别字幕 |
| GPU（可选） | NVIDIA 显卡可显著降低识别耗时；没有 CUDA 时自动回退 CPU int8 |

## 安装与首次运行

### 1. 获取代码

```bat
git clone https://github.com/zhangdeshuai123456/SubLingo.git
cd SubLingo
```

### 2. 安装依赖

建议使用虚拟环境（也可以直接用已有的 Python 环境）：

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

> 如需 GPU 加速：额外安装 `pip install nvidia-cublas-cu12 nvidia-cudnn-cu12`（首次安装需联网一次）；`config.py` 会自动把当前 Python 环境里的 cuBLAS/cuDNN DLL 目录加入搜索路径，没有 GPU 时程序自动回退 CPU。

### 3. 下载语音识别模型（仅首次）

```bat
python tools\fetch_model.py
```

默认下载 faster-whisper `small` 到本地模型缓存（`config.WHISPER_CACHE`，默认位于数据目录下的 `cache\faster-whisper`）。已有缓存时会直接跳过。也可用 `--model` 下载其它模型，并在 `sublingo/config.py` 中修改 `ASR_MODEL`。

### 4. 准备本地翻译模型（可选）

1. 安装并启动 [Ollama](https://ollama.com/)（默认监听 `http://127.0.0.1:11434`）。
2. 准备一个翻译模型：
   - 默认配置使用 **Hy-MT3-1.8B Q8_0**，Ollama 模型名 `hy-mt3:1.8b-q8`（需自行用官方 GGUF 导入 Ollama）；
   - 也可以直接 `ollama pull qwen2.5:7b` 等方式拉取任意模型，然后在 Web 控制台「翻译设置 → 翻译模型」里选择或填写模型名。
3. 暂时没有翻译模型也没关系：在控制台关闭「翻译开关」即可只显示识别出的原文。

### 5. 启动

| 方式 | 命令 |
|---|---|
| 一键脚本（推荐） | 双击 `start.bat`（启动托盘并自动打开控制台） |
| 命令行 | `python -m sublingo.desktop --open-console` |
| 无控制台窗口 | `pythonw -m sublingo.desktop` 或直接运行 `SubLingo.pyw` |
| 环境自检（不启动） | `python -m sublingo.desktop --check` |
| 注册桌面 / 开始菜单快捷方式（可选） | `python tools\install_shortcuts.py`（`--remove` 卸载） |

启动后：

1. 托盘出现 "SL" 图标 → 自动拉起引擎（约 3–8 秒）→ 悬浮字幕窗出现在屏幕底部中央
2. 播放任意外语视频/音频，字幕实时显示；左键单击托盘图标或右键「打开控制台」进入 Web 控制台
3. 托盘右键菜单：引擎/悬浮窗状态、启动/重启/停止引擎、显示/隐藏悬浮窗、切换鼠标穿透、清屏、打开控制台、打开日志目录、退出全部
4. 使用托盘菜单的「退出全部」退出，会同时停止引擎并关闭悬浮字幕窗

> `start.bat` 会在 `PATH` 中查找 `pythonw.exe`（或使用环境变量 `SUBLINGO_PYTHONW` 指定的路径），请先激活安装了依赖的 Python 环境。

**Web 控制台**：`http://127.0.0.1:8761`

---

## 桌面端与悬浮窗行为

| 场景 | 行为 |
|---|---|
| 启动入口 | 快捷方式指向 `pythonw.exe -m sublingo.desktop`（无控制台黑窗）；也可直接运行 `SubLingo.pyw` |
| 应用名称/图标 | SubLingo；图标 `sublingo/assets/sublingo.ico`（多尺寸，托盘/快捷方式/窗口统一） |
| 窗口标题 | 悬浮字幕窗标题为 `SubLingo · 实时字幕`；控制台页面标题为 `SubLingo · 实时字幕控制台` |
| 重复启动 | 命名互斥量保证单实例；已运行时不会重复启动，而是打开控制台并弹窗提示 |
| 启动失败 | 不静默退出：写入数据目录 `logs/desktop.log`，并弹出原生错误对话框（含错误原因、Python 路径、日志路径与日志尾部） |
| 关闭悬浮窗 | 仅关闭悬浮字幕窗，托盘与引擎继续运行，可从托盘再次「显示悬浮窗」 |
| 退出全部 | 停止引擎、结束悬浮窗与托盘进程、清理 PID 文件并释放单实例锁 |
| 关闭引擎 | 托盘「停止引擎」同时结束后台服务，保证下次启动不再抢占 8761 端口 |

### 悬浮窗控制条与窗口交互（v4 · 单窗口离屏渲染）

悬浮字幕窗是一张**圆角浅色卡片**（PIL 离屏绘制 + `UpdateLayeredWindow` 提交，柔和投影 + 发丝描边，2× 超采样抗锯齿，高 DPI 下按物理像素 1:1 渲染）。默认只显示字幕；指针移入卡片时，卡片**上方**展开控制条（底边锚定，字幕位置不动）：

| 区域 / 操作 | 行为 |
|---|---|
| 内容排布 | 滚动字幕栈：最新译文为主槽（32px / 600，主文字色），开启“显示原文”时原文小字（约 0.44×，钳制 12–20px）在下；最近 2 句历史译文以约 0.70× 字号（32 → 约 22px，钳制 14–28px）弱化显示在上方，新句到达时旧主槽进入历史栈，旧句不会立刻被覆盖；总高度不超过工作区 45%，超限优先整句移除最旧历史、不截断当前句。句间不显示占位，仅未连接/引擎停止时显示连接状态（13px 辅助色）。折行英文按词、中文按字，行首标点悬挂、行尾开括号不下沉 |
| 字体规范 | 字体栈 `"PingFang SC","Hiragino Sans GB","HarmonyOS Sans SC","MiSans","Noto Sans SC",…,"Microsoft YaHei UI","Microsoft YaHei",Arial,sans-serif`（不写 `-apple-system`/`BlinkMacSystemFont`）；字重 400/500/600；主文字 `#1F2329`、次级 `#646A73`、辅助 `#8F959E`、强调蓝 `#245BDB`。Windows 未装所选字体族时按字体栈逐级回退；无 600 字重文件时用描边近似 |
| 控制条 | 悬停展开、指针离开 0.55s 后收起：品牌徽标 + 状态点（绿=已连接 / 琥珀=连接中·重连中 / 灰=已停止）+ 12px 状态字、语言药丸（下拉菜单，10 种识别语言）、字号步进器（− / 数字 / ＋，步进 1，范围 12–72）、不透明度（半圆图标 + 滑杆 + 百分比）、穿透药丸 |
| 移动窗口 | 在卡片非控件区域按住拖动，窗口跟随移动且保持置顶 |
| 调整大小 | 四边 / 四角为无可见描边的缩放热区（悬停变为对应缩放指针），可同时调宽高，最小 320px 宽；释放后写回 `window_width/window_height` |
| 不透明度 | 只乘在**卡片材质层**上，文字与控制条始终 100% 不透明；滑杆松手提交并落盘。范围 1%–100%，最低 1%，低不透明度下字幕仍带白色光晕描边保持可读；1% 仍可正常悬停展开控制条 |
| 低透明度兜底 | 托盘菜单“恢复悬浮窗（重置透明度）”或“显示悬浮窗”恢复到上次值（至少 25%）；启动时若旧配置低于 1% 会自动钳制为 1% 并写回配置 |
| 鼠标穿透 | 激活后不再渲染控制条（控制条会拦截下层点击）；控制台、右键菜单、托盘菜单同步切换 |
| 三档自适应 | 逻辑宽 ≥500 显示不透明度组；<500 隐藏；≥372 显示字号步进器；<372 隐藏；状态字过长时截断显示，不挤压右侧控件 |
| 配置同步 | 修改即时生效并落盘；通过本地 `/api/config` 串行提交，服务暂不可用时自动退回直接写配置文件 |
| 旧配置迁移 | `ui_version=3 → 4` 自动迁移：默认配色改为浅色卡片（自定义色保留）、`font_size ×4/3` 换算为逻辑 px（12–72）、`Microsoft YaHei → MiSans`、`window_height = max(60, 旧值−35)`（去掉旧标题栏高度）；实际窗口尺寸仅在配置值变化时重设 |

### 控制台功能

| 区域 | 能力 |
|---|---|
| 顶栏 | 引擎/采集状态、设备/模型信息、启停控制、打开悬浮窗 |
| 指标卡 | 引擎状态、草稿确认、翻译耗时、事件计数 |
| 实时预览 | 与悬浮窗同款浅色圆角卡片（译文在上、原文在下，字体/字重/配色/字号随样式设置实时变化） |
| 音频来源 | 下拉选择“自动（跟随系统默认输出）”、其它扬声器回环或麦克风输入；支持刷新设备列表，切换后立即重启采集线程，无需重启引擎；显示正在采集的设备或采集异常原因 |
| 事件流 | draft/final/translation 实时滚动日志 |
| 翻译设置 | 源语言（10 种）、目标语言（5 种）、翻译模型（Ollama 本地模型下拉 + 手动填写）、翻译开关、原文显示开关（与悬浮窗“显示原文”双向同步） |
| 悬浮窗样式 | 字体族（MiSans / Noto Sans SC / Microsoft YaHei / SimHei / SimSun / KaiTi / DengXian / Arial / Consolas）、字号(12–72px，默认 32)、粗体开关、背景不透明度、**窗口宽度/高度**、背景/译文/原文三色（默认 `#FFFFFF` / `#1F2329` / `#646A73`）、自动高度、原文显示、鼠标穿透、**字幕动效**——全部即时生效 |
| 术语表 | 在线编辑保存，翻译时实时读取 |

**字幕动效**：译文到达时 0.24 秒淡入 + 轻微上浮 7px（缓出曲线），只作用于字幕图层（不动窗口透明度）；草稿阶段顶栏状态点脉冲，译文到达即停止。可在控制台“字幕动效”开关关闭。

**服务 API**：

- `GET  /api/status` — 引擎与采集设备状态（`audio` 字段含 `device/kind/active/error`）
- `POST /api/start` / `/api/stop` — 启停引擎
- `GET  /api/audio/devices` — 枚举可选采集设备（自动 / 扬声器回环 / 麦克风输入）
- `GET/POST /api/config` — 读取/增量保存运行时配置（含 `capture_device`）
- `WS   /captions` — 字幕事件流

**音频来源切换约定**：

- `capture_device` 为空字符串（默认）时自动跟随系统默认输出回环；也可保存某个设备的端点 id（扬声器回环或物理麦克风）。
- 切换只重启采集线程并清空当前半句缓冲与 VAD 状态，不重载 ASR 模型，也不影响翻译线程。
- 指定设备不存在或采集中断时，引擎保持运行，控制台显示“采集异常”和原因；重新选择可用设备即可恢复。

---

## 数据与配置

运行时数据（日志、配置、术语表、模型缓存）**不写入项目目录**，统一放在用户数据目录；Windows 默认 `%LOCALAPPDATA%\SubLingo\`：

| 内容 | 默认位置 |
|---|---|
| 日志 | `<数据目录>\logs\` |
| 配置 / 状态 / 术语表 | `<数据目录>\data\`（`config.json`、`terms.txt`、`state.json`、PID 等） |
| Whisper 模型缓存 | `<数据目录>\cache\faster-whisper\` |

可用环境变量调整：

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `SUBLINGO_HOME` | 运行时数据根目录 | `%LOCALAPPDATA%\SubLingo` |
| `SUBLINGO_WHISPER_CACHE` | faster-whisper 模型缓存目录 | `<数据目录>\cache\faster-whisper` |
| `SUBLINGO_PYTHONW` | `start.bat` / `install_shortcuts.py` 使用的 `pythonw.exe` 完整路径 | 从 `PATH` 查找 `pythonw.exe` |
| `SUBLINGO_ALLOW_DOWNLOAD` | 设为 `1` 时本次运行允许联网下载语音模型（一般无需手动设置，直接运行 `tools\fetch_model.py` 即可） | 未设置（强制 `HF_HUB_OFFLINE=1` 离线） |

---

## 系统架构

```
系统音频(WASAPI回环) → 采集线程(16k单声道) → VAD实时切句
                                              ↓
                                    增量ASR(滑窗草稿 + 句尾整句定稿)
                                              ↓ final句
                              本地翻译模型(Ollama, 默认 Hy-MT3-1.8B)
                                              ↓
                              WebSocket(ws://127.0.0.1:8761/captions)
                                    ┌─────────┼─────────┐
                                悬浮字幕窗   OBS源    调试监视器
```

**解耦设计**：引擎（无界面常驻服务）与呈现端通过 WebSocket 解耦。新增呈现端无需改动识别代码。

**草稿/定稿机制**：

- `draft` — 句中滑动窗口识别的草稿，灰色即时上屏（前缀 `…`），只用于预览、不翻译
- `final` — VAD 检测到句尾时，对该句**完整音频**用 beam=3（`ASR_FINAL_BEAM`）重新识别产生定稿，只对定稿翻译；草稿走贪心 beam=1 + 2 档温度（`ASR_DRAFT_BEAM`），幻觉回退最坏解码次数由 6 降到 2
- `translation` — 定稿的中文译文，蓝色大字显示，原文小字置顶
- `sentence_end` — 句尾标记

**为何句中不推定稿**：早期用 LCP（最长公共前缀）在滑动窗口里分离稳定部分，但固定窗口导致相邻假设无公共前缀、定稿只在句尾 flush 且只拿到最后窗口片段——句子前半段全部丢失，且译文被切成“巨大差异。”这类碎片。现改为句尾整句完整识别，保证内容完整、语义连贯。代价是定稿延迟等于句长。

---

## 文件结构

| 文件 | 作用 |
|---|---|
| `SubLingo.pyw` | 可直接运行的 GUI 入口文件（等价于 `pythonw -m sublingo.desktop`） |
| `start.bat` | 一键启动（调用桌面入口并自动打开控制台） |
| `requirements.txt` | Python 依赖清单 |
| `sublingo/appinfo.py` | 应用元信息：名称、版本、AppUserModelID、单实例名、图标与根目录 |
| `sublingo/desktop.py` | 桌面端启动入口：启动引导、崩溃兜底、重复启动处理、`--check`/`--version` |
| `sublingo/desktop_support.py` | 单实例互斥量、滚动文件日志、原生消息框 |
| `sublingo/assets/sublingo.ico` | 多尺寸应用图标（16–256px） |
| `sublingo/config.py` | 全局配置（数据目录/音频/VAD/ASR/WS/离线环境变量） |
| `sublingo/audio.py` | 音频设备枚举；WASAPI 回环/麦克风采集，16k 重采样，环形缓冲，运行中更换设备 |
| `sublingo/vad.py` | Silero 神经网络 VAD 流式切句（复用 faster-whisper 自带 ONNX 资产；能量门限仅作加载失败兜底） |
| `sublingo/asr.py` | 增量识别（滑窗草稿 + 句尾整句定稿，解码分档）+ 幻觉过滤 |
| `sublingo/engine.py` | 主编排（VAD 实时 + ASR 独立循环） |
| `sublingo/server.py` | aiohttp：WS 字幕流 + HTTP 状态接口 + 控制台页面 |
| `sublingo/overlay.py` | tkinter 悬浮字幕窗：滚动字幕栈（历史句 2 句）、悬停控制条（语言/字号/透明度/穿透/状态）、桌面式拖拽与缩放、低透明度恢复、自动高度 |
| `sublingo/tray.py` | pystray 托盘控制器（统一启停引擎/悬浮窗，单实例、启动失败弹窗、打开日志、恢复悬浮窗透明度） |
| `sublingo/runtime_config.py` | 运行时配置：持久化到 `data/config.json` + 变更订阅 + 旧版界面配置迁移 |
| `sublingo/static/index.html` | 白色主题 Web 控制台（左右等宽平衡布局，单文件，含 CSS/JS） |
| `sublingo/textguard.py` | 识别文本的重复/乱码幻觉过滤 |
| `tools/fetch_model.py` | 首次使用前下载 faster-whisper 语音模型到本地缓存 |
| `tools/make_icon.py` | 生成 `sublingo.ico`（`--preview` 可输出 256px PNG 预览） |
| `tools/install_shortcuts.py` | 创建/删除桌面与开始菜单快捷方式（`--remove` 卸载，`--python` 指定解释器） |
| `docs/caption_display_spec.md` | 字幕显示规格说明（布局、滚动栈、控制条、状态机等详细契约） |

---

## 关键设计决策与踩坑

1. **为什么不用自动语言检测**：2 秒短窗口 + 静音下，Whisper 语言检测极不稳定（容易误判为 `nn` 挪威语）。改为固定 `ASR_LANG='en'`，由配置指定源语言。
2. **deque 切片 bug**：`deque[-n:]` 不支持切片，ASR 线程曾因此崩溃。改用 `itertools.islice` 取尾部。
3. **幻觉抑制**：非语音音频（游戏音效/音乐）会触发 Whisper 幻觉（`ლლლ`、`ᗏᗜ` 等），加入非常规字符占比检测自动丢弃。
4. **VAD 与 ASR 解耦**：VAD 在采集回调实时运行（20ms 粒度），ASR 在独立循环——否则识别阻塞 2 秒会导致切句采样严重稀疏。
5. **静音时跳过识别**：无声音时不送 ASR，避免空音频噪声进入识别。

---

## 术语表用法

在控制台“术语表”区域在线编辑并保存，每行一条 `源词=目标词`（运行时按文件内容变化自动缓存，保存后即时生效、无需重读磁盘），例如：

```
Godlike=超神
```

保存后即时生效，无需重启。文件位于 `<数据目录>\data\terms.txt`（默认 `%LOCALAPPDATA%\SubLingo\data\terms.txt`）。

## 多语言支持

在控制台“翻译设置”中直接选择源语言（10 种）与目标语言（5 种），即时生效无需重启。Hy-MT3 支持 102 种语言互译。

**翻译模型可配置**：控制台“翻译设置 → 翻译模型（Ollama）”可从本地已安装模型下拉选择，也可手动填写任意 Ollama 模型名（默认 `hy-mt3:1.8b-q8`，如 `qwen2.5:7b`）。保存后立即热切换并自动预热新模型，无需重启；模型不可用时日志与控制台会提示先 `ollama pull`。配置文件键为 `translate_model`。

**默认翻译模型（v0.6.0 起）：Hy-MT3-1.8B Q8_0**（Ollama 模型名 `hy-mt3:1.8b-q8`，1.9GB，由官方 `Hy-MT3-1.8B-Q8_0.gguf` 导入）。选型理由：实时字幕优先低延迟，1.8B 热态 0.1s 级且 8GB 显存可整模型驻留；选 Q8_0 而非 Q4_K_M，官方量化评测显示 Q8 相对 BF16 几乎无损（仅 IFMTBench −1.60 分，其余 ≤0.6 分），8K 上下文约 3.2GB 显存。

适配要点（`translator.py`）：Hy-MT3 系列使用官方推荐采样 temperature 0.7 / top_p 0.6 / top_k 20 / repetition_penalty 1.05（无 system prompt），指令格式「将以下文本从X翻译成Y，注意只需要输出翻译后的结果，不要额外解释：」，语种写全称；其它模型走旧的贪心解码与旧指令格式。旧默认 `hy-mt:1.8b`（HY-MT1.5-1.8B Q4_K_M）的配置在启动时自动迁移到新默认，也可在控制台随时切回本地已有的其它模型。

**VAD 与延迟调校（v5 / v6）**：切句改用 Silero 神经网络 VAD（背景音乐/底噪不再误判为人声）；v6 将采集块从 200ms 缩短到 100ms 并修正静音起算时刻，静音切句默认 300ms、范围 100–2000ms；识别轮询默认 200ms、范围 50–1000ms；有声期间超过 8 秒也会强制切句，避免长段累积；翻译关闭时草稿需连续稳定两次才上屏，减少闪烁。旧配置首次加载会按版本迁移（v5→v6 仅钳制越界值，保留用户有效设置）。

---

## 后续路线

- ~~**P2 翻译**~~ ✅ 已完成：Hy-MT3-1.8B Q8_0 via Ollama（已自 HY-MT1.5-1.8B Q4_K_M 升级），术语表 + 上下文 + 复述重试
- **P3 呈现端**：OBS 浏览器源订阅 WS；Chrome 扩展 `tabCapture` 精确抓网页音频
- **P4 调优**：按英/韩/日评测 WER 与延迟；评估更多 GPU 方案（如 sherpa-onnx Zipformer）以进一步降延迟

## 环境依赖

Python 3.10+（Windows 10 / 11），`pip install -r requirements.txt` 安装：

- `faster-whisper` + `ctranslate2` — 语音识别与 Silero VAD
- `soundcard` — WASAPI 回环 / 麦克风采集
- `pystray` + `Pillow` — 托盘图标与悬浮窗离屏渲染
- `websockets` + `aiohttp` — WebSocket 字幕流与 HTTP 控制台
- `numpy` — 音频处理
- `psutil` — 进程身份校验（可选，缺失时降级）
- `tkinter` — Python 标准库（Windows 官方安装包自带），悬浮窗窗口壳
- 可选 GPU 运行库：`nvidia-cublas-cu12`、`nvidia-cudnn-cu12`（NVIDIA 显卡加速识别时需要）

运行时默认强制离线（`HF_HUB_OFFLINE=1`）：除首次通过 `tools/fetch_model.py` 下载语音模型外，其余时间无需联网。

## 许可

本项目基于 [MIT License](LICENSE) 开源。
