# JianYing Pro 11.9 (macOS) 无障碍标签字典

供 `jianying_ui.py` 的三个万能原语（`inspect-ui`、`add-resource`、`toggle-panel`）按需检索使用。若某功能未收录或剪映升级改名，先跑一次 `python3 ~/.gemini/config/skills/jianying-auto/scripts/jianying_ui.py inspect-ui` 现场扫描。

## 1. 顶部 13 个资源库标签（用于 `add-resource --tab`）

`root_素材` · `root_音频` · `root_文本` · `root_贴纸` · `root_特效` · `root_转场` · `root_字幕` · `root_智能包装` · `root_滤镜` · `root_调节` · `root_模板` · `root_数字人` · `root_插件`

- **翻页规律**：`>>` 与 `<<` 位于左面板顶栏最右端同一切换位置（约在播放器 `currentProgress|` 左边缘 `-26pt` 处），`_switch_top_tab` 自动锚定该位置并在点击后验证 `root_*` 坐标平移。

## 2. 左侧资源库通用命名模式

- **分类树**：`VETreeMainCellItem:<主类>`、`VETreeSubCellItem:<子类>`（如 `音乐库/轻快`、`音效库/转场`、`音效库/热门`、`智能识别/识别字幕`）
- **搜索框**：左侧区域（`x < 550`）`AXTextField`
- **资源卡片**：`EffectItemView:<名称>` 或 `OnlineResourceInfoView:<名称>`
- **行内动作按钮**：`OnlineResourceInfoViewDownloadBtn`（未下载）→ 下载后变为 `ImportBtn`（`+` 添加进时间轴）

## 3. 右侧属性面板（`toggle-panel` 开关 + `set-param` 精准数值输入框）

- **顶层主面板（`set-param --panel`）**：`screen`（`video_screen` 画面）、`audio`（`video_audio` 音频）、`speed`（`video_speed` 变速）、`animation`（`video_animation` 动画）、`adjust`（`video_adjust` 调节）
- **子标签（`--tab`）**：
  - 画面：`base`（基础）、`keying`（抠像）、`mask`（蒙版）、`beauty`（美颜美体）
  - 音频：`base`（基础）、`vc`（换音色）、`effects`（声音效果）
  - 变速：`conventional_shifting`（常规变速）、`curve_shifting`（曲线变速）、`velocity_speed`（变速卡点）
  - 调节：`base`（基础）、`hsl`（HSL）、`curve`（曲线）、`color_wheel`（色轮）、`adjust_mask`（蒙版）
- **SpinBox 精准输入铁律**：每行带滑块的参数右侧都紧跟 `automationupButton` / `automationdownButton`，数字输入框在 `upButton` 左侧约 `22pt`；**一律必须通过 `set-param` 双击输入框 + 全选键入精确数值 + 回车**，严禁点击 `▲/▼` 步进箭头凑数或拖拽滑块。运行 `inspect-ui --region right` 可直接列出当前面板全部 `spinboxes` 槽位号与同行标签（如 `videoSpeedSpinBox`、`automationrotateSpinBox`、音频 `slot 0=音量 / 1=淡入时长 / 2=淡出时长` 等）。
- **复选框质心精准点击（默认按 VIP 账号直接放行）**：`stabilize` 与 `toggle-panel` 默认 `--state on`；开启前通过 PNG 青色像素采样判断状态（关闭时点击青色方框**精确像素质心**，开启时点击 `+28pt` 复选框中心，并在点击后二次回读 `verified_checked`）。系统默认账号为剪映 VIP，**禁止检测或拦截会员功能**，仅在用户明确告知无会员时避开付费项。
- **实测已验证的原生开关组（`toggle-panel --panel <p> --group <g>`）与配套下拉（`--selector`）**：

| 功能 | `--panel` | `--group` 标签 | 配套 `--selector`（如有） |
|---|---|---|---|
| 原生 AI 防抖 | `screen` | `automationantiShakingGroup` | `automationantiShakingTypeSelector` |
| 智能画质 / 一键画质提升 | `screen` | `automationintelligentQualityGroup` | — |
| 画质增强 | `screen` | `automationqualityEnhanceGroup` | `automationqualityEnhanceLevelSeletor` |
| 超清画质 | `screen` | `automationsuperResolutionGroup` | `automationsuperResolutionModeSeletor` |
| 画面降噪 | `screen` | `automationvideoNoiseReductionGroup` | `automationnoiseReductionLevelSeletor` / `automationnoiseReductionModelSeletor` |
| 智能补帧 | `screen` | `automationvideoSmartComplementFrameGroup` | `automationsmartCompleteFrameFpsSeletor` / `automationsmartCompleteModelSeletor` |
| 重新打光 | `screen` | `automationsmartRelightSettings` | — |
| 消除频闪 | `screen` | `automationdeflickGroup` | `automationdeflickerModeSelector` |
| 智能运动 / 运动模糊 | `screen` | `automationsmartMotion` | `automationmotionBlurDirectionSelector` / `automationmotionBlurTimesSelector` |
| 智能扩图 / 目标锁定 / 智能构图 | `screen` | `automationoutpaintingGroup` / `automationobjectLockedGroup` / `automationsmartCropSettingsGroup` | `automationcropStableSelector` / `automationcropTrackingSpeedSelector` |
| 眼神矫正 / 口型驱动 | `screen` | `automationeyeCorrectSettingsGroup` / `automationmouthShapeDriverGroup` | — |
| 画布背景 / 变形 / 描边 / 阴影 | `screen` | `automationbackgroundSettings` / `automationcornerPinGroup` / `automationoutlineGroup` / `automationshadowGroup` | `automationbackgroundCombobox` |
| 音频响度统一（-23 LUFS） | `audio` | `automationloudnessSwitch` | — |
| 音频降噪 | `audio` | `automationdenoiseSwitch` | — |
| 人声美化 | `audio` | `automationvocalBeautifyGroup` | — |
| 声音分离 | `audio` | `automationsoundSeparationView` | — |

## 4. 首页、时间轴与导出弹窗

- **首页草稿**：`HomePageDraftTitle:<草稿名>`
- **时间轴片段与工具栏**：`MTLSVideoP:<视频文件名>`、`MTLSAudioP:<音频名>`、`MTLSTextP:<文案>`、`MTLSEffectP:<特效>`、`MTLSFilterP:<滤镜>`、`MTLSStickerP`、`MTLSTransitionP`；进度：`currentProgress|<TC>`、`totalProgress|<TC>`；缩放：`quicklyAdjustZoomFit`（`Shift+Z` 快捷键优先）、`zoomOut`、`zoomIn`、`adsorb`
- **精准卡点（`seek` / `add-resource --at` / `--at-clip`）**：先铺平时间轴，再按视频轨跨度与 `totalProgress|` 点击刻度尺，并以 `currentProgress|` 闭环纠偏；也支持直接卡在某片段 `start` / `end` 边缘
- **编辑顶栏**：`MainWindowTitleBarExportBtn`、`editor.undo`、`editor.redo`
- **突发弹窗自动清理**：`版本更新`、`数据图表`、VIP/会员/更新/公告类浮窗在进入编辑器操作前自动后台关闭（优先点 `automationcloseBtn`/`automationcancel`/`暂不更新`/`稍后再说`，否则发 `escape`）
- **导出弹窗（`导出-<草稿名>`）**：`ExportSharpnessInput`（`480P / 720P / 1080P / 2K / 4K / 原始`）、`FrameRateInput`（`24 / 25 / 29.97 / 30 / 50 / 59.94 / 60 / 120`）、`ExportFormatInput`、`ExportbitRateInput`、`ExportEncoderInput`、`ExportOkBtn`、`automationcancel`、完成态 `automationcloseBtn`

## 5. 高频提效操作范式与 Focus-Guard 约定

- **批量多选一次生效（严禁逐段循环点击）**：
  - 批量防抖：`jianying_ui.py --allow-foreground stabilize --clips "C0019,0537,0538,0539,0540,C0027,C0025,C0028,0542,C0026" --state on`（或 `--clips all --exclude "0092,0093,0094,0095,C0024"`）
  - 批量右侧开关：`jianying_ui.py --allow-foreground toggle-panel --panel audio --group automationdenoiseSwitch --clips "C0024" --state on`
  - 批量直填数值：`jianying_ui.py --allow-foreground set-param --panel audio --slot 1 --value 0.1 --clips "C0024"`（直接双击数字框输入，禁止点 `▲/▼` 箭头）
  - 导出前预览质检：`jianying_ui.py preview-frames -o preview_qc.png --times "0.5,4.0,8.0,15.0,25.0"`（或 `--count 8` 自动均匀抽点裁切播放器并拼总图，受 Focus-Guard 保护）
- **原生快捷键优先（macOS / Windows 双平台）**：
  - `Shift+Z`：时间轴全览缩放（`zoom-fit` 优先发此键）
  - `Cmd/Ctrl+A` / `Cmd/Ctrl+点击` / `Shift+点击`：全选 / 离散多选 / 连续区间多选
  - `⌥⌘C / ⌥⌘V`（Win：`Ctrl+Alt+C / V`）：复制片段属性 / 粘贴属性（批量同步调色、缩放、位置等）
  - `Cmd/Ctrl+B`：分割当前片段 · `Cmd/Ctrl+Z`：撤销 · `Cmd/Ctrl+E`：呼出导出弹窗 · `Space`：播放/暂停
  - 全局调色/滤镜优先添加一条「调节片段」覆盖顶部，而不是逐段重复配置。
- **前台让权哨兵（Focus-Guard，macOS / Windows 默认开启，禁止使用虚拟屏 `hide` 替代方案）**：
  - 每次前台命令最多仅在起始激活一次剪映；后续每步操作前同时校验：① 前台归属（macOS `lsappinfo` ~16ms；Windows 本地 Win32 ~1ms，SSH Session 0 回退 `z_index`）；② 人工鼠标位移（若实时鼠标相对脚本上次落点偏移 `> 40px`，立即触发 `user_moved_mouse` 让权）。
  - 一旦用户切离剪映或手动移动鼠标，脚本立刻中止并输出 `{"ok": false, "paused": true, "reason": "user_left_foreground"|"user_moved_mouse", "completed": [...], "remaining": [...]}`（退出码 `2`），**绝不抢回前台或抢鼠标**。
  - **暂停后恢复约定**：Agent 收到退出码 `2` 时必须立刻停止后续 UI 调用，向用户汇报 `completed` 与 `remaining` 清单并等待确认后再继续，禁止自动重试抢焦点。
- **长片批量多选加速**：当目标占总片段 `> 55%`（且 ≥6 段）时自动走 `Cmd/Ctrl+A` 全选后仅反选排除项；连续区间 ≥4 段自动走首段点击 + `Shift+点击` 尾段连选，大幅减少点击次数。
- **macOS `cua-driver` 裸像素回退避坑（仅用于未收录控件）**：对剪映 Qt 窗口直接传 `window_id` 像素点击存在约 `3%` 坐标漂移，且默认 `background` 投递无法触发 Qt 复选框和 `Cmd+Click` 多选；必须改用 `scope: "desktop"` + **2× Retina 物理像素坐标**（逻辑坐标 `× 2`）+ `delivery_mode: "foreground"`（严格遵守 Focus-Guard）。
- **换配乐防双轨残留**：通过剪映 UI 替换在线配乐后，务必核对时间轴与 `draft_content.json` 中仅保留 1 条 `MTLSAudioP` 音轨，避免底部折叠轨残留旧曲叠播。
