import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';

const IS_HTTP_MODE = document.querySelector('meta[name="orbit-transport"]')?.content === 'http';
const API_TOKEN = document.querySelector('meta[name="orbit-api-token"]')?.content || '';
document.body.dataset.mode = IS_HTTP_MODE ? 'http' : 'mcp';
const app = IS_HTTP_MODE ? null : new App({ name: 'Antigravity Orbit · 三池监工台', version: '0.2.0' }, {});

async function callBackendTool(name, args = {}) {
  if (!IS_HTTP_MODE) return app.callServerTool({ name, arguments: args });

  const options = { cache: 'no-store', headers: { 'X-Orbit-Token': API_TOKEN } };
  let path;
  switch (name) {
    case 'get_snapshot':
      path = `/api/snapshot?force=${args.force_quota_refresh ? '1' : '0'}`;
      break;
    case 'get_context_health':
      path = '/api/context-health';
      break;
    case 'inspect_task':
      path = `/api/tasks/inspect?task_id=${encodeURIComponent(args.task_id || '')}`;
      break;
    case 'cleanup_task':
      path = '/api/tasks/cleanup';
      options.method = 'POST';
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify({ task_id: args.task_id, force: args.force ?? false });
      break;
    default:
      throw new Error(`未知工具 ${name}`);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(`HTTP ${response.status} ${error?.error || response.statusText}`);
  }
  const data = await response.json();
  return { structuredContent: data, isError: data?.ok === false || data?.cleanup?.ok === false };
}

function initWebTheme() {
  const button = document.getElementById('theme-toggle');
  let saved;
  try {
    saved = localStorage.getItem('orbit-theme');
  } catch { /* 浏览器可能禁用本地存储 */ }
  function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    button.textContent = theme === 'dark' ? '☀ 浅色' : '☾ 深色';
    button.title = theme === 'dark' ? '切换到浅色主题' : '切换到深色主题';
  }
  setTheme(saved === 'dark' || saved === 'light'
    ? saved : window.matchMedia?.('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  button.addEventListener('click', () => {
    const theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    setTheme(theme);
    try {
      localStorage.setItem('orbit-theme', theme);
    } catch { /* 当前页面仍可切换 */ }
  });
}

const state = {
  snapshot: null,
  loading: false,
  lastError: null,
  expandedDetails: new Map(), // task_id -> inspect result
  confirmCleanup: new Set(),  // task_id pending confirmation
  forceConfirmCleanup: new Set(), // task_id needing --force
  busyTasks: new Set(),
  selectedSessionId: '__auto__',
};

const POOL_META = [
  { key: 'gemini', title: 'Gemini', role: '中枢规划', color: '#3b82f6', activeKey: 'hub_running' },
  { key: 'codex', title: 'Codex Plus', role: '隔离执行', color: '#10b981', activeKey: 'executor_running' },
  { key: 'claude', title: 'Claude', role: '审美顾问', color: '#f59e0b', activeKey: 'advisor_running' },
];

const dom = {
  liveDot: document.getElementById('live-dot'),
  syncTime: document.getElementById('sync-time'),
  refreshBtn: document.getElementById('refresh-btn'),
  refreshLabel: document.getElementById('refresh-label'),
  orbitCanvas: document.getElementById('orbit-canvas'),
  orbitTooltip: document.getElementById('orbit-tooltip'),
  orbitLegend: document.getElementById('orbit-legend'),
  poolsGrid: document.getElementById('pools-grid'),
  adviceBar: document.getElementById('advice-bar'),
  adviceBadge: document.getElementById('advice-badge'),
  adviceText: document.getElementById('advice-text'),
  tasksCount: document.getElementById('tasks-count'),
  tasksList: document.getElementById('tasks-list'),
  inspector: document.getElementById('inspector'),
};

function escapeHtml(raw) {
  return String(raw ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function applyThemeContext(ctx) {
  if (!ctx) return;
  if (ctx.theme) {
    applyDocumentTheme(ctx.theme);
    document.documentElement.dataset.theme = ctx.theme;
  }
  if (ctx.styles && ctx.styles.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
}

function formatCountdown(iso) {
  if (!iso) return '未重置计时';
  const target = Date.parse(iso);
  if (Number.isNaN(target)) return '';
  const diffMs = target - Date.now();
  if (diffMs <= 0) return '即将刷新';
  const totalMin = Math.floor(diffMs / 60000);
  const days = Math.floor(totalMin / 1440);
  const hours = Math.floor((totalMin % 1440) / 60);
  const mins = totalMin % 60;
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${mins}m`;
  return `${mins}m`;
}

function formatLocalTime(iso) {
  if (!iso) return '--:--:--';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString('zh-CN', { hour12: false });
}

function formatFullDateTime(iso) {
  if (!iso) return '未知时间';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatLastModified(iso) {
  if (!iso) return '暂无记录';
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return String(iso);
  const d = new Date(ts);
  const pad = (n) => String(n).padStart(2, '0');
  const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const mmdd = `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 60) return `刚刚 · ${hhmm}`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}分钟前 · ${hhmm}`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}小时前 · ${hhmm}`;
  const days = Math.floor(diffSec / 86400);
  if (days === 1) return `昨天 ${hhmm}`;
  if (days < 7) return `${days}天前 · ${mmdd} ${hhmm}`;
  return `${mmdd} ${hhmm}`;
}

function formatCompactTokens(n) {
  const num = Number(n || 0);
  if (!Number.isFinite(num) || num <= 0) return '0';
  if (num >= 1000000) return `${(num / 1000000).toFixed(1)}M`;
  if (num >= 1000) return `${(num / 1000).toFixed(1)}K`;
  return String(Math.round(num));
}

function getOrbitTasksByPool(snapshot) {
  const raw = snapshot?.activity?.orbit_tasks;
  if (raw && typeof raw === 'object') {
    return {
      gemini: Array.isArray(raw.gemini) ? raw.gemini : [],
      codex: Array.isArray(raw.codex) ? raw.codex : [],
      claude: Array.isArray(raw.claude) ? raw.claude : [],
    };
  }
  const tasks = Array.isArray(snapshot?.tasks) ? snapshot.tasks : [];
  const codexFallback = tasks
    .filter((t) => t && t.status === 'active')
    .map((t) => ({
      id: `bridge:${t.task_id}`,
      task_id: t.task_id,
      name: t.repo_name ? `${t.task_id} · ${t.repo_name}` : String(t.task_id || ''),
      pool: 'codex',
      source: 'codex_bridge',
      mode: t.mode || 'code',
      rounds: Number(t.rounds || 0),
      cache_hit_pct: Number(t.cache_hit_pct || 0),
      updated_at: t.last_modified_at || t.updated_at || '',
    }));
  return { gemini: [], codex: codexFallback, claude: [] };
}

function getActiveTransfers(snapshot) {
  const raw = snapshot?.activity?.transfers;
  if (Array.isArray(raw)) {
    return raw.filter((item) => item && item.active !== false);
  }
  const tasks = Array.isArray(snapshot?.tasks) ? snapshot.tasks : [];
  const activeBridge = tasks.filter((t) => t && t.status === 'active');
  if (activeBridge.length > 0) {
    return [
      {
        from: 'gemini',
        to: 'codex',
        active: true,
        kind: 'dispatch',
        count: activeBridge.length,
        label: `已派发 ${activeBridge.length} 项隔离任务至 Codex`,
        tasks: activeBridge.slice(0, 5).map((t) => String(t.task_id || '')),
      },
    ];
  }
  return [];
}

function colorForPct(pct, baseColor) {
  if (pct == null) return '#64748b';
  if (pct < 15) return '#ef4444';
  if (pct < 30) return '#f59e0b';
  return baseColor;
}

function setLoading(loading) {
  state.loading = loading;
  dom.refreshBtn.disabled = loading;
  dom.refreshBtn.classList.toggle('loading', loading);
  dom.refreshLabel.textContent = loading ? '刷新中...' : '刷新额度';
  dom.liveDot.classList.toggle('busy', loading);
}

function renderLegend(snapshot) {
  const pools = snapshot?.pools || {};
  const activity = snapshot?.activity || {};
  const orbitTasks = getOrbitTasksByPool(snapshot);
  const transfers = getActiveTransfers(snapshot);

  const poolHtml = POOL_META.map((meta) => {
    const pool = pools[meta.key] || {};
    const eff = pool.effective_remaining_pct;
    const taskCount = (orbitTasks[meta.key] || []).length;
    const isActive = Boolean(activity[meta.activeKey]) || taskCount > 0;
    const pctText = eff != null ? `${Number(eff).toFixed(1)}%` : '--';
    const stateLabel = taskCount > 0 ? `${taskCount} 任务` : isActive ? '运行中' : '空闲';
    return `
      <span class="legend-item">
        <span class="legend-swatch" style="background:${meta.color}"></span>
        <span>${meta.title} <strong>${pctText}</strong></span>
        <span class="legend-state ${isActive ? 'active' : ''}">${stateLabel}</span>
      </span>
    `;
  }).join('');

  const transferHtml = transfers.length
    ? `<span class="legend-transfer" title="${escapeHtml(transfers[0].label || '跨池传输中')}">Gemini → Codex 传输中</span>`
    : '';

  dom.orbitLegend.innerHTML = poolHtml + transferHtml;
}

function renderPools(snapshot) {
  const pools = snapshot?.pools || {};
  const activity = snapshot?.activity || {};
  const radius = 21;
  const circumference = 2 * Math.PI * radius;

  dom.poolsGrid.innerHTML = POOL_META.map((meta) => {
    const pool = pools[meta.key] || {};
    const available = Boolean(pool.available);
    const eff = pool.effective_remaining_pct;
    const isActive = Boolean(activity[meta.activeKey]);
    const tightest = pool.tightest_window || '-';
    const ringColor = colorForPct(eff, meta.color);
    const dashOffset =
      eff != null ? circumference * (1 - Math.max(0, Math.min(100, Number(eff))) / 100) : circumference;
    const effText = eff != null ? `${Math.round(Number(eff))}%` : '--';

    const five = pool.five_hour || {};
    const week = pool.weekly || {};
    const fivePct = five.remaining_pct;
    const weekPct = week.remaining_pct;
    const fiveColor = colorForPct(fivePct, meta.color);
    const weekColor = colorForPct(weekPct, meta.color);

    const subInfo =
      meta.key === 'codex' && pool.plan_type
        ? `方案 ${escapeHtml(pool.plan_type)} · 最紧 ${escapeHtml(tightest)}`
        : available
        ? `最紧窗口 ${escapeHtml(tightest)}`
        : escapeHtml(pool.error || '暂不可用');

    return `
      <article class="pool-card ${isActive ? 'is-active' : ''}">
        <div class="pool-head">
          <div class="pool-meta">
            <div class="pool-title-row">
              <span class="pool-name">${meta.title}</span>
              <span class="role-tag">${meta.role}</span>
            </div>
            <div class="pool-sub">${subInfo}</div>
          </div>
          <div class="ring-wrap" title="当前最紧窗口余量">
            <svg viewBox="0 0 54 54">
              <circle class="ring-bg" cx="27" cy="27" r="${radius}"></circle>
              <circle class="ring-fg" cx="27" cy="27" r="${radius}"
                stroke="${ringColor}"
                stroke-dasharray="${circumference.toFixed(2)}"
                stroke-dashoffset="${dashOffset.toFixed(2)}"></circle>
            </svg>
            <div class="ring-label">${effText}</div>
          </div>
        </div>
        <div class="windows">
          <div class="win-row">
            <div class="win-head">
              <span class="win-name">5h 窗口</span>
              <span class="win-val">
                ${fivePct != null ? `${Number(fivePct).toFixed(1)}%` : '--'}
                <span class="win-countdown">${fivePct != null ? formatCountdown(five.resets_at) : ''}</span>
              </span>
            </div>
            <div class="bar-track">
              <div class="bar-fill" style="width:${fivePct != null ? fivePct : 0}%;background:${fiveColor}"></div>
            </div>
          </div>
          <div class="win-row">
            <div class="win-head">
              <span class="win-name">7d 周窗口</span>
              <span class="win-val">
                ${weekPct != null ? `${Number(weekPct).toFixed(1)}%` : '--'}
                <span class="win-countdown">${weekPct != null ? formatCountdown(week.resets_at) : ''}</span>
              </span>
            </div>
            <div class="bar-track">
              <div class="bar-fill" style="width:${weekPct != null ? weekPct : 0}%;background:${weekColor}"></div>
            </div>
          </div>
        </div>
      </article>
    `;
  }).join('');
}

function renderAdvice(snapshot) {
  const advice = snapshot?.routing_advice || {};
  const level = advice.level === 'critical' ? 'critical' : advice.level === 'warn' ? 'warn' : 'ok';
  const badgeMap = { ok: '健康', warn: '留意', critical: '告急' };
  dom.adviceBar.className = `advice-bar ${level}`;
  dom.adviceBadge.textContent = badgeMap[level];
  dom.adviceText.textContent = advice.summary || '三池监控运行正常。';
}

function renderTasks(snapshot) {
  const tasks = Array.isArray(snapshot?.tasks) ? snapshot.tasks : [];
  const activeCount = tasks.filter((t) => t.status === 'active').length;
  dom.tasksCount.textContent = `${tasks.length} 项（活跃 ${activeCount}）`;

  if (!tasks.length) {
    dom.tasksList.innerHTML = `
      <div class="empty-state">
        <div>当前暂无 Codex Bridge 隔离任务记录</div>
        <div class="empty-tip">使用 <span class="mono">codex_bridge.py start --mode plan</span> 开启独立工作树会话后，此处将实时追踪轮次与提示缓存命中率。</div>
      </div>
    `;
    return;
  }

  dom.tasksList.innerHTML = tasks
    .map((task) => {
      const id = String(task.task_id || '');
      const status = String(task.status || 'unknown');
      const mode = String(task.mode || 'code');
      const usage = task.usage_total || {};
      const inputTokens = Number(usage.input_tokens || 0);
      const cachedTokens = Number(usage.cached_input_tokens || 0);
      const hasUsage = typeof task.has_usage === 'boolean' ? task.has_usage : inputTokens > 0;
      const hit = Number(task.cache_hit_pct || 0);
      const hitTone = !hasUsage ? '' : hit >= 70 ? 'hit-high' : hit >= 40 ? 'hit-mid' : 'hit-low';
      const cacheBadgeTone = !hasUsage ? 'empty' : hit >= 70 ? 'high' : hit < 40 ? 'low' : '';
      const cacheText = hasUsage ? `${hit.toFixed(1)}%` : '待统计';
      const cacheSubText = hasUsage
        ? `${formatCompactTokens(cachedTokens)} / ${formatCompactTokens(inputTokens)} tok`
        : '尚无消耗记录';
      const lastModifiedIso = task.last_modified_at || task.updated_at || '';
      const lastModifiedLabel = formatLastModified(lastModifiedIso);
      const lastModifiedFull = formatFullDateTime(lastModifiedIso);
      const rounds = Number(task.rounds || 0);
      const branch = task.branch || '无独立分支';
      const detail = state.expandedDetails.get(id);
      const confirming = state.confirmCleanup.has(id);
      const needForce = state.forceConfirmCleanup.has(id);
      const busy = state.busyTasks.has(id);

      let detailHtml = '';
      if (detail) {
        if (!detail.ok) {
          detailHtml = `<div class="task-detail"><div class="detail-block">${escapeHtml(detail.message || '读取详情失败')}</div></div>`;
        } else {
          const filesText =
            Array.isArray(detail.git_status) && detail.git_status.length
              ? detail.git_status.join('\n')
              : '工作树干净（无未提交文件）';
          const diffText = detail.diff_stat || '暂无相对于基线的差异统计';
          const commitsText =
            Array.isArray(detail.commits) && detail.commits.length
              ? detail.commits.join('\n')
              : '暂无新增提交';
          detailHtml = `
            <div class="task-detail">
              <div><strong>未提交改动：</strong></div>
              <div class="detail-block">${escapeHtml(filesText)}</div>
              <div><strong>差异统计：</strong></div>
              <div class="detail-block">${escapeHtml(diffText)}</div>
              <div><strong>近期提交：</strong></div>
              <div class="detail-block">${escapeHtml(commitsText)}</div>
            </div>
          `;
        }
      }

      let cleanupControl = '';
      if (status !== 'cleaned') {
        if (needForce) {
          cleanupControl = `
            <button class="btn-sm danger" data-action="force-cleanup" data-task-id="${escapeHtml(id)}" ${busy ? 'disabled' : ''}>确认强制清理</button>
            <button class="btn-sm" data-action="cancel-cleanup" data-task-id="${escapeHtml(id)}" ${busy ? 'disabled' : ''}>取消</button>
          `;
        } else if (confirming) {
          cleanupControl = `
            <button class="btn-sm danger" data-action="confirm-cleanup" data-task-id="${escapeHtml(id)}" ${busy ? 'disabled' : ''}>确认清理</button>
            <button class="btn-sm" data-action="cancel-cleanup" data-task-id="${escapeHtml(id)}" ${busy ? 'disabled' : ''}>取消</button>
          `;
        } else {
          cleanupControl = `
            <button class="btn-sm danger" data-action="ask-cleanup" data-task-id="${escapeHtml(id)}" ${busy ? 'disabled' : ''}>清理</button>
          `;
        }
      }

      return `
        <article class="task-card" data-task-card="${escapeHtml(id)}">
          <div class="task-top">
            <div class="task-id-group">
              <span class="task-id mono">${escapeHtml(id)}</span>
              <span class="badge badge-mode-${escapeHtml(mode)}">${escapeHtml(({plan:'规划', code:'编码', review:'审查'})[mode] || mode)}</span>
              <span class="badge badge-status-${escapeHtml(status)}">${escapeHtml(({active:'进行中', merged:'已合并', cleaned:'已清理', unknown:'未知'})[status] || status)}</span>
              <span class="badge badge-cache ${cacheBadgeTone}" title="已缓存 ${escapeHtml(cacheSubText)}">缓存 ${cacheText}</span>
            </div>
            <div class="task-actions">
              <button class="btn-sm" data-action="inspect" data-task-id="${escapeHtml(id)}" ${busy ? 'disabled' : ''}>
                ${detail ? '收起' : '详情'}
              </button>
              ${cleanupControl}
            </div>
          </div>
          <div class="task-metrics">
            <span class="task-metric ${hitTone}" title="Prompt Cache 命中率（已缓存输入 / 总输入）">
              <span>Prompt Cache 命中率</span>
              <strong>${cacheText}</strong>
              <span class="task-metric-sub">(${escapeHtml(cacheSubText)})</span>
            </span>
            <span class="task-metric" title="完整时间：${escapeHtml(lastModifiedFull)}">
              <span>上次改动</span>
              <strong>${escapeHtml(lastModifiedLabel)}</strong>
            </span>
          </div>
          <div class="task-sub">
            <span class="mono">${escapeHtml(branch)}</span>
            <span>轮次 r${rounds}/${task.max_rounds || 6}</span>
            <span>${escapeHtml(task.model || '')}</span>
            ${task.repo_name ? `<span>仓库 ${escapeHtml(task.repo_name)}</span>` : ''}
          </div>
          ${detailHtml}
        </article>
      `;
    })
    .join('');
}

function truncateText(text, maxLen = 22) {
  const s = String(text || '').trim();
  if (!s) return '';
  return s.length > maxLen ? `${s.slice(0, maxLen - 1)}…` : s;
}

function formatSessionLabel(session) {
  const cid = String(session?.conversation_id || '');
  const shortId = cid.slice(0, 8) || '未知会话';
  return truncateText(session?.title, 22) || shortId;
}

function formatTokenShort(tokens) {
  if (!Number.isFinite(tokens)) return null;
  return `${(tokens / 1000).toFixed(1)}K`;
}

function renderInspector(context) {
  dom.inspector.hidden = !context;
  if (!context) return;
  const h = context.context_health || {};
  const recent = Array.isArray(h.recent_sessions) ? h.recent_sessions.slice(0, 15) : [];
  if (
    state.selectedSessionId !== '__auto__' &&
    !recent.some((s) => s.conversation_id === state.selectedSessionId)
  ) {
    state.selectedSessionId = '__auto__';
  }
  const active =
    state.selectedSessionId === '__auto__'
      ? recent[0] || h
      : recent.find((s) => s.conversation_id === state.selectedSessionId) || recent[0] || h;

  const custom = h.customizations || {};
  const env = context.environment || {};
  const remote = env.remote_control || {};
  const ready = remote.has_plan && remote.latest_log_at;
  const tone = active.level === 'healthy' ? 'good' : active.level === 'compact_now' ? 'bad' : active.level === 'warn' ? 'warm' : '';
  const number = n => Number.isFinite(n) ? n.toLocaleString('zh-CN') : '—';
  const pct = Number.isFinite(active.usage_pct) ? Math.max(0, active.usage_pct) : 0;

  const latest = recent[0] || (h.conversation_id ? h : null);
  const autoText = latest ? `自动跟随当前会话（${formatSessionLabel(latest)}）` : '自动跟随当前会话（暂无活跃会话）';
  const sessionOptions = [
    `<option value="__auto__" ${state.selectedSessionId === '__auto__' ? 'selected' : ''}>${escapeHtml(autoText)}</option>`,
    ...recent.map((s) => {
      const ws = truncateText(s.workspace || '日常会话', 12) || '日常会话';
      const name = formatSessionLabel(s);
      const tok = formatTokenShort(s.estimated_tokens);
      const pctText = Number.isFinite(s.usage_pct) ? `${Math.round(s.usage_pct)}%` : null;
      const metric = tok && pctText ? `（${tok} · ${pctText}）` : '（暂无数据）';
      const prefix = s.is_running ? '● ' : '';
      const label = `${prefix}[${ws}] ${name}${metric}`;
      const selected = state.selectedSessionId === s.conversation_id ? 'selected' : '';
      return `<option value="${escapeHtml(s.conversation_id)}" ${selected}>${escapeHtml(label)}</option>`;
    }),
  ].join('');

  const activeCid = String(active.conversation_id || '');
  const shortCid = activeCid ? activeCid.slice(0, 8) : '';
  const activeTitle = (active.title && String(active.title).trim()) || shortCid || '暂无';
  const activeWorkspace = (active.workspace && String(active.workspace).trim()) || '日常会话';
  const updatedText = active.updated_at ? formatLocalTime(active.updated_at) : '';

  const projects = Array.isArray(env.projects) ? env.projects : [];
  const items = Array.isArray(context.connectors?.items) ? context.connectors.items : [];
  const rows = projects.map(p => `
    <li class="wi-row">
      <div class="wi-name"><strong>${escapeHtml(p.name)}</strong><small>${escapeHtml(p.branch || '分支未知')}</small></div>
      <span class="wi-tags">
        <span class="${p.dirty_count > 0 ? 'warm' : ''}">${p.dirty_count === 0 ? '干净' : p.dirty_count == null ? '状态未知' : number(p.dirty_count) + ' 项变更'}</span>
        <span class="wi-tag ${p.has_auto_rules ? 'active' : ''}">${p.has_auto_rules ? '规则' : '无规则'}</span>
        <span class="wi-tag ${p.has_status_memory ? 'active' : ''}">${p.has_status_memory ? '台账' : '无台账'}</span>
      </span>
    </li>`).join('');
  const chips = items.map(item => {
    const [color, status] = item.status === 'ready' ? ['good', '就绪']
      : item.status === 'missing_entry' ? ['bad', '缺少入口'] : ['', '已配置'];
    const label = escapeHtml(status + ' · ' + (item.detail || ''));
    return `<span class="wi-chip" title="${label}"><i class="${color}" aria-label="${status}"></i>${escapeHtml(item.name)}</span>`;
  }).join('');
  const thresholdTokens = Number.isFinite(h.compact_threshold_tokens) && h.compact_threshold_tokens > 0
    ? h.compact_threshold_tokens
    : 180000;
  const thresholdLabel = `${Math.round(thresholdTokens / 1000)}K`;
  const tokenPrefix = active.is_estimate === false ? '实测' : '估算';
  const compactCount = Number.isFinite(active.compact_count) ? active.compact_count : 0;
  dom.inspector.innerHTML = `
    <div class="wi-head"><h2 class="section-title">工作区 &amp; 上下文体检</h2>
      <strong class="${tone}">${active.usage_pct == null ? '暂无数据' : number(pct) + '%'}</strong></div>
    <div class="wi-switcher">
      <select id="wi-session-select" class="wi-select" aria-label="切换上下文体检会话">${sessionOptions}</select>
    </div>
    <div class="wi-meter ${tone}">
      <div class="wi-head"><b>${tokenPrefix} ${number(active.estimated_tokens)} token</b><span>参考线 ${thresholdLabel}</span></div>
      <div class="wi-track"><div style="width:${Math.min(100, pct)}%"></div></div>
      <p>${escapeHtml(active.advice)}</p>
    </div>
    <div class="wi-session" title="${escapeHtml(activeCid)}">
      <span class="wi-session-ws">${escapeHtml(activeWorkspace)}</span>
      <strong class="wi-session-title">${active.is_running ? '<span class="wi-run-dot" title="运行中">●</span> ' : ''}${escapeHtml(activeTitle)}</strong>
      ${shortCid ? `<span class="wi-session-id">${escapeHtml(shortCid)}</span>` : ''}
      ${updatedText ? `<span class="wi-session-time">更新 ${escapeHtml(updatedText)}</span>` : ''}
    </div>
    <div class="wi-counts">工具调用 ${number(active.tool_calls)}${compactCount > 0 ? `　已压缩 ${number(compactCount)} 次` : ''}　技能 ${number(custom.skills_count)}　规则 ${number(custom.rules_count)}　插件 ${number(custom.plugins_count)}</div>
    <div class="wi-head wi-divider"><h3>活跃项目</h3>
      ${remote && remote.enabled ? `<span class="wi-tag ${ready ? 'active' : ''}" title="计划${remote.has_plan ? '已找到' : '缺失'} · 最近日志 ${escapeHtml(remote.latest_log_at || '暂无')}">${escapeHtml(remote.name || '远控')} · ${ready ? '就绪' : remote.has_plan ? '暂无日志' : '缺少计划'}</span>` : ''}</div>
    <ul>${rows || '<li>未发现本地项目</li>'}</ul>
    <div class="wi-head wi-divider"><h3>MCP 与插件</h3><span>${items.length} 项</span></div>
    <div class="wi-chips">${chips || '暂无连接器'}</div>`;
  const sel = dom.inspector.querySelector('#wi-session-select');
  if (sel) sel.value = state.selectedSessionId;
}

function renderSnapshot(snapshot) {
  if (!snapshot || !snapshot.pools) return;
  state.snapshot = snapshot;
  state.lastError = null;
  dom.liveDot.classList.remove('error');
  dom.syncTime.textContent = `同步于 ${formatLocalTime(snapshot.collected_at)}`;
  renderLegend(snapshot);
  renderPools(snapshot);
  renderAdvice(snapshot);
  renderTasks(snapshot);
  renderInspector(snapshot.workspace_context);
}

let contextPolling = false;
let lastContextSig = '';
let lastActivitySig = '';
let contextReqSeq = 0;
let appliedContextSeq = 0;

function buildContextSignature(health) {
  if (!health || typeof health !== 'object') return '';
  const recent = Array.isArray(health.recent_sessions) ? health.recent_sessions : [];
  return JSON.stringify({
    cid: health.conversation_id || '',
    tok: health.estimated_tokens ?? null,
    est: health.is_estimate ?? null,
    cmp: health.compact_count ?? 0,
    calls: health.tool_calls ?? 0,
    lvl: health.level || '',
    upd: health.updated_at || '',
    top: recent.slice(0, 8).map((s) => [s.conversation_id, s.estimated_tokens, s.is_running, s.updated_at]),
  });
}

function buildActivitySignature(activity) {
  if (!activity || typeof activity !== 'object') return '';
  const ot = activity.orbit_tasks || {};
  const pack = (arr) =>
    Array.isArray(arr)
      ? arr.map((t) => [t?.id || '', t?.name || '', t?.rounds ?? 0, t?.updated_at || ''])
      : [];
  const transfers = Array.isArray(activity.transfers)
    ? activity.transfers.map((tr) => [tr?.from || '', tr?.to || '', tr?.count ?? 0, tr?.label || ''])
    : [];
  return JSON.stringify({
    hub: Boolean(activity.hub_running),
    exec: Boolean(activity.executor_running),
    adv: Boolean(activity.advisor_running),
    g: pack(ot.gemini),
    x: pack(ot.codex),
    c: pack(ot.claude),
    tr: transfers,
  });
}

async function refreshContextHealth() {
  if (contextPolling) return;
  if (document.activeElement && document.activeElement.id === 'wi-session-select') return;
  contextPolling = true;
  const reqSeq = ++contextReqSeq;
  try {
    const res = await callBackendTool('get_context_health');
    const health = res?.structuredContent?.context_health;
    const activity = res?.structuredContent?.activity;
    if ((health || activity) && reqSeq >= appliedContextSeq) {
      appliedContextSeq = reqSeq;
      if (!state.snapshot) {
        state.snapshot = {
          workspace_context: { context_health: health || {}, environment: {}, connectors: { items: [] } },
        };
      }
      if (health) {
        if (!state.snapshot.workspace_context) {
          state.snapshot.workspace_context = { context_health: health, environment: {}, connectors: { items: [] } };
        } else {
          state.snapshot.workspace_context.context_health = health;
        }
        const sig = buildContextSignature(health);
        if (sig !== lastContextSig) {
          lastContextSig = sig;
          renderInspector(state.snapshot.workspace_context);
        }
      }
      if (activity && typeof activity === 'object') {
        state.snapshot.activity = activity;
        const actSig = buildActivitySignature(activity);
        if (actSig !== lastActivitySig) {
          lastActivitySig = actSig;
          renderLegend(state.snapshot);
          if (state.snapshot.pools) {
            renderPools(state.snapshot);
          }
        }
      }
    }
  } catch {
    // 静默忽略单次轻量心跳失败，由全量快照兜底
  } finally {
    contextPolling = false;
  }
}

async function refreshSnapshot(forceQuotaRefresh = false) {
  if (state.loading) return;
  const showSpinner = Boolean(forceQuotaRefresh) || !state.snapshot?.pools;
  state.loading = true;
  if (showSpinner) setLoading(true);
  const reqSeq = ++contextReqSeq;
  try {
    const res = await callBackendTool('get_snapshot', { force_quota_refresh: Boolean(forceQuotaRefresh) });
    if (res && res.structuredContent) {
      const incoming = res.structuredContent;
      // 防止慢回来的全量快照覆盖期间已被 0.5s 心跳更新过的会话上下文与星轨活跃任务
      if (reqSeq < appliedContextSeq) {
        if (state.snapshot?.workspace_context?.context_health && incoming.workspace_context) {
          incoming.workspace_context.context_health = state.snapshot.workspace_context.context_health;
        }
        if (state.snapshot?.activity) {
          incoming.activity = state.snapshot.activity;
        }
      } else {
        appliedContextSeq = reqSeq;
        lastContextSig = buildContextSignature(incoming?.workspace_context?.context_health);
        lastActivitySig = buildActivitySignature(incoming?.activity);
      }
      renderSnapshot(incoming);
    }
  } catch (err) {
    state.lastError = String(err?.message || err);
    dom.liveDot.classList.add('error');
    dom.syncTime.textContent = '同步失败';
  } finally {
    state.loading = false;
    setLoading(false);
  }
}

dom.refreshBtn.addEventListener('click', () => {
  refreshSnapshot(true);
});

dom.inspector.addEventListener('change', (event) => {
  const select = event.target.closest('#wi-session-select');
  if (!select) return;
  state.selectedSessionId = select.value || '__auto__';
  if (state.snapshot?.workspace_context) {
    renderInspector(state.snapshot.workspace_context);
  }
});

dom.tasksList.addEventListener('click', async (event) => {
  const btn = event.target.closest('button[data-action]');
  if (!btn) return;
  const action = btn.dataset.action;
  const taskId = btn.dataset.taskId;
  if (!taskId) return;

  if (action === 'inspect') {
    if (state.expandedDetails.has(taskId)) {
      state.expandedDetails.delete(taskId);
      renderTasks(state.snapshot);
      return;
    }
    state.busyTasks.add(taskId);
    renderTasks(state.snapshot);
    try {
      const res = await callBackendTool('inspect_task', { task_id: taskId });
      state.expandedDetails.set(taskId, res?.structuredContent || { ok: false, message: '无返回数据' });
    } catch (err) {
      state.expandedDetails.set(taskId, { ok: false, message: String(err?.message || err) });
    } finally {
      state.busyTasks.delete(taskId);
      renderTasks(state.snapshot);
    }
    return;
  }

  if (action === 'ask-cleanup') {
    state.confirmCleanup.add(taskId);
    state.forceConfirmCleanup.delete(taskId);
    renderTasks(state.snapshot);
    return;
  }

  if (action === 'cancel-cleanup') {
    state.confirmCleanup.delete(taskId);
    state.forceConfirmCleanup.delete(taskId);
    renderTasks(state.snapshot);
    return;
  }

  if (action === 'confirm-cleanup' || action === 'force-cleanup') {
    const force = action === 'force-cleanup';
    state.busyTasks.add(taskId);
    renderTasks(state.snapshot);
    try {
      const res = await callBackendTool('cleanup_task', { task_id: taskId, force });
      const payload = res?.structuredContent;
      if (payload?.snapshot) {
        state.snapshot = payload.snapshot;
      }
      if (payload?.cleanup?.ok) {
        state.confirmCleanup.delete(taskId);
        state.forceConfirmCleanup.delete(taskId);
        state.expandedDetails.delete(taskId);
      } else if (payload?.cleanup?.error === 'worktree_remove_failed' && !force) {
        state.confirmCleanup.delete(taskId);
        state.forceConfirmCleanup.add(taskId);
        state.expandedDetails.set(taskId, {
          ok: false,
          message: `常规清理被阻止（存在未提交改动）：${payload.cleanup.message || ''}。可点击「确认强制清理」。`,
        });
      } else {
        state.expandedDetails.set(taskId, {
          ok: false,
          message: payload?.cleanup?.message || '清理失败',
        });
      }
    } catch (err) {
      state.expandedDetails.set(taskId, { ok: false, message: String(err?.message || err) });
    } finally {
      state.busyTasks.delete(taskId);
      renderSnapshot(state.snapshot);
    }
  }
});

/* 自适应高清三体星轨动画（真实任务卫星点 + 悬停单点暂停显名 + 星球间轨道传输） */
function startOrbitCanvas() {
  const canvas = dom.orbitCanvas;
  const tooltip = dom.orbitTooltip;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;

  const CANVAS_HEIGHT = 158;
  let width = canvas.clientWidth || 320;
  let height = CANVAS_HEIGHT;

  const resize = () => {
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    width = Math.max(240, canvas.clientWidth || 320);
    height = CANVAS_HEIGHT;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  };

  resize();
  if (typeof ResizeObserver !== 'undefined') {
    const ro = new ResizeObserver(resize);
    ro.observe(canvas);
  } else {
    window.addEventListener('resize', resize);
  }

  const ORBIT_DEFS = [
    { key: 'gemini', label: 'Gemini', color: '#3b82f6', tilt: -0.22, speed: 0.42, phase: 0.25, activeKey: 'hub_running' },
    { key: 'codex', label: 'Codex', color: '#10b981', tilt: 0.24, speed: 0.56, phase: 2.35, activeKey: 'executor_running' },
    { key: 'claude', label: 'Claude', color: '#f59e0b', tilt: 0.02, speed: 0.34, phase: 4.35, activeKey: 'advisor_running' },
  ];

  // 持久任务小点状态：key -> { id, poolKey, task, angle, speed, wx, wy, color }
  const taskNodes = new Map();
  let lastTransferArc = null; // { ax, ay, cpx, cpy, bx, by, transfer }

  const pointer = { inside: false, x: -9999, y: -9999 };
  let hoveredTaskId = null;
  let hoveredTransfer = false;

  const updatePointer = (evt) => {
    const rect = canvas.getBoundingClientRect();
    pointer.inside = true;
    pointer.x = evt.clientX - rect.left;
    pointer.y = evt.clientY - rect.top;
  };

  canvas.addEventListener('pointermove', updatePointer);
  canvas.addEventListener('mousemove', updatePointer);
  const clearPointer = () => {
    pointer.inside = false;
    pointer.x = -9999;
    pointer.y = -9999;
    hoveredTaskId = null;
    hoveredTransfer = false;
    canvas.classList.remove('is-hovering');
    if (tooltip) tooltip.hidden = true;
  };
  canvas.addEventListener('pointerleave', clearPointer);
  canvas.addEventListener('mouseleave', clearPointer);

  canvas.addEventListener('click', () => {
    if (!hoveredTaskId) return;
    const node = taskNodes.get(hoveredTaskId);
    const bridgeTaskId = node?.task?.task_id;
    if (!bridgeTaskId) return;
    const card = Array.from(dom.tasksList.querySelectorAll('[data-task-card]')).find(
      (el) => el.dataset.taskCard === String(bridgeTaskId)
    );
    if (!card) return;
    card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    card.classList.add('is-highlighted');
    setTimeout(() => card.classList.remove('is-highlighted'), 1600);
  });

  const formatTaskTooltip = (node) => {
    const task = node.task || {};
    const poolLabelMap = { gemini: 'Gemini', codex: 'Codex Plus', claude: 'Claude' };
    const modeLabelMap = { plan: '规划', code: '编码', review: '审查', subagent: '子代理', session: '会话' };
    const metaParts = [poolLabelMap[node.poolKey] || node.poolKey];
    if (task.source === 'codex_bridge') {
      metaParts.push(modeLabelMap[task.mode] || task.mode || '编码');
      if (Number.isFinite(task.rounds)) metaParts.push(`r${task.rounds}/${task.max_rounds || 6}`);
      if (Number.isFinite(task.cache_hit_pct) && task.cache_hit_pct > 0) {
        metaParts.push(`缓存 ${Number(task.cache_hit_pct).toFixed(1)}%`);
      }
      metaParts.push('点击定位任务卡');
    } else if (task.source === 'antigravity') {
      metaParts.push(task.kind === 'subagent' ? '子代理运行中' : '运行中');
      if (task.workspace) metaParts.push(task.workspace);
    } else {
      metaParts.push('活跃会话');
    }
    return {
      title: String(task.name || task.task_id || '运行中任务'),
      meta: metaParts.join(' · '),
      color: node.color,
    };
  };

  const positionTooltip = (x, y, info) => {
    if (!tooltip) return;
    tooltip.innerHTML = `
      <div class="orbit-tooltip-title">
        <span class="orbit-tooltip-dot" style="background:${escapeHtml(info.color)}"></span>
        <span>${escapeHtml(info.title)}</span>
      </div>
      <div class="orbit-tooltip-meta">${escapeHtml(info.meta)}</div>
    `;
    tooltip.hidden = false;
    const cardW = canvas.clientWidth || width;
    const tipW = tooltip.offsetWidth || 160;
    const halfW = tipW / 2 + 8;
    const clampedX = Math.max(halfW, Math.min(cardW - halfW, x));
    const showBelow = y < 54;
    tooltip.style.left = `${clampedX}px`;
    tooltip.style.top = `${showBelow ? y + 16 : y - 12}px`;
    tooltip.style.transform = showBelow ? 'translate(-50%, 0)' : 'translate(-50%, -100%)';
  };

  const TWO_PI = Math.PI * 2;
  const normalizeAngle = (rad) => ((rad % TWO_PI) + TWO_PI) % TWO_PI;

  const hashTaskId = (str) => {
    let h = 2166136261;
    for (let i = 0; i < str.length; i += 1) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return h >>> 0;
  };

  const pickLargestGapAngle = (occupiedAngles, fallbackAngle) => {
    if (!occupiedAngles.length) return normalizeAngle(fallbackAngle);
    const sorted = occupiedAngles.map(normalizeAngle).sort((a, b) => a - b);
    let bestGap = -1;
    let bestMid = fallbackAngle;
    for (let i = 0; i < sorted.length; i += 1) {
      const cur = sorted[i];
      const next = i + 1 < sorted.length ? sorted[i + 1] : sorted[0] + TWO_PI;
      const gap = next - cur;
      if (gap > bestGap) {
        bestGap = gap;
        bestMid = cur + gap * 0.5;
      }
    }
    return normalizeAngle(bestMid);
  };

  const syncTaskNodes = (orbitTasksByPool, planetAngleByKey) => {
    const aliveIds = new Set();
    ORBIT_DEFS.forEach((orb) => {
      const list = orbitTasksByPool[orb.key] || [];
      list.forEach((task, idx) => {
        const id = String(task.id || `${orb.key}:${idx}`);
        aliveIds.add(id);
      });
    });
    // 先清理已结束任务，避免旧节点占用新任务的相位空档
    for (const id of Array.from(taskNodes.keys())) {
      if (!aliveIds.has(id)) {
        taskNodes.delete(id);
        if (hoveredTaskId === id) {
          hoveredTaskId = null;
        }
      }
    }

    ORBIT_DEFS.forEach((orb) => {
      const list = orbitTasksByPool[orb.key] || [];
      const occupied = [];
      if (Number.isFinite(planetAngleByKey[orb.key])) {
        occupied.push(planetAngleByKey[orb.key]);
      }
      taskNodes.forEach((existingNode) => {
        if (existingNode.poolKey === orb.key) {
          occupied.push(existingNode.angle);
        }
      });

      list.forEach((task, idx) => {
        const id = String(task.id || `${orb.key}:${idx}`);
        const existing = taskNodes.get(id);
        if (existing) {
          existing.task = task;
          existing.poolKey = orb.key;
          existing.color = orb.color;
        } else {
          // 落入当前轨道最大角间隙中点，确保先后并发加入的多颗小星星绝不重叠
          const h = hashTaskId(id);
          const initialAngle = pickLargestGapAngle(occupied, orb.phase + 1.15);
          occupied.push(initialAngle);
          const speedJitter = 0.88 + (h % 9) * 0.032;
          const radialOffset = (((h >>> 4) % 5) - 2) * 1.6;
          taskNodes.set(id, {
            id,
            poolKey: orb.key,
            task,
            angle: initialAngle,
            speed: orb.speed * 1.45 * speedJitter,
            radialOffset,
            wx: 0,
            wy: 0,
            color: orb.color,
          });
        }
      });
    });
  };

  const pointOnQuad = (ax, ay, cpx, cpy, bx, by, u) => {
    const inv = 1 - u;
    return {
      x: inv * inv * ax + 2 * inv * u * cpx + u * u * bx,
      y: inv * inv * ay + 2 * inv * u * cpy + u * u * by,
    };
  };

  let t = 0;
  let lastFrameTs = performance.now();

  const draw = (nowTs) => {
    const dt = Math.min(0.05, Math.max(0.001, (nowTs - lastFrameTs) / 1000));
    lastFrameTs = nowTs;
    t += dt;

    ctx.clearRect(0, 0, width, height);

    const isLight = document.documentElement.dataset.theme === 'light';
    const labelColor = isLight ? '#0f172a' : '#e2e8f0';
    const subLabelColor = isLight ? '#475569' : '#94a3b8';

    const cx = width * 0.5;
    const cy = height * 0.52;
    const rxBase = Math.min(width * 0.36, 174);
    const ryBase = 48;

    const activity = state.snapshot?.activity || {};
    const pools = state.snapshot?.pools || {};
    const orbitTasksByPool = getOrbitTasksByPool(state.snapshot);
    const transfers = getActiveTransfers(state.snapshot);

    // 中心引力微光核
    const coreGrad = ctx.createRadialGradient(cx, cy, 1, cx, cy, 24);
    coreGrad.addColorStop(0, isLight ? 'rgba(59,130,246,0.28)' : 'rgba(148,163,184,0.35)');
    coreGrad.addColorStop(1, 'rgba(59,130,246,0)');
    ctx.fillStyle = coreGrad;
    ctx.beginPath();
    ctx.arc(cx, cy, 24, 0, Math.PI * 2);
    ctx.fill();

    ctx.fillStyle = isLight ? '#334155' : '#cbd5e1';
    ctx.beginPath();
    ctx.arc(cx, cy, 3.2, 0, Math.PI * 2);
    ctx.fill();

    const planetByKey = {};
    const orbitGeomByKey = {};
    const planetAngleByKey = {};

    // 1. 绘制三条轨道并计算三颗星球实时坐标
    ORBIT_DEFS.forEach((orb, idx) => {
      const rx = rxBase * (0.76 + idx * 0.13);
      const ry = ryBase * (0.74 + idx * 0.14);
      const poolTaskCount = (orbitTasksByPool[orb.key] || []).length;
      const active = Boolean(activity[orb.activeKey]) || poolTaskCount > 0;
      orbitGeomByKey[orb.key] = { orb, rx, ry, active };

      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(orb.tilt);
      ctx.beginPath();
      ctx.ellipse(0, 0, rx, ry, 0, 0, Math.PI * 2);
      ctx.strokeStyle = active
        ? `${orb.color}88`
        : isLight
        ? `${orb.color}36`
        : `${orb.color}40`;
      ctx.lineWidth = active ? 1.5 : 1;
      ctx.stroke();
      ctx.restore();

      const angle = t * (active ? orb.speed * 1.15 : orb.speed * 0.5) + orb.phase;
      planetAngleByKey[orb.key] = angle;
      const lx = Math.cos(angle) * rx;
      const ly = Math.sin(angle) * ry;
      const cosT = Math.cos(orb.tilt);
      const sinT = Math.sin(orb.tilt);
      const wx = cx + lx * cosT - ly * sinT;
      const wy = cy + lx * sinT + ly * cosT;
      planetByKey[orb.key] = { orb, wx, wy, active };
    });

    syncTaskNodes(orbitTasksByPool, planetAngleByKey);

    // 2. 更新每颗真实任务小点位置（被悬停的那个小点单独暂停移动，其余照常公转）
    const activeNodes = [];
    taskNodes.forEach((node) => {
      const geom = orbitGeomByKey[node.poolKey];
      if (!geom) return;
      const isPaused = hoveredTaskId === node.id;
      if (!isPaused) {
        node.angle += node.speed * dt;
      }
      const rOff = Number(node.radialOffset || 0);
      const lx = Math.cos(node.angle) * (geom.rx + rOff);
      const ly = Math.sin(node.angle) * (geom.ry + rOff * 0.65);
      const cosT = Math.cos(geom.orb.tilt);
      const sinT = Math.sin(geom.orb.tilt);
      node.wx = cx + lx * cosT - ly * sinT;
      node.wy = cy + lx * sinT + ly * cosT;
      activeNodes.push(node);
    });

    // 3. 星球间实时传输轨道（如 Gemini 派活给 Codex 时的定向光束与数据包）
    lastTransferArc = null;
    if (transfers.length > 0 && planetByKey.gemini && planetByKey.codex) {
      const transfer = transfers[0];
      const src = planetByKey[transfer.from] || planetByKey.gemini;
      const dst = planetByKey[transfer.to] || planetByKey.codex;
      const midX = (src.wx + dst.wx) * 0.5;
      const midY = (src.wy + dst.wy) * 0.5;
      const dx = dst.wx - src.wx;
      const dy = dst.wy - src.wy;
      const dist = Math.hypot(dx, dy) || 1;
      const bend = Math.min(34, Math.max(16, dist * 0.18));
      const cpx = midX - (dy / dist) * bend;
      const cpy = midY + (dx / dist) * bend - 6;

      lastTransferArc = { ax: src.wx, ay: src.wy, cpx, cpy, bx: dst.wx, by: dst.wy, transfer };

      // 底层柔光传输轨
      const arcGrad = ctx.createLinearGradient(src.wx, src.wy, dst.wx, dst.wy);
      arcGrad.addColorStop(0, 'rgba(59, 130, 246, 0.72)');
      arcGrad.addColorStop(0.55, 'rgba(56, 189, 248, 0.8)');
      arcGrad.addColorStop(1, 'rgba(16, 185, 129, 0.88)');

      ctx.save();
      ctx.beginPath();
      ctx.moveTo(src.wx, src.wy);
      ctx.quadraticCurveTo(cpx, cpy, dst.wx, dst.wy);
      ctx.strokeStyle = hoveredTransfer ? 'rgba(52, 211, 153, 0.42)' : 'rgba(56, 189, 248, 0.22)';
      ctx.lineWidth = hoveredTransfer ? 5.5 : 4;
      ctx.stroke();

      ctx.beginPath();
      ctx.moveTo(src.wx, src.wy);
      ctx.quadraticCurveTo(cpx, cpy, dst.wx, dst.wy);
      ctx.strokeStyle = arcGrad;
      ctx.setLineDash([5, 5]);
      ctx.lineDashOffset = -t * 34;
      ctx.lineWidth = 1.6;
      ctx.stroke();
      ctx.restore();

      // 沿传输轨道从 Gemini 飞向 Codex 的光点数据包（带拖尾）
      const packetCount = Math.min(4, Math.max(2, Number(transfer.count || 1) + 1));
      for (let i = 0; i < packetCount; i += 1) {
        const u = (t * 0.48 + i / packetCount) % 1;
        const head = pointOnQuad(src.wx, src.wy, cpx, cpy, dst.wx, dst.wy, u);
        const tailU = Math.max(0, u - 0.085);
        const tail = pointOnQuad(src.wx, src.wy, cpx, cpy, dst.wx, dst.wy, tailU);

        const trailGrad = ctx.createLinearGradient(tail.x, tail.y, head.x, head.y);
        trailGrad.addColorStop(0, 'rgba(59, 130, 246, 0)');
        trailGrad.addColorStop(1, 'rgba(52, 211, 153, 0.95)');
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(tail.x, tail.y);
        ctx.lineTo(head.x, head.y);
        ctx.strokeStyle = trailGrad;
        ctx.lineWidth = 2.4;
        ctx.lineCap = 'round';
        ctx.stroke();

        ctx.fillStyle = '#a7f3d0';
        ctx.beginPath();
        ctx.arc(head.x, head.y, 2.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }
    }

    // 4. 指针命中检测（优先命中真实任务小点，悬停即锁定暂停）
    if (pointer.inside) {
      let bestNode = null;
      let bestDist = Infinity;
      activeNodes.forEach((node) => {
        const d = Math.hypot(pointer.x - node.wx, pointer.y - node.wy);
        const threshold = hoveredTaskId === node.id ? 17 : 13;
        if (d <= threshold && d < bestDist) {
          bestDist = d;
          bestNode = node;
        }
      });

      if (bestNode) {
        hoveredTaskId = bestNode.id;
        hoveredTransfer = false;
        canvas.classList.add('is-hovering');
        positionTooltip(bestNode.wx, bestNode.wy, formatTaskTooltip(bestNode));
      } else {
        hoveredTaskId = null;
        // 其次检测是否悬停在传输光弧附近
        let nearArc = false;
        let arcPt = null;
        if (lastTransferArc) {
          for (let step = 2; step <= 8; step += 1) {
            const pt = pointOnQuad(
              lastTransferArc.ax,
              lastTransferArc.ay,
              lastTransferArc.cpx,
              lastTransferArc.cpy,
              lastTransferArc.bx,
              lastTransferArc.by,
              step / 10
            );
            if (Math.hypot(pointer.x - pt.x, pointer.y - pt.y) <= 12) {
              nearArc = true;
              arcPt = pt;
              break;
            }
          }
        }
        hoveredTransfer = nearArc;
        canvas.classList.toggle('is-hovering', nearArc);
        if (nearArc && arcPt && lastTransferArc) {
          const tr = lastTransferArc.transfer;
          const names = Array.isArray(tr.tasks) && tr.tasks.length ? tr.tasks.join('、') : '实时跨池联动';
          positionTooltip(arcPt.x, arcPt.y, {
            title: tr.label || 'Gemini → Codex 轨道传输中',
            meta: names,
            color: '#10b981',
          });
        } else if (tooltip) {
          tooltip.hidden = true;
        }
      }
    }

    // 5. 绘制三颗主星球与标签
    ORBIT_DEFS.forEach((orb) => {
      const p = planetByKey[orb.key];
      if (!p) return;
      const { wx, wy, active } = p;
      const pulse = active ? 1 + 0.22 * Math.sin(t * 4.8) : 1;
      const glowRadius = (active ? 18 : 11) * pulse;
      const glow = ctx.createRadialGradient(wx, wy, 2, wx, wy, glowRadius);
      glow.addColorStop(0, `${orb.color}aa`);
      glow.addColorStop(1, `${orb.color}00`);
      ctx.fillStyle = glow;
      ctx.beginPath();
      ctx.arc(wx, wy, glowRadius, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = orb.color;
      ctx.beginPath();
      ctx.arc(wx, wy, active ? 5.8 : 4.7, 0, Math.PI * 2);
      ctx.fill();

      ctx.strokeStyle = '#ffffffb8';
      ctx.lineWidth = 1.1;
      ctx.stroke();

      const eff = pools[orb.key]?.effective_remaining_pct;
      const pctStr = eff != null ? `${Number(eff).toFixed(0)}%` : '--';
      const text = `${orb.label} ${pctStr}`;
      const alignRight = wx > cx + rxBase * 0.45;
      ctx.font = '600 10.5px system-ui, -apple-system, sans-serif';
      ctx.textAlign = alignRight ? 'right' : 'left';
      ctx.textBaseline = 'middle';
      const tx = alignRight ? wx - 10 : wx + 10;
      ctx.fillStyle = active ? labelColor : subLabelColor;
      ctx.fillText(text, tx, wy);
    });

    // 6. 绘制所有真实运行中任务小点（在最顶层，便于视觉聚焦与悬停瞄准）
    activeNodes.forEach((node) => {
      const isHovered = hoveredTaskId === node.id;
      const isBridge = node.task?.source === 'codex_bridge';
      const baseR = isHovered ? 5.2 : isBridge ? 4.0 : 3.5;

      // 发光晕圈
      const haloR = isHovered ? 13 : 8.5;
      const halo = ctx.createRadialGradient(node.wx, node.wy, 1, node.wx, node.wy, haloR);
      halo.addColorStop(0, isHovered ? '#ffffffcc' : `${node.color}bb`);
      halo.addColorStop(1, `${node.color}00`);
      ctx.fillStyle = halo;
      ctx.beginPath();
      ctx.arc(node.wx, node.wy, haloR, 0, Math.PI * 2);
      ctx.fill();

      // 悬停锁定环（表明该点已暂停）
      if (isHovered) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(node.wx, node.wy, 8.8, 0, Math.PI * 2);
        ctx.strokeStyle = '#ffffffdd';
        ctx.lineWidth = 1.4;
        ctx.setLineDash([3, 2]);
        ctx.stroke();
        ctx.restore();
      } else if (isBridge) {
        // Codex Bridge 隔离任务外环标识
        ctx.beginPath();
        ctx.arc(node.wx, node.wy, 6.2, 0, Math.PI * 2);
        ctx.strokeStyle = `${node.color}88`;
        ctx.lineWidth = 1;
        ctx.stroke();
      }

      ctx.fillStyle = isHovered ? '#ffffff' : node.color;
      ctx.beginPath();
      ctx.arc(node.wx, node.wy, baseR, 0, Math.PI * 2);
      ctx.fill();

      ctx.strokeStyle = isHovered ? node.color : '#ffffffcc';
      ctx.lineWidth = isHovered ? 1.8 : 1;
      ctx.stroke();
    });

    requestAnimationFrame(draw);
  };

  requestAnimationFrame(draw);
}

/* 严格按照 MCP App SDK 生命周期：先注册处理器，再 connect() */
if (app) {
  app.ontoolinput = ({ arguments: args }) => {
    if (args && args.force_quota_refresh) {
      setLoading(true);
    }
  };

  app.ontoolresult = (result) => {
    setLoading(false);
    const sc = result?.structuredContent;
    if (sc && sc.pools) {
      renderSnapshot(sc);
    } else if (sc && sc.snapshot && sc.snapshot.pools) {
      renderSnapshot(sc.snapshot);
    }
  };

  app.onhostcontextchanged = (ctx) => {
    applyThemeContext(ctx);
  };
}

async function bootstrap() {
  if (IS_HTTP_MODE) initWebTheme();
  startOrbitCanvas();
  try {
    if (app) {
      await app.connect();
      applyThemeContext(app.getHostContext());
    }
    if (!state.snapshot) {
      // 首屏并行拉上下文体检（~40ms 秒开）与全量快照，不等额度接口
      refreshContextHealth();
      refreshSnapshot(false);
    }
    // 0.5 秒超轻量上下文心跳（独立于全量刷新，永不被额度查询阻塞，签名不变零重绘）
    setInterval(() => {
      if (document.visibilityState === 'visible') {
        refreshContextHealth();
      }
    }, 500);
    // 窗口获焦或侧边栏切回可见时 0 延迟立刻同步上下文体检
    window.addEventListener('focus', () => {
      refreshContextHealth();
    });
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        refreshContextHealth();
      }
    });
    // 15 秒全量快照刷新（三池额度 + 活跃项目 + Codex 任务）
    setInterval(() => {
      if (document.visibilityState === 'visible' && !state.loading) {
        refreshSnapshot(false);
      }
    }, 15000);
  } catch (err) {
    dom.liveDot.classList.add('error');
    dom.syncTime.textContent = '连接宿主失败';
    dom.adviceText.textContent = `MCP App 握手失败：${String(err?.message || err)}`;
  }
}

bootstrap();
