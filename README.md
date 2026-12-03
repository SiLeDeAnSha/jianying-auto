# jianying-auto

> macOS 剪映专业版（JianYing Pro）AI 自动化剪辑工具集与 Agent Skill：
> **离线原生写草稿（85%~90%） + Flue 式零 Token 本地 UI 桥接 CLI（10%） + CUA MCP 兜底（<1%）**。

[![macOS](https://img.shields.io/badge/platform-macOS%20Apple%20Silicon-black)](https://www.apple.com/macos/)
[![Python](https://img.shields.io/badge/python-3.12+-blue)](https://www.python.org/)
[![JianYing Pro](https://img.shields.io/badge/JianYing%20Pro-11.9+-00d4aa)](https://www.capcut.cn/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## 为什么做这套系统？

剪映专业版没有像 Photoshop（ExtendScript）或 DaVinci Resolve（Python API）那样提供官方脚本接口，且 macOS 版草稿保存后会加密 `draft_info.json`，界面按钮为 Qt 自绘控件。如果让大模型直接通过视觉截图一步步操作剪映：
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
| **第 1 层（主力）** | 离线草稿脚本 | 原生 `pyJianYingDraft` + `scripts/draft_tools.py` | 切镜、多轨对齐、字幕、转场、滤镜、关键帧、缩放/位置/旋转/音量/变速、本地 BGM 与音效。**0.1~1 秒完成，不开剪映、0 抢屏、0 视觉 Token** |
| **第 2 层（原生补齐）** | Flue 式零 Token 本地桥接 | `scripts/jianying_ui.py` + `references/ui-index.md` | 底层直调本地免费的 `cua-driver` CLI 无障碍树，大模型仅发 **1 条命令**、收 **1 段 JSON**（**0 截图进上下文，省 95%+ Token，提速 5~15 倍**）。覆盖剪映内置音乐/音效库、花字、特效、滤镜、贴纸、转场、AI 防抖、画面降噪、精确数值输入框、自动字幕与导出 |
| **第 3 层（兜底）** | CUA MCP 探路 | `cua-driver` MCP | 仅在剪映大版本改版或遇到未收录的新界面时临时探路，扫出控件 ID 后固化回 `ui-index.md` |

---

## 仓库结构

```text
jianying-auto/
├── README.md                    # 项目总览与使用文档
├── SKILL.md                     # Agent Skill 标准规约（兼容 Antigravity / Claude Code / Codex）
├── install.sh                   # 一键配置独立 Python 虚拟环境与多端 Skill 软链
├── LICENSE                      # MIT 协议
├── references/
│   ├── ui-index.md              # 剪映专业版 11.9 无障碍控件 ID 速查字典
│   └── macos-pitfalls.md        # macOS 转码、防抖余量、BGM 避让与口播粗剪避坑指南
└── scripts/
    ├── draft_tools.py           # 草稿工具（sync-info / validate / inspect / search-enum）
    ├── jianying_ui.py           # 零 Token 本地 UI 桥接 CLI（15 个子命令）
    └── check_env.py             # 本机依赖与剪映草稿目录自检脚本
```

---

## 快速安装（macOS）

### 前置依赖
- macOS（已实测 Apple Silicon + 剪映专业版 `11.9+`）
- `ffmpeg` / `ffprobe`：`brew install ffmpeg`
- `cua-driver`（第 2/3 层 UI 控制需要）：
  ```bash
  /bin/bash -c "$(curl -fsSL https://cua.ai/driver/install.sh)"
  cua-driver permissions status && cua-driver doctor
  ```
  建议同时关闭默认虚拟演示光标与 600ms 飞行动画，获得更干净更快的体验：
  ```bash
  cua-driver call set_config '{"cursor.badges":"off","cursor.float":"off","cursor.halo":"off","cursor.rotate":"off","cursor.motion.style":"classic","cursor.motion.timing":"native"}'
  ```

### 一键初始化环境与安装 Skill
```bash
git clone git@github.com:SiLeDeAnSha/jianying-auto.git
cd jianying-auto
chmod +x install.sh
./install.sh
```
`install.sh` 会自动创建独立 `.venv`、安装最新原生 `pyJianYingDraft`、运行 `scripts/check_env.py` 自检，并将本目录软链到本机已检测到的 AI 客户端技能目录（Antigravity IDE / Antigravity CLI / Claude Code / Codex）。

---

## 常用命令速查

### 1. 草稿工具：`scripts/draft_tools.py`
```bash
# 检索本机 pyJianYingDraft 真实枚举名（拒绝凭空编造）
.venv/bin/python scripts/draft_tools.py search-enum "叠化" --category transition

# 将 pyJianYingDraft 生成的 draft_content.json 安全同步到 macOS 剪映实际读取的 draft_info.json
# （若目标已加密，默认拒绝覆盖，防止破坏既有草稿）
.venv/bin/python scripts/draft_tools.py sync-info "<草稿名或路径>"

# 静态验收（校验 JSON、轨道非空、时长 > 0、所有媒体路径存在、同轨 0 重叠）
.venv/bin/python scripts/draft_tools.py validate "<草稿名或路径>"

# 查看本机剪映草稿列表及加密状态
.venv/bin/python scripts/draft_tools.py inspect
```

### 2. 零 Token 本地 UI 桥接：`scripts/jianying_ui.py`

> **安全护栏**：默认严格禁止主动切前台抢占屏幕；仅在明确授权集中操控剪映 UI 时传入 `--allow-foreground`。所有子命令均返回单条结构化 JSON，且自动清理剪映突发的「版本更新 / VIP / 数据图表」类干扰弹窗。

| 子命令 | 说明 | 示例 |
|---|---|---|
| `status` | 查剪映进程、当前阶段与首页可见草稿 | `python3 scripts/jianying_ui.py status` |
| `restart` | 优雅退出并重启剪映刷新新草稿列表 | `python3 scripts/jianying_ui.py restart` |
| `open <草稿名>` | 从首页打开指定草稿进入编辑界面 | `python3 scripts/jianying_ui.py open "我的草稿"` |
| `stop` | 优雅退出剪映并清理会话 | `python3 scripts/jianying_ui.py stop` |
| `inspect-ui` | 零截图实时扫描顶栏/左区/右区（含输入框槽位）/时间轴/导出弹窗控件 ID | `python3 scripts/jianying_ui.py inspect-ui --region all` |
| `zoom-fit` | 一键缩放时间轴至全景（适配多镜头长片） | `python3 scripts/jianying_ui.py zoom-fit` |
| `seek` | 播放头精准卡点（按秒数/时间码闭环校准，或按片段起止边缘） | `python3 scripts/jianying_ui.py seek --to 2.5` / `--clip clip2.mp4 --edge start` |
| `add-resource` | 全能在线资源库添加（自动翻页 `>>`/`<<`、下载、过滤空名功能弹窗、支持 `--at` / `--at-clip` 卡点） | `python3 scripts/jianying_ui.py add-resource --tab 音频 --category 音效库 --name "唰" --at 2.5` |
| `stabilize` | 选中指定视频片段并开启原生 AI 防抖 | `python3 scripts/jianying_ui.py stabilize --clip "clip1.mp4"` |
| `toggle-panel` | 通用右侧属性面板开关与下拉选择（降噪/超清/补帧/抠像等 16+ 项） | `python3 scripts/jianying_ui.py toggle-panel --clip "clip1.mp4" --group automationvideoNoiseReductionGroup` |
| `set-param` | 通过 SpinBox 数字输入框精确设置右侧任意参数（支持画面/美颜/变速/音频/调节，`--verify` 可回读校验） | `python3 scripts/jianying_ui.py set-param --panel screen --tab base --slot 0 --value 120` |
| `auto-captions` | 打开「字幕 → 识别字幕」并触发智能识别 | `python3 scripts/jianying_ui.py auto-captions` |
| `export` | 设置分辨率/帧率（支持 `480p`~`4k`、`24`~`120fps`）、监控出片并用 `ffprobe` 自动验收 | `python3 scripts/jianying_ui.py --allow-foreground export --res 4k --fps 60 --output-dir ./out --quit-after` |

---

## macOS 关键避坑与客观边界

1. **必须同步 `draft_info.json`**：`pyJianYingDraft` 默认写 `draft_content.json`，macOS 剪映实际读写 `draft_info.json`，生成后必须跑 `draft_tools.py sync-info`。
2. **绝不覆盖加密草稿**：草稿在剪映中打开并保存后，`draft_info.json` 会转为加密二进制；后续修改一律新建草稿名。
3. **`pyJianYingDraft 0.3.1` 关键用法**：建轨使用 `script.append_track(draft.TrackSpec(TrackType.video))`；`add_transition()` 必须在 `add_segment()` **之前**调用；时间一律使用整数微秒 `int(round(sec * 1_000_000))`。
4. **窗口前台边界（实话说明）**：剪映专业版编辑主窗口为自绘 Qt 窗口且锁死了 macOS `AXPosition`，不支持原生无障碍 `AXPress`。因此推荐工作流为：**平时 85%~90% 离线写草稿（不开剪映、0 打扰），仅在最后需要在线素材/防抖/识别字幕/导出时集中用 15~30 秒带 `--allow-foreground` 跑完并自动退出**（若需主力机彻底 0 干扰，可将剪映渲染层部署到局域网另一台机器或 Windows 工作站）。

---

## License

MIT
