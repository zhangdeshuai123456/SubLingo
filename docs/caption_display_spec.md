# SubLingo 实时字幕显示规则与状态机（本地适配规范）

> 适用基线：SubLingo v0.4.0（`overlay.py` tkinter 悬浮窗 + `server.py` WebSocket + `engine.py` VAD/ASR + `translator.py` HY-MT + `runtime_config.py`）。
> 来源：对《实时字幕悬浮窗字幕显示规则设计》的评审结论，经项目现状核对后形成的**可执行适配版**。本文只覆盖字幕文本的呈现层，不引入任何说话人相关维度。
> 文档性质：设计基线，不直接改代码；落地阶段与改动点见 §10。

---

## 1. 现状盘点（决定哪些规则能直接落地）

| 现状 | 代码位置 | 对规则的影响 |
|---|---|---|
| 事件流：`draft`（滑窗整段全文，约 300ms 一次）、`final`（句尾整句复识别，翻译开启时**不推给客户端**）、`translation`（带 `source`/`cost`）、`sentence_end`、`status`、`config`、`error` | `engine.py::_emit_final/_asr_loop`、`translator.py::_loop`、`server.py::_emit` | 无 `sid`，迟到译文无法归句；`final` 缺省导致译文慢或失败时无回退；`sentence_end` 语义被误用 |
| 悬浮窗（v4）：单窗口离屏渲染（PIL + `UpdateLayeredWindow`），圆角浅色卡片（柔和投影 + 发丝描边）；译文大字在上、原文小字在下；状态以顶栏“状态点 + 状态字”呈现（控制条悬停展开：语言 / 字号步进器 / 不透明度滑杆 / 穿透）；`sentence_end` 到达即**清空文本**；无上一句、无历史、无暂停、无空闲收缩 | `overlay.py`、`overlay_render.py` | 与“驻留 1.5–3s、保留上一句、空闲仅留状态条”直接冲突，必须重做显示状态机 |
| 草稿显示：翻译关闭时显示 `… text` 灰色；翻译开启时草稿不显示文本，仅状态条脉冲 | `overlay.py::show_caption` | 翻译开启时主区域在等译文的 3–4s 内没有可读文本，需要“主槽保持最近稳定句” |
| 控件能力：`tk.Label` 单色、`wraplength` 自动按像素折行，无法分段着色、无法保证不拆英文单词 | `overlay.py`、`static/index.html` | “临时尾部弱化 / 关键词高亮 / 低置信度弱化”和“精确断行”需要 Canvas/Text 富文本改造（P1） |
| ASR 不读取置信度（`_recognize` 丢弃 segment 属性），`transcribe` 不产出稳定前缀 | `asr.py::_recognize/transcribe` | “低置信度待确认”“稳定部分+临时尾部”词级切分不能直接实现，列为可选扩展 |
| 窗口固定/自动高度（`window_height` 120、`auto_height` 向上增高），底边锚定；句间保留上一句直到下一句译文到达；仅在未连接/引擎停止时显示状态文案（13px 辅助色），已连接时不显示「正在聆听…」占位 | `overlay.py::apply_style/_compute_stage_h/_clear_from_event` | 空闲应收缩为状态条高度；否则“文字淡出”后留下黑色空框，违反“不显示空白大框” |
| 配置机制：`runtime_config.DEFAULTS` + `update()` 白名单校验 + WS `config` 广播热生效 | `runtime_config.py`、`server.py::_on_config_changed` | 新参数沿用同一机制；布尔/枚举/数值校验需补白名单与枚举约束 |
| 无历史面板；控制台事件流仅保留 60 条 DOM 节点、不持久化 | `static/index.html` | 历史面板优先落 Web 控制台；桌面悬浮窗保持只读（穿透模式下不可交互） |
| 无暂停入口；悬浮窗默认鼠标穿透，右键菜单在穿透时不可用 | `overlay.py`、`tray.py` | 暂停/查看历史入口放在托盘菜单与控制台，不放悬浮窗 |
| `server.recent` 缓存最近 20 条事件，新客户端补发最近 5 条原始事件 | `server.py::ws_captions` | 重连会倒灌旧 `draft/final`，需 `replay` 标记或快照 |
| 数据目录约定：`<数据目录>/data/`（默认 `%LOCALAPPDATA%\SubLingo\data\`，见 `config.WORK_ROOT`） | `config.py` | 历史持久化、脱敏配置均落在此目录 |

---

## 2. 规则采纳总览

| 输入规范条目 | 结论 | 落地方式 |
|---|---|---|
| 1 显示粒度（句段、2/3 行、上一句、历史、不拆词） | **采纳并适配** | 主槽/次槽/实时槽三层模型；行宽用统一“显示单位”；超长句按语义段拆视图、整句进历史 |
| 2 更新与稳定（三态、合批 200–500ms、稳定条件、静默纠错、低置信度） | **部分采纳** | 稳定由引擎 `final`/`translation` 决定，显示端不自行提交；合批 300ms（首字不等）；低置信度暂缓（无数据源） |
| 3 滚动与替换（平滑上滚、上一句、暂停、空闲、有新字幕） | **采纳并适配** | 正交状态机；平滑上滚 P1 用 Canvas 位移动画；暂停入口移到托盘/控制台 |
| 4 驻留与消失（1.5–3s、上一句 5–8s、空闲 3–5s、淡出） | **采纳（修正现状清空）** | `sentence_end` 不再清空；`hold_min_ms`、`prev_max_ms`、`idle_hide_ms` 参数化 |
| 5 分行断句（优先级、禁止项、双语对齐） | **采纳（P1 实现精确断行）** | P0 沿用 Label 折行；P1 用单位宽度+不可拆 token 软换行；拆段不拆数据 |
| 6 双语（三模式、占位不跳动、总行数） | **采纳并修正冲突** | 三模式沿用 `translate_enabled`+`show_source` 映射；默认译文为主、稳定句兜底；译文大字在上/原文小字在下 |
| 7 高亮/纠错/隐私（默认关闭、静默替换、脱敏、历史本地） | **部分采纳** | 纠错静默替换（P0）；脱敏文本替换（P1）；高亮/局部模糊/词级置信度 P2；历史本地 JSONL（P1） |
| 8 异常降级（断网保留、延迟提示、无音频、空结果、多屏游戏、虚拟滚动） | **采纳并适配** | 断网保持 + 状态条；翻译失败回退原文；延迟提示不改变节奏；历史虚拟滚动放 Web 控制台；全屏降级默认手动以免误伤视频全屏 |
| 9 默认参数 | **采纳并全部配置化** | §6 参数表，新键进入 `runtime_config.DEFAULTS` |

---

## 3. 显示模型（所有规则的基础）

### 3.1 三个槽位

| 槽位 | 内容 | 样式 | 行数上限 |
|---|---|---|---|
| **主槽 main** | 最新**已稳定可读**句：译文优先，无译文时原文（翻译关闭/回退） | 正常高对比（`text_color`，`font_size`） | `caption_max_lines`（默认 2，可配 3） |
| **次槽 prev** | 主槽之前最近 1 句稳定可读句（`caption_prev_count` 可配 0） | 弱化小字（复用 `source_color`/降字号） | 1 行，超出末尾省略 |
| **实时槽 live** | 当前**未定稿**句（`sid > main.sid`） | 弱化/半透明（P0 用灰色；P1 富文本尾部更淡） | 1 行，超出末尾省略 |
| 状态条 | 运行/异常/提示 | 顶栏状态点（绿/琥珀/灰）+ 12px 状态字；悬停展开控制条时可见 | 1 行 |

- 原文行（`source`）复用为实时/原文小字行：双语模式下位于主译文**下方**（显示端统一规则：译文大字在上、原文小字在下）。
- 历史上/代码里“上一句”与“当前句”统一按 **sid 单调** 解释：主槽永远取 `(session_id, sid)` 最大的已稳定可读内容；不能因为旧句译文迟到而把主槽倒回旧句。

### 3.2 主槽单调规则（解决译文乱序/迟到）

1. 引擎为每句分配单调递增 `sid`（同一次进程内），并随 `draft/final/sentence_end/translation/translation_failed` 下发（P1 协议改造，见 §7）。
2. 显示端只接受 `sid >= main.sid` 的稳定内容作为主槽候选：
   - `sid == main.sid` 且 `main` 当前是原文、收到译文 → 原地升级为译文（淡入替换，不移动布局，不弹提示）。
   - `sid > main.sid` 且该句有可读内容（译文，或翻译关闭/回退/超时时的原文）→ 成为新主槽，原主槽进入次槽，按驻留与上滚规则执行。
   - `sid < main.sid` → 只更新历史与次槽（若等于 `prev.sid` 且为译文升级），**绝不覆盖主槽**。
3. 没有 `sid` 的 P0 过渡期：以“`translation` 或（翻译关闭时的）`final` 到达顺序”作为单调来源；`draft` 不参与主槽。P1 加上 `sid` 后切到严格规则，客户端忽略 `sid` 缺失的旧逻辑仅作兼容。

### 3.3 稳定提交判定（显示端不重复判稳）

| 稳定来源 | 触发 | 显示端动作 |
|---|---|---|
| 句末边界 | VAD 静音 `VAD_SILENCE_MS=800ms` 或最长句 `VAD_MAX_SENTENCE_S=8s` | 引擎在句尾整句复识别并推 `final`；显示端收到 `final` 才算稳定原文 |
| 译文定稿 | `translation` 事件（含 `sid`） | 作为该 `sid` 的最终可读文本 |
| 显示端禁则 | — | 不得把 `draft` 提升为稳定；不得凭字数/时间自行 commit；`sentence_end` 不是稳定文本，只是边界 |

> 置信度连续稳定、句末标点独立判定：项目整句识别已使用 `beam=3`，句末标点由模型输出，不另设规则；置信度见 §9 的 C5。

---

## 4. 字幕显示状态机

采用**正交子状态**（连接态 × 会话态 × 内容态 × 浏览态），避免“断网+暂停+空闲”等组合被硬塞进单一枚举。主状态视图由合成结果决定。

### 4.1 子状态定义

**A. 连接态 `conn`**（由 WS 连接驱动，优先级最高）

| 状态 | 进入条件 | 显示行为 | 退出条件 |
|---|---|---|---|
| `CONNECTING` | 启动后尚未首次连上 | 窗口收缩为状态条高度；状态条“连接中…”；无字幕 | WS 连上 → `CONNECTED`；重试中保持 |
| `CONNECTED` | WS `open` | 正常渲染 | WS 断开 → `RECONNECTING` |
| `RECONNECTING` | 已连过后断开，重连计时中 | **保留主槽/次槽最后内容，不清空、不淡出、不收缩**；状态条“重连中…”；忽略回放事件对主槽的覆盖（仅接受快照/最新） | 连上 → `CONNECTED`；持续失败超 `caption_offline_after_ms`(10000) → `OFFLINE` |
| `OFFLINE` | 重连连续失败超时 | 同上，状态条“离线 · 保留字幕”；后台继续重试（间隔 2s） | 连上 → `CONNECTED`，不弹大错误框 |

**B. 会话态 `session`**（用户控制，优先级次于连接态）

| 状态 | 进入条件 | 显示行为 | 退出条件 |
|---|---|---|---|
| `RUNNING` | 默认 | 按内容态渲染 | 用户点击“暂停字幕显示”（托盘/控制台/热键）→ `PAUSED` |
| `PAUSED` | 暂停指令 | 冻结当前主槽/次槽；状态条“已暂停”；不滚动、不变暗、不收缩；新事件只更新内部最新稳定数据并累计 `pending_count`，显示端不展示；`idle` 计时暂停 | 恢复指令 → `RUNNING`：直接跳到最新稳定内容（不逐条回放），状态条短暂“已恢复 · 有 N 条新字幕”≤1.5s，pending 进历史 |

**C. 内容态 `content`**（字幕事件驱动）

| 状态 | 进入条件 | 显示行为 | 退出条件 |
|---|---|---|---|
| `IDLE` | 启动连上后无内容；或距最后一次语音/字幕活动超过 `caption_idle_hide_ms`（默认 4000ms）且无暂停/断网/查看历史 | 主槽/次槽在 `caption_fade_ms` 内淡出；窗口 150ms 内收缩至状态条高度 `caption_idle_status_h`(36px)，底边保持不动；状态条“监听中”（或“未检测到音频”，见 §5.6） | 收到 `draft`(新 `sid`) → `DRAFTING`；收到 `final`/`translation` → 按 §4.2 进入 `WAITING_TRANSLATION` 或 `HOLDING` |
| `DRAFTING` | 收到 `draft` 且 `sid > main.sid`；或从空闲被语音唤醒 | 主槽保持最近稳定句；live 槽按 `caption_draft_display` 渲染：`auto` 下翻译开=不显示文本（仅状态脉冲），翻译关=弱化显示；状态条“识别中 ●/○”（沿用现有 420ms 脉冲） | `final(sid)` 到达：翻译开且无该句译文 → `WAITING_TRANSLATION`；翻译关 → `HOLDING`。`sentence_end(sid)` 后仍无 `final` → 丢弃该 `sid` 草稿，回到 `HOLDING`（无草稿超时 `caption_draft_stale_ms`=1500ms 同样处理）。新的 `draft` 同 `sid` 留在本状态。空闲超时 → `IDLE` |
| `WAITING_TRANSLATION` | 已收到 `final(sid)`，翻译开启，等该 `sid` 译文 | 主槽仍显示旧稳定句（不空白）；原文行按 `show_source` 显示该句原文小字；状态条“翻译中…”；启动 `caption_translate_fallback_ms` 计时 | `translation(sid)` → `HOLDING`（译文升级主槽）；计时到或 `translation_failed` → 该 `sid` 以原文成为主槽，`HOLDING`，状态条短暂提示“翻译超时/失败，显示原文”≤2s；有更晚 `sid` 的稳定内容也可直接按 sid 规则推进 |
| `HOLDING` | 主槽存在稳定可读句，且无活跃草稿/等待译文 | 渲染主槽 + 次槽；驻留：主槽至少停留 `caption_hold_min_ms`(默认 2000ms) 才允许被新稳定句替换；早到的新稳定句排队，只保留最新一条，到点一次替换（不逐条补播）；状态条空白或“监听中”仅在空闲后出现 | 新 `draft`(新 `sid`) → `DRAFTING`；新稳定句到达且满足驻留 → 仍在 `HOLDING`（切主槽、上滚、旧主槽进次槽）；无活动超 `caption_idle_hide_ms` → 淡出 → `IDLE` |

**D. 浏览态 `view`**（历史查看 / 悬停）

| 状态 | 进入条件 | 显示行为 | 退出条件 |
|---|---|---|---|
| `FOLLOWING` | 默认 | 自动跟随最新稳定句 | 打开历史面板（控制台/托盘）或非穿透模式下鼠标悬停（`caption_hover_review=true` 时）→ `REVIEWING` |
| `REVIEWING` | 查看历史/悬停 | 冻结画面与滚动位置；新稳定句只累计 `pending_count`，状态条“有新字幕 N 条”；不强制滚动；不进入 `IDLE` 收缩 | 关闭历史/移出 → `FOLLOWING`：跳至最新稳定句，短提示“已回到实时”≤1s；pending 清零 |

### 4.2 关键转移序列表（事件 → 动作）

| 当前合成状态 | 事件 | 动作 | 目标 |
|---|---|---|---|
| 任意 | `ws_open` | 状态条清“重连中”；必要时下发/接收快照，恢复 `main/prev` | `conn=CONNECTED` |
| 任意（已连接） | `ws_close` | 记录最后稳定内容并冻结显示；启动重连 | `conn=RECONNECTING` |
| `conn=RECONNECTING` 且 >10s | 计时器 | 状态条改“离线 · 保留字幕” | `conn=OFFLINE` |
| `CONNECTED` + `IDLE` | `draft(sid)` | 立即渲染一次（不等合批，避免首字延迟）；窗口恢复内容高度；置脉冲 | `content=DRAFTING` |
| `DRAFTING` | `draft(sid)`（同 sid，300ms 内多次） | 进合批队列，只保留最新文本；前缀相同只更新尾部，否则原位替换（不重排、不闪烁） | 保持 |
| `DRAFTING` | `final(sid)` | 取消草稿脉冲；翻译开 → 等待译文计时；翻译关 → 提交主槽 | `WAITING_TRANSLATION` / `HOLDING` |
| `WAITING_TRANSLATION` | `translation(sid)` | 同 sid：原地淡入替换主槽（或升级原文）；旧 sid：只入历史/次槽 | `HOLDING` |
| `WAITING_TRANSLATION` | 计时器到 / `translation_failed(sid)` | 以 `final` 原文提交主槽；状态条提示 ≤2s；迟到译文仍可在同 sid 原地升级 | `HOLDING` |
| `HOLDING` | `translation(sid > main.sid)` | 若主槽驻留未满 `hold_min_ms` → 暂存 `pending_main` 仅留最新；满则切换并上滚，旧主槽进次槽 | `HOLDING` |
| `HOLDING` | `sentence_end(sid)`（无 final） | 不清空；无对应稳定内容则忽略（仅清该 sid 草稿与脉冲） | 保持/回 `HOLDING` |
| `HOLDING`/`DRAFTING` | 无语音/无事件超 `idle_hide_ms` | 主槽/次槽淡出 `fade_ms`；收缩到状态条高度；清脉冲与 live | `content=IDLE`（`conn=CONNECTED` 且 `session=RUNNING` 且 `view=FOLLOWING` 才收缩） |
| `IDLE` | 新 `draft`/`final`/`translation` | 窗口恢复内容高度；恢复渲染 | 对应内容态 |
| 任意 | 暂停指令 | 冻结快照与计时；状态条“已暂停” | `session=PAUSED` |
| `PAUSED` | 恢复指令 | 直接应用最新稳定数据（跳过中间） | `session=RUNNING` |
| 任意 | 打开历史/悬停 | 记 `pending_count=0`；冻结 | `view=REVIEWING` |
| `REVIEWING` | 关闭/移出 | 跳到最新稳定句 | `view=FOLLOWING` |
| `WAITING_TRANSLATION` 等 | `config` 变更 | 即时按新参数重算布局/模式；不重放历史事件；`translate_enabled` 切换按当前 `main` 重渲染 | 保持 |
| 任意 | `error` | 仅状态条轻量显示（≤2s），不弹窗，不清空主槽 | 保持 |

### 4.3 显示状态 → 状态条优先级（自高到低，命中第一个）

1. `conn != CONNECTED`：“连接中…” / “重连中…” / “离线 · 保留字幕”
2. 音频采集不可用（P1 心跳 `capture_ok=false` 持续 > `idle_hide_ms`）：“未检测到音频”
3. `session=PAUSED`：“已暂停”
4. `view=REVIEWING` 或 `PAUSED` 且 `pending_count>0`：“有新字幕 N 条”
5. 翻译失败/超时短暂提示（TTL 2000ms）：“翻译超时，显示原文”/“翻译失败，显示原文”
6. `content=DRAFTING`：“识别中 ●/○”；`content=WAITING_TRANSLATION`：“翻译中…”
7. 延迟提示（见 §5.6）： “延迟 X.Xs”
8. `content=IDLE`：“监听中”（`capture_ok=true`）或空白
9. 其余：空白

> 低置信度“待确认”标记（P2）与高亮不作为状态条文本，不打断优先级；禁止显示置信度百分比。

---

## 5. 显示、分行、驻留与降级规则

### 5.1 内容选取与布局

- 主窗只显示：主槽（≤`caption_max_lines` 行）+ 次槽（≤1 行）+ 原文/实时槽（≤1 行）+ 状态条；其余全部进历史。
- 译文/原文布局顺序（自上而下）：主槽（译文大字）→ 原文/实时槽（小字，译文下方）→ 次槽（弱化）。译文在上、原文在下。
- 窗口：宽度沿用 `window_width`；高度 = 内容所需（`auto_height=true` 时）且底边固定、水平位置不变；空闲收缩到 `caption_idle_status_h`；恢复时直接回到内容高度（不做高度缓动，避免和文字动画竞争）。
- 空内容保护：不渲染空占位符；主槽无内容时绝不显示“空白字幕区”。

### 5.2 更新、合批与稳定

- **首事件立即渲染**：`IDLE`/`CONNECTED` 下首条 `draft`、任何 `final`/`translation` 立即触发一次渲染。
- **合批**：其余 `draft` 更新进入 300ms（`caption_merge_ms`，200–500）合批窗口，同 sid 只保留最新文本，窗口结束时渲染一次。`caption_merge_ms=0` 退回即时渲染（调试用）。
- **不整句闪烁**：draft 渲染不先清空控件；若新文本以旧文本为前缀，P1 只重绘尾部；前缀不同则同一位置原位替换（静默纠错）。P0 使用同一控件 `set` 文本并固定行高/底边锚定。
- **不提前稳定**：`draft` 永不进入主槽；`final` 仅在翻译关闭、回退或超时后作为主槽内容。
- **已稳定不回改**：同一 `sid` 的主槽文本只允许一次“原文 → 译文”原地升级；之后不再改写。未来若引擎支持修订已提交句，仅静默原位替换，不弹提示、不播动画之外的强调。

### 5.3 分行与断行

- 行宽统一用**显示单位** `caption_line_units`（默认 24，范围 20–30）：全角字符（CJK、全角标点）计 1，其余字符（拉丁字母、数字、半角标点、空格）计 0.5。等价于中文 20–30 字/行、英文 40–60 字符/行。
- 断行优先级（从高到低）：句末标点后 > 分号/冒号/逗号后 > 连词/介词短语前 > 空格 > 中文字间。
- 不可拆单元（禁止在内部断行）：英文单词、数字及紧跟单位/百分号/货币符号（`3.5 GHz`、`$120`）、带内部标点的拉丁串（`COVID-19`、`U.S.`、`e-mail`、URL）、术语表词（`terms.txt` 源词/目标词）、以及中文里被识别为连续数字/英文的片段。
- 仍放不下时：不缩字号；从最早的可断点省略，末尾加 `…`；单个不可拆单元本身超行宽时允许截断该单元加 `…`，并保留完整文本在历史。
- 双语行数：`caption_max_lines` 约束主槽（默认 2，可配 3）；双语时总行数 ≤3（原文 1 + 译文 ≤2）；原文行超 1 行省略末尾不换行。
- 超长句（主槽所需行数 > 上限，常见于接近 8s 的整句）：按 §5.3 优先级把整句切成语义段，**只把最后 ≤`caption_max_lines` 行的语义段作为主槽**，前置语义段以弱化样式暂放次槽行（不额外增加行数），完整整句仍进历史与复制；不拆单词、不拆数字单位、不拆英文单词。
- 双语对齐：原文与译文按同一 `sid` 绑定；译文缺失时原文槽仍可显示，不预留会造成跳动的空占位；译文到达原位替换，不改变主槽高度锚点（除非行数变化导致底边锚定增高）。

### 5.4 滚动、替换、驻留、消失

| 规则 | 参数 | 行为 |
|---|---|---|
| 新句上滚 | `caption_scroll_anim_ms=180` | 新稳定句成为主槽时，旧主槽平滑下移/整体上移一行（P1 Canvas 位移，最低档为淡入替换）；`caption_anim=false` 时直接切换 |
| 主槽最小驻留 | `caption_hold_min_ms=2000`（1500–3000） | 未满期间新稳定句排队（只留最新），到点一次上滚切换；主槽不因计时到点而消失 |
| 次槽（上一句） | `caption_prev_count=1`、`caption_prev_max_ms=6000`（5000–8000） | 旧主槽进入次槽后保留：被下一条次槽替换、或计时到点后 `caption_fade_ms` 淡出；当前句未结束时不得提前清空上一句 |
| 空闲隐藏 | `caption_idle_hide_ms=4000`（3000–5000） | 无语音/无字幕活动超时 → 主槽/次槽淡出 → 窗口收缩为状态条高度“监听中”；重新有语音时立即恢复 |
| 淡出 | `caption_fade_ms=200` | 通过文字颜色向背景过渡（复用现有 `_animate_in` 思路，不改变窗口 alpha，避免整窗闪） |
| 隐藏历史 | `history_limit=200` | 历史面板不自动消失、不随时间删除；只在超上限时按最旧裁剪 |
| 暂停 | 会话态 `PAUSED` | 保留最后一句 + “已暂停”，不淡出、不收缩、不空白 |
| 查看历史/悬停 | 浏览态 `REVIEWING` | 不强制滚动，累计并提示“有新字幕 N 条”；退出时跳最新 |
| 清屏 | 现有右键/托盘“清屏” | 显式用户动作：清空主槽/次槽/live，回 `IDLE`；在 `PAUSED` 下也清空但保留“已暂停” |

### 5.5 双语模式

| 模式 | 配置表达（无需新键） | 主槽 | 原文行 |
|---|---|---|---|
| 仅原文 | `translate_enabled=false` | 引擎 `final` 原文，正常样式 | 不单独显示（与主槽相同） |
| 仅译文 | `translate_enabled=true`、`show_source=false` | 译文；等待/失败时按规则回退原文 | 不显示 |
| 双语 | `translate_enabled=true`、`show_source=true`（默认） | 译文；等待/失败时回退原文 | 当前句原文小字在下（译文下方；翻译开启时随 `final` 更新；翻译关闭时与主槽重复，不额外显示） |

- 译文更新频率天然低于原文（只对 `final` 翻译）；显示端不得把 `draft` 送去翻译或渲染成译文。
- 模式切换热生效：收到 WS `config` 后立即重渲染当前主槽/次槽/live，不重放旧事件。
- 翻译失败/超时回退：若同一 `sid` 的迟到译文到达且主槽仍是该句原文，原位淡入为译文；若主槽已被更晚 `sid` 占据，则只更新历史/次槽（见 §3.2）。

### 5.6 状态提示、延迟与异常降级

| 场景 | 行为 |
|---|---|
| 断网/引擎停止 | `RECONNECTING` 保留最后稳定字幕 + “重连中…”；>10s 改“离线 · 保留字幕”；不弹窗、不清空；恢复后继续 |
| 识别失败/结果为空 | 引擎已跳过空 draft；`sentence_end` 无 `final` 时显示端丢弃该 sid 草稿、保持主槽；不显示空占位 |
| 翻译失败/超时 | `translation_failed` 或计时到 → 主槽回退原文 + 状态条短暂提示；`error` 事件只进状态条（≤2s），不入主槽 |
| 音频无输入 | P1 状态心跳 `capture_ok=false` 持续 > `idle_hide_ms` → 状态条“未检测到音频”，保留最后主槽直至空闲超时后按正常规则收缩；不得空白 |
| 延迟提示 | `caption_latency_hint_ms=2500`：事件 `at` 与当前时间的差（或 `translation.cost`/端到端估算）超阈值时状态条显示“延迟 X.Xs”，平滑更新（≥500ms 一次），不改变渲染节奏；`0` 关闭 |
| 新客户端/重连补发 | 服务端补发事件标 `replay=true`；客户端只据此恢复最后稳定快照，不触发动画、不累计“新字幕”、不重置 idle 计时。推荐后续改为单一 `snapshot` 事件 |
| 降低动效 | `reduce_motion=on`：关闭上滚/淡入/脉冲（状态点变静态），合并窗口取上限 500ms；`auto` 为可选的 Windows 前台全屏检测（P2，默认 `off`，避免视频全屏常态误判） |
| 多屏/DPI | 窗口位置计算使用当前显示器工作区/虚拟屏坐标，`winfo_screenwidth/height` 在多屏下只返回主屏尺寸——P2 用 `MonitorFromWindow/GetMonitorInfo` 取所在屏；DPI 缩放变化时重算字号/行宽 |
| 历史内存 | 控制台事件流/历史面板只保留 `history_limit` 条并做虚拟滚动（只渲染视口 ± 缓冲），桌面悬浮窗不持有历史 DOM |

### 5.7 隐私、脱敏、高亮

- 历史：`history_enabled=true` 时内存保留 `history_limit` 条；`history_persist=true` 时 P1 落 `data/history.jsonl`（每条 `{session_id, sid, source, translation, at, target, source_lang}`，不含音频），超过上限按最旧截断重写。关闭时立即删除已有历史文件。
- 脱敏：`privacy_mask`（每行 `原词=>替换`，默认空）在渲染与写入历史前替换；`privacy_history_mask=true` 时历史写脱敏后文本。默认仅文本替换；局部模糊（P2）只在 Web 控制台用 CSS 模糊实现，桌面窗不做图像模糊。
- 高亮（P2）：`caption_highlight=false` 默认关闭；仅关键词列表匹配后轻量着色，不高亮整句、不对低置信度标红；依赖 Canvas 富文本改造。
- 低置信度（P2）：仅在扩展 ASR 输出 segment `avg_logprob` 后启用，整句级弱化 + 状态条小标记“待确认”，禁止显示百分比与逐词闪烁；默认关闭，不影响当前吞吐。

---

## 6. 可配置参数表

全部为 `runtime_config.DEFAULTS` 级别（JSON 持久化，WS `config` 广播热生效）。现有键继续使用；新增键需同步补 `update()` 的类型/枚举校验。

### 6.1 现有可复用参数

| 键 | 默认值 | 与显示规则的关系 |
|---|---|---|
| `translate_enabled` | `true` | 三模式开关之一；关闭=仅原文，`final` 直接进主槽 |
| `show_source` | `true` | 双语/仅译文切换；同时控制原文小字与实时草稿行是否可用 |
| `caption_anim` | `true` | 总动效开关；`false` 时上滚/淡入/脉冲退化为直接切换 |
| `auto_height` | `true` | 内容增高；空闲收缩由状态机强制，不受此项关闭影响（关闭时固定高度不收缩，但空闲仍淡出文本） |
| `window_width` / `window_height` | `900` / `160` | 宽度与基础内容高度；多行+次槽内容不足时按内容增大 |
| `opacity` | `0.88` | 窗口透明度，范围 0.01–1.0（最低 1%，文字始终不透明），空闲/断网不修改它（避免整窗闪） |
| `text_color` / `source_color` / `bg_color` | `#FFFFFF` / `#888888` / `#000000` | 主槽/次槽/淡出目标色 |
| `font_family` / `font_size` / `font_bold` | `MiSans` / `32`（逻辑 px）/ `true` | 主槽字体；字重 600/400，原文与次级文字按 ratio（0.44×，钳制 12–20px）缩小 |
| `passthrough` | `true` | 穿透时不可交互，暂停/历史入口走托盘与控制台 |

### 6.2 新增显示规则参数（建议命名）

| 键 | 默认值 | 范围/枚举 | 说明 | 阶段 |
|---|---|---|---|---|
| `caption_max_lines` | `2` | 2–3 | 主槽最大行数 | P0 |
| `caption_line_units` | `24` | 20–30 | 每行显示单位（中文 1/英文 0.5），换算见 §5.3 | P1 |
| `caption_prev_count` | `1` | 0–1 | 次槽保留句数 | P0 |
| `caption_prev_max_ms` | `6000` | 5000–8000 | 次槽最长驻留，超时淡出 | P0 |
| `caption_merge_ms` | `300` | 200–500（0=关闭合批） | 草稿渲染合批窗口；首字不等 | P0 |
| `caption_hold_min_ms` | `2000` | 1500–3000 | 主槽最小驻留后再允许被替换 | P0 |
| `caption_idle_hide_ms` | `4000` | 3000–5000 | 无语音/无事件隐藏文本并收缩 | P0 |
| `caption_idle_status_h` | `36` | 28–64 | 空闲状态条窗口高度 | P0 |
| `caption_translate_fallback_ms` | `2500` | 1500–4000 | 等待译文超时后回退显示原文 | P1（P0 依赖 `translation_failed` 也可提前） |
| `caption_latency_hint_ms` | `2500` | 0（关）或 1500–5000 | 延迟提示阈值 | P1 |
| `caption_draft_display` | `auto` | `auto` / `off` / `tail` | 草稿文本显示策略：auto=翻译开不显示文本、翻译关弱化显示；tail=总是弱化显示尾部；off=只留脉冲 | P0（P1 支持 tail 精确重绘） |
| `caption_scroll_anim_ms` | `180` | 0（关）–300 | 上滚/替换动画时长 | P1 |
| `caption_fade_ms` | `200` | 0–300 | 淡出/淡入时长 | P0 |
| `caption_draft_stale_ms` | `1500` | 800–3000 | 草稿无更新即丢弃回 HOLDING | P0 |
| `caption_offline_after_ms` | `10000` | 5000–30000 | 重连失败多久改显示“离线” | P0 |
| `caption_hover_review` | `false` | bool | 非穿透时悬停进入 REVIEWING | P2 |
| `caption_highlight` | `false` | bool | 关键词高亮（需富文本） | P2 |
| `caption_confidence_display` | `false` | bool | 低置信度时整句“待确认”弱化（需 ASR 扩展） | P2 |
| `reduce_motion` | `off` | `off` / `on` / `auto` | 降级动效与刷新频率；auto 为全屏检测（P2） | P1（`on`）/P2（`auto`） |
| `privacy_mask` | `""` | 字符串，多行 `原词=>替换` | 显示与历史写入前脱敏 | P1 |
| `privacy_history_mask` | `true` | bool | 历史写脱敏后文本 | P1 |
| `history_enabled` | `true` | bool | 历史记录总开关（关闭即清空） | P1 |
| `history_limit` | `200` | 100–500 | 历史保留条数上限 | P1 |
| `history_persist` | `true` | bool | 历史落盘 `data/history.jsonl` | P1 |

> 校验注意：`runtime_config.update()` 目前只对白名单键做 bool 转换，新增 bool 键（`history_enabled`、`history_persist`、`privacy_history_mask`、`caption_hover_review`、`caption_highlight`、`caption_confidence_display`）必须加入白名单；`caption_draft_display`、`reduce_motion` 需加枚举校验；数值键按上表 clamp；`privacy_mask` 限制长度（如 ≤4000 字符）。

---

## 7. 事件协议适配（P1 前置）

不改协议也能做 P0（以到达顺序近似），但要让主槽单调、双语对齐、异常回退可验证，需要以下最小改动：

| 改动 | 内容 | 涉及文件 |
|---|---|---|
| 句标识 | `engine` 维护 `session_id`（进程启动时间戳/随机串）与 `_sid`（静音→有声上升沿 +1，首句从 1）；`draft`、`final`、`sentence_end`、`translation`、`translation_failed` 全部带 `session_id`、`sid` | `engine.py::_on_audio_chunk/_emit_final/_asr_loop` |
| `final` 总下发 | 翻译开启时也发 `final`（带 `sid`，语义=稳定原文）；是否显示由显示端模式/回退策略决定，不再作为“英文闪现”的开关 | `engine.py::_emit_final`、`overlay.py` |
| 译文关联 | 翻译队列项携带 `sid/session_id`，`translation` 回填；过期丢弃/失败/超时发 `translation_failed`（带 `sid`、`reason`） | `translator.py::submit/_loop` |
| 状态心跳 | `status` 扩展 `capture_ok`、`voice_active`、`last_voice_at`，约 1s 一次（轻量 JSON），用于空闲/无音频判定与“有新字幕”的语音活动基准 | `engine.py`、`server.py` |
| 回放标记/快照 | `server.ws_captions` 补发时给事件加 `replay:true`（或改为发送 `snapshot`：`session_id`、`main`、`prev`、`status`）；客户端对 replay 只恢复稳定内容 | `server.py` |
| 向后兼容 | 客户端缺 `sid` 时退回“到达顺序”逻辑；旧事件字段不删除，仅新增 | `overlay.py`、`static/index.html` |

事件示例（P1）：

```json
{"type":"draft","session_id":"1765860000","sid":12,"text":"...","lang":"en","at":1765860000.1}
{"type":"final","session_id":"1765860000","sid":12,"text":"...","lang":"en","at":1765860000.9}
{"type":"translation","session_id":"1765860000","sid":12,"text":"...","source":"...","target":"简体中文","cost":0.14,"at":1765860000.95}
{"type":"sentence_end","session_id":"1765860000","sid":12,"at":1765860000.9}
{"type":"translation_failed","session_id":"1765860000","sid":12,"reason":"timeout","at":1765860003.4}
```

---

## 8. 边界条件清单

1. **整句识别为空**：`sentence_end` 无 `final` → 丢弃该 `sid` 草稿与脉冲，保持主槽，启动空闲计时；不显示空占位。
2. **翻译结果乱序**：译文只按 `sid` 单调归属；旧 `sid` 译文只进历史/次槽，主槽不回退。
3. **译文永久丢失**（队列丢弃/超时/Ollama 不可用）：`caption_translate_fallback_ms` 到期或 `translation_failed` → 原文上主槽 + 轻量状态；`error` 不再让主窗空白。
4. **快速连续短句**（句间隔 < `hold_min_ms`）：新稳定句只保留最新一条排队，到点一次切换；不补播中间句，不堆积延迟。
5. **同一句多次 draft 差异大**：原位替换文本，不触发上滚/高度动画外的重排；不把草稿切出主槽。
6. **超长句**（接近 8s，超过 `caption_max_lines`）：语义段拆分只影响视图；主槽保留最后语义段，前置段入次槽行弱化；历史存整句；不拆单词/数字单位/英文单词，不缩小字号。
7. **单行英文长词 / 长 URL**：作为不可拆单元，超宽时截断加 `…`，完整文本在历史。
8. **中英混排与全角标点**：按显示单位计宽；全角标点后可作为断点，半角标点后需跟空格才优先断。
9. **标点缺失连续语音**：依赖 VAD 静音/8s 上限切句；草稿只弱化显示，`final` 到来才进主槽，不自行判稳。
10. **空闲与暂停/断网/历史叠加**：只有 `CONNECTED + RUNNING + FOLLOWING + IDLE` 才收缩；其他组合保持当前内容或状态条，不收缩到只剩空白。
11. **空闲后立即继续说话**：首条 `draft` 立即渲染并恢复内容高度，不等待合批窗口，避免首字延迟。
12. **空闲状态收到 replay 旧事件**：不把旧句当新语音；不退出空闲、不计入“新字幕”。
13. **重连补发与快照**：`replay=true` 只恢复主槽/次槽/状态，不触发动画/驻留计时重置；若快照过期（`at` 早于 `idle_hide_ms`）按空闲处理。
14. **暂停期间新事件**：内部只更新 `latest stable + pending_count`，显示冻结；恢复后只显示最新稳定句；暂停期间不触发空闲隐藏。
15. **查看历史/悬停**：画面冻结，`pending_count` 累计并提示；退出跳最新；该期间不自动滚动、不收缩。
16. **配置热更新**：模式/字号/尺寸/参数变更即时重渲染当前状态，不重放事件；正在进行的动画取消后按新参数重排。
17. **`auto_height=false`**：窗口固定 `window_height`，内容超出时主槽按行数截断并省略（完整文本在历史），空闲只淡出不收缩。
18. **窗口高度大于内容**：底边固定；收缩/恢复不改变用户拖动的水平位置。
19. **鼠标穿透开启**：右键/悬停不可用；暂停、清屏、历史经托盘/控制台完成；穿透状态切换后重新应用 WS_EX 样式，不丢失当前字幕。
20. **多显示器/DPI 变化**：P2 前按主屏定位可能偏出副屏；落地前在副屏场景验证并记录为已知限制（见 §11）。
21. **清屏后立即有新语音**：清空主槽/次槽/live，回 IDLE，新 `draft` 正常恢复；清屏不影响 `_sid` 单调。
22. **旧数据目录/历史文件损坏**：历史读取失败时忽略文件并从内存重新开始，不阻塞启动、不影响字幕显示。
23. **语言/目标语言切换**：`config` 到达后清空次槽（旧语言上下文不再相关），主槽保留直至新句替换。
24. **引擎停止（托盘“停止引擎”）**：等同连接断开路径？否——WS 仍连但 `status.running=false`；状态条显示“引擎已停止”，保留最后字幕，不收缩；重新启动后恢复。

---

## 9. 与输入规范的冲突与取舍（必须明确）

| 编号 | 输入规范要求 | SubLingo 现状 | 结论与替代方案 |
|---|---|---|---|
| C1 | 当前句“稳定部分正常 + 临时尾部弱化” | LocalAgreement 已废弃，`draft` 是滑窗整段全文（每 300ms 覆盖），且翻译开启时不显示草稿 | **不能词级实现**。P0：草稿整段弱化（`caption_draft_display=tail`）或仅脉冲（`auto` 默认，延续“译文不闪英文”）。P1：显示端对连续 `draft` 做 LCP，连续 2 次一致的前缀视为稳定前缀，用 Canvas 尾部弱化（需富文本+合批）。不恢复服务端 LocalAgreement（有碎片定稿历史问题） |
| C2 | 翻译未完成时先显示原文，译文位置占位/淡入 | README 明确“翻译开启时不推 final，悬浮窗只显示中文”，避免英文闪现；现状译文等待期只有脉冲，可能空白 3–4s | **修正为“稳定句兜底 + 超时回退”**：等待期间主槽保持最近稳定译文（不空白、不闪英文）；`caption_translate_fallback_ms` 到期或 `translation_failed` 才显示该句原文，译文到达原地升级；`show_source=true` 时原文小字随 final 显示。协议需 `final` 总下发 + `sid` |
| C3 | 当前句稳定后至少停留 1.5–3s，再被下一句替换 | `overlay.py` 收到 `sentence_end` 立即清空主槽/原文 | **直接冲突，按规范修正**：`sentence_end` 降级为边界事件；主槽驻留 `caption_hold_min_ms`(默认 2000)；新稳定句早到排队只留最新 |
| C4 | 上一句保留 1 句、历史面板、虚拟滚动 | 仅单句；无历史面板；控制台事件流 60 条 DOM 不持久 | P0 增加次槽（内存中上一句）；历史放 Web 控制台 P1（内存 ring `history_limit` + 虚拟滚动渲染），P1 末落 JSONL 持久化；桌面悬浮窗不承载历史面板（穿透只读） |
| C5 | 低置信度弱化 + “待确认”标记 | `asr.py` 未读取任何置信度（segment 对象属性被丢弃） | **默认关闭并后置（P2）**。扩展时用 segment `avg_logprob`（无需 `word_timestamps`，避免额外延迟）做整句级判断（阈值约 −1.0），只弱化+小标记，不显示百分比、不逐词标红；阈值与开关参数化，不改变当前识别路径 |
| C6 | 关键词/人名/数字高亮 | `tk.Label` 单色，无法局部着色；局部重绘会破坏布局稳定 | **默认关闭（P2）**，依赖 Canvas/Text 富文本改造；`caption_highlight=false`；高亮仅施于稳定文本，不施于草稿/低置信度 |
| C7 | 当前句未结束不提前清空上一句；新句平滑上滚一行 | tkinter Label 无布局过渡；`auto_height` 增高时底边锚定 | P1 以 Canvas 文本项/`place` 位移实现 `caption_scroll_anim_ms`（180ms ease-out）；`caption_anim=false` 或 `reduce_motion=on` 时直接替换。P0 先保证“不清空、不跳高度”，动画从简 |
| C8 | 无语音 3–5s 后文本淡出，仅保留“监听中”指示，不显示空白大框 | 窗口固定高度且黑底，文字清空后仍是大黑框；无“语音活动”心跳事件可用 | 用显示端“无事件超时”近似无语音（draft/final/translation/status 重置计时），超 `caption_idle_hide_ms` 淡出并**收缩到 `caption_idle_status_h`**；P1 加 `status.voice_active` 心跳区分“监听中/未检测到音频”；暂停/断网/查看历史不收缩 |
| C9 | 暂停、查看历史或悬停时不强制滚动，显示“有新字幕” | 无暂停功能；悬浮窗默认穿透，悬停/右键不可用 | 暂停入口放托盘与控制台（可加热键，P1）；`caption_hover_review` 仅在非穿透时启用，默认关；暂停/查看期间冻结快照并计数，恢复跳最新，不逐条回放 |
| C10 | 多屏/全屏/游戏模式自动降低动画与刷新频率 | 无检测；悬浮窗置顶常用于视频全屏，自动全屏检测会误杀动画 | `reduce_motion` 默认 `off`，先提供 `on` 手动降级（关动画/脉冲变静态/合批取上限）；`auto` 留 P2，且需区分“悬浮窗所在屏被全屏”与“用户主动游戏”；多屏坐标用 `MonitorFromWindow` 取所在屏修正 |
| C11 | 历史默认本地保存，容量上限自动清理 | 无历史，无文件 | 默认 `history_enabled=true`、`history_persist=true`、`history_limit=200`（100–500），写 `<数据目录>/data/history.jsonl`（只存文本元数据，不存音频），FIFO 截断；关闭开关即清空文件 |
| C12 | 断网/识别失败：保留最后稳定字幕 + 轻量状态 | 断网保留文本（除 `sentence_end` 清空外）基本满足；翻译失败 `error` 未在 overlay 处理，翻译超时无事件导致空白 | 断网路径保留现状并补 `OFFLINE`；`error` 只进状态条；翻译失败/超时走回退原文；识别空结果不覆盖主槽 |
| C13 | 临时结果只在句尾增量变化，不整句闪烁 | `draft` 是整段覆盖，每 300ms 全量替换文本；`overlay` 每次 `set` 全量文本 | 显示端 300ms 合批 + 前缀相同只改尾部（P1 富文本）；前缀不同原位静默替换；不重建控件、不清空主槽、不重排窗口位置 |
| C14 | 支持“仅原文 / 仅译文 / 双语”切换 | 已可通过 `translate_enabled` + `show_source` 表达，但无显式三态 UI | 不新增重复键，控制台用三选一控件映射到两键；文档与参数保持单一事实来源，避免“两份模式配置打架” |

---

## 10. 分期落地路线（对应代码）

**P0 — 显示状态机基础（不改 WS 协议，可独立验收）**
- `runtime_config.py`：`DEFAULTS` 增 §6.2 中 P0 键；`update()` 补 bool 白名单/枚举/数值 clamp；`options()` 暴露默认值。
- `overlay.py`：
  - 引入 `DisplayState`（conn/session/content/view）与 `main/prev/live` 数据；`sentence_end` 不再清空。
  - 合批渲染（首字直通）；`final`/`translation` 驻留与替换；`hold_min_ms` 延迟切换；`prev_max_ms` 次槽淡出；`idle_hide_ms` 淡出 + 状态条高度收缩/恢复。
  - 次槽 Label（顶部弱化单行）+ live 槽；高度计算覆盖“次槽 1 行 + 原文 1 行 + 主槽 N 行 + 状态条”；底边锚定不变。
  - 断网保留 + 状态条“重连中/离线”；`error` 轻量状态；`status.running=false` 显示“引擎已停止”。
  - 托盘/控制台暂停开关（若托盘菜单改动推迟，至少控制台提供 `/api/caption/pause` 或经 `config` 布尔 `caption_paused` 下发；推荐后者，复用配置通道，默认 `false`，不持久化也可）。
- `translator.py`/`engine.py`（可选最小提前）：翻译失败时 emit `translation_failed` 无 sid 版本，overlay 收到后保持主槽/回退原文。

**P1 — 协议与富文本渲染**
- `engine.py`/`translator.py`/`server.py`：`session_id/sid` 贯穿；`final` 总下发；`translation_failed`；`status` 心跳（`capture_ok/voice_active/last_voice_at`）；`replay` 标记或快照。
- `overlay.py`：Canvas/Text 渲染层替换 Label 布局，支持多行多段、单位宽度软换行、不拆词、语义段拆分、平滑上滚、淡入淡出、草稿尾部弱化、前缀增量重绘、`caption_draft_display=tail`。
- `overlay.py`：`WAITING_TRANSLATION` 超时回退（`caption_translate_fallback_ms`）；延迟提示（`caption_latency_hint_ms`）；`caption_line_units`/`caption_max_lines`/`caption_scroll_anim_ms` 生效；`reduce_motion=on`。
- 历史：`server.py` 内存 ring（`history_limit`）+ `static/index.html` 历史面板（虚拟滚动）+ 控制台三态字幕模式选择 + 暂停/继续按钮；`history.jsonl` 落盘与裁剪、`privacy_mask` 渲染/写入前替换。
- `overlay.py` 启动/连接时按快照恢复，替代原始事件倒灌。

**P2 — 增强能力**
- ASR 置信度（`avg_logprob`）→ 整句“待确认”弱化/标记（默认关闭）。
- 关键词高亮（默认关闭）、局部模糊（Web 控制台 CSS）、`caption_hover_review`。
- `reduce_motion=auto` 前台全屏检测、多屏 `MonitorFromWindow`/DPI 感知。
- 语义断句增强（更完善的分词/连词边界）、历史搜索/导出。

---

## 11. 验收清单

标注阶段：P0 为必须项，P1/P2 为增强项。测试方式：真实音频回放 + 用 WebSocket 模拟脚本注入事件（附录 A）检查悬浮窗状态与 DOM/日志。

### 状态机与驻留（P0）

| ID | 场景/步骤 | 期望 |
|---|---|---|
| AC-01 | 启动引擎，播放一句英文（翻译开启） | 首条 draft 出现后 ≤300ms 状态条出现“识别中 ●/○”；翻译到达后主槽显示译文，原文小字在下 |
| AC-02 | 句尾后不播放新语音，等待 10s | 主槽在 `sentence_end` 后**不清空**；至少停留 `hold_min_ms`(2s)；无新活动满 `idle_hide_ms`(4s) 后文本淡出、窗口收缩到状态条高度（约 36px），状态条“监听中”；不是空白大黑框 |
| AC-03 | 空闲状态下播放新语音 | 首条 draft 立即恢复内容高度与窗口，不等待合批，不出现空白大框 |
| AC-04 | 连续两句间隔 800ms（< hold_min_ms） | 第二句不立即顶掉第一句；第一句驻留满 `hold_min_ms` 后一次切换；中间不闪烁、不逐条补播 |
| AC-05 | 主槽切换为新句 | 旧主槽进入次槽（若 `caption_prev_count=1`），次槽 1 行弱化；次槽在 `prev_max_ms`(6s) 后无替换则淡出；当前句未结束时不清空次槽 |
| AC-06 | 收到 `sentence_end` 但无对应 `final`（整句识别为空） | 主槽保持上一稳定句，不显示空占位；草稿丢弃；无“已清空”闪烁 |
| AC-07 | 暂停后再恢复 | 暂停期间画面冻结、状态条“已暂停”、不收缩不淡出；新事件累计“有新字幕 N 条”；恢复后直接显示最新稳定句，不逐条回放 |
| AC-08 | 打开历史面板/悬停（非穿透，开启 `caption_hover_review`） | 不自动滚动；新稳定句仅提示“有新字幕 N 条”；关闭后回到最新句并提示 ≤1s |
| AC-09 | 托盘/控制台“清屏” | 主槽/次槽/live 清空并回 `IDLE`；不弹窗；新语音正常恢复 |

### 双语与翻译（P0/P1）

| ID | 场景/步骤 | 期望 |
|---|---|---|
| AC-10 | 切换仅原文 / 仅译文 / 双语 | 当前主槽立即按新模式重渲染，无需重启；不重放历史事件；仅原文模式 `final` 直接上主槽 |
| AC-11 | 关闭/阻塞翻译服务后播一句（翻译开启） | `caption_translate_fallback_ms`(2.5s) 内保持上一稳定句不空白；超时或 `translation_failed` 后该句原文上主槽，状态条短暂“翻译超时/失败，显示原文”≤2s，不弹窗 |
| AC-12 | 译文比新句草稿晚到（sid 旧） | 旧 sid 译文不覆盖当前主槽；若旧 sid 是次槽则升级次槽/历史；主槽保持 sid 最大 |
| AC-13 | 同一 sid 译文到达时主槽仍是该句原文 | 原地淡入升级为译文，不移动布局、不触发上滚、不弹提示 |
| AC-14 | 双语模式长句（译文 2 行 + 原文 1 行） | 总行数 ≤3（原文 1 行 + 译文 ≤2 行）；原文行超出省略末尾；窗口高度底边锚定不变，顶部不裁切 |

### 分行断句（P1）

| ID | 场景/步骤 | 期望 |
|---|---|---|
| AC-15 | 注入 60 词英文长句（接近 8s） | 每行 ≤48 字符（`caption_line_units=24`）；不在单词内部断行；主槽 ≤2 行；前置语义段进次槽弱化，完整句进历史 |
| AC-16 | 注入含 `3.5 GHz`、`COVID-19`、`$120`、术语表词的句子 | 数字+单位、带连字符词、术语不被拆行；术语表词高亮/保护生效 |
| AC-17 | 注入含 30+ 中文字无标点句 | 按连词/标点优先断行，否则按字断行但保持行宽 ≤24 字；不缩小字号；不超过 `caption_max_lines` |
| AC-18 | `caption_max_lines=3` + 单语模式 | 主槽允许 3 行，窗口高度相应增高且底边固定 |

### 更新与动画（P0/P1）

| ID | 场景/步骤 | 期望 |
|---|---|---|
| AC-19 | 1 秒内注入 10 条同 sid draft（每次改尾部） | 合批后渲染次数 ≤ 约 4 次/秒（`merge_ms=300`）；文本不清空闪烁；前缀相同时不重绘前缀（P1 帧差可验证） |
| AC-20 | 注入与上次完全不同的 draft（纠错） | 同一位置静默替换，不弹窗、不震动位置、不重置动画外的布局；主槽不受影响 |
| AC-21 | 关闭 `caption_anim` / 开启 `reduce_motion=on` | 上滚与淡入直接切换为瞬时替换；脉冲点静态；草稿合批窗口取 500ms 上限；不出现空白帧 |
| AC-22 | 新稳定句替换旧主槽 | 平滑上滚一行（P1）或瞬时替换（`caption_anim=false`）；无跳变、无先清空后出字 |

### 异常与边界（P0/P1）

| ID | 场景/步骤 | 期望 |
|---|---|---|
| AC-23 | 停止引擎/断开 WS 10s 再恢复 | 主槽保留最后稳定字幕并显示“重连中…”→“离线 · 保留字幕”；不弹错误框、不收缩；恢复后正常续显 |
| AC-24 | 空闲时重连收到 replay 旧事件 | 不退出空闲、不把旧句当新句显示、不累计“有新字幕” |
| AC-25 | 注入延迟 >2.5s（`caption_latency_hint_ms`） | 状态条显示“延迟 X.Xs”（≥500ms 更新一次），字幕渲染节奏与位置不变；`0` 时无提示 |
| AC-26 | P1 `status.capture_ok=false` 持续 4s | 状态条“未检测到音频”；主槽保留；不显示空白字幕区 |
| AC-27 | 断开/恢复非穿透悬停、右键、穿透切换 | 穿透切换后当前字幕/状态不丢；暂停/清屏/历史入口可用（托盘/控制台） |
| AC-28 | `auto_height=false` 固定高度下 3 行译文 | 主槽按行截断并省略，不溢出窗口；完整文本在历史可查 |
| AC-29 | 配置热改字号/宽度/行数/模式/参数 | 立即重排当前内容；不重放旧事件；动画中断时不残留半透明帧 |
| AC-30 | 历史超过 `history_limit`、重启后（P1 `history_persist=true`） | 最旧记录被裁剪；重启后历史仍在；关闭 `history_enabled` 后文件被删除、面板清空 |
| AC-31 | `privacy_mask` 配置 `某词=>***`（P1） | 主窗与历史均显示掩码后文本；原文不外泄到历史文件（`privacy_history_mask=true`） |
| AC-32 | 多屏/DPI（P2 前已知限制） | 记录实际偏移现象；P2 修正后悬浮窗位于所在显示器工作区底部且不越界 |

---

## 附录 A：状态机验证用事件序列（翻译开启，P1 协议）

```
connect
{type:status, running:true, capture_ok:true, voice_active:false}
{type:draft, sid:1, text:"hello world"}                 -> DRAFTING（主槽仍空；status 识别中）
{type:draft, sid:1, text:"hello world this is"}         -> 合批替换草稿
{type:final, sid:1, text:"Hello world, this is a test."} -> WAITING_TRANSLATION（主槽仍空，原文小字可显）
{type:sentence_end, sid:1}
{type:translation, sid:1, text:"你好世界，这是一个测试。", source:"Hello world, this is a test.", cost:0.13}
                                                          -> HOLDING（主槽=译文；main.sid=1）
{type:draft, sid:2, text:"next sentence"}                -> DRAFTING（主槽保持 sid1 译文）
{type:final, sid:2, text:"Next sentence."}               -> WAITING_TRANSLATION
{type:translation_failed, sid:2, reason:"timeout"}       -> HOLDING（主槽=sid2 原文，短提示；sid1 进次槽）
{type:translation, sid:1, ...}                           -> 旧 sid 仅历史/次槽，主槽不动
等待 4s 无事件                                               -> IDLE（淡出 + 收缩到 36px，“监听中”）
{type:draft, sid:3, text:"wake"}                         -> DRAFTING（立即展开）
```

---

## 附录 B：本次评审确认的“明确不做”

- 不引入任何说话人相关字段、分段、标签或切换逻辑。
- 不恢复服务端 LocalAgreement 定稿（历史已证明碎片化丢内容）；稳定只来自句尾整句识别与译文定稿。
- 不显示置信度百分比；低置信度装饰默认关闭。
- 不以无限缩小字号容纳文本；不按固定字数硬切句子。
- 不在桌面悬浮窗做历史交互面板（穿透只读），历史与设置交互在 Web 控制台与托盘。
