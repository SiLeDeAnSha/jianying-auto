"""The offline footage review page template."""
from __future__ import annotations



DEFAULT_REVIEW_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>jianying-auto 通用选片评分控制台 · Gemini Decision 1</title>
<style>
  :root {
    --bg: #0f1115;
    --panel: #161920;
    --card: #1c2029;
    --border: #2a303f;
    --text: #e7ebf3;
    --muted: #8b95a7;
    --accent: #f59e0b;
    --tier-s: #f59e0b;
    --tier-a: #10b981;
    --tier-b: #3b82f6;
    --tier-c: #9ca3af;
    --tier-d: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 13px; line-height: 1.45;
  }
  header {
    position: sticky; top: 0; z-index: 20;
    background: rgba(15, 17, 21, 0.95); backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border); padding: 10px 18px;
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
  }
  .brand { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .brand h1 { margin: 0; font-size: 15px; font-weight: 700; }
  .brand .meta { color: var(--muted); font-size: 12px; }
  .server-controls { display: none; align-items: center; gap: 8px; flex-wrap: wrap; }
  .server-controls.active { display: flex; }
  .server-controls select {
    background: var(--card); border: 1px solid var(--border); color: var(--text);
    padding: 5px 10px; border-radius: 6px; font-size: 12px; max-width: 240px;
  }
  .preset-bar { display: flex; flex-wrap: wrap; gap: 6px; }
  .preset-btn {
    border: 1px solid var(--border); background: var(--panel); color: var(--text);
    padding: 5px 10px; border-radius: 7px; cursor: pointer; font-size: 12px; transition: all .15s;
  }
  .preset-btn:hover { border-color: var(--accent); }
  .preset-btn.active { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 600; }
  .job-banner {
    display: none; background: #182030; border-bottom: 1px solid #2c3f63;
    padding: 8px 18px; font-size: 12px; color: #bfdbfe;
    align-items: center; justify-content: space-between; gap: 12px;
  }
  .job-banner.active { display: flex; }
  .job-progress-wrap { flex: 1; max-width: 360px; background: #0d121d; height: 8px; border-radius: 4px; overflow: hidden; }
  .job-progress-bar { height: 100%; background: var(--accent); transition: width .3s; }
  .layout { display: grid; grid-template-columns: 280px 1fr; min-height: calc(100vh - 56px); }
  aside {
    background: var(--panel); border-right: 1px solid var(--border);
    padding: 15px; overflow-y: auto; max-height: calc(100vh - 56px);
    position: sticky; top: 56px;
  }
  aside h2 { margin: 0 0 8px 0; font-size: 13px; color: var(--accent); letter-spacing: 0.4px; }
  .preset-desc { color: var(--muted); font-size: 12px; margin-bottom: 14px; }
  .slider-group { margin-bottom: 16px; }
  .slider-group h3 { margin: 0 0 8px 0; font-size: 12px; color: var(--muted); border-bottom: 1px solid var(--border); padding-bottom: 4px; }
  .slider-row { margin-bottom: 8px; }
  .slider-head { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 2px; }
  .slider-head span:last-child { font-variant-numeric: tabular-nums; color: var(--accent); }
  input[type=range] { width: 100%; accent-color: var(--accent); cursor: pointer; }
  .aside-actions { display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
  .btn {
    border: 1px solid var(--border); background: var(--card); color: var(--text);
    padding: 6px 10px; border-radius: 6px; cursor: pointer; font-size: 12px;
  }
  .btn:hover { border-color: var(--accent); }
  .btn.primary { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 600; }
  main { padding: 16px 20px 96px; }
  .stats-row { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; align-items: center; }
  .stat-pill {
    background: var(--panel); border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 12px; font-size: 12px; display: flex; align-items: center; gap: 6px;
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; align-items: center; }
  .toolbar select, .toolbar input[type=text] {
    background: var(--panel); border: 1px solid var(--border); color: var(--text);
    padding: 6px 9px; border-radius: 6px; font-size: 12px;
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 14px; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    overflow: hidden; display: flex; flex-direction: column;
  }
  .card:hover { border-color: #465066; }
  .card.selected { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
  .thumb-wrap { position: relative; background: #08090c; aspect-ratio: 16 / 9; overflow: hidden; cursor: pointer; }
  .thumb-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .play-overlay {
    position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
    background: rgba(0,0,0,0.18); opacity: 0; transition: opacity .15s;
  }
  .thumb-wrap:hover .play-overlay { opacity: 1; }
  .play-circle {
    width: 46px; height: 46px; border-radius: 50%; background: rgba(15,17,21,0.82);
    border: 2px solid var(--accent); color: #fff; font-size: 18px;
    display: flex; align-items: center; justify-content: center; padding-left: 3px;
  }
  .tier-badge {
    position: absolute; top: 8px; left: 8px; z-index: 2;
    padding: 3px 8px; border-radius: 6px; font-weight: 700; font-size: 12px; color: #111;
    font-variant-numeric: tabular-nums;
  }
  .tier-S { background: var(--tier-s); }
  .tier-A { background: var(--tier-a); }
  .tier-B { background: var(--tier-b); color: #fff; }
  .tier-C { background: var(--tier-c); }
  .tier-D { background: var(--tier-d); color: #fff; }
  .dur-badge {
    position: absolute; bottom: 8px; right: 8px; z-index: 2;
    background: rgba(0,0,0,0.75); color: #fff; padding: 2px 6px; border-radius: 4px;
    font-size: 11px; font-variant-numeric: tabular-nums;
  }
  .pick-box { position: absolute; top: 8px; right: 8px; z-index: 3; width: 20px; height: 20px; accent-color: var(--accent); cursor: pointer; }
  .card-body { padding: 10px 12px 12px; display: flex; flex-direction: column; gap: 7px; flex: 1; }
  .filename { font-weight: 600; font-size: 13px; word-break: break-all; display: flex; justify-content: space-between; gap: 6px; }
  .tags { display: flex; flex-wrap: wrap; gap: 5px; }
  .tag { font-size: 11px; padding: 2px 6px; border-radius: 4px; background: #252b38; color: #cbd5e1; }
  .tag.warn { background: rgba(239, 68, 68, 0.2); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.4); }
  .tag.good { background: rgba(16, 185, 129, 0.16); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.35); }
  .mini-bars { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; font-size: 11px; color: var(--muted); }
  .mini-metric { background: #141820; border-radius: 5px; padding: 4px 6px; text-align: center; }
  .mini-metric b { display: block; color: var(--text); font-size: 12px; font-variant-numeric: tabular-nums; }
  .card-footer-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-top: auto; }
  .details-toggle { font-size: 11px; color: var(--muted); cursor: pointer; user-select: none; }
  .details-toggle:hover { color: var(--accent); }
  .detail-panel { display: none; border-top: 1px solid var(--border); padding-top: 8px; font-size: 11px; }
  .detail-panel.open { display: block; }
  .prob-row { display: grid; grid-template-columns: 115px 1fr 48px; align-items: center; gap: 6px; margin-bottom: 4px; }
  .prob-bar-bg { background: #101319; height: 6px; border-radius: 3px; overflow: hidden; }
  .prob-bar-fill { height: 100%; background: var(--accent); }
  .prob-bar-fill.danger { background: var(--tier-d); }
  .floating-bar {
    position: fixed; bottom: 16px; right: 20px; left: 300px;
    background: rgba(22, 25, 32, 0.96); border: 1px solid var(--accent);
    border-radius: 10px; padding: 10px 14px; display: flex; flex-wrap: wrap;
    gap: 10px; align-items: center; justify-content: space-between;
    box-shadow: 0 10px 30px rgba(0,0,0,0.5); z-index: 30;
  }
  .modal-backdrop {
    display: none; position: fixed; inset: 0; z-index: 60;
    background: rgba(5, 7, 10, 0.86); backdrop-filter: blur(6px);
    align-items: center; justify-content: center; padding: 20px;
  }
  .modal-backdrop.open { display: flex; }
  .player-dialog {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    width: min(1140px, 96vw); max-height: 92vh; overflow: hidden;
    display: grid; grid-template-columns: 1fr 320px;
    box-shadow: 0 24px 60px rgba(0,0,0,0.7);
  }
  .player-left { background: #050608; display: flex; flex-direction: column; }
  .player-topbar {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 10px 14px; background: #11141b; border-bottom: 1px solid var(--border);
  }
  .player-video-wrap { flex: 1; display: flex; align-items: center; justify-content: center; background: #000; min-height: 360px; }
  .player-video-wrap video { width: 100%; max-height: 70vh; background: #000; outline: none; }
  .player-controls-bar {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 10px 14px; background: #11141b; border-top: 1px solid var(--border); flex-wrap: wrap;
  }
  .player-right {
    padding: 14px; overflow-y: auto; max-height: 92vh; border-left: 1px solid var(--border);
    display: flex; flex-direction: column; gap: 10px;
  }
  .scan-dialog {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    width: min(520px, 94vw); padding: 18px; display: flex; flex-direction: column; gap: 12px;
  }
  .form-row { display: flex; flex-direction: column; gap: 5px; }
  .form-row label { font-size: 12px; color: var(--muted); }
  .form-row input, .form-row select {
    background: var(--bg); border: 1px solid var(--border); color: var(--text);
    padding: 8px 10px; border-radius: 6px; font-size: 13px;
  }
  .toast {
    position: fixed; top: 68px; right: 20px; background: #10b981; color: #06281e;
    padding: 8px 14px; border-radius: 7px; font-weight: 600; display: none; z-index: 80;
  }
  @media (max-width: 960px) {
    .layout { grid-template-columns: 1fr; }
    aside { position: static; max-height: none; border-right: none; border-bottom: 1px solid var(--border); }
    .floating-bar { left: 16px; right: 16px; }
    .player-dialog { grid-template-columns: 1fr; max-height: 95vh; overflow-y: auto; }
    .player-right { border-left: none; border-top: 1px solid var(--border); max-height: none; }
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>jianying-auto 选片控制台</h1>
    <div class="server-controls" id="serverControls">
      <select id="runSelect" title="切换已审核项目"></select>
      <button class="btn primary" id="openScanModalBtn">+ 扫描新目录</button>
      <button class="btn" id="refreshRunBtn">刷新</button>
    </div>
    <span class="meta" id="headerMeta"></span>
  </div>
  <div class="preset-bar" id="presetBar"></div>
</header>

<div class="job-banner" id="jobBanner">
  <span id="jobText">正在扫描...</span>
  <div class="job-progress-wrap"><div class="job-progress-bar" id="jobBar" style="width:0%"></div></div>
</div>

<div class="layout">
  <aside>
    <h2>权重调音台（0 成本实时重排）</h2>
    <div class="preset-desc" id="presetDesc"></div>
    <div class="slider-group">
      <h3>正向权重（决定偏好）</h3>
      <div id="posSliders"></div>
    </div>
    <div class="slider-group">
      <h3>缺陷扣分（决定容忍度）</h3>
      <div id="penSliders"></div>
    </div>
    <div class="aside-actions">
      <button class="btn" id="resetPresetBtn">重置当前预设</button>
      <button class="btn" id="exportPresetBtn">复制预设 JSON</button>
    </div>
  </aside>

  <main>
    <div class="stats-row" id="statsRow"></div>
    <div class="toolbar">
      <select id="tierFilter">
        <option value="">全部评级</option>
        <option value="S">仅 S 级</option>
        <option value="A">仅 A 级</option>
        <option value="B">仅 B 级</option>
        <option value="C">仅 C 级</option>
        <option value="D">仅 D 级（待复核）</option>
        <option value="conflict">清理与题材评分冲突</option>
        <option value="missing">原片路径失效</option>
      </select>
      <select id="roleFilter"><option value="">全部主体</option></select>
      <select id="scaleFilter"><option value="">全部景别</option></select>
      <select id="motionFilter"><option value="">全部运镜</option></select>
      <select id="sortBy">
        <option value="score">按综合分降序</option>
        <option value="energy">按动态张力降序</option>
        <option value="aesthetics">按构图质感降序</option>
        <option value="hook">按片头钩子降序</option>
        <option value="duration">按时长降序</option>
        <option value="file">按文件名</option>
      </select>
      <input type="text" id="searchInput" placeholder="搜索文件名/标签..." />
      <label style="display:flex;align-items:center;gap:4px;cursor:pointer;">
        <input type="checkbox" id="onlySelected" /> 只看已勾选
      </label>
      <button class="btn" id="selectTopBtn">勾选全部 S/A 级</button>
      <button class="btn" id="clearSelectBtn">清空勾选</button>
    </div>
    <div class="grid" id="grid"></div>
  </main>
</div>

<div class="floating-bar">
  <div id="selectionInfo">已勾选 <b>0</b> 条素材</div>
  <div style="display:flex;gap:8px;flex-wrap:wrap;">
    <button class="btn" id="exportUpdatesBtn">导出 catalog updates.json</button>
    <button class="btn" id="copyPathsBtn">复制路径列表</button>
    <button class="btn" id="exportCsvBtn">导出筛选 CSV</button>
    <button class="btn primary" id="copySymlinkBtn">复制一键软链命令（导入剪映）</button>
  </div>
</div>

<div class="modal-backdrop" id="playerModal">
  <div class="player-dialog">
    <div class="player-left">
      <div class="player-topbar">
        <div style="display:flex;align-items:center;gap:8px;min-width:0;">
          <span class="tier-badge" id="modalTier" style="position:static;"></span>
          <b id="modalTitle" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></b>
        </div>
        <div style="display:flex;gap:6px;align-items:center;">
          <button class="btn" id="modeOrigBtn">高清原片</button>
          <button class="btn" id="modeProxyBtn">轻量代理(H.264)</button>
          <button class="btn" id="closePlayerBtn">关闭 (Esc)</button>
        </div>
      </div>
      <div class="player-video-wrap">
        <video id="modalVideo" controls playsinline preload="metadata"></video>
      </div>
      <div class="player-controls-bar">
        <div style="display:flex;gap:8px;">
          <button class="btn" id="prevClipBtn">← 上一条</button>
          <button class="btn" id="nextClipBtn">下一条 →</button>
        </div>
        <span id="modalHint" style="color:var(--muted);font-size:12px;">快捷键：Space 播放/暂停 · ←/→ 切镜头 · P 勾选 · Esc 关闭</span>
        <button class="btn primary" id="modalPickBtn">勾选素材 (P)</button>
      </div>
    </div>
    <div class="player-right">
      <div id="modalTags" class="tags"></div>
      <div id="modalMiniBars" class="mini-bars"></div>
      <div id="modalScoreFormula" style="font-size:12px;color:var(--muted);"></div>
      <div id="modalDetails"></div>
    </div>
  </div>
</div>

<div class="modal-backdrop" id="scanModal">
  <div class="scan-dialog">
    <h2 style="margin:0;font-size:15px;color:var(--accent);">扫描新素材目录（Gemini Decision 1）</h2>
    <div class="form-row">
      <label>本地视频文件夹路径</label>
      <div style="display:flex;gap:8px;">
        <input type="text" id="scanDirInput" placeholder="/Users/你的用户名/Desktop/素材目录" style="flex:1;" />
        <button class="btn" id="pickFolderBtn">选择文件夹…</button>
      </div>
    </div>
    <div class="form-row">
      <label>项目名称（留空则使用文件夹名）</label>
      <input type="text" id="scanNameInput" placeholder="可选，例如：飞盘_1209" />
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
      <div class="form-row">
        <label>默认权重预设</label>
        <select id="scanPresetSelect"></select>
      </div>
      <div class="form-row">
        <label>并发线程数</label>
        <select id="scanWorkersSelect">
          <option value="4">4 并发</option>
          <option value="6" selected>6 并发（推荐）</option>
          <option value="8">8 并发</option>
        </select>
      </div>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:6px;">
      <button class="btn" id="cancelScanBtn">取消</button>
      <button class="btn primary" id="startScanBtn">开始审核</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
let DATA = __EMBEDDED_DATA__;
let RUBRIC = DATA.rubric;
let QMETA = RUBRIC.questions;
const IS_SERVER = location.protocol === 'http:' || location.protocol === 'https:';

let currentRunName = DATA.run_name || '';
let activePreset = DATA.default_preset || Object.keys(RUBRIC.presets)[0];
let workingWeights = {};
let workingPenalties = {};
let workingBonuses = {};
const selectedIds = new Set();

let modalFilteredList = [];
let modalIndex = -1;
let modalVideoMode = 'orig';

function deepClone(obj) { return JSON.parse(JSON.stringify(obj)); }

function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = 'none'; }, 2600);
}

function loadPreset(name) {
  activePreset = RUBRIC.presets[name] ? name : Object.keys(RUBRIC.presets)[0];
  const p = RUBRIC.presets[activePreset];
  workingWeights = deepClone(p.weights || {});
  workingPenalties = deepClone(p.penalties || {});
  workingBonuses = deepClone(p.bonuses || {});
  renderPresetBar();
  renderSliders();
  renderAll();
}

function stretchScore(score15) {
  const st = RUBRIC.score_stretch || { min_1_5: 1.6, max_1_5: 4.0 };
  const lo = Number(st.min_1_5 || 1.6);
  const hi = Number(st.max_1_5 || 4.0);
  if (hi <= lo) return Math.max(0, Math.min(1, (score15 - 1) / 4));
  return Math.max(0, Math.min(1, (score15 - lo) / (hi - lo)));
}

function scoreItem(item, presetName = activePreset, settings = null) {
  const weights = settings ? settings.weights || {} : workingWeights;
  const bonuses = settings ? settings.bonuses || {} : workingBonuses;
  const penalties = settings ? settings.penalties || {} : workingPenalties;
  const ans = item.answers || {};
  const wSum = Object.values(weights).reduce((s, v) => s + Math.max(0, Number(v)), 0);
  let posRaw = 0;
  for (const [qid, w] of Object.entries(weights)) {
    const wf = Math.max(0, Number(w));
    if (!wf || !ans[qid]) continue;
    const a = ans[qid];
    const val = a.type === 'score' ? stretchScore(Number(a.score_1_5 || 1.0)) : (a.type === 'noul' ? Number(a.noul || 0) : 0);
    posRaw += wf * val;
  }
  const baseScore = wSum > 0 ? (posRaw / wSum) * 100 : 50;

  let bonusTotal = 0;
  for (const [qid, cmap] of Object.entries(bonuses)) {
    const a = ans[qid];
    if (a && a.type === 'choice' && cmap[a.choice] !== undefined) bonusTotal += Number(cmap[a.choice]);
  }

  const role = (ans.subject_role || {}).choice || '';
  const tags = (item.tags || []).join(' ');
  const detailPreset = ['qc_cleanup', 'broll_clean'].includes(presetName) && role !== 'unusable_misc';
  const screen = detailPreset && (role === 'text_signage' || /屏幕|screen/i.test(tags));
  const detail = detailPreset && (screen || role === 'object_detail' || /静物|细节特写|教材|书本|手作|屏幕|book|textbook|handcraft|screen/i.test(tags));
  let penaltyTotal = 0;
  for (const [qid, pw] of Object.entries(penalties)) {
    const pwf = Number(pw) * (detail && qid === 'is_accidental_dead' ? 0.2 : 1);
    if (pwf <= 0 || !ans[qid]) continue;
    const prob = Number(ans[qid].noul || 0);
    const onset = screen && qid === 'bad_exposure' ? 0.40 : 0.25;
    if (prob > onset) penaltyTotal += pwf * ((prob - onset) / (1 - onset));
  }

  const durRules = RUBRIC.duration_rules || {};
  const dur = Number(item.duration_sec || 0);
  if (dur > 0 && durRules.very_short_sec && dur < Number(durRules.very_short_sec)) {
    penaltyTotal += Number(durRules.very_short_penalty || 0);
  } else if (dur > 0 && durRules.short_sec && dur < Number(durRules.short_sec)) {
    penaltyTotal += Number(durRules.short_penalty || 0);
  }

  let finalScore = Math.max(0, Math.min(100, Math.round((baseScore + bonusTotal - penaltyTotal) * 10) / 10));
  const vetoReasons = [];
  for (const [qid, thresh] of Object.entries(RUBRIC.hard_veto || {})) {
    const a = ans[qid];
    if (a && a.type === 'noul' && Number(a.noul) >= Number(thresh)) {
      vetoReasons.push(`${(QMETA[qid] && QMETA[qid].label_zh) || qid}(${a.noul.toFixed(2)})`);
    }
  }

  const th = RUBRIC.tier_thresholds || { S: 74, A: 58, B: 42, C: 26 };
  const limits = {is_accidental_dead: .66, is_out_of_focus: .60, is_shaky: .65,
                  bad_exposure: .70, has_obstruction_flaw: .65, has_privacy_leak: .55};
  const detailReview = !vetoReasons.length && detail && finalScore < th.C && dur >= 2 &&
    Number((ans.visual_aesthetics || {}).score_1_5 || 0) >= 2.4 &&
    Object.entries(limits).every(([q, limit]) => ans[q] && Number(ans[q].noul ?? 1) < limit);
  if (detailReview) finalScore = th.C;
  let tier = 'D';
  if (vetoReasons.length) { tier = 'D'; finalScore = Math.min(finalScore, 24.0); }
  else if (finalScore >= th.S) tier = 'S';
  else if (finalScore >= th.A) tier = 'A';
  else if (finalScore >= th.B) tier = 'B';
  else if (finalScore >= th.C) tier = 'C';

  const conflict = !settings && presetName === 'qc_cleanup' && tier === 'D' &&
    ['event_recap', 'promo_hype'].some(k => RUBRIC.presets[k] &&
      ['S','A','B'].includes(scoreItem(item,k,RUBRIC.presets[k]).tier));
  return { score_100: finalScore, tier, conflict, baseScore, bonusTotal, penaltyTotal, vetoReasons, detailReview };
}

function choiceLabel(item, qid) {
  const a = (item.answers || {})[qid];
  if (!a) return '-';
  const map = (QMETA[qid] && QMETA[qid].labels_zh) || {};
  return map[a.choice] || a.choice;
}

function thumbSrc(item) {
  if (IS_SERVER && currentRunName) {
    const base = (item.thumb_rel || '').split('/').pop();
    return `/thumbs/${encodeURIComponent(currentRunName)}/${encodeURIComponent(base)}`;
  }
  return item.thumb_rel;
}

function videoUrl(item, mode) {
  if (IS_SERVER && currentRunName) {
    return `/api/video?run=${encodeURIComponent(currentRunName)}&clip_id=${encodeURIComponent(item.clip_id)}&mode=${mode}`;
  }
  const p = mode === 'proxy' ? item.proxy_path : item.abs_path;
  return 'file://' + encodeURI(p);
}

function renderPresetBar() {
  const bar = document.getElementById('presetBar');
  bar.innerHTML = '';
  for (const [k, p] of Object.entries(RUBRIC.presets)) {
    const btn = document.createElement('button');
    btn.className = 'preset-btn' + (k === activePreset ? ' active' : '');
    btn.textContent = p.name_zh;
    btn.onclick = () => loadPreset(k);
    bar.appendChild(btn);
  }
  document.getElementById('presetDesc').textContent = (RUBRIC.presets[activePreset] || {}).description || '';
}

function renderSliders() {
  const posWrap = document.getElementById('posSliders');
  const penWrap = document.getElementById('penSliders');
  posWrap.innerHTML = '';
  penWrap.innerHTML = '';
  const makeSlider = (container, obj, qid, maxVal) => {
    const row = document.createElement('div');
    row.className = 'slider-row';
    const label = (QMETA[qid] && QMETA[qid].label_zh) || qid;
    row.innerHTML = `<div class="slider-head"><span>${label}</span><span class="val">${obj[qid]}</span></div>
      <input type="range" min="0" max="${maxVal}" step="1" value="${obj[qid]}" />`;
    const input = row.querySelector('input');
    const valSpan = row.querySelector('.val');
    input.oninput = () => { obj[qid] = Number(input.value); valSpan.textContent = input.value; renderAll(); };
    container.appendChild(row);
  };
  for (const qid of Object.keys(workingWeights)) makeSlider(posWrap, workingWeights, qid, 60);
  for (const qid of Object.keys(workingPenalties)) makeSlider(penWrap, workingPenalties, qid, 60);
}

function populateFilters() {
  const fill = (selId, qid, firstLabel) => {
    const sel = document.getElementById(selId);
    sel.innerHTML = `<option value="">${firstLabel}</option>`;
    const map = (QMETA[qid] && QMETA[qid].labels_zh) || {};
    for (const [k, v] of Object.entries(map)) {
      const opt = document.createElement('option');
      opt.value = k; opt.textContent = v; sel.appendChild(opt);
    }
  };
  fill('roleFilter', 'subject_role', '全部主体');
  fill('scaleFilter', 'shot_scale', '全部景别');
  fill('motionFilter', 'camera_motion', '全部运镜');
  const sp = document.getElementById('scanPresetSelect');
  sp.innerHTML = '';
  for (const [k, p] of Object.entries(RUBRIC.presets)) {
    const opt = document.createElement('option');
    opt.value = k; opt.textContent = p.name_zh;
    if (k === activePreset) opt.selected = true;
    sp.appendChild(opt);
  }
}

function getFilteredScored() {
  const tierF = document.getElementById('tierFilter').value;
  const roleF = document.getElementById('roleFilter').value;
  const scaleF = document.getElementById('scaleFilter').value;
  const motionF = document.getElementById('motionFilter').value;
  const q = document.getElementById('searchInput').value.trim().toLowerCase();
  const onlySel = document.getElementById('onlySelected').checked;
  const sortBy = document.getElementById('sortBy').value;

  const list = (DATA.items || []).map(item => ({ item, sc: scoreItem(item) }));
  const filtered = list.filter(({ item, sc }) => {
    if (tierF === 'conflict' ? !sc.conflict : tierF === 'missing' ? !item.source_missing :
        tierF && sc.tier !== tierF) return false;
    if (roleF && (item.answers.subject_role || {}).choice !== roleF) return false;
    if (scaleF && (item.answers.shot_scale || {}).choice !== scaleF) return false;
    if (motionF && (item.answers.camera_motion || {}).choice !== motionF) return false;
    if (onlySel && !selectedIds.has(item.clip_id)) return false;
    if (q) {
      const hay = `${item.file} ${item.segment_label} ${choiceLabel(item,'subject_role')} ${choiceLabel(item,'shot_scale')} ${choiceLabel(item,'camera_motion')}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  filtered.sort((a, b) => {
    if (sortBy === 'energy') return ((b.item.answers.action_energy||{}).score_1_5||0) - ((a.item.answers.action_energy||{}).score_1_5||0);
    if (sortBy === 'aesthetics') return ((b.item.answers.visual_aesthetics||{}).score_1_5||0) - ((a.item.answers.visual_aesthetics||{}).score_1_5||0);
    if (sortBy === 'hook') return ((b.item.answers.hook_potential||{}).score_1_5||0) - ((a.item.answers.hook_potential||{}).score_1_5||0);
    if (sortBy === 'duration') return b.item.duration_sec - a.item.duration_sec;
    if (sortBy === 'file') return a.item.clip_id.localeCompare(b.item.clip_id);
    return b.sc.score_100 - a.sc.score_100;
  });
  return { all: list, filtered };
}

function buildDetailRowsHtml(item) {
  const ans = item.answers || {};
  return Object.entries(QMETA).map(([qid, meta]) => {
    const a = ans[qid];
    if (!a) return '';
    let pct = 0, valText = '', danger = false;
    if (a.type === 'noul') {
      pct = Math.round(a.noul * 100);
      valText = `${pct}%`;
      danger = meta.group === 'technical_gate' || qid === 'speech_has_ng' || qid === 'has_privacy_leak';
    } else if (a.type === 'score') {
      pct = Math.round(stretchScore(a.score_1_5) * 100);
      valText = `${a.score_1_5}/5`;
    } else {
      pct = Math.round(a.confidence * 100);
      valText = (meta.labels_zh && meta.labels_zh[a.choice]) || a.choice;
    }
    return `<div class="prob-row"><span>${meta.label_zh || qid}</span><div class="prob-bar-bg"><div class="prob-bar-fill ${danger ? 'danger' : ''}" style="width:${pct}%"></div></div><span style="text-align:right">${valText}</span></div>`;
  }).join('');
}

function buildBadgesHtml(item, sc) {
  const ans = item.answers || {};
  const warns = [], goods = [];
  for (const [k, label] of [['is_out_of_focus','虚焦'],['is_shaky','抖动'],['bad_exposure','曝光差'],['has_obstruction_flaw','遮挡/穿帮'],['speech_has_ng','口播NG'],['has_privacy_leak','隐私露出']]) {
    const p = (ans[k] || {}).noul || 0;
    if (p >= 0.45) warns.push(`${label} ${Math.round(p*100)}%`);
  }
  for (const [k, label] of [['has_usable_speech','有效人声'],['has_establishing_info','背景交代'],['has_atmosphere_audio','现场氛围']]) {
    const p = (ans[k] || {}).noul || 0;
    if (p >= 0.60) goods.push(`${label} ${Math.round(p*100)}%`);
  }
  return `
    <span class="tag">${choiceLabel(item, 'subject_role')}</span>
    ${sc.detailReview ? '<span class="tag">静物保留复看</span>' : ''}
    ${item.can_slowmo ? '<span class="tag">可升格</span>' : ''}
    <span class="tag">${choiceLabel(item, 'shot_scale')}</span>
    <span class="tag">${choiceLabel(item, 'camera_motion')}</span>
    <span class="tag">${choiceLabel(item, 'lighting_env')}</span>
    ${goods.map(g => `<span class="tag good">${g}</span>`).join('')}
    ${warns.map(w => `<span class="tag warn">${w}</span>`).join('')}
  `;
}

function openPlayerAt(idx, list) {
  modalFilteredList = list;
  if (idx < 0 || idx >= modalFilteredList.length) return;
  modalIndex = idx;
  const { item, sc } = modalFilteredList[idx];
  const ans = item.answers || {};
  document.getElementById('playerModal').classList.add('open');

  const tierEl = document.getElementById('modalTier');
  tierEl.className = `tier-badge tier-${sc.tier}`;
  tierEl.textContent = `${sc.tier} · ${sc.score_100.toFixed(1)}`;
  document.getElementById('modalTitle').textContent = `${item.file}${item.segment_label ? ' [' + item.segment_label + ']' : ''} (${item.duration_sec}s · ${item.size_mb}MB)`;
  document.getElementById('modalTags').innerHTML = buildBadgesHtml(item, sc);
  document.getElementById('modalMiniBars').innerHTML = `
    <div class="mini-metric">质感<b>${(ans.visual_aesthetics||{}).score_1_5||'-'}</b></div>
    <div class="mini-metric">张力<b>${(ans.action_energy||{}).score_1_5||'-'}</b></div>
    <div class="mini-metric">钩子<b>${(ans.hook_potential||{}).score_1_5||'-'}</b></div>
    <div class="mini-metric">可用<b>${(ans.overall_usability||{}).score_1_5||'-'}</b></div>
  `;
  document.getElementById('modalScoreFormula').textContent =
    `基础分 ${sc.baseScore.toFixed(1)} + 奖励 ${sc.bonusTotal.toFixed(1)} - 扣分 ${sc.penaltyTotal.toFixed(1)} · 序号 ${idx + 1}/${modalFilteredList.length}`;
  document.getElementById('modalDetails').innerHTML = buildDetailRowsHtml(item);
  updateModalPickBtn();
  loadModalVideo(item, modalVideoMode);
}

function updateModalPickBtn() {
  if (modalIndex < 0 || !modalFilteredList[modalIndex]) return;
  const cid = modalFilteredList[modalIndex].item.clip_id;
  const btn = document.getElementById('modalPickBtn');
  const picked = selectedIds.has(cid);
  btn.textContent = picked ? '✓ 已勾选（点击取消）' : '勾选素材 (P)';
  btn.className = picked ? 'btn' : 'btn primary';
}

function loadModalVideo(item, mode) {
  modalVideoMode = mode;
  document.getElementById('modeOrigBtn').className = mode === 'orig' ? 'btn primary' : 'btn';
  document.getElementById('modeProxyBtn').className = mode === 'proxy' ? 'btn primary' : 'btn';
  const vid = document.getElementById('modalVideo');
  vid.onerror = () => {
    if (modalVideoMode === 'orig') {
      showToast('原片编码（如 10-bit HEVC）当前浏览器无法直解，已自动切换为 H.264 轻量代理播放');
      loadModalVideo(item, 'proxy');
    } else {
      showToast('这段的精确代理不可用，请切回原片或重新生成代理');
    }
  };
  if (mode === 'proxy' && !item.proxy_path) {
    vid.removeAttribute('src');
    vid.load();
    showToast('这段没有精确代理，请切回原片或重新生成代理');
    return;
  }
  vid.src = videoUrl(item, mode);
  if (item.start_sec && mode === 'orig') {
    vid.onloadedmetadata = () => { vid.currentTime = Number(item.start_sec); vid.play().catch(()=>{}); };
  } else {
    vid.onloadedmetadata = () => { vid.play().catch(()=>{}); };
  }
}

function closePlayer() {
  const vid = document.getElementById('modalVideo');
  vid.pause();
  vid.removeAttribute('src');
  vid.load();
  document.getElementById('playerModal').classList.remove('open');
  modalIndex = -1;
}

function renderAll() {
  const { all, filtered } = getFilteredScored();
  const counts = { S: 0, A: 0, B: 0, C: 0, D: 0 };
  let totalCost = 0;
  for (const { item, sc } of all) {
    counts[sc.tier] = (counts[sc.tier] || 0) + 1;
    totalCost += Number(item.est_cost_usd || 0);
  }
  document.getElementById('headerMeta').textContent =
    `${DATA.source_dir || '暂无项目'} · 共 ${all.length} 条片段 · API 成本 $${totalCost.toFixed(5)}`;

  document.getElementById('statsRow').innerHTML = `
    <div class="stat-pill"><span class="dot" style="background:var(--tier-s)"></span>S 高光: <b>${counts.S}</b></div>
    <div class="stat-pill"><span class="dot" style="background:var(--tier-a)"></span>A 优质: <b>${counts.A}</b></div>
    <div class="stat-pill"><span class="dot" style="background:var(--tier-b)"></span>B 可用: <b>${counts.B}</b></div>
    <div class="stat-pill"><span class="dot" style="background:var(--tier-c)"></span>C 备选: <b>${counts.C}</b></div>
    <div class="stat-pill"><span class="dot" style="background:var(--tier-d)"></span>D 待复核 <b>${counts.D}</b> · 评分冲突 <b>${all.filter(x => x.sc.conflict).length}</b></div>
    <div class="stat-pill">当前展示: <b>${filtered.length}</b> / ${all.length}</div>
  `;

  const grid = document.getElementById('grid');
  grid.innerHTML = '';
  if (!filtered.length) {
    grid.innerHTML = `<div style="grid-column:1/-1;color:var(--muted);padding:40px;text-align:center;">暂无匹配素材。${IS_SERVER ? '点击顶部「+ 扫描新目录」开始审核。' : ''}</div>`;
  }

  filtered.forEach(({ item, sc }, idx) => {
    const ans = item.answers || {};
    const card = document.createElement('div');
    card.className = 'card' + (selectedIds.has(item.clip_id) ? ' selected' : '');
    card.innerHTML = `
      <div class="thumb-wrap" title="点击预览播放视频">
        <img src="${thumbSrc(item)}" loading="lazy" alt="${item.file}" />
        <div class="play-overlay"><div class="play-circle">▶</div></div>
        <span class="tier-badge tier-${sc.tier}">${sc.tier} · ${sc.score_100.toFixed(1)}</span>
        <span class="dur-badge">${item.segment_label ? item.segment_label + ' · ' : ''}${item.duration_sec}s</span>
        <input class="pick-box" type="checkbox" ${selectedIds.has(item.clip_id) ? 'checked' : ''} title="勾选素材" />
      </div>
      <div class="card-body">
        <div class="filename">
          <span>${item.file}</span>
          <span style="color:var(--muted);font-weight:400;font-size:11px;white-space:nowrap;">${item.size_mb}MB</span>
        </div>
        <div class="tags">${sc.conflict ? '<strong>题材评分高，保留复看</strong>' : ''}${item.source_missing ? '<strong>原片路径失效</strong>' : ''}${buildBadgesHtml(item, sc)}</div>
        <div class="mini-bars">
          <div class="mini-metric">质感<b>${(ans.visual_aesthetics||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">张力<b>${(ans.action_energy||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">钩子<b>${(ans.hook_potential||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">可用<b>${(ans.overall_usability||{}).score_1_5||'-'}</b></div>
        </div>
        <div class="card-footer-row">
          <span class="details-toggle">▸ 18 项明细（基础 ${sc.baseScore.toFixed(0)} + 奖 ${sc.bonusTotal.toFixed(0)} - 扣 ${sc.penaltyTotal.toFixed(0)}）</span>
          <button class="btn play-btn-sm" style="padding:3px 8px;font-size:11px;">▶ 预览</button>
        </div>
        <div class="detail-panel">${buildDetailRowsHtml(item)}</div>
      </div>
    `;
    const chk = card.querySelector('.pick-box');
    chk.onclick = (e) => {
      e.stopPropagation();
      if (selectedIds.has(item.clip_id)) selectedIds.delete(item.clip_id);
      else selectedIds.add(item.clip_id);
      renderAll();
    };
    card.querySelector('.thumb-wrap').onclick = () => openPlayerAt(idx, filtered);
    card.querySelector('.play-btn-sm').onclick = () => openPlayerAt(idx, filtered);
    const tog = card.querySelector('.details-toggle');
    const dp = card.querySelector('.detail-panel');
    tog.onclick = () => {
      const open = dp.classList.toggle('open');
      tog.textContent = (open ? '▾ 收起' : '▸ 18 项明细') + `（基础 ${sc.baseScore.toFixed(0)} + 奖 ${sc.bonusTotal.toFixed(0)} - 扣 ${sc.penaltyTotal.toFixed(0)}）`;
    };
    grid.appendChild(card);
  });
  document.getElementById('selectionInfo').innerHTML = `已勾选 <b>${selectedIds.size}</b> 条素材`;
}

document.getElementById('closePlayerBtn').onclick = closePlayer;
document.getElementById('playerModal').onclick = (e) => { if (e.target.id === 'playerModal') closePlayer(); };
document.getElementById('prevClipBtn').onclick = () => { if (modalIndex > 0) openPlayerAt(modalIndex - 1, modalFilteredList); };
document.getElementById('nextClipBtn').onclick = () => { if (modalIndex < modalFilteredList.length - 1) openPlayerAt(modalIndex + 1, modalFilteredList); };
document.getElementById('modeOrigBtn').onclick = () => { if (modalIndex >= 0) loadModalVideo(modalFilteredList[modalIndex].item, 'orig'); };
document.getElementById('modeProxyBtn').onclick = () => { if (modalIndex >= 0) loadModalVideo(modalFilteredList[modalIndex].item, 'proxy'); };
document.getElementById('modalPickBtn').onclick = () => {
  if (modalIndex < 0) return;
  const cid = modalFilteredList[modalIndex].item.clip_id;
  if (selectedIds.has(cid)) selectedIds.delete(cid); else selectedIds.add(cid);
  updateModalPickBtn();
  renderAll();
};
document.addEventListener('keydown', (e) => {
  if (!document.getElementById('playerModal').classList.contains('open')) return;
  if (e.key === 'Escape') closePlayer();
  else if (e.key === 'ArrowLeft' && modalIndex > 0) { e.preventDefault(); openPlayerAt(modalIndex - 1, modalFilteredList); }
  else if (e.key === 'ArrowRight' && modalIndex < modalFilteredList.length - 1) { e.preventDefault(); openPlayerAt(modalIndex + 1, modalFilteredList); }
  else if (e.key === ' ' && e.target.tagName !== 'BUTTON') {
    e.preventDefault();
    const v = document.getElementById('modalVideo');
    if (v.paused) v.play().catch(()=>{}); else v.pause();
  } else if (e.key.toLowerCase() === 'p') {
    document.getElementById('modalPickBtn').click();
  }
});

async function refreshRunsList(autoSelect) {
  if (!IS_SERVER) return;
  const resp = await fetch('/api/runs');
  const list = await resp.json();
  const sel = document.getElementById('runSelect');
  sel.innerHTML = '';
  if (!list.length) {
    sel.innerHTML = '<option value="">（尚无已扫描项目）</option>';
    return;
  }
  for (const r of list) {
    const opt = document.createElement('option');
    opt.value = r.name;
    opt.textContent = `${r.name} (${r.clip_count}条)`;
    if (r.name === (autoSelect || currentRunName)) opt.selected = true;
    sel.appendChild(opt);
  }
  if (!currentRunName && list.length) await switchRun(list[0].name);
}

async function switchRun(name) {
  if (!IS_SERVER || !name) return;
  const resp = await fetch(`/api/run?name=${encodeURIComponent(name)}`);
  if (!resp.ok) return showToast('加载项目失败');
  DATA = await resp.json();
  currentRunName = name;
  RUBRIC = DATA.rubric;
  QMETA = RUBRIC.questions;
  selectedIds.clear();
  populateFilters();
  loadPreset(DATA.default_preset || activePreset);
  const sel = document.getElementById('runSelect');
  if (sel.value !== name) sel.value = name;
}

let lastJobDoneCount = -1;
async function pollJobs() {
  if (!IS_SERVER) return;
  try {
    const resp = await fetch('/api/jobs');
    const jobs = await resp.json();
    const active = jobs.find(j => j.status === 'running') || jobs[0];
    const banner = document.getElementById('jobBanner');
    if (active && active.status === 'running') {
      banner.classList.add('active');
      const pct = active.total > 0 ? Math.round((active.done / active.total) * 100) : 0;
      document.getElementById('jobText').textContent =
        `正在审核 [${active.run_name}]：${active.done}/${active.total} (${pct}%) · 失败 ${active.failed} · ${active.last_file || '准备中...'}`;
      document.getElementById('jobBar').style.width = pct + '%';
      if (active.done !== lastJobDoneCount && active.done > 0) {
        lastJobDoneCount = active.done;
        await refreshRunsList(active.run_name);
        if (currentRunName === active.run_name || !currentRunName) await switchRun(active.run_name);
      }
    } else if (banner.classList.contains('active') && active) {
      banner.classList.remove('active');
      showToast(`项目 [${active.run_name}] 审核完成 (${active.done} 条)`);
      await refreshRunsList(active.run_name);
      await switchRun(active.run_name);
    }
  } catch (_) {}
}

if (IS_SERVER) {
  document.getElementById('serverControls').classList.add('active');
  document.getElementById('runSelect').onchange = (e) => switchRun(e.target.value);
  document.getElementById('refreshRunBtn').onclick = async () => { await refreshRunsList(currentRunName); if (currentRunName) await switchRun(currentRunName); showToast('已刷新'); };
  document.getElementById('openScanModalBtn').onclick = () => document.getElementById('scanModal').classList.add('open');
  document.getElementById('cancelScanBtn').onclick = () => document.getElementById('scanModal').classList.remove('open');
  document.getElementById('scanModal').onclick = (e) => { if (e.target.id === 'scanModal') document.getElementById('scanModal').classList.remove('open'); };
  document.getElementById('pickFolderBtn').onclick = async () => {
    const r = await fetch('/api/pick-folder', { method: 'POST' });
    const d = await r.json();
    if (d.ok && d.path) document.getElementById('scanDirInput').value = d.path;
    else if (d.error) showToast(d.error);
  };
  document.getElementById('startScanBtn').onclick = async () => {
    const dir = document.getElementById('scanDirInput').value.trim();
    if (!dir) return showToast('请先填写或选择本地文件夹路径');
    const body = {
      dir,
      run_name: document.getElementById('scanNameInput').value.trim(),
      preset: document.getElementById('scanPresetSelect').value,
      workers: Number(document.getElementById('scanWorkersSelect').value || 6),
    };
    const r = await fetch('/api/scan', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
    const d = await r.json();
    if (!d.ok) return showToast(d.error || '启动失败');
    document.getElementById('scanModal').classList.remove('open');
    currentRunName = d.run_name;
    lastJobDoneCount = -1;
    showToast(`已启动审核任务：${d.run_name}`);
    pollJobs();
  };
  refreshRunsList(currentRunName);
  setInterval(pollJobs, 2000);
}

function getSelectedItems() {
  const { all } = getFilteredScored();
  return all.filter(({ item }) => selectedIds.has(item.clip_id));
}
document.getElementById('resetPresetBtn').onclick = () => { loadPreset(activePreset); showToast('已重置当前预设权重'); };
document.getElementById('exportPresetBtn').onclick = async () => {
  const obj = { [activePreset + '_custom']: { name_zh: RUBRIC.presets[activePreset].name_zh + '（自定义）', weights: workingWeights, bonuses: workingBonuses, penalties: workingPenalties } };
  await navigator.clipboard.writeText(JSON.stringify(obj, null, 2));
  showToast('已复制自定义预设 JSON 到剪贴板');
};
document.getElementById('selectTopBtn').onclick = () => {
  const { filtered } = getFilteredScored();
  for (const { item, sc } of filtered) if (sc.tier === 'S' || sc.tier === 'A') selectedIds.add(item.clip_id);
  renderAll();
};
document.getElementById('clearSelectBtn').onclick = () => { selectedIds.clear(); renderAll(); };
document.getElementById('exportUpdatesBtn').onclick = () => {
  const { all } = getFilteredScored();
  const updates = all.map(({ item, sc }) => {
    const picked = selectedIds.size > 0 ? selectedIds.has(item.clip_id) : (sc.tier !== 'D');
    const qMap = { S: 5, A: 4, B: 3, C: 2, D: 1 };
    return {
      id: item.catalog_id || item.file,
      file: item.file,
      quality: qMap[sc.tier] || 3,
      exclude: !picked,
      exclude_reason: picked ? '' : (sc.vetoReasons.length ? sc.vetoReasons.join('; ') : `tier_${sc.tier}_unselected`)
    };
  });
  const blob = new Blob([JSON.stringify(updates, null, 2)], { type: 'application/json;charset=utf-8;' });
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = `catalog_updates_${activePreset}.json`; a.click();
  showToast('已导出 catalog_updates.json');
};
document.getElementById('copyPathsBtn').onclick = async () => {
  const list = getSelectedItems();
  if (!list.length) return showToast('请先勾选素材');
  if (list.some(x => x.item.source_missing)) return showToast('所选素材有失效路径，请先复核');
  const uniquePaths = [...new Set(list.map(x => x.item.abs_path))];
  await navigator.clipboard.writeText(uniquePaths.join('\n'));
  showToast(`已复制 ${uniquePaths.length} 个原片绝对路径`);
};
document.getElementById('copySymlinkBtn').onclick = async () => {
  const list = getSelectedItems();
  if (!list.length) return showToast('请先勾选素材');
  if (list.some(x => x.item.source_missing)) return showToast('所选素材有失效路径，请先复核');
  const uniquePaths = [...new Set(list.map(x => x.item.abs_path))];
  const targetDir = '~/Desktop/精选素材_导入剪映';
  const lines = [`mkdir -p ${targetDir}`];
  uniquePaths.forEach((p, idx) => {
    const safeName = `${String(idx + 1).padStart(3, '0')}_` + p.split('/').slice(-2).join('_');
    lines.push(`ln -sf "${p}" "${targetDir}/${safeName}"`);
  });
  await navigator.clipboard.writeText(lines.join('\n'));
  showToast(`已复制 ${uniquePaths.length} 条软链命令`);
};
document.getElementById('exportCsvBtn').onclick = () => {
  const { filtered } = getFilteredScored();
  const header = ['tier','score_100','file','segment','duration_sec','subject_role','shot_scale','camera_motion','abs_path','review_conflict','source_missing'];
  const rows = [header.join(',')];
  for (const { item, sc } of filtered) {
    rows.push([
      sc.tier, sc.score_100, `"${item.file}"`, `"${item.segment_label}"`, item.duration_sec,
      `"${choiceLabel(item,'subject_role')}"`, `"${choiceLabel(item,'shot_scale')}"`, `"${choiceLabel(item,'camera_motion')}"`,
      `"${item.abs_path}"`, Boolean(sc.conflict), Boolean(item.source_missing)
    ].join(','));
  }
  const blob = new Blob(['\ufeff' + rows.join('\n')], { type: 'text/csv;charset=utf-8;' });
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = `selected_${activePreset}.csv`; a.click();
};

for (const id of ['tierFilter','roleFilter','scaleFilter','motionFilter','sortBy','onlySelected']) {
  document.getElementById(id).onchange = renderAll;
}
document.getElementById('searchInput').oninput = renderAll;

populateFilters();
loadPreset(activePreset);
</script>
</body>
</html>"""
