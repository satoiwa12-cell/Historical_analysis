(() => {
  "use strict";

  const state = {
    dashboard: null,
    history: null,
    filter: "all",
    sort: "score_desc",
    openIds: new Set(),
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function formatSigned(val, suffix = "") {
    if (typeof val !== "number" || Number.isNaN(val)) return "-";
    const sign = val > 0 ? "+" : "";
    return `${sign}${val}${suffix}`;
  }

  function renderHeaderAndStatus(meta) {
    const dateEl = document.getElementById("meta-date");
    const badgesEl = document.getElementById("status-badges");
    badgesEl.replaceChildren();

    if (!meta) {
      dateEl.textContent = "データ未取得";
      return;
    }
    dateEl.textContent = `基準: ${meta.as_of_date || "-"}`;

    const st = meta.data_status || {};
    const items = [];
    items.push(st.jquants_ok ? { text: "J-Quants OK", cls: "ok" } : { text: "J-Quants NG", cls: "bad" });
    if (typeof st.mof_stale_days === "number" && st.mof_stale_days > 3) {
      items.push({ text: `MOF遅延 ${st.mof_stale_days}d`, cls: "warn" });
    }
    if (typeof st.fred_stale_days === "number" && st.fred_stale_days > 45) {
      items.push({ text: `FRED月次 ${st.fred_stale_days}d`, cls: "warn" });
    }
    if (Array.isArray(st.yfinance_missing) && st.yfinance_missing.length > 0) {
      items.push({ text: `YF欠損 ${st.yfinance_missing.length}`, cls: "warn" });
    }
    if (st.fallback_used) {
      items.push({ text: "フォールバック使用", cls: "warn" });
    }
    items.push({ text: `更新: ${(meta.updated_at || "").slice(11, 16)} JST`, cls: "" });

    for (const it of items) {
      badgesEl.appendChild(el("span", `badge ${it.cls}`.trim(), it.text));
    }
  }

  function renderMacroBar(macroBar) {
    const grid = document.getElementById("macro-grid");
    grid.replaceChildren();
    if (!macroBar) return;

    const cards = [];
    const usd = macroBar.usdjpy || {};
    cards.push({
      label: "USD/JPY",
      val: usd.val !== undefined ? Number(usd.val).toFixed(2) : "-",
      footL: `chg20d ${formatSigned(usd.chg_20d_pct, "%")}`,
      footR: usd.above_ma20 ? "MA20上" : "MA20下",
      stale: false,
    });

    const jgb = macroBar.jgb_10y || {};
    cards.push({
      label: "10年国債利回り(MOF)",
      val: jgb.val !== undefined ? `${Number(jgb.val).toFixed(3)}%` : "-",
      footL: `chg20d ${formatSigned(jgb.chg_20d_bp, "bp")}`,
      footR: jgb.above_ma20 ? "MA20上" : "MA20下",
      stale: false,
    });

    const tw = macroBar.taiwan_idx || {};
    cards.push({
      label: "台湾加権",
      val: tw.val !== undefined ? Number(tw.val).toLocaleString("ja-JP") : "-",
      footL: `chg20d ${formatSigned(tw.chg_20d_pct, "%")}`,
      footR: tw.above_ma20 ? "MA20上" : "MA20下",
      stale: false,
    });

    const ratio = macroBar.order_inv_ratio || {};
    cards.push({
      label: "米受注/在庫比(FRED)",
      val: ratio.val !== undefined ? Number(ratio.val).toFixed(3) : "-",
      footL: ratio.phase || "-",
      footR: ratio.stale ? "遅延" : "最新",
      stale: Boolean(ratio.stale),
    });
    
    const iip = macroBar.jp_iip || {};
    cards.push({
      label: "国内製造業(e-Stat)",
      val: iip.available ? Number(iip.val).toFixed(1) : "-",
      footL: iip.available ? `前月比 ${formatSigned(iip.mom_pct, "%")}` : (iip.status || "未設定"),
      footR: iip.available ? (iip.last_obs_date || "").slice(0, 7) : "任意",
      stale: false,
    });
    
    for (const c of cards) {
      const card = el("div", `macro-card ${c.stale ? "stale" : ""}`.trim());
      card.appendChild(el("div", "macro-label", c.label));
      card.appendChild(el("div", "macro-val", c.val));
      const foot = el("div", "macro-foot");
      foot.appendChild(el("span", "", c.footL));
      foot.appendChild(el("span", "", c.footR));
      card.appendChild(foot);
      grid.appendChild(card);
    }
  }

  function getFilteredSortedSectors() {
    const raw = Array.isArray(state.dashboard?.sectors) ? [...state.dashboard.sectors] : [];
    const filtered = raw.filter((s) => {
      if (state.filter === "climax") return Boolean(s.flags?.sell_climax);
      if (state.filter === "score70") return Number(s.total_score || 0) >= 70;
      return true;
    });

    filtered.sort((a, b) => {
      if (state.sort === "pbr_asc") return Number(a.details?.avg_pbr ?? 99) - Number(b.details?.avg_pbr ?? 99);
      if (state.sort === "range_asc") return Number(a.details?.range_12w_pct ?? 999) - Number(b.details?.range_12w_pct ?? 999);
      return Number(b.total_score ?? 0) - Number(a.total_score ?? 0);
    });
    return filtered;
  }

  function renderSectorList() {
    const listEl = document.getElementById("sector-list");
    listEl.replaceChildren();
    const sectors = getFilteredSortedSectors();

    if (sectors.length === 0) {
      listEl.appendChild(el("div", "empty-msg", "該当セクターがありません"));
      return;
    }

    sectors.forEach((sec, idx) => {
      const card = el("article", `sector-card ${state.openIds.has(sec.id) ? "open" : ""}`.trim());
      const top = el("div", "sector-top");
      top.addEventListener("click", () => {
        if (state.openIds.has(sec.id)) state.openIds.delete(sec.id);
        else state.openIds.add(sec.id);
        card.classList.toggle("open");
      });

      const left = el("div", "sector-name-wrap");
      const titleLine = el("div");
      titleLine.appendChild(el("span", "sector-rank", `#${idx + 1}`));
      titleLine.appendChild(el("span", "sector-name", sec.name));
      left.appendChild(titleLine);

      const tags = el("div", "tags");
      if (sec.flags?.sell_climax) tags.appendChild(el("span", "tag climax", "セリクラ検知"));
      if (sec.flags?.regime_tag) tags.appendChild(el("span", "tag", sec.flags.regime_tag));
      if (sec.details?.rrg_quadrant) tags.appendChild(el("span", "tag", `RRG:${sec.details.rrg_quadrant}`));
      left.appendChild(tags);

      const scoreBox = el("div", "score-box");
      scoreBox.appendChild(el("div", "score-num", String(sec.total_score ?? 0)));
      scoreBox.appendChild(el("div", "score-max", "/ 100"));

      top.appendChild(left);
      top.appendChild(scoreBox);
      card.appendChild(top);

      const bd = sec.breakdown || {};
      const rrg = Number(bd.rrg_flow || 0);
      const trig = Number(bd.trigger_macro || 0);
      const pbr = Number(bd.valuation_pbr || 0);
      const ext = Number(bd.external_cycle || 0);
      const denom = Math.max(1, rrg + trig + pbr + ext);

      const stack = el("div", "stack-bar");
      const segs = [
        ["seg-rrg", rrg],
        ["seg-trig", trig],
        ["seg-pbr", pbr],
        ["seg-ext", ext],
      ];
      for (const [cls, val] of segs) {
        const seg = el("div", cls);
        seg.style.width = `${(val / denom) * 100}%`;
        stack.appendChild(seg);
      }
      card.appendChild(stack);

      const bdText = el("div", "breakdown-text");
      bdText.appendChild(el("span", "", `RRG ${rrg}/35`));
      bdText.appendChild(el("span", "", `外需 ${trig}/30`));
      bdText.appendChild(el("span", "", `PBR ${pbr}/20`));
      bdText.appendChild(el("span", "", `環 ${ext}/15`));
      card.appendChild(bdText);

      const det = sec.details || {};
      const panel = el("div", "details-panel");
      panel.appendChild(el("div", "", `代表3社: ${(sec.proxy_names || []).join(" / ")}`));
      const dGrid = el("div", "detail-grid");
      dGrid.appendChild(el("div", "", `PBR: ${det.avg_pbr ?? "-"}倍`));
      dGrid.appendChild(el("div", "", `12週レンジ: ${det.range_12w_pct ?? "-"}%`));
      dGrid.appendChild(el("div", "", `Ratio: ${det.rrg_ratio ?? "-"}`));
      dGrid.appendChild(el("div", "", `Mom: ${det.rrg_momentum ?? "-"}`));
      panel.appendChild(dGrid);
      panel.appendChild(el("div", "", `トリガー: ${det.trigger_label || "-"}`, { style: "margin-top:6px;" }));
      card.appendChild(panel);

      listEl.appendChild(card);
    });
  }

  function renderRrgMap() {
    const svg = document.getElementById("rrg-svg");
    const legend = document.getElementById("rrg-legend");
    svg.replaceChildren();
    legend.replaceChildren();

    const sectors = Array.isArray(state.dashboard?.sectors) ? state.dashboard.sectors : [];
    const W = 400;
    const H = 360;
    const pad = 28;

    function addSvg(tag, attrs) {
      const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
      return n;
    }

    const midX = W / 2;
    const midY = H / 2;

    svg.appendChild(addSvg("rect", { x: pad, y: pad, width: midX - pad, height: midY - pad, fill: "rgba(56,189,248,0.08)" }));
    svg.appendChild(addSvg("rect", { x: midX, y: pad, width: W - pad - midX, height: midY - pad, fill: "rgba(34,197,94,0.08)" }));
    svg.appendChild(addSvg("rect", { x: pad, y: midY, width: midX - pad, height: H - pad - midY, fill: "rgba(148,163,184,0.07)" }));
    svg.appendChild(addSvg("rect", { x: midX, y: midY, width: W - pad - midX, height: H - pad - midY, fill: "rgba(245,158,11,0.08)" }));

    svg.appendChild(addSvg("line", { x1: midX, y1: pad, x2: midX, y2: H - pad, stroke: "#475569", "stroke-dasharray": "3,3" }));
    svg.appendChild(addSvg("line", { x1: pad, y1: midY, x2: W - pad, y2: midY, stroke: "#475569", "stroke-dasharray": "3,3" }));

    const labels = [
      [pad + 6, pad + 14, "Improving"],
      [W - pad - 52, pad + 14, "Leading"],
      [pad + 6, H - pad - 6, "Lagging"],
      [W - pad - 64, H - pad - 6, "Weakening"],
    ];
    for (const [x, y, txt] of labels) {
      const t = addSvg("text", { x, y, fill: "#94a3b8", "font-size": "10" });
      t.textContent = txt;
      svg.appendChild(t);
    }

    function mapCoord(val, minV, maxV, outMin, outMax) {
      const clamped = Math.max(minV, Math.min(maxV, val));
      return outMin + ((clamped - minV) / (maxV - minV)) * (outMax - outMin);
    }

    sectors.forEach((sec, i) => {
      const ratio = Number(sec.details?.rrg_ratio ?? 100);
      const mom = Number(sec.details?.rrg_momentum ?? 100);
      const cx = mapCoord(ratio, 92, 108, pad + 10, W - pad - 10);
      const cy = mapCoord(mom, 108, 92, pad + 10, H - pad - 10);

      svg.appendChild(addSvg("circle", { cx, cy, r: 7, fill: "#38bdf8", stroke: "#0b0f17", "stroke-width": 1.5 }));
      const txt = addSvg("text", { x: cx + 9, y: cy + 3, fill: "#e6edf7", "font-size": "10" });
      txt.textContent = `${i + 1}.${sec.name.slice(0, 4)}`;
      svg.appendChild(txt);
      legend.appendChild(el("span", "tag", `${i + 1}. ${sec.name} (${ratio}/${mom})`));
    });
  }

  function renderHistory() {
    const regEl = document.getElementById("regime-content");
    const tbody = document.getElementById("backtest-tbody");
    tbody.replaceChildren();

    const hist = state.history;
    if (!hist) {
      regEl.textContent = "history_stats.json 未生成（週次バッチ後に表示）";
      return;
    }

    const mr = hist.macro_regimes || {};
    const oi = mr.order_inv_ratio_series_meta || {};
    const jgb = mr.jgb_10y_regime || {};

    regEl.className = "";
    regEl.replaceChildren();
    regEl.appendChild(el("div", "", `在庫/受注比: ${oi.regime_label || "-"}（15年分位 ${oi.percentile_15y ?? "-"}% / 基準 ${oi.last_obs_date || "-"}）`));
    regEl.appendChild(el("div", "", `10年国債レジーム: 15年分位 ${jgb.percentile_15y ?? "-"}% / シフト警告: ${jgb.regime_shift_flag ? "あり" : "なし"}`, { style: "margin-top:4px;" }));

    const nameMap = {};
    for (const s of state.dashboard?.sectors || []) nameMap[s.id] = s.name;

    const bt = hist.sector_backtest || {};
    for (const [secId, row] of Object.entries(bt)) {
      const h20 = row.horizon_20d || {};
      const h60 = row.horizon_60d || {};
      const tr = el("tr");
      tr.appendChild(el("td", "", nameMap[secId] || secId));
      tr.appendChild(el("td", "", formatSigned(h20.median_ret_pct, "%")));
      tr.appendChild(el("td", "", h20.win_rate !== undefined ? `${Math.round(h20.win_rate * 100)}%` : "-"));
      tr.appendChild(el("td", "", formatSigned(h60.median_ret_pct, "%")));
      tr.appendChild(el("td", "", h60.win_rate !== undefined ? `${Math.round(h60.win_rate * 100)}%` : "-"));
      tr.appendChild(el("td", "", formatSigned(h60.max_dd_pct, "%")));
      tbody.appendChild(tr);
    }
  }

  function bindEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
        document.getElementById("tab-ranking").classList.toggle("hidden", tab !== "ranking");
        document.getElementById("tab-rrg").classList.toggle("hidden", tab !== "rrg");
        document.getElementById("tab-history").classList.toggle("hidden", tab !== "history");
        if (tab === "rrg") renderRrgMap();
        if (tab === "history") renderHistory();
      });
    });

    document.querySelectorAll(".chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.filter = chip.dataset.filter;
        document.querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === chip));
        renderSectorList();
      });
    });

    document.getElementById("sort-select").addEventListener("change", (e) => {
      state.sort = e.target.value;
      renderSectorList();
    });
  }

  async function init() {
    bindEvents();
    try {
      const res = await fetch("data/dashboard.json", { cache: "no-store" });
      if (!res.ok) throw new Error(`dashboard.json HTTP ${res.status}`);
      state.dashboard = await res.json();
      renderHeaderAndStatus(state.dashboard.meta);
      renderMacroBar(state.dashboard.macro_bar);
      renderSectorList();
    } catch (err) {
      document.getElementById("meta-date").textContent = "読込エラー";
      document.getElementById("sector-list").replaceChildren(el("div", "empty-msg", `dashboard.json 読込失敗: ${err.message}`));
    }

    try {
      const hRes = await fetch("data/history_stats.json", { cache: "no-store" });
      if (hRes.ok) {
        state.history = await hRes.json();
      }
    } catch (_) {
      state.history = null;
    }
  }

  init();
})();

