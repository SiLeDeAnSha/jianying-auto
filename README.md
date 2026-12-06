# jianying-auto

> **macOS & Windows** 剪映专业版（JianYing Pro）AI 自动化剪辑工具集与 Agent Skill：
> **离线原生写草稿（85%~90%） + Flue 式零 Token 本地 UI 桥接 CLI（10%） + CUA MCP 兜底（<1%）**。

[![macOS](https://img.shields.io/badge/macOS-Apple%20Silicon-black)](https://www.apple.com/macos/)
[![Windows](https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6)](https://www.microsoft.com/windows)
[![Python](https://img.shields.io/badge/python-3.12+-blue)](https://www.python.org/)
[![JianYing Pro](https://img.shields.io/badge/JianYing%20Pro-11.8%2B%20%2F%2011.9%20Verified-00d4aa)](https://www.capcut.cn/)
[![Release](https://img.shields.io/badge/Release-v1.8.1-orange)](https://github.com/SiLeDeAnSha/jianying-auto/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## 为什么做这套系统？

剪映专业版没有像 Photoshop（ExtendScript）或 DaVinci Resolve（Python API）那样提供官方脚本接口，且草稿保存后可能加密 `draft_info.json`，界面按钮为 Qt 自绘控件。如果让大模型直接通过视觉截图一步步点鼠标操作剪映：
- 每步往返云端大模型 + 传图，极慢且疯狂消耗 Token；
- 像素点击时间轴容易偏位，且容易误触弹窗。

`jianying-auto` 将整个剪辑链路按成本与能力边界拆为**三层漏斗**：

```mermaid
flowchart LR
    A["素材与剪辑需求"] --> B["FFmpeg / ffprobe：探测参数与音频预处理"]
    B --> C["第1层 pyJianYingDraft：离线写草稿 JSON（85%~90%）"]
    C --> D["draft_tools.py：同步 draft_info.json + 静态验收"]
    D --> E["第2层 jianying_ui.py：Flue式零Token本地桥接（10%）"]
    E --> F["第3层 cua-driver MCP：陌生新界面探路兜底（<1%）"]
```

| 优先级 | 执行层 | 核心组件 | 职责与特性 |
|---|---|---|---|
| **第 1 层（主力）** | 离线草稿脚本 | 原生 `pyJianYingDraft` + `scripts/draft_tools.py` | 切镜、多轨对齐、字幕、转场、滤镜、关键帧、缩放/位置/旋转/音量/变速、本地 BGM 与音效。**macOS & Windows 通用，0.1~1 秒完成，不开剪映、0 抢屏、0 视觉 Token** |
| **第 2 层（原生补齐）** | Flue 式零 Token 本地桥接 | `scripts/jianying_ui.py` + `references/ui-index.md` | 底层直调本地免费的 `cua-driver` CLI（macOS AX / Windows UIA），Windows 另内置 `pyJianYingDraft.JianyingController` 备选导出通道。大模型仅发 **1 条命令**、收 **1 段 JSON**（**0 截图进上下文，省 95%+ Token，提速 5~15 倍**） |
| **第 3 层（兜底）** | CUA MCP 探路 | `cua-driver` MCP | 仅在剪映大版本改版或遇到未收录的新界面时临时探路，扫出控件 ID 后固化回 `ui-index.md` |

---

## 仓库结构

```text
jianying-auto/
├── README.md                    # 项目总览与双平台使用文档
├── SKILL.md                     # Agent Skill 标准规约（Antigravity / Claude Code / Codex）
├── requirements.lock.txt        # 依赖锁文件（固定已验证的 pyJianYingDraft 提交与核心库版本）
├── install.sh                   # macOS 一键初始化脚本（按 lockfile 安装并链接 Skill）
├── install.ps1                  # Windows PowerShell 一键初始化脚本（含 uiautomation）
├── LICENSE                      # MIT 协议
├── references/
│   ├── plan-schema.md           # 声明式分镜 plan.json 规范（含字幕精修规则 & 领导排序红线）
│   ├── glossary-example.txt     # 本地专有名词错别字纠错词库示例模板
│   ├── leaders-example.json     # 政务/会议领导官方排序与规范头衔模板
│   ├── title-examples.md        # 抖音竖屏封面规范与团队历史过审标题案例库模板
│   ├── ui-index.md              # 剪映专业版无障碍控件 ID 速查字典
│   ├── windows-notes.md         # Windows 10/11 路径、Mac→Win11 渲染交接与 WinRT OCR 说明
│   └── macos-pitfalls.md        # 转码、防抖余量、BGM 避让与口播粗剪避坑指南
├── scripts/
│   ├── media_tools.py           # 零依赖视听分析 CLI（probe / contact-sheet / speech-pauses / detect-beats / duck-bgm / audit-color / dissect-ref / pick-cover）
│   ├── catalog_tools.py         # 素材语义建库、文配画自动匹配与《素材缺口补采清单》引擎（init / annotate / match）
│   ├── subtitle_tools.py        # 字幕精修引擎（本地专词库错别字纠错 + 整数毫秒时间窗无越界拆句/缩字）
│   ├── build_from_plan.py       # 声明式分镜原子建稿器（JSON -> 临时目录校验 -> 原子发布/失败回滚 + 领导完整职务红线）
│   ├── plan_tools.py            # 单镜局部热替换（保护共享别名）与未使用备选素材推荐 CLI
│   ├── draft_tools.py           # 跨平台草稿工具（sync-info / validate / inspect / search-enum / remap-paths / pack-draft / qc-mp4 / check-leaders）
│   ├── jianying_ui.py           # 跨平台零 Token 本地 UI 桥接 CLI 薄门面（17 个子命令，100% 兼容外部脚本与单测）
│   ├── jy_ui/                   # 模块化 UI 桥接核心包（严格无环 5 层：core -> timeline -> export -> inspector -> batch）
│   │   ├── core.py              # 平台探测、Focus-Guard 跨进程防抢屏锁、cua-driver IPC 与窗口生命周期
│   │   ├── timeline.py          # 双端打开草稿（含 Win11 4K DPI 自适应 + OCR 滚屏重扫）、精准 seek/preview 与多选
│   │   ├── export.py            # macOS CUA / Win11 Ctrl+E+WinRT OCR / pyjianying 导出、预渲染兼容与可插拔后端注册表
│   │   ├── inspector.py         # 右面板开关、AI 防抖、SpinBox 剪贴板探焦粘贴、在线素材库与全品类商用 OCR
│   │   └── batch.py             # 声明式 batch 批处理、原子 checkpoint、跨草稿身份锁与 CLI 解析入口
│   ├── win_ocr.ps1              # Windows 11 原生离线 WinRT OCR 坐标引擎（适配剪映 11.9+ Qt6Quick）
│   └── check_env.py             # 双平台环境与加载路径自检、UI 冒烟（--ui-smoke）与跨草稿安全缓存盘点清理（--disk-audit / --prune-cache）
└── tests/
    └── test_regression_all.py   # 16 项全链路回归测试（临时草稿根 + FFmpeg 合成媒体 + 符号链接 + Mock UI，macOS/Win11 双端通过）
```

---

## 快速安装

### macOS

```bash
# 1. 前置依赖
brew install ffmpeg
/bin/bash -c "$(curl -fsSL https://cua.ai/driver/install.sh)"
cua-driver permissions status && cua-driver doctor

# 建议关闭虚拟演示光标与 600ms 飞行动画
cua-driver call set_config '{"cursor.badges":"off","cursor.float":"off","cursor.halo":"off","cursor.rotate":"off","cursor.motion.style":"classic","cursor.motion.timing":"native"}'

# 2. 克隆并一键初始化
git clone git@github.com:SiLeDeAnSha/jianying-auto.git
cd jianying-auto
chmod +x install.sh
./install.sh
```

### Windows 10 / 11

```powershell
# 1. 前置依赖（PowerShell）
winget install Gyan.FFmpeg
winget install ByteDance.JianyingPro
irm https://cua.ai/driver/install.ps1 | iex

# 2. 克隆并一键初始化（自动装 pyJianYingDraft + uiautomation 并链接 AI 客户端技能）
git clone git@github.com:SiLeDeAnSha/jianying-auto.git
cd jianying-auto
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

> **提示**：
> - `install.sh` 与 `install.ps1` 均默认按 `requirements.lock.txt` 固定安装已验证版本的 `pyJianYingDraft 0.3.1`（精确提交 `1e228479dda361e312e85f6037002346cf6dca9a`）与多媒体依赖；运行 `python scripts/check_env.py` 可直接确认当前实际加载的脚本路径、Skill 目录与 Python 环境。
> - Windows 上即使暂未安装 `cua-driver`，第 1 层离线写草稿与 `export --backend pyjianying`（基于 `uiautomation`，需本地交互桌面 Session 1）也可直接工作；安装 `cua-driver` 后即可解锁全部 UI 子命令及 SSH 远程操控。

### 环境自检与回归测试

```bash
# 1) 查看当前生效的脚本路径、依赖版本与草稿目录
.venv/bin/python scripts/check_env.py          # Windows: .\.venv\Scripts\python.exe scripts\check_env.py

# 2) 运行 17 项全链路回归测试（仅使用临时目录与 FFmpeg 合成媒体，不碰正式草稿）
.venv/bin/python -m unittest discover -s tests -v
```

---

## 工程级安全护栏（v1.8.x）

| 保护领域 | 关键机制 |
|---|---|
| **草稿原子发布与回滚** | `build_from_plan.py` 拒绝路径逃逸与草稿根内符号链接别名；先在同盘隐藏临时目录完成素材检查、建稿、`sync-info`、`validate` 全部通过后再原子替换；覆盖失败保留旧稿，新建失败自动清理可同名重试 |
| **迁移 / 打包 / 缓存防误删** | `remap-paths` 与 `pack-draft` 拒绝同目录、彼此嵌套及符号链接等价路径；`remap-paths --in-place --check-exists` 写前内存校验（失败零字节写入）；`pack-draft` 覆盖主草稿及 `Timelines/**` 全部子时间线引用；`check_env.py --prune-cache` 先全局预扫所有兄弟草稿引用，严禁删掉其他草稿正在使用的 `Resources` 文件并如实报告删除失败 |
| **跨进程防抢屏与跨草稿锁** | 默认后台静默，未传 `--allow-foreground` 硬拒绝 `bring_to_front`；前台操作中途切屏或鼠标移动 `> 40px` 立刻停手保存 `batch` 断点并落盘跨进程锁 `jianying_ui_focus_paused.lock`，未显式传 `--resume-focus` 绝不再切回前景；`batch --resume` 强校验草稿名、完整片段集与 `total_tc`，切错草稿零写入 |
| **成片导出防覆盖与校验** | 导出前原子备份已有 MP4；导出参数与目标值一致时幂等跳过下拉点击；自动确认 AI 超清/降噪触发的「当前有任务执行中 → 继续导出」模态框；长耗时轮询遇 `cua-driver` socket 瞬断自动重连；点击失败、超时（即使生成残缺文件）、损坏或分辨率/帧率不符时无条件回滚恢复旧成片；兼容 macOS / Windows 剪映 11.9 后台预渲染原子 `rename`；`preview-frames` 自动裁切竖屏左右黑边提升预览清晰度 |
| **质检与内容合规** | `validate` 严查悬挂 `material_id`、负起点、零时长、缺失素材及双明文稿不一致；`check-leaders` 与建稿按完整职务字段（含换行拼接）校验领导称谓；`qc-mp4` 如实上报 FFmpeg/ffprobe 失败并捕获持续至 EOF 的片尾定格帧 |

---

## 常用命令速查

### 1. 零依赖视听分析与声明式建稿：`scripts/media_tools.py` & `scripts/build_from_plan.py`
```bash
# 1) 盘片与抽帧联系表（单镜头抽帧或整目录总览图 + JSON 坐标清单）
python scripts/media_tools.py probe ./footage/
python scripts/media_tools.py contact-sheet ./footage/ -o overview.png --cols 4

# 2) 口播/采访自然停顿表 & BGM 真鼓点检测 & 平滑闪避 WAV & 三机位色差体检 & 拉片与选封面
python scripts/media_tools.py speech-pauses interview.mp4
python scripts/media_tools.py detect-beats bgm.wav
python scripts/media_tools.py duck-bgm bgm.wav -o bgm_ducked.wav --start 0.24 --duration 30 --duck "12.0-24.0:-22"
python scripts/media_tools.py audit-color ./footage/
python scripts/media_tools.py dissect-ref exemplar.mp4 -o style_template.json --contact-sheet ref_shots.png
python scripts/media_tools.py pick-cover final.mp4 -o cover_preview.png --aspect 9:16 --title "文明养犬进社区" --subtitle "荣县首场宣传启动"

# 2.5) 大批量素材语义建库 + 文配画匹配 + 自动生成《素材缺口与补采需求单》
python scripts/catalog_tools.py init ./footage/ -o catalog.json --contact-sheet-dir ./sheets
python scripts/catalog_tools.py annotate --catalog catalog.json --id clip_001 --desc "航拍社区广场群众聚集" --subjects "广场,群众,横幅"
python scripts/catalog_tools.py match --catalog catalog.json --script voiceover.txt --glossary references/glossary-example.txt --gap-report gaps.md --emit-plan-skeleton skeleton.json

# 3) 字幕精修（专词库自动改错别字 + 强制单行防折行拆句/缩字）
python scripts/subtitle_tools.py process raw.srt -o clean.srt --glossary references/glossary-example.txt --max-chars 18 --strip-trailing-punct

# 4) 声明式 JSON 一键建稿（支持字幕规则、政务领导排序/头衔红线校验 + 自动 sync-info & validate）
python scripts/build_from_plan.py --schema
python scripts/build_from_plan.py --plan plan.json --glossary glossary.txt --leaders leaders.json --dry-run
python scripts/build_from_plan.py --plan plan.json --glossary glossary.txt --leaders leaders.json

# 5) 领导打回单镜时：一句命令局部热替换（保原时长/转场/调色/字幕）+ 自动推未使用备选镜头
python scripts/plan_tools.py list-shots --plan plan.json
python scripts/plan_tools.py suggest-alternatives --plan plan.json --at 10.0 --pool ./footage --contact-sheet alts.png
python scripts/plan_tools.py replace-shot --plan plan.json --at 10.0 --new-src ./footage/alt.mp4 -o plan_v2.json --build
```

### 2. 跨平台草稿、双机映射与自动质检：`scripts/draft_tools.py`
```bash
# 政务会议草稿专项审片：核验领导出场顺序与姓名职务红线
python scripts/draft_tools.py check-leaders "<草稿名或路径>" --roster leaders.json --json
# 检索本机 pyJianYingDraft 真实枚举名（拒绝凭空编造）
python scripts/draft_tools.py search-enum "叠化" --category transition

# 将 draft_content.json 安全同步到 draft_info.json（已加密文件默认拒绝覆盖）
python scripts/draft_tools.py sync-info "<草稿名或路径>"

# 静态验收（校验 JSON、轨道非空、时长 > 0、所有媒体路径存在、同轨 0 重叠）
python scripts/draft_tools.py validate "<草稿名或路径>"

# Mac 写稿 -> Win11 独显工作站路径映射 / 自包含打包迁移
python scripts/draft_tools.py remap-paths "<草稿名>" --map "/Volumes/NAS/Media=Z:\Media" --target-os windows --output ./out_win
python scripts/draft_tools.py pack-draft "<草稿名>" -o ./portable/my_draft --target-root "D:\Render\my_draft" --target-os windows --slim

# 成片自动视听质检（分辨率/帧率/黑帧/静帧/静音段/EBU R128 响度与 True Peak + 可选联系表）
python scripts/draft_tools.py qc-mp4 ./out/final.mp4 --expected-duration 30 --expected-res 1920x1080 --contact-sheet qc.png --json

# 查看本机剪映草稿列表及加密状态（自动识别 macOS / Windows 默认路径）
python scripts/draft_tools.py inspect
```

### 3. 跨平台零 Token 本地 UI 桥接：`scripts/jianying_ui.py`

> **Focus-Guard 跨进程防抢屏哨兵（默认开启）**：常规读/控（`status` / `open` / `inspect-ui` / `zoom-fit` / `seek`）走后台投递，不抢焦点；未传 `--allow-foreground` 时硬拒绝 `bring_to_front`。授权前台操作后，每步前均实时校验前台归属与鼠标漂移（`> 40px`）：一旦你切离剪映或手动挪鼠标，脚本立刻暂停让权、保存 `batch` 断点、写入跨进程锁 `jianying_ui_focus_paused.lock` 并返回退出码 `2`。锁生效期间即使切回剪映也不会继续发前台输入，必须用户确认后显式传入 `--resume-focus` 才解锁续跑。

| 子命令 | 说明 | 示例 |
|---|---|---|
| `status` | 查剪映进程、当前阶段与首页可见草稿 | `python scripts/jianying_ui.py status` |
| `restart` | 优雅退出并重启剪映刷新新草稿列表 | `python scripts/jianying_ui.py restart` |
| `open <草稿名>` | 从首页打开指定草稿进入编辑界面 | `python scripts/jianying_ui.py open "我的草稿"` |
| `hide` / `show` | 将剪映移入后台虚拟屏 / 拉回主屏（macOS） | `python scripts/jianying_ui.py --allow-foreground hide` |
| `stop` | 优雅退出剪映并清理会话 | `python scripts/jianying_ui.py stop` |
| `inspect-ui` | 零截图实时扫描顶栏/左区/右区（含输入框槽位）/时间轴/导出弹窗控件 ID | `python scripts/jianying_ui.py inspect-ui --region all` |
| `zoom-fit` | 一键缩放时间轴至全景（后台投递不抢屏） | `python scripts/jianying_ui.py zoom-fit` |
| `seek` | 播放头精准卡点（按秒数/时间码或片段起止边缘闭环校准，误差 `> 0.25s` 报错） | `python scripts/jianying_ui.py seek --to 2.5` / `--clip clip2.mp4 --edge start` |
| `preview-frames` | 自动跳转关键时间点截取剪映预览画布并拼接视觉质检总图（支持 `--times` 或 `--count` 均分抽点） | `python scripts/jianying_ui.py preview-frames -o preview.png --count 8` |
| `add-resource` | 全能在线资源库添加（自动翻页、下载、读取预览栏全品类 `不可商用` 非阻断 OCR 提醒、支持 `--at` / `--at-clip` 卡点） | `python scripts/jianying_ui.py add-resource --tab 音频 --category 音效库 --name "唰" --at 2.5` |
| `stabilize` | 支持单片段或 `--clips` / `--exclude` 一次性批量多选并幂等开启原生 AI 防抖（`--state on\|off\|toggle`） | `python scripts/jianying_ui.py --allow-foreground stabilize --clips all --exclude "0092,C0024" --state on` |
| `toggle-panel` | 通用右侧属性面板开关与下拉选择（支持 `--panel screen\|audio\|speed\|adjust`、`--clips` 批量多选、PNG 青色复选框幂等防反关；Windows 11.9+ 自动走 WinRT OCR 中文匹配） | `python scripts/jianying_ui.py --allow-foreground toggle-panel --panel audio --clip "C0024" --group automationdenoiseSwitch --state on` |
| `set-param` | 剪贴板安全探焦粘贴直填精确数值并恢复原剪贴板（支持负数与 `--clips` 批量直填、Windows WinRT OCR 定位与 `--verify` 回读校验） | `python scripts/jianying_ui.py --allow-foreground set-param --panel audio --clip "C0024" --slot 1 --value 0.1` |
| `auto-captions` | 打开「字幕 → 识别字幕」并触发智能识别 | `python scripts/jianying_ui.py auto-captions` |
| `batch` | 声明式 JSON 单进程批处理（支持 `--dry-run`、`--resume`、`--checkpoint`、`ops_hash` 校验与跨草稿身份锁，适合 2 步以上 UI 任务） | `python scripts/jianying_ui.py --allow-foreground batch --ops ops.json` / `--resume --resume-focus` |
| `export` | 设置分辨率/帧率（`480p`~`4k`、`24`~`120fps`）、原子备份旧片、监控完成信号并 `ffprobe` 核验；双后端支持 `--dry-run` 与 `--backend auto\|cua\|pyjianying` | `python scripts/jianying_ui.py --allow-foreground export --res 1080p --fps 30 --output-dir ./out --close-after` |

---

## 关键避坑与客观边界

1. **全品类版权提醒（非一刀切）**：覆盖**字体、配乐、音效、贴纸、花字、特效、转场、模板与素材库图/视频**。默认优先选用明确免费可商用字体（如思源系列、阿里巴巴普惠体、站酷免费商用系列、HarmonyOS Sans、MiSans、得意黑、台北黑体）及标注「可商用」的音频/素材；若选用的任意资源在剪映预览栏标注「不可商用」或商用授权不明，**不强行阻断**，而是主动向用户发出版权提醒并提供可商用备选，由用户拍板决定保留或替换。
2. **批量多选与输入框直填（默认按 VIP 账号放行）**：
   - 多个片段施加同类操作（如批量防抖、批量调音量/淡入淡出）务必用 `--clips` / `--exclude` 一次性多选后单次触发，避免逐段循环点击；全局调色优先用「调节片段」或复制/粘贴属性（macOS `⌥⌘C/V` · Win `Ctrl+Alt+C/V`）。
   - 所有滑块参数一律通过 `set-param` 双击数字框直填精确值，严禁反复点击 `▲/▼` 步进或拖拽滑块。
   - 默认按剪映 VIP 会员账号直接调用全部功能，不再做会员状态检测或拦截；仅当用户明确说明无会员时再避开付费项。
3. **草稿 JSON 差异**：macOS 剪映读写 `draft_info.json`（保存后加密）；Windows 5.x/6.x 直接读 `draft_content.json`，新版亦可能使用 `draft_info.json`。`draft_tools.py sync-info` 与 `validate` 已自动兼容两平台并保护加密文件不被覆盖。
4. **`pyJianYingDraft 0.3.1` 关键用法**：建轨使用 `script.append_track(draft.TrackSpec(TrackType.video))`；`add_transition()` 必须在 `add_segment()` **之前**调用；时间一律使用整数微秒 `int(round(sec * 1_000_000))`。
5. **前台交互与“离开即暂停”协作体验**：
   - **单机协作（默认推荐）**：85%~90% 工作通过离线脚本零干扰完成；剩余 15~30 秒原生 UI 增强/导出在 **Focus-Guard** 保护下执行——你随时可以切回聊天或其它应用打字，脚本会立刻暂停让权绝不抢回焦点。
   - **双机（Mac 主力 + Win11 独显工作站）**：通过 SSH + NAS 把剪映 UI/导出任务交给独立的 Windows 11 工作站执行，主力 Mac 全程 100% 0 干扰且享 NVENC 硬件加速。

---

## License

MIT
