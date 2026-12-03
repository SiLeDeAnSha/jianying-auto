# jianying-auto

> **macOS & Windows** 剪映专业版（JianYing Pro）AI 自动化剪辑工具集与 Agent Skill：
> **离线原生写草稿（85%~90%） + Flue 式零 Token 本地 UI 桥接 CLI（10%） + CUA MCP 兜底（<1%）**。

[![macOS](https://img.shields.io/badge/macOS-Apple%20Silicon-black)](https://www.apple.com/macos/)
[![Windows](https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6)](https://www.microsoft.com/windows)
[![Python](https://img.shields.io/badge/python-3.12+-blue)](https://www.python.org/)
[![JianYing Pro](https://img.shields.io/badge/JianYing%20Pro-11.8%2B-00d4aa)](https://www.capcut.cn/)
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
├── install.sh                   # macOS 一键初始化脚本
├── install.ps1                  # Windows PowerShell 一键初始化脚本
├── LICENSE                      # MIT 协议
├── references/
│   ├── ui-index.md              # 剪映专业版无障碍控件 ID 速查字典
│   ├── windows-notes.md         # Windows 10/11 路径、双后端与远程渲染节点说明
│   └── macos-pitfalls.md        # 转码、防抖余量、BGM 避让与口播粗剪避坑指南
└── scripts/
    ├── draft_tools.py           # 跨平台草稿工具（sync-info / validate / inspect / search-enum）
    ├── jianying_ui.py           # 跨平台零 Token 本地 UI 桥接 CLI（15 个子命令，含 Windows WinRT OCR 引擎）
    ├── win_ocr.ps1              # Windows 11 原生离线 WinRT OCR 坐标引擎（适配剪映 11.9+ Qt6Quick）
    └── check_env.py             # macOS & Windows 依赖与草稿目录自检脚本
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

> **提示**：Windows 上即使暂未安装 `cua-driver`，第 1 层离线写草稿与 `export --backend pyjianying`（基于 `uiautomation`）也可直接工作；安装 `cua-driver` 后即可解锁全部 15 个 UI 子命令。

---

## 常用命令速查

### 1. 跨平台草稿工具：`scripts/draft_tools.py`
```bash
# 检索本机 pyJianYingDraft 真实枚举名（拒绝凭空编造）
python scripts/draft_tools.py search-enum "叠化" --category transition

# 将 draft_content.json 安全同步到 draft_info.json（已加密文件默认拒绝覆盖）
python scripts/draft_tools.py sync-info "<草稿名或路径>"

# 静态验收（校验 JSON、轨道非空、时长 > 0、所有媒体路径存在、同轨 0 重叠）
python scripts/draft_tools.py validate "<草稿名或路径>"

# 查看本机剪映草稿列表及加密状态（自动识别 macOS / Windows 默认路径）
python scripts/draft_tools.py inspect
```

### 2. 跨平台零 Token 本地 UI 桥接：`scripts/jianying_ui.py`

> **安全护栏**：默认严格禁止主动切前台抢占屏幕；仅在明确授权集中操控剪映 UI 时传入 `--allow-foreground`。所有子命令均返回单条结构化 JSON，且自动清理剪映突发的「版本更新 / VIP / 数据图表」类干扰弹窗。

| 子命令 | 说明 | 示例 |
|---|---|---|
| `status` | 查剪映进程、当前阶段与首页可见草稿 | `python scripts/jianying_ui.py status` |
| `restart` | 优雅退出并重启剪映刷新新草稿列表 | `python scripts/jianying_ui.py restart` |
| `open <草稿名>` | 从首页打开指定草稿进入编辑界面 | `python scripts/jianying_ui.py open "我的草稿"` |
| `stop` | 优雅退出剪映并清理会话 | `python scripts/jianying_ui.py stop` |
| `inspect-ui` | 零截图实时扫描顶栏/左区/右区（含输入框槽位）/时间轴/导出弹窗控件 ID | `python scripts/jianying_ui.py inspect-ui --region all` |
| `zoom-fit` | 一键缩放时间轴至全景（适配多镜头长片） | `python scripts/jianying_ui.py zoom-fit` |
| `seek` | 播放头精准卡点（按秒数/时间码闭环校准，或按片段起止边缘） | `python scripts/jianying_ui.py seek --to 2.5` / `--clip clip2.mp4 --edge start` |
| `add-resource` | 全能在线资源库添加（自动翻页 `>>`/`<<`、下载、过滤空名功能弹窗、支持 `--at` / `--at-clip` 卡点） | `python scripts/jianying_ui.py add-resource --tab 音频 --category 音效库 --name "唰" --at 2.5` |
| `stabilize` | 选中指定视频片段并开启原生 AI 防抖 | `python scripts/jianying_ui.py stabilize --clip "clip1.mp4"` |
| `toggle-panel` | 通用右侧属性面板开关与下拉选择（降噪/超清/补帧/抠像等 16+ 项） | `python scripts/jianying_ui.py toggle-panel --clip "clip1.mp4" --group automationvideoNoiseReductionGroup` |
| `set-param` | 通过 SpinBox 数字输入框精确设置右侧任意参数（支持画面/美颜/变速/音频/调节，`--verify` 可回读校验） | `python scripts/jianying_ui.py set-param --panel screen --tab base --slot 0 --value 120` |
| `auto-captions` | 打开「字幕 → 识别字幕」并触发智能识别 | `python scripts/jianying_ui.py auto-captions` |
| `export` | 设置分辨率/帧率（`480p`~`4k`、`24`~`120fps`）、监控出片并 `ffprobe` 校验；Windows 支持 `--backend auto\|cua\|pyjianying` | `python scripts/jianying_ui.py --allow-foreground export --res 4k --fps 60 --output-dir ./out --quit-after` |

---

## 关键避坑与客观边界

1. **字体版权铁律（防侵权）**：仅允许使用**明确免费可商用字体**（如思源黑体/宋体、阿里巴巴普惠体、站酷免费商用系列、HarmonyOS Sans、MiSans、台北黑体等）或**剪映内置且在当前会员授权范围内的字体**；严禁私自调用未授权的第三方商业字库。
2. **草稿 JSON 差异**：macOS 剪映读写 `draft_info.json`（保存后加密）；Windows 5.x/6.x 直接读 `draft_content.json`，新版亦可能使用 `draft_info.json`。`draft_tools.py sync-info` 与 `validate` 已自动兼容两平台并保护加密文件不被覆盖。
3. **`pyJianYingDraft 0.3.1` 关键用法**：建轨使用 `script.append_track(draft.TrackSpec(TrackType.video))`；`add_transition()` 必须在 `add_segment()` **之前**调用；时间一律使用整数微秒 `int(round(sec * 1_000_000))`。
4. **窗口前台边界与“零干扰”推荐**：剪映编辑主窗口为自绘 Qt 窗口，单机操作 UI 时那 15~30 秒无法被完全遮挡。推荐两套落地姿势：
   - **单机**：平时 85%~90% 离线写草稿（不开剪映、0 干扰），最后集中 15~30 秒带 `--allow-foreground` 跑完原生增强与导出并自动关闭；
   - **双机（Mac 主力 + Win11 独显工作站）**：通过 SSH + NAS 把剪映 UI/导出任务交给独立的 Windows 11 工作站执行，主力 Mac 全程 100% 0 干扰且享 NVENC 硬件加速。

---

## License

MIT
