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
- **SpinBox 精准输入规律**：每行带滑块的参数右侧都紧跟 `automationupButton` / `automationdownButton`，数字框在 `upButton` 左侧约 22pt；`set-param` 通过双击聚焦 + `pbpaste` 确认数值 + `type_text` 精确输入 + 回读校验，彻底避免拖滑块误差或误触时间轴。运行 `inspect-ui --region right` 可直接列出当前面板全部 `spinboxes` 槽位号与同行标签（如 `videoSpeedSpinBox`、`automationrotateSpinBox`、美颜 ID `7408076339699322112` 等）。
- **实测已验证的原生开关组（`toggle-panel --group`）与配套下拉（`--selector`）**：

| 功能 | `--group` 标签 | 配套 `--selector`（如有） |
|---|---|---|
| 原生 AI 防抖 | `automationantiShakingGroup` | `automationantiShakingTypeSelector` |
| 智能画质 | `automationintelligentQualityGroup` | — |
| 画质增强 | `automationqualityEnhanceGroup` | `automationqualityEnhanceLevelSeletor` |
| 画面降噪 | `automationvideoNoiseReductionGroup` | `automationnoiseReductionLevelSeletor` / `automationnoiseReductionModelSeletor` |
| 智能补帧 | `automationvideoSmartComplementFrameGroup` | `automationsmartCompleteFrameFpsSeletor` / `automationsmartCompleteModelSeletor` |
| 重新打光 | `automationsmartRelightSettings` | — |
| 超清画质 | `automationsuperResolutionGroup` | `automationsuperResolutionModeSeletor` |
| 消除频闪 | `automationdeflickGroup` | `automationdeflickerModeSelector` |
| 智能运动 / 运动模糊 | `automationsmartMotion` | `automationmotionBlurDirectionSelector` / `automationmotionBlurTimesSelector` |
| 智能扩图 | `automationoutpaintingGroup` | — |
| 目标锁定 | `automationobjectLockedGroup` | — |
| 智能构图 | `automationsmartCropSettingsGroup` | `automationcropStableSelector` / `automationcropTrackingSpeedSelector` |
| 眼神矫正 | `automationeyeCorrectSettingsGroup` | — |
| 口型驱动 | `automationmouthShapeDriverGroup` | — |
| 画布背景 | `automationbackgroundSettings` | `automationbackgroundCombobox` |
| 变形 / 描边 / 阴影 | `automationcornerPinGroup` / `automationoutlineGroup` / `automationshadowGroup` | — |

## 4. 首页、时间轴与导出弹窗

- **首页草稿**：`HomePageDraftTitle:<草稿名>`
- **时间轴片段与工具栏**：`MTLSVideoP:<视频文件名>`、`MTLSAudioP:<音频名>`、`MTLSTextP:<文案>`、`MTLSEffectP:<特效>`、`MTLSFilterP:<滤镜>`、`MTLSStickerP`、`MTLSTransitionP`；进度：`currentProgress|<TC>`、`totalProgress|<TC>`；缩放：`quicklyAdjustZoomFit`（`zoom-fit` 与长片选片自动调用）、`zoomOut`、`zoomIn`、`adsorb`
- **精准卡点（`seek` / `add-resource --at` / `--at-clip`）**：先自动 `zoom-fit` 铺平时间轴，再按视频轨跨度与 `totalProgress|` 点击刻度尺，并以 `currentProgress|` 闭环纠偏；也支持直接卡在某片段 `start` / `end` 边缘
- **编辑顶栏**：`MainWindowTitleBarExportBtn`、`editor.undo`、`editor.redo`
- **突发弹窗自动清理**：`版本更新`、`数据图表`、VIP/会员/更新/公告类浮窗在进入编辑器操作前自动后台关闭（优先点 `automationcloseBtn`/`automationcancel`/`暂不更新`/`稍后再说`，否则发 `escape`）
- **导出弹窗（`导出-<草稿名>`）**：`ExportSharpnessInput`（`480P / 720P / 1080P / 2K / 4K / 原始`）、`FrameRateInput`（`24 / 25 / 29.97 / 30 / 50 / 59.94 / 60 / 120`）、`ExportFormatInput`、`ExportbitRateInput`、`ExportEncoderInput`、`ExportOkBtn`、`automationcancel`、完成态 `automationcloseBtn`
