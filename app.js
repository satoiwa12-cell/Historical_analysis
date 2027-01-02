(() => {
  "use strict";

  const RRG_COLORS = [
    "#38bdf8",
    "#34d399",
    "#fbbf24",
    "#c084fc",
    "#fb7185",
    "#2dd4bf",
    "#fb923c",
  ];

  const FALLBACK_GLOSSARY = [
    {
      id: "total_score",
      label: "総合スコア（0〜100点）",
      scope: ["RANKING"],
      summary: "RRG/フロー(35) + 外需トリガー(30) + PBR評価(20) + 外部環境(15) の合算スコア。",
      formula_or_rule: "最大100点。70点以上が上位候補の目安。",
      how_to_read: "内訳バーの偏り（RRG主導か外需主導か）と鮮度バッジを併読する。",
      caveats: "売買指示ではなく優先度指標。",
    },
    {
      id: "rrg_quadrant",
      label: "RRG 4象限",
      scope: ["RRG", "RANKING"],
      summary: "基準100に対する相対水準（Ratio）と勢い（Momentum）の4象限マップ。",
      formula_or_rule: "右上: Leading / 左上: Improving / 右下: Weakening / 左下: Lagging。",
      how_to_read: "Improving → Leading への遷移を順張り候補として見る。",
      caveats: "13060 代替基準時は TOPIX 指数と微差が出ることがある。",
    },
  ];

  const state = {
    dashboard: null,
    history: null,
    trends: null,
    trendSubtab: "macro",
    trendMetric: "usdjpy",
    trendSectorId: null,
    glossary: FALLBACK_GLOSSARY,
    glossaryScope: "ALL",
    glossaryQuery: "",
    glossaryOpenIds: new Set(),
    glossaryHighlightId: null,
    filter: "all",
    sort: "score_desc",
    openIds: new Set(),
    selectedRrgId: null,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function addSvg(tag, attrs) {
    const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
    return n;
  }

  function formatSigned(val, suffix = "") {
    if (typeof val !== "number" || Number.isNaN(val)) return "-";
    const sign = val > 0 ? "+" : "";
    return `${sign}${val}${suffix}`;
  }

  function quadrantFromCoords(ratio, mom) {
    const r = Number(ratio);
    const m = Number(mom);
    if (!Number.isFinite(r) || !Number.isFinite(m)) return "Lagging";
    if (r >= 100 && m >= 100) return "Leading";
    if (r < 100 && m >= 100) return "Improving";
    if (r >= 100 && m < 100) return "Weakening";
    return "Lagging";
  }

  function computeSymmetricRrgBounds(values, baseRadius = 20, margin = 5, center = 100) {
    const finite = values.filter((v) => typeof v === "number" && Number.isFinite(v));
    let maxDev = baseRadius;
    for (const v of finite) {
      const dev = Math.abs(v - center);
      if (dev + margin > maxDev) {
        maxDev = Math.ceil((dev + margin) / 5) * 5;
      }
    }
    return {
      min: center - maxDev,
      max: center + maxDev,
      radius: maxDev,
    };
  }

  function getSectorEntries() {
    const sectorsObj = state.trends?.sectors;
    if (!sectorsObj || typeof sectorsObj !== "object") return [];
    const orderMap = new Map();
    (state.dashboard?.sectors || []).forEach((s, idx) => orderMap.set(s.id, idx));
    return Object.entries(sectorsObj)
      .filter(([, v]) => v && typeof v === "object")
      .map(([id, v], idx) => ({
        id: v.id || id,
        name: v.name || id,
        data: v,
        order: orderMap.has(v.id || id) ? orderMap.get(v.id || id) : 100 + idx,
      }))
      .sort((a, b) => a.order - b.order);
  }

  function ensureTrendSectorId(entries) {
    if (entries.length === 0) {
      state.trendSectorId = null;
      return null;
    }
    const exists = entries.some((e) => e.id === state.trendSectorId);
    if (!exists) {
      state.trendSectorId = state.selectedRrgId && entries.some((e) => e.id === state.selectedRrgId)
        ? state.selectedRrgId
        : entries[0].id;
    }
    return entries.find((e) => e.id === state.trendSectorId) || entries[0];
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
      const trigLine = el("div", "", `トリガー: ${det.trigger_label || "-"}`);
      trigLine.style.marginTop = "6px";
      panel.appendChild(trigLine);
      card.appendChild(panel);

      listEl.appendChild(card);
    });
  }

  function renderRrgSelectedInfo(points) {
    const box = document.getElementById("rrg-selected");
    if (!box) return;
    const active = points.find((p) => p.id === state.selectedRrgId);
    if (!active) {
      box.textContent = "銘柄を選択すると Ratio / Mom / 象限を表示します";
      return;
    }
    box.replaceChildren();
    const left = el("div", "rrg-axis-mid");
    const badge = el("span", "rrg-num-badge", String(active.num));
    badge.style.background = active.color;
    left.appendChild(badge);
    left.appendChild(el("strong", "", active.name));
    box.appendChild(left);
    box.appendChild(
      el(
        "span",
        "panel-note",
        `${active.quadrant} / Ratio ${active.ratio.toFixed(2)} / Mom ${active.mom.toFixed(2)}`
      )
    );
  }

  function renderRrgMap() {
    const svg = document.getElementById("rrg-svg");
    const legend = document.getElementById("rrg-legend");
    svg.replaceChildren();
    legend.replaceChildren();

    const sectors = Array.isArray(state.dashboard?.sectors) ? [...state.dashboard.sectors] : [];
    const W = 360;
    const H = 360;
    const pad = 18;

    const rawPoints = sectors.map((sec, i) => {
      const ratio = Number(sec.details?.rrg_ratio ?? 100);
      const mom = Number(sec.details?.rrg_momentum ?? 100);
      return {
        id: sec.id,
        num: i + 1,
        name: sec.name,
        ratio,
        mom,
        quadrant: quadrantFromCoords(ratio, mom),
        color: RRG_COLORS[i % RRG_COLORS.length],
      };
    });

    const ratioBounds = computeSymmetricRrgBounds(rawPoints.map((p) => p.ratio));
    const momBounds = computeSymmetricRrgBounds(rawPoints.map((p) => p.mom));

    function mapCoord(val, minV, maxV, outMin, outMax) {
      const clamped = Math.max(minV, Math.min(maxV, val));
      return outMin + ((clamped - minV) / (maxV - minV)) * (outMax - outMin);
    }

    const midX = mapCoord(100, ratioBounds.min, ratioBounds.max, pad, W - pad);
    const midY = mapCoord(100, momBounds.min, momBounds.max, H - pad, pad);

    svg.appendChild(addSvg("rect", { x: pad, y: pad, width: midX - pad, height: midY - pad, fill: "rgba(56,189,248,0.07)" }));
    svg.appendChild(addSvg("rect", { x: midX, y: pad, width: W - pad - midX, height: midY - pad, fill: "rgba(34,197,94,0.07)" }));
    svg.appendChild(addSvg("rect", { x: pad, y: midY, width: midX - pad, height: H - pad - midY, fill: "rgba(148,163,184,0.06)" }));
    svg.appendChild(addSvg("rect", { x: midX, y: midY, width: W - pad - midX, height: H - pad - midY, fill: "rgba(245,158,11,0.07)" }));

    svg.appendChild(addSvg("line", { x1: midX, y1: pad, x2: midX, y2: H - pad, stroke: "#475569", "stroke-dasharray": "4,4" }));
    svg.appendChild(addSvg("line", { x1: pad, y1: midY, x2: W - pad, y2: midY, stroke: "#475569", "stroke-dasharray": "4,4" }));

    const axis100X = addSvg("text", { x: midX + 5, y: pad + 12, fill: "#64748b", "font-size": "10" });
    axis100X.textContent = `Ratio 100 (${ratioBounds.min}〜${ratioBounds.max})`;
    svg.appendChild(axis100X);

    const axis100Y = addSvg("text", { x: pad + 4, y: midY - 14, fill: "#64748b", "font-size": "10" });
    axis100Y.textContent = `Mom 100 (${momBounds.min}〜${momBounds.max})`;
    svg.appendChild(axis100Y);

    const points = rawPoints.map((p) => {
      const baseX = mapCoord(p.ratio, ratioBounds.min, ratioBounds.max, pad + 12, W - pad - 12);
      const baseY = mapCoord(p.mom, momBounds.min, momBounds.max, H - pad - 12, pad + 12);
      return { ...p, baseX, baseY, x: baseX, y: baseY };
    });

    const minDist = 26;
    for (let iter = 0; iter < 6; iter++) {
      for (let i = 0; i < points.length; i++) {
        for (let j = i + 1; j < points.length; j++) {
          const dx = points[j].x - points[i].x;
          const dy = points[j].y - points[i].y;
          const dist = Math.hypot(dx, dy);
          if (dist < minDist) {
            const angle = dist > 0.01 ? Math.atan2(dy, dx) : ((i + j) * 1.1);
            const push = (minDist - dist) * 0.55;
            points[i].x = Math.max(pad + 14, Math.min(W - pad - 14, points[i].x - Math.cos(angle) * push));
            points[i].y = Math.max(pad + 14, Math.min(H - pad - 14, points[i].y - Math.sin(angle) * push));
            points[j].x = Math.max(pad + 14, Math.min(W - pad - 14, points[j].x + Math.cos(angle) * push));
            points[j].y = Math.max(pad + 14, Math.min(H - pad - 14, points[j].y + Math.sin(angle) * push));
          }
        }
      }
    }

    if (!state.selectedRrgId && points.length > 0) {
      state.selectedRrgId = points[0].id;
    }

    function selectPoint(id) {
      state.selectedRrgId = id;
      renderRrgMap();
    }

    for (const p of points) {
      const isSelected = p.id === state.selectedRrgId;
      if (Math.hypot(p.x - p.baseX, p.y - p.baseY) > 4) {
        svg.appendChild(
          addSvg("line", {
            x1: p.baseX,
            y1: p.baseY,
            x2: p.x,
            y2: p.y,
            stroke: p.color,
            "stroke-opacity": "0.55",
            "stroke-width": "1.2",
          })
        );
      }

      const g = addSvg("g", { style: "cursor:pointer;" });
      if (isSelected) {
        g.appendChild(
          addSvg("circle", {
            cx: p.x,
            cy: p.y,
            r: 16,
            fill: "none",
            stroke: "#ffffff",
            "stroke-width": 2,
          })
        );
      }
      g.appendChild(
        addSvg("circle", {
          cx: p.x,
          cy: p.y,
          r: 11,
          fill: p.color,
          stroke: "#0b0f17",
          "stroke-width": 1.5,
        })
      );
      const numText = addSvg("text", {
        x: p.x,
        y: p.y + 3.5,
        fill: "#0b0f17",
        "font-size": "10",
        "font-weight": "800",
        "text-anchor": "middle",
      });
      numText.textContent = String(p.num);
      g.appendChild(numText);
      g.addEventListener("click", () => selectPoint(p.id));
      svg.appendChild(g);

      const chip = el("button", `rrg-chip ${isSelected ? "active" : ""}`.trim());
      chip.type = "button";
      const badge = el("span", "rrg-num-badge", String(p.num));
      badge.style.background = p.color;
      chip.appendChild(badge);
      chip.appendChild(el("span", "", p.name));
      chip.appendChild(el("span", "rrg-chip-meta", `${p.ratio.toFixed(1)}/${p.mom.toFixed(1)}`));
      chip.addEventListener("click", () => selectPoint(p.id));
      legend.appendChild(chip);
    }

    renderRrgSelectedInfo(points);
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
    const jgbLine = el("div", "", `10年国債レジーム: 15年分位 ${jgb.percentile_15y ?? "-"}% / シフト警告: ${jgb.regime_shift_flag ? "あり" : "なし"}`);
    jgbLine.style.marginTop = "4px";
    regEl.appendChild(jgbLine);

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

  function renderLineChartSvg(svg, validPoints, lineColor, maKey = "ma20") {
    svg.replaceChildren();
    const W = 640;
    const H = 240;
    const padL = 52;
    const padR = 16;
    const padT = 16;
    const padB = 24;

    const values = validPoints.map((p) => p.value);
    const maVals = validPoints
      .map((p) => (typeof p[maKey] === "number" && !Number.isNaN(p[maKey]) ? p[maKey] : null))
      .filter((v) => v !== null);
    const allVals = maVals.length ? values.concat(maVals) : values;
    const minV = Math.min(...allVals);
    const maxV = Math.max(...allVals);
    const span = Math.max(1e-9, maxV - minV);

    const xAt = (i) =>
      validPoints.length === 1
        ? (padL + W - padR) / 2
        : padL + (i / (validPoints.length - 1)) * (W - padL - padR);
    const yAt = (v) => padT + (1 - (v - minV) / span) * (H - padT - padB);

    for (let k = 0; k <= 2; k++) {
      const ratio = k / 2;
      const y = padT + ratio * (H - padT - padB);
      const val = (maxV - ratio * span).toFixed(maxV < 10 ? 2 : 1);
      svg.appendChild(addSvg("line", { x1: padL, y1: y, x2: W - padR, y2: y, stroke: "#263248", "stroke-dasharray": "3,3" }));
      const t = addSvg("text", { x: 6, y: y + 4, fill: "#93a4be", "font-size": "11" });
      t.textContent = val;
      svg.appendChild(t);
    }

    const linePts = validPoints.map((p, i) => `${xAt(i).toFixed(1)},${yAt(p.value).toFixed(1)}`).join(" ");
    svg.appendChild(
      addSvg("polyline", {
        fill: "none",
        stroke: lineColor,
        "stroke-width": 2.4,
        points: linePts,
      })
    );

    const maPts = validPoints
      .map((p, i) =>
        typeof p[maKey] === "number" && !Number.isNaN(p[maKey])
          ? `${xAt(i).toFixed(1)},${yAt(p[maKey]).toFixed(1)}`
          : null
      )
      .filter(Boolean);
    if (maPts.length >= 2) {
      svg.appendChild(
        addSvg("polyline", {
          fill: "none",
          stroke: "#f59e0b",
          "stroke-width": 1.6,
          "stroke-dasharray": "5,3",
          points: maPts.join(" "),
        })
      );
    }
  }

  function renderSectorChips(containerId, entries, activeId, onSelect) {
    const box = document.getElementById(containerId);
    if (!box) return;
    box.replaceChildren();
    entries.forEach((entry, idx) => {
      const chip = el("button", `chip ${entry.id === activeId ? "active" : ""}`.trim());
      chip.type = "button";
      chip.textContent = `${idx + 1}. ${entry.name}`;
      chip.addEventListener("click", () => onSelect(entry.id));
      box.appendChild(chip);
    });
  }

  function renderTrendMacro() {
    const metaEl = document.getElementById("trends-meta");
    const sumEl = document.getElementById("trend-summary");
    const svg = document.getElementById("trend-svg");
    const footEl = document.getElementById("trend-axis-foot");
    if (!metaEl || !sumEl || !svg || !footEl) return;

    svg.replaceChildren();
    sumEl.replaceChildren();
    footEl.replaceChildren();

    const metric = state.trendMetric || "usdjpy";
    const series = state.trends?.macro_series?.[metric];
    const rawPoints = Array.isArray(series?.points) ? series.points : [];
    const validPoints = rawPoints.filter(
      (p) => p && typeof p.value === "number" && !Number.isNaN(p.value)
    );

    if (validPoints.length === 0) {
      metaEl.textContent = "trends.json 未生成（スナップショット表示）";
      const snap = state.dashboard?.macro_bar?.[metric];
      if (snap && snap.val !== undefined) {
        sumEl.appendChild(el("span", "", `直近値: ${snap.val}`));
        sumEl.appendChild(el("span", "panel-note", "時系列データ追加後に折れ線を表示"));
      } else {
        sumEl.appendChild(el("span", "empty-msg", "表示できる推移データがありません"));
      }
      return;
    }

    const cadenceLabel = series.cadence === "monthly" ? "月次" : "日次";
    metaEl.textContent = `${cadenceLabel} / ${validPoints.length}点（基準 ${state.trends.as_of_date || "-"}）`;

    const values = validPoints.map((p) => p.value);
    const minV = Math.min(...values);
    const maxV = Math.max(...values);
    const latest = validPoints[validPoints.length - 1];
    const first = validPoints[0];

    sumEl.appendChild(el("strong", "", series.label || metric));
    sumEl.appendChild(el("span", "", `最新: ${latest.value}${series.unit || ""} (${latest.date || "-"})`));
    sumEl.appendChild(el("span", "panel-note", `期間Min/Max: ${minV} / ${maxV}`));

    renderLineChartSvg(svg, validPoints, "#38bdf8", "ma20");

    footEl.appendChild(el("span", "", `始点: ${first.date || "-"}`));
    footEl.appendChild(el("span", "", "実線: 値 / 破線: MA20"));
    footEl.appendChild(el("span", "", `終点: ${latest.date || "-"}`));
  }

  function renderTrendSynth() {
    const metaEl = document.getElementById("trends-meta");
    const sumEl = document.getElementById("synth-summary");
    const svg = document.getElementById("synth-svg");
    const footEl = document.getElementById("synth-axis-foot");
    if (!metaEl || !sumEl || !svg || !footEl) return;

    svg.replaceChildren();
    sumEl.replaceChildren();
    footEl.replaceChildren();

    const entries = getSectorEntries();
    renderSectorChips("synth-sector-chips", entries, state.trendSectorId, (id) => {
      state.trendSectorId = id;
      renderTrendSynth();
    });

    const active = ensureTrendSectorId(entries);
    if (!active) {
      metaEl.textContent = "セクター推移データ未生成";
      sumEl.appendChild(el("span", "empty-msg", "trends.sectors が未生成です"));
      return;
    }

    const sec = active.data;
    const dates = Array.isArray(sec.dates) ? sec.dates : [];
    const synthArr = Array.isArray(sec.synth_index) ? sec.synth_index : [];
    const ma20Arr = Array.isArray(sec.ma20) ? sec.ma20 : [];
    const points = dates
      .map((d, i) => ({
        date: d,
        value: typeof synthArr[i] === "number" && Number.isFinite(synthArr[i]) ? synthArr[i] : null,
        ma20: typeof ma20Arr[i] === "number" && Number.isFinite(ma20Arr[i]) ? ma20Arr[i] : null,
      }))
      .filter((p) => p.value !== null);

    if (points.length === 0) {
      metaEl.textContent = `${active.name} / データなし`;
      sumEl.appendChild(el("span", "empty-msg", "合成指数の有効データがありません"));
      return;
    }

    const latest = points[points.length - 1];
    const first = points[0];
    const ret20 = sec.latest?.ret_20d_pct;
    const status = state.trends?.sectors_meta?.status || "ok";
    const latestQuad =
      typeof sec.latest?.rs_ratio === "number" && typeof sec.latest?.rs_momentum === "number"
        ? quadrantFromCoords(sec.latest.rs_ratio, sec.latest.rs_momentum)
        : (sec.latest?.quadrant || "-");
    metaEl.textContent = `日次 / ${points.length}点（status: ${status}）`;

    sumEl.appendChild(el("strong", "", `${active.name} 合成指数`));
    sumEl.appendChild(el("span", "", `最新: ${latest.value.toFixed(2)} (${latest.date})`));
    sumEl.appendChild(el("span", "panel-note", `20d: ${formatSigned(ret20, "%")} / ${latestQuad}`));

    const colorIdx = entries.findIndex((e) => e.id === active.id);
    const color = RRG_COLORS[Math.max(0, colorIdx) % RRG_COLORS.length];
    renderLineChartSvg(svg, points, color, "ma20");

    footEl.appendChild(el("span", "", `始点: ${first.date}`));
    footEl.appendChild(el("span", "", "実線: 合成指数(基準100) / 破線: MA20"));
    footEl.appendChild(el("span", "", `終点: ${latest.date}`));
  }

  function renderTrendTrail() {
    const metaEl = document.getElementById("trends-meta");
    const sumEl = document.getElementById("trail-summary");
    const svg = document.getElementById("trail-svg");
    const stepsEl = document.getElementById("trail-steps");
    if (!metaEl || !sumEl || !svg || !stepsEl) return;

    svg.replaceChildren();
    sumEl.replaceChildren();
    stepsEl.replaceChildren();

    const entries = getSectorEntries();
    renderSectorChips("trail-sector-chips", entries, state.trendSectorId, (id) => {
      state.trendSectorId = id;
      renderTrendTrail();
    });

    const active = ensureTrendSectorId(entries);
    if (!active) {
      metaEl.textContent = "RRG軌跡データ未生成";
      sumEl.appendChild(el("span", "empty-msg", "trends.sectors が未生成です"));
      return;
    }

    const sec = active.data;
    const trail = Array.isArray(sec.rrg_trail) ? sec.rrg_trail : [];
    const meta = state.trends?.sectors_meta || {};
    metaEl.textContent = `刻み ${meta.trail_step_days || 5}日 / ${trail.length}点`;

    const W = 360;
    const H = 360;
    const pad = 18;

    const colorIdx = entries.findIndex((e) => e.id === active.id);
    const color = RRG_COLORS[Math.max(0, colorIdx) % RRG_COLORS.length];

    if (trail.length === 0) {
      const ratioBounds = computeSymmetricRrgBounds([]);
      const momBounds = computeSymmetricRrgBounds([]);
      const midX = pad + (W - pad * 2) / 2;
      const midY = pad + (H - pad * 2) / 2;
      svg.appendChild(addSvg("line", { x1: midX, y1: pad, x2: midX, y2: H - pad, stroke: "#475569", "stroke-dasharray": "4,4" }));
      svg.appendChild(addSvg("line", { x1: pad, y1: midY, x2: W - pad, y2: midY, stroke: "#475569", "stroke-dasharray": "4,4" }));
      sumEl.appendChild(el("strong", "", active.name));
      sumEl.appendChild(el("span", "panel-note", `軌跡データなし（窓不足 / ${ratioBounds.min}〜${ratioBounds.max}, ${momBounds.min}〜${momBounds.max}）`));
      return;
    }

    const ratios = trail.map((pt) => Number(pt.rs_ratio ?? 100));
    const moms = trail.map((pt) => Number(pt.rs_momentum ?? 100));
    const ratioBounds = computeSymmetricRrgBounds(ratios);
    const momBounds = computeSymmetricRrgBounds(moms);

    function mapCoord(val, minV, maxV, outMin, outMax) {
      const clamped = Math.max(minV, Math.min(maxV, val));
      return outMin + ((clamped - minV) / (maxV - minV)) * (outMax - outMin);
    }

    const midX = mapCoord(100, ratioBounds.min, ratioBounds.max, pad, W - pad);
    const midY = mapCoord(100, momBounds.min, momBounds.max, H - pad, pad);

    svg.appendChild(addSvg("rect", { x: pad, y: pad, width: midX - pad, height: midY - pad, fill: "rgba(56,189,248,0.07)" }));
    svg.appendChild(addSvg("rect", { x: midX, y: pad, width: W - pad - midX, height: midY - pad, fill: "rgba(34,197,94,0.07)" }));
    svg.appendChild(addSvg("rect", { x: pad, y: midY, width: midX - pad, height: H - pad - midY, fill: "rgba(148,163,184,0.06)" }));
    svg.appendChild(addSvg("rect", { x: midX, y: midY, width: W - pad - midX, height: H - pad - midY, fill: "rgba(245,158,11,0.07)" }));
    svg.appendChild(addSvg("line", { x1: midX, y1: pad, x2: midX, y2: H - pad, stroke: "#475569", "stroke-dasharray": "4,4" }));
    svg.appendChild(addSvg("line", { x1: pad, y1: midY, x2: W - pad, y2: midY, stroke: "#475569", "stroke-dasharray": "4,4" }));

    const scaleText = addSvg("text", { x: pad + 6, y: H - pad - 6, fill: "#93a4be", "font-size": "9.5" });
    scaleText.textContent = `R:${ratioBounds.min}-${ratioBounds.max} / M:${momBounds.min}-${momBounds.max}`;
    svg.appendChild(scaleText);

    const mapped = trail.map((pt, idx) => {
      const r = Number(pt.rs_ratio ?? 100);
      const m = Number(pt.rs_momentum ?? 100);
      return {
        idx: idx + 1,
        date: pt.date || "-",
        ratio: r,
        mom: m,
        quadrant: quadrantFromCoords(r, m),
        x: mapCoord(r, ratioBounds.min, ratioBounds.max, pad + 10, W - pad - 10),
        y: mapCoord(m, momBounds.min, momBounds.max, H - pad - 10, pad + 10),
      };
    });

    if (mapped.length >= 2) {
      svg.appendChild(
        addSvg("polyline", {
          fill: "none",
          stroke: color,
          "stroke-width": 2.2,
          "stroke-opacity": "0.85",
          points: mapped.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" "),
        })
      );
    }

    mapped.forEach((p, idx) => {
      const isLast = idx === mapped.length - 1;
      svg.appendChild(
        addSvg("circle", {
          cx: p.x,
          cy: p.y,
          r: isLast ? 9 : 5.5,
          fill: isLast ? color : "#0d1320",
          stroke: color,
          "stroke-width": isLast ? 2.2 : 1.6,
        })
      );
      const t = addSvg("text", {
        x: p.x,
        y: p.y + (isLast ? 3.5 : -8),
        fill: isLast ? "#0b0f17" : "#e6edf7",
        "font-size": "9.5",
        "font-weight": "700",
        "text-anchor": "middle",
      });
      t.textContent = String(p.idx);
      svg.appendChild(t);

      const pill = el(
        "div",
        `trail-step-pill ${isLast ? "latest" : ""}`.trim(),
        `${p.idx}. ${p.date.slice(5)} ${p.ratio.toFixed(1)}/${p.mom.toFixed(1)} (${p.quadrant})`
      );
      stepsEl.appendChild(pill);
    });

    const first = mapped[0];
    const last = mapped[mapped.length - 1];
    sumEl.appendChild(el("strong", "", `${active.name} RRG軌跡`));
    sumEl.appendChild(el("span", "", `${first.quadrant} → ${last.quadrant}`));
    sumEl.appendChild(el("span", "panel-note", `最新 ${last.ratio.toFixed(2)} / ${last.mom.toFixed(2)}`));
  }

  function renderTrends() {
    const titleEl = document.getElementById("trends-panel-title");
    const macroPane = document.getElementById("trend-sub-macro");
    const synthPane = document.getElementById("trend-sub-synth");
    const trailPane = document.getElementById("trend-sub-trail");
    if (!macroPane || !synthPane || !trailPane) return;

    const sub = state.trendSubtab || "macro";
    macroPane.classList.toggle("hidden", sub !== "macro");
    synthPane.classList.toggle("hidden", sub !== "synth");
    trailPane.classList.toggle("hidden", sub !== "trail");

    document.querySelectorAll("#trend-subtabs .subtab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.subtab === sub);
    });

    if (sub === "synth") {
      if (titleEl) titleEl.textContent = "セクター合成指数 推移";
      renderTrendSynth();
      return;
    }
    if (sub === "trail") {
      if (titleEl) titleEl.textContent = "RRG軌跡（ローテーション推移）";
      renderTrendTrail();
      return;
    }
    if (titleEl) titleEl.textContent = "マクロ5指標 推移";
    renderTrendMacro();
  }

  function renderGlossary() {
    const listEl = document.getElementById("glossary-list");
    listEl.replaceChildren();

    const q = state.glossaryQuery.trim().toLowerCase();
    const scope = state.glossaryScope;

    const items = state.glossary.filter((entry) => {
      const scopes = Array.isArray(entry.scope) ? entry.scope : [];
      const scopeOk = scope === "ALL" || scopes.includes(scope);
      if (!scopeOk) return false;
      if (!q) return true;
      const hay = [
        entry.id,
        entry.label,
        scopes.join(" "),
        entry.summary,
        entry.formula_or_rule,
        entry.how_to_read,
        entry.caveats,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });

    if (items.length === 0) {
      listEl.appendChild(el("div", "empty-msg", "該当する用語が見つかりません"));
      return;
    }

    for (const entry of items) {
      const isOpen = state.glossaryOpenIds.has(entry.id) || entry.id === state.glossaryHighlightId;
      const isHighlight = entry.id === state.glossaryHighlightId;
      const card = el(
        "article",
        `glossary-card ${isOpen ? "open" : ""} ${isHighlight ? "highlight" : ""}`.trim()
      );
      card.dataset.entryId = entry.id;

      const top = el("div", "glossary-top");
      top.addEventListener("click", () => {
        if (state.glossaryOpenIds.has(entry.id)) state.glossaryOpenIds.delete(entry.id);
        else state.glossaryOpenIds.add(entry.id);
        renderGlossary();
      });

      const left = el("div");
      left.appendChild(el("div", "glossary-label", entry.label || entry.id));
      const tags = el("div", "tags");
      for (const sc of entry.scope || []) {
        tags.appendChild(el("span", "tag", sc));
      }
      left.appendChild(tags);
      left.appendChild(el("div", "glossary-summary", entry.summary || ""));

      top.appendChild(left);
      top.appendChild(el("span", "glossary-toggle", isOpen ? "閉じる" : "詳細"));
      card.appendChild(top);

      const detail = el("div", "glossary-detail");
      const sections = [
        ["算出・定義", entry.formula_or_rule],
        ["読み方", entry.how_to_read],
        ["注意点", entry.caveats],
      ];
      for (const [title, body] of sections) {
        if (!body) continue;
        detail.appendChild(el("div", "glossary-sec-title", title));
        detail.appendChild(el("div", "", body));
      }
      card.appendChild(detail);

      listEl.appendChild(card);
    }

    if (state.glossaryHighlightId) {
      const target = listEl.querySelector(`[data-entry-id="${state.glossaryHighlightId}"]`);
      if (target) target.scrollIntoView({ block: "nearest" });
    }
  }

  function openGlossary(highlightId = null) {
    state.glossaryHighlightId = highlightId;
    if (highlightId) {
      state.glossaryOpenIds.add(highlightId);
      state.glossaryScope = "ALL";
      document.querySelectorAll("#glossary-scopes .chip").forEach((c) => {
        c.classList.toggle("active", c.dataset.scope === "ALL");
      });
    }
    const modal = document.getElementById("glossary-modal");
    if (!modal) return;
    modal.classList.remove("hidden");
    renderGlossary();
  }

  function closeGlossary() {
    const modal = document.getElementById("glossary-modal");
    if (!modal) return;
    modal.classList.add("hidden");
    state.glossaryHighlightId = null;
  }

  function bindEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
        document.getElementById("tab-ranking").classList.toggle("hidden", tab !== "ranking");
        document.getElementById("tab-rrg").classList.toggle("hidden", tab !== "rrg");
        document.getElementById("tab-history").classList.toggle("hidden", tab !== "history");
        document.getElementById("tab-trends").classList.toggle("hidden", tab !== "trends");
        if (tab === "rrg") renderRrgMap();
        if (tab === "history") renderHistory();
        if (tab === "trends") renderTrends();
      });
    });

    document.querySelectorAll("#trend-subtabs .subtab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.trendSubtab = btn.dataset.subtab || "macro";
        renderTrends();
      });
    });

    document.querySelectorAll("#tab-ranking .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.filter = chip.dataset.filter;
        document.querySelectorAll("#tab-ranking .chip").forEach((c) => c.classList.toggle("active", c === chip));
        renderSectorList();
      });
    });

    document.getElementById("sort-select").addEventListener("change", (e) => {
      state.sort = e.target.value;
      renderSectorList();
    });

    document.querySelectorAll("#trend-metric-chips .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.trendMetric = chip.dataset.metric;
        document.querySelectorAll("#trend-metric-chips .chip").forEach((c) => {
          c.classList.toggle("active", c === chip);
        });
        renderTrendMacro();
      });
    });

    document.getElementById("open-glossary-btn").addEventListener("click", () => openGlossary(null));
    document.getElementById("close-glossary-btn").addEventListener("click", closeGlossary);

    const modal = document.getElementById("glossary-modal");
    modal.addEventListener("click", (e) => {
      if (e.target === modal) closeGlossary();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !modal.classList.contains("hidden")) {
        closeGlossary();
      }
    });

    document.getElementById("glossary-search").addEventListener("input", (e) => {
      state.glossaryQuery = e.target.value;
      renderGlossary();
    });

    document.querySelectorAll("#glossary-scopes .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.glossaryScope = chip.dataset.scope;
        document.querySelectorAll("#glossary-scopes .chip").forEach((c) => {
          c.classList.toggle("active", c === chip);
        });
        renderGlossary();
      });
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

    try {
      const tRes = await fetch("data/trends.json", { cache: "no-store" });
      if (tRes.ok) {
        state.trends = await tRes.json();
      }
    } catch (_) {
      state.trends = null;
    }

    try {
      const gRes = await fetch("data/glossary.json", { cache: "no-store" });
      if (gRes.ok) {
        const gJson = await gRes.json();
        if (Array.isArray(gJson.entries) && gJson.entries.length > 0) {
          state.glossary = gJson.entries;
        }
      }
    } catch (_) {
      // FALLBACK_GLOSSARY を維持
    }
  }

  init();
})();
