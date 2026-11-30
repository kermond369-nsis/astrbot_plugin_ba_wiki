"use strict";

(() => {
  const $ = (id) => document.getElementById(id);

  // 动态读取桥接对象（绝不在顶层冻结为 const，避免任何加载顺序竞态）
  function getBridge() {
    return window.AstrBotPluginView || window.AstrBotPluginPage || null;
  }

  const TAB_META = {
    monitor: {
      title: "运行监视与运维总览",
      desc: "实时监视 6 条上游数据流、更新倒计时、综合卡片版本、内存/磁盘缓存，并执行管理员手工维护。",
    },
    cards: {
      title: "卡片库明细与调试",
      desc: "查看 cards_index.db 排版版本、渲染时间、待更新/未生成明细，并控制预构建或单卡重绘。",
    },
    settings: {
      title: "功能与泛指令配置",
      desc: "可视化调整免斜杠泛指令、助战筛选、综合卡片、测评卡与字体加速配置。",
    },
    aliases: {
      title: "别名表 aliases.json 管理",
      desc: "实时解析校验学生目标，新增、编辑或删除自定义别名后免重载立即生效。",
    },
    font: {
      title: "字体与诊断",
      desc: "检测文本转图片 CJK 字体字形完整性，查看管理员运维审计日志流。",
    },
  };

  const state = {
    activeTab: "monitor",
    monitor: null,
    schaleTablesExpanded: false,
    settingsGroups: [],
    savedValues: {},
    draftValues: {},
    dirty: new Set(),
    pollTimer: null,
    cardsTimer: null,
    tickTimer: null,
    aliases: [],
    editingAlias: "",
    previewTimer: null,
    modalResolver: null,
    busyActions: new Set(),
    logs: [],
  };

  // ==================== 纯安全 DOM 节点构造（全部走 textContent） ====================
  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === undefined || v === null) continue;
        if (k === "className") {
          node.className = v;
        } else if (k === "text") {
          node.textContent = String(v);
        } else if (k.startsWith("on") && typeof v === "function") {
          node.addEventListener(k.slice(2).toLowerCase(), v);
        } else if (k === "checked" || k === "disabled" || k === "value") {
          node[k] = v;
        } else {
          node.setAttribute(k, String(v));
        }
      }
    }
    if (children !== undefined && children !== null) {
      const list = Array.isArray(children) ? children : [children];
      for (const child of list) {
        if (child === undefined || child === null || child === false) continue;
        if (typeof child === "string" || typeof child === "number") {
          node.appendChild(document.createTextNode(String(child)));
        } else {
          node.appendChild(child);
        }
      }
    }
    return node;
  }

  function clearNode(node) {
    if (!node) return;
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function formatDuration(seconds) {
    const sec = Math.max(0, Math.floor(Number(seconds) || 0));
    const days = Math.floor(sec / 86400);
    const rem1 = sec % 86400;
    const hours = Math.floor(rem1 / 3600);
    const rem2 = rem1 % 3600;
    const mins = Math.floor(rem2 / 60);
    const secs = rem2 % 60;
    if (days > 0) return hours > 0 ? `${days} 天 ${hours} 小时` : `${days} 天`;
    if (hours > 0) return mins > 0 ? `${hours} 小时 ${mins} 分` : `${hours} 小时`;
    if (mins > 0) return secs > 0 ? `${mins} 分 ${secs} 秒` : `${mins} 分`;
    return `${secs} 秒`;
  }

  function healthToPillClass(health) {
    if (health === "ok") return "pill pill-ok";
    if (health === "busy") return "pill pill-brand";
    if (health === "danger") return "pill pill-danger";
    if (health === "warn") return "pill pill-warn";
    return "pill pill-muted";
  }

  function logLevelToPillClass(level) {
    if (level === "ok") return "pill pill-ok";
    if (level === "warn") return "pill pill-warn";
    if (level === "error") return "pill pill-danger";
    return "pill pill-brand";
  }

  // ==================== Bridge 请求封装 ====================
  async function apiGet(endpoint) {
    const b = getBridge();
    if (!b || typeof b.apiGet !== "function") {
      throw new Error("未检测到 AstrBot 面板桥接环境（AstrBotPluginView）");
    }
    return b.apiGet(endpoint);
  }

  async function apiPost(endpoint, payload) {
    const b = getBridge();
    if (!b || typeof b.apiPost !== "function") {
      throw new Error("未检测到 AstrBot 面板桥接环境（AstrBotPluginView）");
    }
    return b.apiPost(endpoint, payload || {});
  }

  // ==================== Toast & Modal ====================
  function toast(message, kind = "info") {
    const stack = $("toast-stack");
    const item = el("div", { className: `toast ${kind}`, text: message });
    stack.appendChild(item);
    window.setTimeout(() => {
      item.remove();
    }, 3800);
  }

  function confirmModal(title, body, confirmText = "确认", danger = false) {
    return new Promise((resolve) => {
      state.modalResolver = resolve;
      $("modal-title").textContent = title;
      $("modal-body").textContent = body;
      const btnConfirm = $("modal-confirm");
      btnConfirm.textContent = confirmText;
      btnConfirm.className = danger ? "btn btn-danger" : "btn btn-primary";
      $("modal-backdrop").classList.remove("hidden");
    });
  }

  function closeModal(result) {
    $("modal-backdrop").classList.add("hidden");
    if (state.modalResolver) {
      const fn = state.modalResolver;
      state.modalResolver = null;
      fn(result);
    }
  }

  // ==================== 主题与导航 ====================
  function applyTheme(isDark) {
    document.documentElement.dataset.theme = isDark ? "dark" : "light";
  }

  function switchTab(tab) {
    if (!TAB_META[tab]) return;
    state.activeTab = tab;

    document.querySelectorAll(".nav-item").forEach((btn) => {
      const active = btn.dataset.tab === tab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tab}`);
    });

    $("page-title").textContent = TAB_META[tab].title;
    $("page-desc").textContent = TAB_META[tab].desc;
    $("btn-save-top").classList.toggle("hidden", tab !== "settings" && state.dirty.size === 0);

    if (tab === "monitor") loadMonitor(true);
    if (tab === "cards") loadCardsStatus();
    if (tab === "settings" && !state.settingsGroups.length) loadSettings();
    if (tab === "aliases") loadAliases();
    if (tab === "font") {
      loadFontStatus();
      renderAuditLogTable();
    }
  }

  function setRuntime(kind, text) {
    const dot = $("runtime-dot");
    dot.className = `status-dot ${kind}`;
    $("runtime-text").textContent = text;
  }

  function setGlobalAlert(text, danger = false) {
    const bar = $("global-alert");
    if (!text) {
      bar.classList.add("hidden");
      bar.textContent = "";
      return;
    }
    bar.textContent = text;
    bar.className = danger ? "alert-bar danger" : "alert-bar";
  }

  // ==================== 实时操作日志渲染 ====================
  function setOpsLogs(logs) {
    if (Array.isArray(logs)) {
      state.logs = logs;
    }
    renderOpsLogPanel();
    renderAuditLogTable();
  }

  function renderOpsLogPanel() {
    const box = $("ops-log-list");
    const countEl = $("ops-log-count");
    clearNode(box);
    const list = state.logs || [];
    countEl.textContent = `${list.length} 条记录`;
    if (!list.length) {
      box.appendChild(
        el("div", {
          className: "muted-text",
          text: "尚无维护操作记录，执行任意清理、同步或重绘后将在此实时回显。",
        })
      );
      return;
    }
    for (const item of list.slice(0, 20)) {
      box.appendChild(
        el("div", { className: "ops-log-row" }, [
          el("span", { className: "ops-log-ts", text: item.time || "—" }),
          el("span", { className: logLevelToPillClass(item.level), text: item.action || "ops" }),
          el("span", { className: "ops-log-msg", text: item.summary || "" }),
        ])
      );
    }
  }

  function renderAuditLogTable() {
    const tbody = $("diag-log-tbody");
    clearNode(tbody);
    const list = state.logs || [];
    if (!list.length) {
      tbody.appendChild(
        el("tr", null, [
          el("td", { colspan: 4, className: "muted-cell", text: "本次进程运行期间暂无面板维护操作日志" }),
        ])
      );
      return;
    }
    for (const item of list) {
      tbody.appendChild(
        el("tr", null, [
          el("td", { className: "mono", text: item.time || "—" }),
          el("td", null, [el("span", { className: logLevelToPillClass(item.level), text: item.level || "info" })]),
          el("td", { className: "mono", text: item.action || "—" }),
          el("td", { text: item.summary || "" }),
        ])
      );
    }
  }

  // ==================== 总览（顶栏/侧边栏轻量同步） ====================
  async function loadOverview() {
    try {
      const res = await apiGet("panel/overview");
      $("brand-title").textContent = res.display_name || "蔚蓝档案数值查询";
      $("plugin-version").textContent = `v${res.version || "0.9.1"}`;
      $("runtime-uptime").textContent = `运行时长：${res.uptime_human || "—"}`;
      const dataDir = res.data_dir || "未知";
      const dirEl = $("plugin-data-dir");
      dirEl.textContent = `数据目录：${dataDir}`;
      dirEl.title = dataDir;

      const sum = res.summary || {};
      $("pill-students").textContent = `学生：${sum.students ?? 0}`;
      $("pill-arona").textContent = `Arona：${sum.arona_mode_label || "未知"}`;

      const badgeMon = $("badge-monitor");
      badgeMon.textContent = `${sum.streams_ready ?? 0}/${sum.streams_total ?? 6}`;
      badgeMon.className =
        (sum.streams_ready ?? 0) >= (sum.streams_total ?? 6) ? "nav-badge ok" : "nav-badge warn";

      const badgeCards = $("badge-cards");
      badgeCards.textContent = `${sum.cards_ready ?? 0}/${sum.cards_total ?? 0}`;
      badgeCards.className = sum.cards_running
        ? "nav-badge warn"
        : sum.cards_total > 0 && sum.cards_ready === sum.cards_total
          ? "nav-badge ok"
          : "nav-badge";

      const badgeAliases = $("badge-aliases");
      badgeAliases.textContent = String(sum.aliases_total ?? 0);
      badgeAliases.className = sum.aliases_invalid > 0 ? "nav-badge warn" : "nav-badge";

      const badgeFont = $("badge-font");
      badgeFont.textContent = sum.font_ok ? "就绪" : "缺失";
      badgeFont.className = sum.font_ok ? "nav-badge ok" : "nav-badge danger";

      const tasks = res.tasks || {};
      const anyRunning = Boolean(tasks.cards || tasks.kivo || tasks.review || tasks.font);
      setRuntime(anyRunning ? "busy" : "ok", anyRunning ? "后台任务运行中" : "运行正常");

      const warnings = [];
      if (!sum.font_ok) warnings.push("T2I 字体未就绪，文本转图片可能出现方块（可点「强制下载 / 修复字体」）");
      if (!sum.students) warnings.push("SchaleDB 角色数据尚未同步，请点击「强制刷新全部上游」拉取");
      if (sum.aliases_invalid > 0) warnings.push(`别名表中有 ${sum.aliases_invalid} 条未匹配到学生的别名，建议前往「别名表管理」核对`);
      setGlobalAlert(warnings.join("；"), !sum.font_ok && !sum.students);
    } catch (err) {
      setRuntime("err", "连接异常");
      setGlobalAlert(`无法获取面板总览：${err.message || err}`, true);
    }
  }

  // ==================== Tab 1: 运行监视与运维总览 ====================
  function updateLiveCountdowns() {
    const mon = state.monitor;
    if (!mon) return;
    const nowSec = Date.now() / 1000;

    // 1) 更新顶部第 4 张 KPI 卡（下次自动更新倒计时）
    const nxt = mon.next_auto_update || {};
    const valEl = $("kpi-mon-next");
    const subEl = $("kpi-mon-next-sub");
    const pillEl = $("kpi-mon-next-pill");
    if (nxt.next_ts && nxt.next_ts > 0) {
      const remain = Math.floor(nxt.next_ts - nowSec);
      if (remain <= 0) {
        valEl.textContent = "已到期";
        pillEl.textContent = "待按需触发";
        pillEl.className = "pill pill-warn";
      } else {
        valEl.textContent = formatDuration(remain);
        pillEl.textContent = nxt.interval_label || "按需懒刷新";
        pillEl.className = "pill pill-brand";
      }
      subEl.textContent = `${nxt.label || "上游数据"} · ${nxt.next_at || "—"}`;
    } else {
      valEl.textContent = nxt.in_human || "待首次同步";
      pillEl.textContent = "未排程";
      pillEl.className = "pill pill-muted";
      subEl.textContent = nxt.label || "尚无已同步数据源";
    }

    // 2) 更新表格中所有带 data-next-ts 的倒计时单元格
    document.querySelectorAll("[data-next-ts]").forEach((node) => {
      const ts = Number(node.getAttribute("data-next-ts") || 0);
      if (!ts) return;
      const rem = Math.floor(ts - nowSec);
      if (rem <= 0) {
        node.textContent = "已到期（下次查询/刷新触发）";
        node.classList.add("countdown-overdue");
      } else {
        node.textContent = `约 ${formatDuration(rem)} 后`;
        node.classList.remove("countdown-overdue");
      }
    });
  }

  function ensureCountdownTicker() {
    if (state.tickTimer) return;
    state.tickTimer = window.setInterval(updateLiveCountdowns, 1000);
  }

  function scheduleMonitorPoll(shouldPoll) {
    if (state.pollTimer) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (shouldPoll) {
      state.pollTimer = window.setInterval(() => {
        if (state.activeTab === "monitor") {
          loadMonitor(true);
        }
      }, 4000);
    }
  }

  function renderMonitor(res) {
    state.monitor = res;
    const plug = res.plugin || {};
    const kpis = res.kpis || {};
    const tasks = res.tasks || {};

    $("brand-title").textContent = plug.display_name || "蔚蓝档案数值查询";
    $("plugin-version").textContent = `v${plug.version || "0.9.1"}`;
    $("runtime-uptime").textContent = `运行时长：${res.uptime_human || "—"}`;
    const dataDir = plug.data_dir || "未知";
    const dirEl = $("plugin-data-dir");
    dirEl.textContent = `数据目录：${dataDir}`;
    dirEl.title = dataDir;

    $("pill-students").textContent = `学生：${kpis.students ?? 0}`;
    const aronaStream = (res.streams || {}).arona || {};
    if (aronaStream.mode === "proxy") {
      const sc = Number(aronaStream.source_count || 0);
      const strat = aronaStream.strategy === "failover" ? "主备" : "轮询";
      $("pill-arona").textContent = sc > 1 ? `Arona：中转池 ${sc} 源 (${strat})` : "Arona：中转 1 源";
    } else {
      $("pill-arona").textContent = `Arona：${kpis.arona_mode_label || "未知"}`;
    }
    $("pill-refreshed").textContent = `采集：${(res.generated_at || "").slice(11) || "刚刚"}`;

    // 侧边栏角标同步
    const sReady = kpis.streams_ready ?? 0;
    const sTotal = kpis.streams_total ?? 6;
    const badgeMon = $("badge-monitor");
    badgeMon.textContent = `${sReady}/${sTotal}`;
    badgeMon.className = sReady >= sTotal ? "nav-badge ok" : "nav-badge warn";

    const badgeCards = $("badge-cards");
    badgeCards.textContent = `${kpis.cards_ready ?? 0}/${kpis.cards_total ?? 0}`;
    badgeCards.className = kpis.cards_running
      ? "nav-badge warn"
      : kpis.cards_total > 0 && kpis.cards_ready === kpis.cards_total
        ? "nav-badge ok"
        : "nav-badge";

    const badgeAliases = $("badge-aliases");
    badgeAliases.textContent = String(kpis.aliases_total ?? 0);
    badgeAliases.className = kpis.aliases_invalid > 0 ? "nav-badge warn" : "nav-badge";

    const badgeFont = $("badge-font");
    badgeFont.textContent = kpis.font_ok ? "就绪" : "缺失";
    badgeFont.className = kpis.font_ok ? "nav-badge ok" : "nav-badge danger";

    const anyRunning = Boolean(tasks.cards || tasks.kivo || tasks.review || tasks.font);
    setRuntime(anyRunning ? "busy" : "ok", anyRunning ? "后台任务运行中" : "运行正常");

    // 4 张顶部 KPI 状态卡
    $("kpi-mon-streams").textContent = `${sReady} / ${sTotal} 就绪`;
    const stPill = $("kpi-mon-streams-pill");
    stPill.textContent = sReady >= sTotal ? "全链路健康" : "有待处理项";
    stPill.className = sReady >= sTotal ? "pill pill-ok" : "pill pill-warn";
    $("kpi-mon-streams-sub").textContent =
      `SchaleDB 核心表：${kpis.schale_tables_ready ?? 0}/${kpis.schale_tables_total ?? 10} · 学生 ${kpis.students ?? 0} 名`;

    $("kpi-mon-cards-ver").textContent = `排版 ${kpis.cards_schema_version_label || "v2"}`;
    $("kpi-mon-cards").textContent = `${kpis.cards_ready ?? 0} / ${kpis.cards_total ?? 0} 就绪`;
    const latestRender = kpis.cards_latest_rendered_at || "尚未渲染";
    const avgMs = kpis.cards_avg_render_ms ? `${kpis.cards_avg_render_ms} ms` : "—";
    $("kpi-mon-cards-sub").textContent =
      `最新渲染：${latestRender} · 平均耗时：${avgMs}` +
      (kpis.cards_stale || kpis.cards_missing ? ` · 待处理 ${(kpis.cards_stale || 0) + (kpis.cards_missing || 0)}` : "");

    $("kpi-mon-cache").textContent =
      `${kpis.mem_cache_total_entries ?? 0} 条 · ${kpis.disk_cache_total_mb ?? 0} MB`;
    const bd = kpis.disk_cache_breakdown || {};
    $("kpi-mon-cache-sub").textContent =
      `成品图 ${bd.cards_prebuilt ?? 0}M · 素材 ${bd.card_assets ?? 0}M · 测评 ${bd.review_cards ?? 0}M · DB ${bd.cards_index_db ?? 0}M · 数据 ${bd.data_json ?? 0}M`;

    const nxt = res.next_auto_update || {};
    $("mon-schedule-note").textContent =
      nxt.schedule_note || "采用按需懒刷新机制：到期后将在下次查询、重载预热或手工刷新时触发更新。";

    // 渲染 6 条数据流表
    renderStreamsTable(res.stream_rows || [], res.streams || {});
    renderSchaleTables(res.schaledb_tables || [], (res.streams || {}).schaledb || {});
    renderMemoryCachesTable(res.memory_caches || [], res.memory_cache_total ?? 0);
    renderDiskCachesTable(res.disk_caches || [], res.disk_cache_total_mb ?? 0);

    // 运维卡片按钮联动
    $("btn-ops-cards-stop").disabled = !Boolean(tasks.cards);
    $("btn-ops-cards-inc").disabled = Boolean(tasks.cards);

    const fontInfo = (res.streams || {}).font || {};
    $("ops-font-brief").textContent = fontInfo.ok
      ? `字体已就绪：${fontInfo.ready_files ?? 2}/${fontInfo.total_files ?? 2} 个文件 · 共 ${fontInfo.total_size_mb ?? 0} MB · 缺字 0`
      : `字体异常：${fontInfo.ready_files ?? 0}/${fontInfo.total_files ?? 2} 就绪 · 缺字 ${fontInfo.missing_count ?? 0}（请点击修复）`;

    // 告警条
    const warnings = [];
    if (!kpis.font_ok) warnings.push("T2I 字体未就绪，文本转图片可能出现方块");
    if (!kpis.students) warnings.push("SchaleDB 角色数据尚未同步");
    if (kpis.aliases_invalid > 0) warnings.push(`别名表中有 ${kpis.aliases_invalid} 条未匹配学生`);
    setGlobalAlert(warnings.join("；"), !kpis.font_ok && !kpis.students);

    setOpsLogs(res.logs || []);
    updateLiveCountdowns();
    ensureCountdownTicker();
    scheduleMonitorPoll(anyRunning);
  }

  function formatAronaPoolSummary(aronaInfo, fallbackSummary) {
    if (aronaInfo && aronaInfo.mode === "proxy") {
      const count = Number(aronaInfo.source_count || 0);
      const hf = Number(aronaInfo.healthy_friends ?? count);
      const hr = Number(aronaInfo.healthy_raid ?? count);
      const strat = aronaInfo.strategy === "failover" ? "主备" : "轮询";
      if (count > 1) {
        return `中转池 ${count} 源 (${strat}) · friends ${hf}/${count} · raid ${hr}/${count}`;
      }
      if (count === 1) {
        return hf === 1 && hr === 1 ? "中转 1 源" : `中转 1 源 · friends ${hf}/1 · raid ${hr}/1`;
      }
    }
    return fallbackSummary || "—";
  }

  function formatAronaSourcesBrief(aronaInfo) {
    if (!aronaInfo || aronaInfo.mode !== "proxy") return "";
    const list = Array.isArray(aronaInfo.sources) ? aronaInfo.sources : [];
    if (!list.length) return "";
    const parts = [];
    for (const src of list) {
      if (!src || typeof src !== "object") continue;
      const name = String(src.label || src.id || "source");
      const q = Number(src.quarantined_s || 0);
      const err = Number(src.error_cooldown_s || 0);
      const fcd = Number(src.friends_cooldown_s || 0);
      const rcd = Number(src.raid_cooldown_s || 0);
      if (q > 0) {
        parts.push(`${name}(隔离 ${q}s)`);
      } else if (err > 0) {
        parts.push(`${name}(异常 ${err}s)`);
      } else if (fcd > 0 || rcd > 0) {
        const cds = [];
        if (fcd > 0) cds.push(`friends ${fcd}s`);
        if (rcd > 0) cds.push(`raid ${rcd}s`);
        parts.push(`${name}(冷却 ${cds.join("/")})`);
      } else if (list.length > 1) {
        parts.push(`${name}(正常)`);
      }
    }
    return parts.join(" · ");
  }

  function renderStreamsTable(rows, streams = {}) {
    const tbody = $("mon-streams-tbody");
    clearNode(tbody);
    if (!rows.length) {
      tbody.appendChild(
        el("tr", null, [el("td", { colspan: 7, className: "muted-cell", text: "暂无数据流遥测" })])
      );
      return;
    }

    for (const row of rows) {
      const nextCellChildren = [];
      if (row.next_refresh_ts && row.next_refresh_ts > 0) {
        nextCellChildren.push(
          el("div", {
            className: row.overdue ? "countdown-overdue mono-num" : "mono-num",
            "data-next-ts": String(row.next_refresh_ts),
            text: row.countdown || "—",
          })
        );
        nextCellChildren.push(
          el("div", { className: "stream-cycle mono", text: row.next_refresh_at || "" })
        );
      } else {
        nextCellChildren.push(el("div", { text: row.countdown || "—" }));
      }

      let actionBtn = null;
      if (row.action === "sync_schaledb") {
        actionBtn = el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm",
          text: row.running ? "探测中…" : "立即刷新",
          disabled: Boolean(row.running),
          onClick: () => runSourceSync("schaledb", true),
        });
      } else if (row.action === "sync_kivo") {
        actionBtn = el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm",
          text: row.running ? "同步中…" : "立即刷新",
          disabled: Boolean(row.running),
          onClick: () => runSourceSync("kivo", true),
        });
      } else if (row.action === "sync_review") {
        actionBtn = el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm",
          text: row.running ? "同步中…" : "立即刷新",
          disabled: Boolean(row.running),
          onClick: () => runSourceSync("review", true),
        });
      } else if (row.action === "check_arona") {
        actionBtn = el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm",
          text: "连通自检",
          onClick: () => runAronaCheck(),
        });
      } else if (row.action === "clear_query_cache") {
        actionBtn = el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm",
          text: "清查询缓存",
          onClick: () => runCacheClear("query", false),
        });
      } else if (row.action === "fix_font") {
        actionBtn = el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm",
          text: row.running ? "修复中…" : "检测 / 修复",
          disabled: Boolean(row.running),
          onClick: () => runFontDownload(),
        });
      }

      const nameCellChildren = [
        el("div", { className: "stream-name-cell", text: row.name }),
        el("div", { className: "stream-cycle", text: row.cycle_label || "" }),
      ];

      const summaryCellChildren = [];
      if (row.key === "arona") {
        const aronaInfo = (streams && streams.arona) || {};
        summaryCellChildren.push(
          el("div", { text: formatAronaPoolSummary(aronaInfo, row.summary) })
        );
        const sourcesBrief = formatAronaSourcesBrief(aronaInfo);
        if (sourcesBrief) {
          summaryCellChildren.push(el("div", { className: "stream-cycle", text: sourcesBrief }));
        }
        summaryCellChildren.push(
          el("div", { className: "stream-cycle mono", text: row.version_info || "" })
        );
      } else {
        summaryCellChildren.push(el("div", { text: row.summary || "—" }));
        summaryCellChildren.push(
          el("div", { className: "stream-cycle mono", text: row.version_info || "" })
        );
      }

      tbody.appendChild(
        el("tr", null, [
          el("td", null, nameCellChildren),
          el("td", null, [
            el("span", { className: healthToPillClass(row.health), text: row.health_label || "—" }),
          ]),
          el("td", null, summaryCellChildren),
          el("td", { className: "mono", text: row.updated_at || "—" }),
          el("td", null, nextCellChildren),
          el("td", { className: "mono", text: row.disk_size_mb > 0 ? `${row.disk_size_mb} MB` : "内存态" }),
          el("td", { className: "col-actions" }, [
            el("div", { className: "row-actions" }, [actionBtn]),
          ]),
        ])
      );
    }
  }

  function renderSchaleTables(tables, schaleMeta) {
    const tbody = $("mon-schale-tables-tbody");
    clearNode(tbody);
    $("mon-schale-meta-line").textContent =
      `ETag：${schaleMeta.etag || "无"} ｜ 最近探测：${schaleMeta.checked_at || "—"} ｜ 下次 7d 兜底：${schaleMeta.next_full_refresh_at || "—"}`;

    if (!tables.length) {
      tbody.appendChild(
        el("tr", null, [el("td", { colspan: 7, className: "muted-cell", text: "暂无表数据" })])
      );
      return;
    }

    for (const t of tables) {
      const cdNode = t.next_refresh_ts
        ? el("span", {
            className: t.expired ? "countdown-overdue mono-num" : "mono-num",
            "data-next-ts": String(t.next_refresh_ts),
            text: t.expires_in_human || "—",
          })
        : el("span", { className: "muted-text", text: "未同步" });

      tbody.appendChild(
        el("tr", null, [
          el("td", null, [
            el("div", { className: "stream-name-cell", text: t.label }),
            el("div", { className: "stream-cycle mono", text: t.file }),
          ]),
          el("td", null, [
            el("span", {
              className: t.ready ? "pill pill-ok" : "pill pill-warn",
              text: t.ready ? "就绪" : "缺失",
            }),
          ]),
          el("td", { className: "mono", text: String(t.record_count ?? 0) }),
          el("td", { className: "mono", text: `${t.size_kb ?? 0} KB` }),
          el("td", { className: "mono", text: t.updated_at || "—" }),
          el("td", null, [cdNode]),
          el("td", null, [
            el("span", {
              className: t.in_mem_cache ? "pill pill-brand" : "pill pill-muted",
              text: t.in_mem_cache ? "热缓存" : "冷态",
            }),
          ]),
        ])
      );
    }
  }

  function renderMemoryCachesTable(rows, totalEntries) {
    $("mon-mem-total").textContent = `${totalEntries} 条`;
    const tbody = $("mon-mem-tbody");
    clearNode(tbody);
    if (!rows.length) {
      tbody.appendChild(
        el("tr", null, [el("td", { colspan: 3, className: "muted-cell", text: "无内存缓存数据" })])
      );
      return;
    }

    for (const r of rows) {
      const capText = r.max ? `${r.entries} / ${r.max}` : `${r.entries} 条`;
      tbody.appendChild(
        el("tr", null, [
          el("td", { className: "stream-name-cell", text: r.label }),
          el("td", { className: "mono", text: capText }),
          el("td", { className: "muted-text", text: r.note || "—" }),
        ])
      );
    }
  }

  function renderDiskCachesTable(rows, totalMb) {
    $("mon-disk-total").textContent = `${totalMb} MB`;
    const tbody = $("mon-disk-tbody");
    clearNode(tbody);
    if (!rows.length) {
      tbody.appendChild(
        el("tr", null, [el("td", { colspan: 4, className: "muted-cell", text: "无磁盘占用数据" })])
      );
      return;
    }

    const maxBytes = Math.max(1, ...rows.map((r) => Number(r.size_bytes || 0)));
    for (const r of rows) {
      const pct = Math.min(100, Math.round((Number(r.size_bytes || 0) * 100) / maxBytes));
      const fill = el("div", { className: "disk-bar-fill" });
      fill.style.width = `${r.size_bytes > 0 ? Math.max(4, pct) : 0}%`;

      const actionNode = r.clearable
        ? el("button", {
            type: "button",
            className: "btn btn-warn btn-sm",
            text: "清理",
            disabled: Number(r.file_count || 0) === 0,
            onClick: () => runCacheClear(r.clear_target, true),
          })
        : el("span", { className: "muted-text", text: "保留" });

      tbody.appendChild(
        el("tr", null, [
          el("td", null, [
            el("div", { className: "stream-name-cell", text: r.label }),
            el("div", { className: "stream-cycle", text: r.note || "" }),
          ]),
          el("td", { className: "mono", text: `${r.file_count ?? 0} 个` }),
          el("td", null, [
            el("div", { className: "disk-bar-wrap" }, [
              el("div", { className: "disk-bar-track" }, [fill]),
              el("span", { className: "mono", text: `${r.size_mb ?? 0} MB` }),
            ]),
          ]),
          el("td", { className: "col-actions-sm" }, [actionNode]),
        ])
      );
    }
  }

  async function loadMonitor(silent = false) {
    try {
      const res = await apiGet("panel/monitor");
      renderMonitor(res);
    } catch (err) {
      scheduleMonitorPoll(false);
      setRuntime("err", "连接异常");
      if (!silent) toast(`读取监视大盘失败：${err.message || err}`, "err");
      setGlobalAlert(`无法读取运行监视大盘：${err.message || err}`, true);
    }
  }

  // ==================== 管理员运维操作 ====================
  async function runWithBusy(key, btnId, busyText, taskFn) {
    if (state.busyActions.has(key)) return;
    state.busyActions.add(key);
    const btn = btnId ? $(btnId) : null;
    const oldText = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      if (busyText) btn.textContent = busyText;
    }
    try {
      return await taskFn();
    } finally {
      state.busyActions.delete(key);
      if (btn) {
        btn.disabled = false;
        if (busyText) btn.textContent = oldText;
      }
    }
  }

  async function runCacheClear(target, needConfirm) {
    if (needConfirm) {
      const descMap = {
        card_assets: "将删除 data/card_assets/ 下的全部角色立绘与图标缓存（绝不触碰成品图、别名表与凭据）。下次重绘卡片时会自动按需补下。",
        review_images: "将删除 data/review_cards/ 下的测评卡本地图片缓存（绝不删除测评卡索引 review_cards.json 与凭据）。",
      };
      const ok = await confirmModal(
        "确认清理磁盘素材缓存？",
        descMap[target] || `即将清理 ${target} 缓存。`,
        "确认清理",
        true
      );
      if (!ok) return;
    }

    const btnMap = {
      memory: "btn-ops-clear-memory",
      query: "btn-ops-clear-query",
      sessions: "btn-ops-clear-sessions",
      card_assets: "btn-ops-clear-assets",
      review_images: "btn-ops-clear-review-img",
    };
    await runWithBusy(`cache:${target}`, btnMap[target], "清理中…", async () => {
      try {
        const res = await apiPost("panel/cache/clear", { target });
        toast(res.message || "缓存清理完成", "ok");
        if (Array.isArray(res.logs)) setOpsLogs(res.logs);
        await loadMonitor(true);
      } catch (err) {
        toast(`缓存清理失败：${err.message || err}`, "err");
      }
    });
  }

  async function runSourceSync(source, force) {
    const btnMap = {
      all: "btn-ops-sync-all",
      schaledb: "btn-ops-sync-schale",
      kivo: "btn-ops-sync-kivo",
      review: "btn-ops-sync-review",
    };
    await runWithBusy(`sync:${source}`, btnMap[source], "同步中…", async () => {
      try {
        const res = await apiPost("panel/sources/sync", { source, force: Boolean(force) });
        toast(res.message || "数据源同步已触发", res.ok ? "ok" : "warn");
        if (Array.isArray(res.logs)) setOpsLogs(res.logs);
        // 顺带校验数据源状态接口
        await apiGet("panel/sources/status");
        await loadMonitor(true);
      } catch (err) {
        toast(`数据源同步失败：${err.message || err}`, "err");
      }
    });
  }

  async function runAronaCheck() {
    const srv = Number($("select-ops-arona-srv").value || 1);
    const box = $("mon-arona-result");
    await runWithBusy("arona-check", "btn-ops-arona-check", "检测中…", async () => {
      try {
        const res = await apiPost("panel/sources/arona/check", { server: srv });
        clearNode(box);
        box.classList.remove("hidden");
        box.className = res.reachable ? "result-box ok" : "result-box bad";
        box.appendChild(el("div", { text: res.summary || (res.reachable ? "连通正常" : "连通失败") }));
        const poolExtra =
          res.mode === "proxy" && Number(res.source_count || 0) > 1
            ? `（friends ${res.healthy_friends ?? 0}/${res.source_count} · raid ${res.healthy_raid ?? 0}/${res.source_count}）`
            : "";
        box.appendChild(
          el("div", {
            className: "hint-text",
            text: `模式：${res.mode_label || "—"}${poolExtra} ｜ 延迟：${res.latency_ms ?? 0} ms ｜ 时间：${res.checked_at || "—"}（已严格脱敏）`,
          })
        );
        if (Array.isArray(res.logs)) setOpsLogs(res.logs);
        toast(res.summary || "Arona 自检完成", res.reachable ? "ok" : "err");
        await loadMonitor(true);
      } catch (err) {
        toast(`Arona 连通自检失败：${err.message || err}`, "err");
      }
    });
  }

  async function runOpsSingleCardRebuild(event) {
    event.preventDefault();
    const kw = $("input-ops-card-kw").value.trim();
    if (!kw) {
      toast("请先输入角色名（例如：若藻、水星野）", "warn");
      return;
    }
    const box = $("ops-card-result");
    await runWithBusy("ops-card-rebuild", "btn-ops-card-rebuild", "重绘中…", async () => {
      try {
        const res = await apiPost("panel/cards/test", { keyword: kw, force: true });
        renderCardTestBox(box, res, (s) => {
          $("input-ops-card-kw").value = s;
        });
        if (Array.isArray(res.logs)) setOpsLogs(res.logs);
        if (res.ok) {
          toast(`已重绘「${res.name}」（${res.schema_version_label || "v2"} · ${res.elapsed_ms}ms）`, "ok");
          await loadMonitor(true);
        }
      } catch (err) {
        toast(`单卡重绘失败：${err.message || err}`, "err");
      }
    });
  }

  function renderCardTestBox(box, res, onPickSuggest) {
    clearNode(box);
    box.classList.remove("hidden");
    if (res.ok) {
      box.className = "result-box ok";
      box.appendChild(
        el("div", {
          text: `✓ 重绘成功：${res.name}（ID: ${res.id}） · ${res.cached ? "缓存命中" : "现场重绘"}`,
        })
      );
      const grid = el("div", { className: "result-grid" }, [
        el("div", null, [
          el("div", { className: "result-item-label", text: "卡片编码 (card_code)" }),
          el("div", { className: "result-item-val mono", text: res.card_code || "—" }),
        ]),
        el("div", null, [
          el("div", { className: "result-item-label", text: "排版版本" }),
          el("div", { className: "result-item-val mono", text: res.schema_version_label || "v2" }),
        ]),
        el("div", null, [
          el("div", { className: "result-item-label", text: "渲染时间" }),
          el("div", { className: "result-item-val mono", text: res.rendered_at || "—" }),
        ]),
        el("div", null, [
          el("div", { className: "result-item-label", text: "渲染耗时 / 体积" }),
          el("div", { className: "result-item-val", text: `${res.elapsed_ms ?? 0} ms · ${res.file_size_kb ?? 0} KB` }),
        ]),
        el("div", null, [
          el("div", { className: "result-item-label", text: "测评卡拼接" }),
          el("div", { className: "result-item-val", text: res.has_review ? "已拼接" : "未拼接 / 无测评卡" }),
        ]),
      ]);
      box.appendChild(grid);
    } else {
      box.className = "result-box bad";
      box.appendChild(el("div", { text: `✗ ${res.reason || "未能生成卡片"}` }));
      const sugg = res.suggest || [];
      if (sugg.length) {
        const chips = el("div", { className: "suggest-chips" });
        for (const s of sugg) {
          chips.appendChild(
            el("button", {
              type: "button",
              className: "chip",
              text: s,
              onClick: () => {
                if (onPickSuggest) onPickSuggest(s);
              },
            })
          );
        }
        box.appendChild(el("div", { className: "action-row" }, ["你是不是想找：", chips]));
      }
    }
  }

  // ==================== Tab 2: 卡片库明细与调试 ====================
  function scheduleCardsPoll(shouldPoll) {
    if (state.cardsTimer) {
      window.clearInterval(state.cardsTimer);
      state.cardsTimer = null;
    }
    if (shouldPoll) {
      state.cardsTimer = window.setInterval(() => {
        if (state.activeTab === "cards") {
          loadCardsStatus(true);
        }
      }, 3000);
    }
  }

  function renderCardsStatus(res) {
    const total = res.total_students ?? 0;
    const ready = res.ready ?? 0;
    const stale = res.stale ?? 0;
    const missing = res.missing ?? 0;
    const pct = Number(res.progress_pct ?? 0);
    const running = Boolean(res.running);

    $("cards-schema-pill").textContent = `排版 ${res.schema_version_label || "v2"}`;
    const pill = $("cards-running-pill");
    pill.textContent = running ? "预生成运行中…" : total > 0 && ready === total ? "全部就绪" : "空闲";
    pill.className = running ? "pill pill-brand" : total > 0 && ready === total ? "pill pill-ok" : "pill pill-muted";

    $("cards-progress-label").textContent = `就绪进度：${ready} / ${total} 名学生`;
    $("cards-progress-pct").textContent = `${pct.toFixed(1)}%`;
    $("cards-progress-bar").style.width = `${Math.max(0, Math.min(100, pct))}%`;

    $("kpi-cards-ready").textContent = String(ready);
    $("kpi-cards-stale").textContent = String(stale);
    $("kpi-cards-missing").textContent = String(missing);
    $("kpi-cards-size").textContent = `${res.total_size_mb ?? 0} MB`;

    $("cards-review-summary").textContent =
      `含测评卡拼接：${res.with_review ?? 0} 张（当前配置：${res.include_review ? "开启" : "关闭"}）`;
    $("cards-db-summary").textContent =
      `SQLite 索引库（${res.db_name || "cards_index.db"}）：${res.db_exists ? `${res.db_size_mb ?? 0} MB` : "尚未创建"}`;
    $("cards-assets-summary").textContent =
      `图标素材缓存：${res.assets_file_count ?? 0} 个文件 · ${res.assets_size_mb ?? 0} MB`;
    $("cards-timing-summary").textContent =
      `最新渲染：${res.latest_rendered_at || "—"} · 平均耗时：${res.avg_render_ms || 0} ms（${res.min_render_ms || 0}~${res.max_render_ms || 0} ms）`;
    $("cards-earliest-summary").textContent = `最早渲染：${res.earliest_rendered_at || "—"}`;
    $("cards-orphan-summary").textContent =
      `成品图文件：${res.prebuilt_file_count ?? 0} 张（孤儿图 ${res.orphan_file_count ?? 0} 张）`;

    const lr = res.last_run;
    $("cards-lastrun-summary").textContent = lr
      ? `上次预构建（${lr.mode === "force" ? "全量" : "增量"}）：新生成 ${lr.built ?? 0} / 跳过 ${lr.skipped ?? 0} / 失败 ${lr.failed ?? 0}，耗时 ${lr.elapsed_s ?? 0}s（${lr.finished_at || "—"}）`
      : "上次预构建：本次进程尚未触发";

    $("btn-cards-stop").disabled = !running;
    $("btn-cards-incremental").disabled = running;
    $("btn-ops-cards-stop").disabled = !running;
    $("btn-ops-cards-inc").disabled = running;

    const notice = $("cards-notice");
    if (res.notice) {
      notice.textContent = res.notice;
      notice.classList.remove("hidden");
    } else {
      notice.classList.add("hidden");
      notice.textContent = "";
    }

    // 待更新 / 未生成明细表
    const pendingTbody = $("cards-pending-tbody");
    clearNode(pendingTbody);
    const staleItems = res.stale_items || [];
    const missingItems = res.missing_items || [];
    const totalPending = stale + missing;
    $("cards-pending-summary").textContent =
      totalPending > 0
        ? `共 ${totalPending} 名待处理（待更新 ${stale}，未生成 ${missing}；最多展示前 80 条）`
        : "全部学生综合卡片均已最新就绪";

    if (!staleItems.length && !missingItems.length) {
      pendingTbody.appendChild(
        el("tr", null, [el("td", { colspan: 4, className: "muted-cell", text: "无待更新或未生成角色 ✓" })])
      );
    } else {
      for (const it of staleItems) {
        pendingTbody.appendChild(
          el("tr", null, [
            el("td", { text: `${it.name} (#${it.id})` }),
            el("td", null, [el("span", { className: "pill pill-warn", text: "待更新" })]),
            el("td", { className: "mono", text: it.updated_at || "—" }),
            el("td", { className: "col-actions-sm" }, [
              el("button", {
                type: "button",
                className: "btn btn-ghost btn-sm",
                text: "重绘",
                onClick: () => rebuildCardByName(it.name),
              }),
            ]),
          ])
        );
      }
      for (const it of missingItems) {
        pendingTbody.appendChild(
          el("tr", null, [
            el("td", { text: `${it.name} (#${it.id})` }),
            el("td", null, [el("span", { className: "pill pill-danger", text: "未生成" })]),
            el("td", { className: "muted-text", text: "—" }),
            el("td", { className: "col-actions-sm" }, [
              el("button", {
                type: "button",
                className: "btn btn-ghost btn-sm",
                text: "生成",
                onClick: () => rebuildCardByName(it.name),
              }),
            ]),
          ])
        );
      }
    }

    // 最近渲染记录表
    const recentTbody = $("cards-recent-tbody");
    clearNode(recentTbody);
    const recents = res.recent_items || [];
    if (!recents.length) {
      recentTbody.appendChild(
        el("tr", null, [el("td", { colspan: 4, className: "muted-cell", text: "暂无已渲染卡片记录" })])
      );
    } else {
      for (const it of recents) {
        recentTbody.appendChild(
          el("tr", null, [
            el("td", { text: `${it.name} (#${it.id})` }),
            el("td", { className: "mono", text: it.card_code || "—" }),
            el("td", { className: "mono", text: it.updated_at || "—" }),
            el("td", { className: "mono", text: `${it.render_ms ?? 0}ms · ${it.file_size_kb ?? 0}KB` }),
          ])
        );
      }
    }

    scheduleCardsPoll(running);
  }

  async function rebuildCardByName(name) {
    $("input-card-keyword").value = name;
    $("chk-card-force").checked = true;
    const box = $("card-test-result");
    try {
      const res = await apiPost("panel/cards/test", { keyword: name, force: true });
      renderCardTestBox(box, res, (s) => {
        $("input-card-keyword").value = s;
      });
      if (Array.isArray(res.logs)) setOpsLogs(res.logs);
      if (res.ok) {
        toast(`已重绘「${res.name}」（耗时 ${res.elapsed_ms}ms）`, "ok");
        await loadCardsStatus(true);
        loadMonitor(true);
      }
    } catch (err) {
      toast(`重绘失败：${err.message || err}`, "err");
    }
  }

  async function loadCardsStatus(silent = false) {
    try {
      const res = await apiGet("panel/cards/status");
      renderCardsStatus(res);
    } catch (err) {
      scheduleCardsPoll(false);
      if (!silent) toast(`读取卡片库状态失败：${err.message || err}`, "err");
    }
  }

  async function triggerCardsPrebuild(force) {
    if (force) {
      const ok = await confirmModal(
        "确认强制全量重绘全部卡片？",
        "将忽略已有内容指纹重新绘制全部学生的综合卡片 PNG，可能需要数分钟。确定继续吗？",
        "开始全量重绘",
        false
      );
      if (!ok) return;
    }
    try {
      const res = await apiPost("panel/cards/prebuild", { force: Boolean(force) });
      toast(res.message || "已触发预生成任务", res.started ? "ok" : "warn");
      if (Array.isArray(res.logs)) setOpsLogs(res.logs);
      await Promise.all([loadCardsStatus(true), loadMonitor(true)]);
    } catch (err) {
      toast(`启动预生成失败：${err.message || err}`, "err");
    }
  }

  async function stopCardsPrebuild() {
    try {
      const res = await apiPost("panel/cards/stop", {});
      toast(res.message || "已发送停止信号", "info");
      if (Array.isArray(res.logs)) setOpsLogs(res.logs);
      await Promise.all([loadCardsStatus(true), loadMonitor(true)]);
    } catch (err) {
      toast(`停止任务失败：${err.message || err}`, "err");
    }
  }

  async function testSingleCard(event) {
    event.preventDefault();
    const kw = $("input-card-keyword").value.trim();
    if (!kw) {
      toast("请先输入角色名（例如：若藻）", "warn");
      return;
    }
    const force = Boolean($("chk-card-force").checked);
    const box = $("card-test-result");
    await runWithBusy("tab-card-test", "btn-card-test", "渲染中…", async () => {
      try {
        const res = await apiPost("panel/cards/test", { keyword: kw, force });
        renderCardTestBox(box, res, (s) => {
          $("input-card-keyword").value = s;
        });
        if (Array.isArray(res.logs)) setOpsLogs(res.logs);
        if (res.ok) {
          await loadCardsStatus(true);
          loadMonitor(true);
        }
      } catch (err) {
        toast(`重绘卡片失败：${err.message || err}`, "err");
      }
    });
  }

  // ==================== Tab 3: 功能与泛指令配置 ====================
  function cloneValues(vals) {
    const out = {};
    for (const [g, fields] of Object.entries(vals || {})) {
      out[g] = { ...(fields || {}) };
    }
    return out;
  }

  function updateDirtyUI() {
    const count = state.dirty.size;
    const badge = $("badge-settings-dirty");
    badge.classList.toggle("hidden", count === 0);
    badge.className = count === 0 ? "nav-badge hidden" : "nav-badge warn";
    badge.textContent = `${count} 项未保存`;

    const savebar = $("savebar");
    savebar.classList.toggle("hidden", count === 0);
    $("savebar-text").textContent = `有 ${count} 项设置尚未保存，保存后将立即生效`;
    $("btn-save-top").disabled = count === 0;
    $("btn-save-top").classList.toggle("hidden", state.activeTab !== "settings" && count === 0);

    document.querySelectorAll(".setting-row[data-field-id]").forEach((row) => {
      const fid = row.dataset.fieldId;
      const isDirty = state.dirty.has(fid);
      row.classList.toggle("dirty", isDirty);
      const tag = row.querySelector(".dirty-tag");
      if (tag) tag.classList.toggle("hidden", !isDirty);
    });
  }

  function setDraftField(gkey, fkey, value) {
    if (!state.draftValues[gkey]) state.draftValues[gkey] = {};
    state.draftValues[gkey][fkey] = value;
    const fid = `${gkey}.${fkey}`;
    const saved = (state.savedValues[gkey] || {})[fkey];
    if (saved === value) {
      state.dirty.delete(fid);
    } else {
      state.dirty.add(fid);
    }
    updateDirtyUI();
  }

  function renderSettings() {
    const container = $("settings-container");
    clearNode(container);

    if (!state.settingsGroups.length) {
      container.appendChild(el("div", { className: "card empty-state", text: "暂无可配置项" }));
      return;
    }

    for (const group of state.settingsGroups) {
      const rows = el("div", { className: "setting-list" });
      for (const field of group.fields || []) {
        const fid = `${group.key}.${field.key}`;
        const curVal = (state.draftValues[group.key] || {})[field.key];
        let controlNode = null;

        if (field.type === "bool") {
          const chk = el("input", {
            type: "checkbox",
            checked: Boolean(curVal),
            "aria-label": field.label,
            onChange: (e) => setDraftField(group.key, field.key, Boolean(e.target.checked)),
          });
          controlNode = el("label", { className: "switch" }, [
            chk,
            el("span", { className: "switch-slider" }),
          ]);
        } else if (field.type === "int") {
          controlNode = el("input", {
            type: "number",
            className: "input input-num",
            min: field.min ?? 0,
            max: field.max ?? 50,
            step: 1,
            value: curVal ?? field.default ?? 0,
            "aria-label": field.label,
            onInput: (e) => {
              const raw = e.target.value.trim();
              if (raw === "") return;
              const num = Number(raw);
              if (Number.isInteger(num)) {
                setDraftField(group.key, field.key, num);
              }
            },
          });
        } else {
          controlNode = el("input", {
            type: "text",
            className: "input input-wide",
            value: curVal ?? "",
            placeholder: field.placeholder || "",
            maxLength: field.max_length || 256,
            "aria-label": field.label,
            onInput: (e) => setDraftField(group.key, field.key, e.target.value.trim()),
          });
        }

        const dirtyTag = el("span", {
          className: state.dirty.has(fid) ? "dirty-tag" : "dirty-tag hidden",
          text: "已修改",
        });

        rows.appendChild(
          el(
            "div",
            {
              className: state.dirty.has(fid) ? "setting-row dirty" : "setting-row",
              "data-field-id": fid,
            },
            [
              el("div", { className: "setting-meta" }, [
                el("div", { className: "setting-label" }, [field.label, dirtyTag]),
                el("div", { className: "setting-hint", text: field.hint || "" }),
              ]),
              el("div", { className: "setting-control" }, [controlNode]),
            ]
          )
        );
      }

      container.appendChild(
        el("div", { className: "card" }, [
          el("div", { className: "card-head" }, [
            el("div", null, [
              el("h2", { className: "card-title", text: group.title }),
              el("p", { className: "card-sub", text: group.hint || "" }),
            ]),
          ]),
          rows,
        ])
      );
    }

    updateDirtyUI();
  }

  async function loadSettings() {
    try {
      const res = await apiGet("panel/settings");
      state.settingsGroups = res.groups || [];
      state.savedValues = cloneValues(res.values || {});
      state.draftValues = cloneValues(res.values || {});
      state.dirty.clear();
      renderSettings();
    } catch (err) {
      toast(`读取配置失败：${err.message || err}`, "err");
    }
  }

  async function saveSettings() {
    if (state.dirty.size === 0) {
      toast("当前没有需要保存的更改", "info");
      return;
    }

    const patch = {};
    for (const fid of state.dirty) {
      const [gkey, fkey] = fid.split(".", 2);
      if (!patch[gkey]) patch[gkey] = {};
      patch[gkey][fkey] = (state.draftValues[gkey] || {})[fkey];
    }

    const btnTop = $("btn-save-top");
    const btnBar = $("btn-save-bar");
    btnTop.disabled = true;
    btnBar.disabled = true;

    try {
      const res = await apiPost("panel/settings/save", { values: patch });
      state.savedValues = cloneValues(res.values || state.draftValues);
      state.draftValues = cloneValues(state.savedValues);
      state.dirty.clear();
      renderSettings();
      toast(res.message || "设置已保存并生效", "ok");
      loadMonitor(true);
    } catch (err) {
      toast(`保存失败：${err.message || err}`, "err");
    } finally {
      btnBar.disabled = false;
      updateDirtyUI();
    }
  }

  function revertSettings() {
    state.draftValues = cloneValues(state.savedValues);
    state.dirty.clear();
    renderSettings();
    toast("已还原所有未保存的修改", "info");
  }

  // ==================== Tab 4: 别名表管理 ====================
  function renderAliasesTable() {
    const tbody = $("aliases-tbody");
    clearNode(tbody);
    const filter = ($("input-alias-filter").value || "").trim().toLowerCase();

    const filtered = state.aliases.filter((it) => {
      if (!filter) return true;
      return (
        String(it.alias || "").toLowerCase().includes(filter) ||
        String(it.target || "").toLowerCase().includes(filter) ||
        String(it.resolved_name || "").toLowerCase().includes(filter) ||
        String(it.resolved_id || "").includes(filter)
      );
    });

    if (!filtered.length) {
      tbody.appendChild(
        el("tr", null, [
          el("td", {
            colspan: 4,
            className: "muted-cell",
            text: state.aliases.length ? "没有匹配的别名记录" : "暂无自定义别名，可在上方表单添加。",
          }),
        ])
      );
      return;
    }

    for (const item of filtered) {
      let statusNode = null;
      if (item.valid === true) {
        statusNode = el("span", {
          className: "pill pill-ok",
          text: `✓ ${item.resolved_name} (#${item.resolved_id})`,
        });
      } else if (item.valid === false) {
        statusNode = el("span", {
          className: "pill pill-danger",
          text: "✗ 未匹配到学生",
        });
      } else {
        statusNode = el("span", {
          className: "pill pill-muted",
          text: "等待角色数据同步",
        });
      }

      const actions = el("div", { className: "row-actions" }, [
        el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm",
          text: "编辑",
          onClick: () => startEditAlias(item),
        }),
        el("button", {
          type: "button",
          className: "btn btn-danger btn-sm",
          text: "删除",
          onClick: () => deleteAlias(item.alias),
        }),
      ]);

      tbody.appendChild(
        el("tr", null, [
          el("td", { className: "mono", text: item.alias }),
          el("td", { text: item.target }),
          el("td", null, [statusNode]),
          el("td", { className: "col-actions" }, [actions]),
        ])
      );
    }
  }

  function applyAliasesPayload(res) {
    state.aliases = res.items || [];
    const total = res.total ?? state.aliases.length;
    const invalid = res.invalid_count ?? 0;
    $("aliases-summary").textContent = invalid > 0
      ? `共 ${total} 条别名（其中 ${invalid} 条目标未能解析，请核对）`
      : `共 ${total} 条自定义别名（全部解析有效）`;
    const badge = $("badge-aliases");
    badge.textContent = String(total);
    badge.className = invalid > 0 ? "nav-badge warn" : "nav-badge";
    renderAliasesTable();
  }

  async function loadAliases() {
    try {
      const res = await apiGet("panel/aliases");
      applyAliasesPayload(res);
    } catch (err) {
      toast(`读取别名表失败：${err.message || err}`, "err");
    }
  }

  function resetAliasForm() {
    state.editingAlias = "";
    $("input-alias-key").value = "";
    $("input-alias-target").value = "";
    $("alias-form-title").textContent = "新增自定义别名";
    $("btn-alias-submit").textContent = "新增别名";
    $("btn-alias-cancel").classList.add("hidden");
    $("alias-editing-pill").classList.add("hidden");
    const preview = $("alias-preview");
    preview.classList.add("hidden");
    clearNode(preview);
  }

  function startEditAlias(item) {
    state.editingAlias = item.alias;
    $("input-alias-key").value = item.alias;
    $("input-alias-target").value = item.target;
    $("alias-form-title").textContent = `编辑别名：${item.alias}`;
    $("btn-alias-submit").textContent = "保存修改";
    $("btn-alias-cancel").classList.remove("hidden");
    const editPill = $("alias-editing-pill");
    editPill.textContent = `编辑中：${item.alias}`;
    editPill.classList.remove("hidden");
    triggerAliasPreview();
    $("input-alias-key").focus();
  }

  function triggerAliasPreview() {
    if (state.previewTimer) {
      window.clearTimeout(state.previewTimer);
      state.previewTimer = null;
    }
    const target = $("input-alias-target").value.trim();
    const box = $("alias-preview");
    if (!target) {
      box.classList.add("hidden");
      clearNode(box);
      return;
    }
    state.previewTimer = window.setTimeout(async () => {
      try {
        const res = await apiPost("panel/aliases/preview", { target });
        if ($("input-alias-target").value.trim() !== target) return;
        clearNode(box);
        box.classList.remove("hidden");

        if (res.valid === true) {
          box.appendChild(
            el("span", {
              className: "pill pill-ok",
              text: `✓ 实时解析命中：${res.resolved_name}（ID: ${res.resolved_id}）`,
            })
          );
        } else if (res.data_ready === false) {
          box.appendChild(
            el("span", { className: "pill pill-muted", text: "本地尚无 SchaleDB 角色数据，保存后待数据同步即可生效" })
          );
        } else {
          box.appendChild(
            el("span", { className: "pill pill-danger", text: `✗ 未能将「${target}」解析为已知学生` })
          );
          const sugg = res.suggest || [];
          if (sugg.length) {
            const chips = el("div", { className: "suggest-chips" });
            for (const s of sugg) {
              chips.appendChild(
                el("button", {
                  type: "button",
                  className: "chip",
                  text: s,
                  onClick: () => {
                    $("input-alias-target").value = s;
                    triggerAliasPreview();
                  },
                })
              );
            }
            box.appendChild(el("span", { text: "候选：" }));
            box.appendChild(chips);
          }
        }
      } catch (_err) {
        // 忽略临时预览失败
      }
    }, 240);
  }

  async function submitAlias(event) {
    event.preventDefault();
    const alias = $("input-alias-key").value.trim();
    const target = $("input-alias-target").value.trim();
    if (!alias || !target) {
      toast("请填写完整的别名和指向学生", "warn");
      return;
    }

    const btn = $("btn-alias-submit");
    btn.disabled = true;
    try {
      const res = await apiPost("panel/aliases/save", {
        alias,
        target,
        old_alias: state.editingAlias || "",
      });
      applyAliasesPayload(res);
      resetAliasForm();
      toast(res.message || "别名已保存并立即生效", res.item && res.item.valid === false ? "warn" : "ok");
      loadMonitor(true);
    } catch (err) {
      toast(`保存别名失败：${err.message || err}`, "err");
    } finally {
      btn.disabled = false;
    }
  }

  async function deleteAlias(alias) {
    const ok = await confirmModal(
      "确认删除别名？",
      `即将删除自定义别名「${alias}」，删除后立即生效。`,
      "删除",
      true
    );
    if (!ok) return;

    try {
      const res = await apiPost("panel/aliases/delete", { alias });
      applyAliasesPayload(res);
      if (state.editingAlias === alias) resetAliasForm();
      toast(res.message || "已删除别名", "ok");
      loadMonitor(true);
    } catch (err) {
      toast(`删除别名失败：${err.message || err}`, "err");
    }
  }

  // ==================== Tab 5: 字体与诊断 ====================
  function appendFontLog(line) {
    const box = $("font-log");
    const ts = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    box.textContent += (box.textContent ? "\n" : "") + `[${ts}] ${line}`;
    box.scrollTop = box.scrollHeight;
  }

  function renderFontStatus(res) {
    const ok = Boolean(res.ok);
    const pill = $("font-status-pill");
    pill.textContent = ok ? "已就绪" : "缺失 / 不完整";
    pill.className = ok ? "pill pill-ok" : "pill pill-danger";

    $("font-mirror-info").textContent = res.mirror_prefix
      ? `当前下载加速前缀：${res.mirror_prefix}`
      : "当前下载加速前缀：默认内置镜像顺序";
    $("font-auto-info").textContent = `启动自动补装：${res.auto_download ? "开启" : "关闭"}`;
    $("font-size-info").textContent =
      `总占用：${res.total_size_mb ?? 0} MB · 缺字总数：${res.missing_count ?? 0}`;
    $("font-summary").textContent = res.summary || (ok ? "字体已就绪" : "字体缺失或不完整");

    const tbody = $("font-tbody");
    clearNode(tbody);
    const entries = Object.entries(res.files || {});
    if (!entries.length) {
      tbody.appendChild(
        el("tr", null, [el("td", { colspan: 5, className: "muted-cell", text: "无字体检测数据" })])
      );
      return;
    }

    for (const [fname, info] of entries) {
      tbody.appendChild(
        el("tr", null, [
          el("td", { className: "mono", text: fname }),
          el("td", { text: info.family || "—" }),
          el("td", null, [
            el("span", {
              className: info.ok ? "pill pill-ok" : "pill pill-danger",
              text: info.ok ? "就绪" : "待安装",
            }),
          ]),
          el("td", { text: `${info.size_mb ?? 0} MB` }),
          el("td", { className: "mono", text: info.missing_chars || "—" }),
        ])
      );
    }
  }

  async function loadFontStatus(showToast = false) {
    try {
      const res = await apiGet("font/status");
      renderFontStatus(res);
      if (showToast) toast(res.ok ? "字体校验通过 ✓" : "字体存在缺失，请执行修复", res.ok ? "ok" : "warn");
    } catch (err) {
      toast(`读取字体状态失败：${err.message || err}`, "err");
      appendFontLog(`读取状态失败：${err.message || err}`);
    }
  }

  async function runFontDownload() {
    await runWithBusy("font-dl", "btn-font-download", "下载修复中…", async () => {
      const opsBtn = $("btn-ops-font-fix");
      if (opsBtn) opsBtn.disabled = true;
      appendFontLog("开始检查并下载/修复 CJK 字体（请耐心等待）…");
      try {
        const res = await apiPost("font/download", { force: true });
        for (const act of res.actions || []) appendFontLog(`· ${act}`);
        for (const err of res.errors || []) appendFontLog(`✗ ${err}`);
        appendFontLog(res.ok ? `完成 ✓（耗时 ${res.elapsed ?? 0}s）` : "完成，但存在失败项，请查看上方日志");
        renderFontStatus(res);
        if (Array.isArray(res.logs)) setOpsLogs(res.logs);
        toast(res.ok ? "字体已修复并校验通过" : "字体下载存在失败项，请查看日志", res.ok ? "ok" : "warn");
        await loadMonitor(true);
      } catch (err) {
        appendFontLog(`下载失败：${err.message || err}`);
        toast(`下载字体失败：${err.message || err}`, "err");
      } finally {
        if (opsBtn) opsBtn.disabled = false;
      }
    });
  }

  // ==================== 全局刷新 & 事件绑定 ====================
  async function refreshAll() {
    if (state.dirty.size > 0) {
      const ok = await confirmModal(
        "放弃未保存的设置？",
        `当前有 ${state.dirty.size} 项设置尚未保存，刷新将重新从后端加载并丢弃未保存修改。`,
        "放弃并刷新",
        true
      );
      if (!ok) return;
    }
    await Promise.all([
      loadMonitor(true),
      loadOverview(),
      loadCardsStatus(true),
      loadSettings(),
      loadAliases(),
      loadFontStatus(false),
    ]);
    toast("监控与运维数据已全部刷新", "info");
  }

  function toggleSchaleTables() {
    state.schaleTablesExpanded = !state.schaleTablesExpanded;
    $("mon-schale-tables-wrap").classList.toggle("hidden", !state.schaleTablesExpanded);
    $("btn-toggle-schale-tables").textContent = state.schaleTablesExpanded
      ? "收起 SchaleDB 10 张表"
      : "展开 SchaleDB 10 张表";
  }

  function bindEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    $("btn-refresh-all").addEventListener("click", refreshAll);
    $("btn-save-top").addEventListener("click", saveSettings);
    $("btn-save-bar").addEventListener("click", saveSettings);
    $("btn-revert-settings").addEventListener("click", revertSettings);

    // Tab 1: 监视大盘 & 管理员维护中心
    $("btn-toggle-schale-tables").addEventListener("click", toggleSchaleTables);
    $("btn-mon-sync-all").addEventListener("click", () => runSourceSync("all", true));

    $("btn-ops-clear-memory").addEventListener("click", () => runCacheClear("memory", false));
    $("btn-ops-clear-query").addEventListener("click", () => runCacheClear("query", false));
    $("btn-ops-clear-sessions").addEventListener("click", () => runCacheClear("sessions", false));
    $("btn-ops-clear-assets").addEventListener("click", () => runCacheClear("card_assets", true));
    $("btn-ops-clear-review-img").addEventListener("click", () => runCacheClear("review_images", true));

    $("btn-ops-cards-inc").addEventListener("click", () => triggerCardsPrebuild(false));
    $("btn-ops-cards-force").addEventListener("click", () => triggerCardsPrebuild(true));
    $("btn-ops-cards-stop").addEventListener("click", stopCardsPrebuild);
    $("form-ops-card-rebuild").addEventListener("submit", runOpsSingleCardRebuild);

    $("btn-ops-sync-all").addEventListener("click", () => runSourceSync("all", true));
    $("btn-ops-sync-schale").addEventListener("click", () => runSourceSync("schaledb", true));
    $("btn-ops-sync-kivo").addEventListener("click", () => runSourceSync("kivo", true));
    $("btn-ops-sync-review").addEventListener("click", () => runSourceSync("review", true));
    $("btn-ops-arona-check").addEventListener("click", runAronaCheck);

    $("btn-ops-font-check").addEventListener("click", async () => {
      await loadFontStatus(true);
      loadMonitor(true);
    });
    $("btn-ops-font-fix").addEventListener("click", runFontDownload);
    $("btn-ops-goto-font").addEventListener("click", () => switchTab("font"));

    // Tab 2: 卡片库明细
    $("btn-cards-incremental").addEventListener("click", () => triggerCardsPrebuild(false));
    $("btn-cards-force").addEventListener("click", () => triggerCardsPrebuild(true));
    $("btn-cards-stop").addEventListener("click", stopCardsPrebuild);
    $("btn-cards-refresh").addEventListener("click", () => loadCardsStatus());
    $("form-card-test").addEventListener("submit", testSingleCard);

    // Tab 4: 别名管理
    $("form-alias").addEventListener("submit", submitAlias);
    $("btn-alias-cancel").addEventListener("click", resetAliasForm);
    $("input-alias-target").addEventListener("input", triggerAliasPreview);
    $("input-alias-filter").addEventListener("input", renderAliasesTable);
    $("btn-aliases-refresh").addEventListener("click", loadAliases);

    // Tab 5: 字体与诊断
    $("btn-font-download").addEventListener("click", runFontDownload);
    $("btn-font-refresh").addEventListener("click", () => loadFontStatus(true));
    $("btn-font-goto-mirror").addEventListener("click", () => switchTab("settings"));
    $("btn-diag-refresh").addEventListener("click", () => loadMonitor(false));

    // Modal
    $("modal-cancel").addEventListener("click", () => closeModal(false));
    $("modal-confirm").addEventListener("click", () => closeModal(true));
    $("modal-backdrop").addEventListener("click", (e) => {
      if (e.target === $("modal-backdrop")) closeModal(false);
    });

    // 快捷键 Ctrl/Cmd + S 保存设置
    window.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        if (state.dirty.size > 0) saveSettings();
      } else if (e.key === "Escape" && state.modalResolver) {
        closeModal(false);
      }
    });

    window.addEventListener("beforeunload", () => {
      scheduleMonitorPoll(false);
      scheduleCardsPoll(false);
      if (state.tickTimer) {
        window.clearInterval(state.tickTimer);
        state.tickTimer = null;
      }
    });
  }

  async function init() {
    bindEvents();

    const prefersDark =
      window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    if (!document.documentElement.dataset.theme) {
      applyTheme(prefersDark);
    }

    const b = getBridge();
    if (b && typeof b.ready === "function") {
      try {
        const ctx = await b.ready();
        if (ctx && typeof ctx.isDark === "boolean") {
          applyTheme(ctx.isDark);
        }
      } catch (_err) {
        // 忽略 ready 失败，继续初始化
      }
    }
    if (b && typeof b.onContext === "function") {
      b.onContext((next) => {
        if (next && typeof next.isDark === "boolean") {
          applyTheme(next.isDark);
        }
      });
    }

    await Promise.all([loadMonitor(), loadOverview(), loadSettings()]);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
