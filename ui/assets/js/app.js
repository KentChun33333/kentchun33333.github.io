(() => {
  "use strict";

  const state = {
    meta: { document_types: [], issue_tags: [], keys_by_type: {} },
    runs: [],
    currentRunId: null,
    currentRun: null,
    currentFileId: null,
    fileDetail: null,
    queueFilter: "all",
    fileSearch: "",
    previewMode: "visual", // visual | text
    currentPage: 1,
    zoom: "fit",           // "fit" | 75 | 100 | 125 | 150 | 200 | 250
    lightboxOpen: false,
    excelData: null,
    excelSheetIdx: 0,
    recordSearch: "",
    lowConfOnly: false,
    editingRecordId: null,
    addingRow: false,
    saveTimer: null,
    selectedUploadFiles: [],
    activeView: "review",        // review | report
    outputFolders: [],
    currentOutputFolder: "",
    outputReport: null,
    scatterXAxis: "file_size_mb", // file_size_mb | total_pages
    highlightedFile: "",
    reportTableSearch: "",
    reportSortKey: "",            // "" | numerical column key
    reportSortDir: "desc",        // desc | asc
    reportPollTimer: null,
    leftCollapsed: false,
    rightCollapsed: false,
    reportLeftCollapsed: false,
    reportRightCollapsed: false,
    rowScope: "page",            // page | all
    feedbackItems: [],
  };

  const $ = (id) => document.getElementById(id);

  function esc(v) {
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Reverse-proxy-safe base path resolution (supports direct :8000 AND any subpath proxy like /user/x/proxy/8000)
  const APP_BASE = (() => {
    const meta = document.querySelector('meta[name="app-base"]');
    if (meta && meta.content) return meta.content.replace(/\/+$/, "");
    const p = window.location.pathname || "/";
    return p.replace(/\/ui(?:\/.*)?$/, "").replace(/\/+$/, "");
  })();

  function apiUrl(path) {
    const s = String(path || "");
    if (/^https?:\/\//i.test(s)) return s;
    const clean = s.startsWith("/") ? s : `/${s}`;
    return `${APP_BASE}${clean}`;
  }

  async function api(url, opts = {}) {
    const res = await fetch(apiUrl(url), opts);
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        msg = j.detail || j.error || msg;
      } catch (_) {}
      throw new Error(msg);
    }
    return res.json();
  }

  // ---------------- Health & Bootstrap ----------------
  async function loadHealth() {
    const pill = $("healthPill");
    try {
      const h = await api("/health");
      const qOk = h.dependencies?.qwen3_8?.ok;
      const oOk = h.dependencies?.paddle_ocr?.ok;
      const dot = pill.querySelector(".dot");
      const txt = pill.querySelector("span");
      if (qOk && oOk) {
        dot.className = "dot ok";
        txt.textContent = "Qwen3.8 + OCR ready";
      } else if (qOk || oOk) {
        dot.className = "dot warn";
        txt.textContent = qOk ? "Qwen ready · OCR off" : "OCR ready · Qwen off";
      } else {
        dot.className = "dot bad";
        txt.textContent = "Local engines offline";
      }
      pill.title = `Qwen3.8: ${qOk ? "OK" : "OFF"} | PaddleOCR: ${oOk ? "OK" : "OFF"}`;
    } catch (_) {
      pill.querySelector(".dot").className = "dot bad";
      pill.querySelector("span").textContent = "API unreachable";
    }
  }

  async function init() {
    loadHealth();
    try {
      state.meta = await api("/api/meta");
    } catch (_) {}
    await loadRuns();
    const params = new URLSearchParams(location.search);
    if (params.get("view") === "report" || params.get("folder")) {
      switchView("report", params.get("folder") || "");
    }
  }

  // ---------------- Output Folder Live Report & Scatter Chart ----------------
  function stopReportPolling() {
    if (state.reportPollTimer) {
      clearInterval(state.reportPollTimer);
      state.reportPollTimer = null;
    }
  }

  function syncReportPolling() {
    stopReportPolling();
    const enabled = state.activeView === "report" && $("autoRefreshChk").checked;
    const pill = $("reportLivePill");
    pill.classList.toggle("on", enabled);
    if (!enabled) {
      $("reportLiveText").textContent = "Auto-update paused";
      return;
    }
    state.reportPollTimer = setInterval(() => {
      if (state.activeView === "report" && state.currentOutputFolder) {
        loadOutputReport(state.currentOutputFolder, true);
      }
    }, 3000);
  }

  function applyReportPaneCollapse() {
    const shell = $("reportShell");
    if (!shell) return;
    shell.classList.toggle("left-collapsed", state.reportLeftCollapsed);
    shell.classList.toggle("right-collapsed", state.reportRightCollapsed);
    const lBtn = $("toggleReportLeftBtn");
    if (lBtn) {
      lBtn.innerHTML = state.reportLeftCollapsed ? "Controls &rsaquo;" : "&lsaquo; Controls";
      lBtn.title = state.reportLeftCollapsed ? "Show run controls ([)" : "Fold run controls ([)";
    }
    const rBtn = $("toggleReportRightBtn");
    if (rBtn) {
      rBtn.innerHTML = state.reportRightCollapsed ? "&lsaquo; Summary" : "Hide Summary &rsaquo;";
      rBtn.title = state.reportRightCollapsed ? "Show summary panel (])" : "Fold summary panel (])";
    }
  }

  async function switchView(view, folderOverride = "") {
    state.activeView = view;
    const isReport = view === "report";
    $("reviewShell").style.display = isReport ? "none" : "grid";
    $("reportShell").style.display = isReport ? "grid" : "none";
    $("runPickerWrap").style.display = isReport ? "none" : "flex";
    $("viewReviewBtn").classList.toggle("active", !isReport);
    $("viewReportBtn").classList.toggle("active", isReport);
    $("viewReviewBtn").setAttribute("aria-selected", String(!isReport));
    $("viewReportBtn").setAttribute("aria-selected", String(isReport));

    if (isReport) {
      applyReportPaneCollapse();
      await loadOutputFolders(folderOverride || state.currentOutputFolder);
      syncReportPolling();
    } else {
      stopReportPolling();
      await loadRuns(state.currentRunId);
    }
  }

  function renderOutputFolderList() {
    const strip = $("outputFolderList");
    const sel = $("outputFolderSelect");
    const folders = state.outputFolders || [];

    if (!folders.length) {
      sel.innerHTML = '<option value="">No output folders found</option>';
      strip.innerHTML = `<div style="font-size:12px;color:var(--muted);padding:4px 2px;">No batch output folders detected yet. Run <code>batch_run.py --output-dir outputs/run1</code> or type a path above.</div>`;
      return;
    }

    sel.innerHTML = folders
      .map((f) => {
        const statusTxt = `${f.succeeded}/${f.total_files} ok` + (f.failed ? ` · ${f.failed} err` : "") + (f.running ? ` · ${f.running} live` : "");
        return `<option value="${esc(f.folder)}">${esc(f.label)} (${esc(statusTxt)})</option>`;
      })
      .join("");
    if (folders.some((f) => f.folder === state.currentOutputFolder)) {
      sel.value = state.currentOutputFolder;
    }

    strip.innerHTML = folders
      .map((f) => {
        const active = f.folder === state.currentOutputFolder ? "active" : "";
        const stCls = f.running > 0 ? "st-running" : f.failed > 0 ? "st-error" : "st-ok";
        const stTxt = f.running > 0
          ? `${f.running} live`
          : f.failed > 0
          ? `${f.succeeded}/${f.total_files} · ${f.failed} err`
          : `${f.succeeded}/${f.total_files} ok`;
        const metaTag = f.has_meta_csv ? `<span class="meta-tag">meta.csv</span>` : "";
        const ts = (f.updated_at || "").slice(0, 16).replace("T", " ");
        return `
          <button class="folder-card ${active}" data-out-folder="${esc(f.folder)}" title="${esc(f.abs_path || f.folder)}">
            <div class="folder-card-top">
              <span>${esc(f.label)}</span>
              <span class="st-pill ${stCls}">${esc(stTxt)}</span>
            </div>
            <div class="folder-card-meta">
              ${metaTag}
              <span>${esc(ts)}</span>
            </div>
          </button>
        `;
      })
      .join("");

    strip.querySelectorAll("[data-out-folder]").forEach((btn) => {
      btn.onclick = () => {
        state.highlightedFile = "";
        loadOutputReport(btn.dataset.outFolder);
      };
    });
  }

  async function loadOutputFolders(preferredFolder = "") {
    try {
      const data = await api("/api/outputs");
      state.outputFolders = data.folders || [];
      if (!state.outputFolders.length) {
        renderOutputFolderList();
        if (preferredFolder) {
          state.currentOutputFolder = preferredFolder;
          await loadOutputReport(preferredFolder);
        }
        return;
      }
      const target = preferredFolder || state.currentOutputFolder || state.outputFolders[0].folder;
      state.currentOutputFolder = target;
      renderOutputFolderList();
      await loadOutputReport(target);
    } catch (err) {
      $("reportLiveText").textContent = `Error: ${err.message}`;
    }
  }

  async function loadOutputReport(folder, silent = false) {
    if (!folder) return;
    state.currentOutputFolder = folder;
    renderOutputFolderList();
    try {
      if (!silent) $("reportLiveText").textContent = "Loading...";
      const [report, foldersResp] = await Promise.all([
        api(`/api/outputs/report?folder=${encodeURIComponent(folder)}`),
        silent ? api("/api/outputs").catch(() => null) : Promise.resolve(null),
      ]);
      if (foldersResp && foldersResp.folders) {
        state.outputFolders = foldersResp.folders;
        renderOutputFolderList();
      }
      state.outputReport = report;
      renderOutputReport();
      const nowStr = new Date().toLocaleTimeString();
      const runningCnt = report.summary?.running || 0;
      $("reportLiveText").textContent = runningCnt > 0
        ? `Live (${runningCnt} running) · ${nowStr}`
        : `Updated ${nowStr}`;
    } catch (err) {
      $("reportLiveText").textContent = `Load error: ${err.message}`;
    }
  }

  function renderOutputReport() {
    const rep = state.outputReport;
    if (!rep) return;
    const s = rep.summary || {};
    const avgSteps = s.avg_steps || {};

    $("downloadMetaCsvBtn").disabled = !rep.has_meta_csv;
    $("openLinkedRunBtn").disabled = !rep.run_id;
    $("reportSourceNote").textContent = `Source: ${rep.source} · Folder: ${rep.folder}`;
    const badge = $("reportActiveFolderBadge");
    if (badge) {
      badge.textContent = rep.folder || "";
      badge.style.display = rep.folder ? "inline-block" : "none";
    }

    $("reportKpis").innerHTML = `
      <div class="kpi-card">
        <small>Files Status</small>
        <strong>${s.succeeded ?? 0} / ${s.total_files ?? 0} OK</strong>
        <span>${s.failed ?? 0} error · ${s.running ?? 0} running/pending</span>
      </div>
      <div class="kpi-card">
        <small>Latency (Avg / P95)</small>
        <strong>${Number(s.avg_latency_sec || 0).toFixed(2)}s</strong>
        <span>P95: ${Number(s.p95_latency_sec || 0).toFixed(2)}s</span>
      </div>
      <div class="kpi-card">
        <small>Extracted Rows</small>
        <strong>${s.total_records ?? 0}</strong>
        <span>Avg size ${Number(s.avg_file_size_mb || 0).toFixed(2)} MB · ${Number(s.avg_total_pages || 0).toFixed(1)} pages</span>
      </div>
      <div class="kpi-card">
        <small>Avg Step Breakdown</small>
        <strong>LLM ${Number(avgSteps.llm_sec || 0).toFixed(2)}s</strong>
        <span>Parse ${Number(avgSteps.parse_sec || 0).toFixed(2)}s · OCR ${Number(avgSteps.ocr_sec || 0).toFixed(2)}s · Triage ${Number(avgSteps.triage_sec || 0).toFixed(2)}s · Ver ${Number(avgSteps.verify_sec || 0).toFixed(2)}s</span>
      </div>
    `;

    renderScatterChart(rep.rows || []);
    renderReportTable(rep.rows || []);
  }

  function renderScatterChart(rows) {
    const svg = $("scatterSvg");
    const tooltip = $("scatterTooltip");
    const xKey = state.scatterXAxis;
    const xLabel = xKey === "file_size_mb" ? "File Size (MB)" : "Total Pages / Sheets";
    $("scatterTitle").textContent = `Latency (s) vs ${xLabel}`;

    const W = 920, H = 340;
    const pad = { top: 24, right: 34, bottom: 48, left: 62 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;

    const pts = rows.filter((r) => r.status === "ok" || r.status === "error");
    if (!pts.length) {
      $("scatterSub").textContent = "No completed file metrics in this output folder yet.";
      svg.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" fill="#627381" font-size="13">No completed file metrics yet.</text>`;
      return;
    }

    $("scatterSub").textContent = `${pts.length} file${pts.length === 1 ? "" : "s"} plotted (1 dot = 1 file) · Hover any dot for step breakdown; click dot or table row to highlight.`;

    const maxPageOf = (r) => Math.max(Number(r.total_pages || 0), Number(r.selected_pages || 0));
    const xValOf = (r) => (xKey === "file_size_mb" ? Number(r.file_size_mb || 0) : maxPageOf(r));

    const xVals = pts.map(xValOf);
    const yVals = pts.map((r) => Number(r.total_latency_sec || 0));
    const yTicks = 5;
    const xTicks = 5;
    const rawMaxX = Math.max(xKey === "file_size_mb" ? 0.1 : 1, ...xVals);
    const maxX = xKey === "file_size_mb"
      ? rawMaxX * 1.12
      : Math.max(1, Math.ceil((rawMaxX * 1.1) / xTicks)) * xTicks;
    const slaSec = Number(state.meta?.sla_timeout_sec || 60);
    const maxY = Math.max(slaSec + 5, ...yVals) * 1.12;

    const sx = (v) => pad.left + (Math.max(0, v) / maxX) * plotW;
    const sy = (v) => pad.top + plotH - (Math.max(0, v) / maxY) * plotH;

    const colorOf = (r) => {
      if (r.status === "error") return "#b84238";
      if (r.file_kind === "excel") return "#1d8a68";
      if (r.file_kind === "image") return "#b8860b";
      return "#3b6fd8";
    };

    const shortName = (fn) => {
      const stem = String(fn || "").replace(/\.[^.]+$/, "");
      return stem.length > 20 ? stem.slice(0, 19) + "…" : stem;
    };

    let out = "";

    // Grid & axes
    for (let i = 0; i <= yTicks; i++) {
      const val = (maxY / yTicks) * i;
      const y = sy(val);
      out += `<line x1="${pad.left}" y1="${y.toFixed(1)}" x2="${W - pad.right}" y2="${y.toFixed(1)}" stroke="#ece5d8" stroke-width="1"/>`;
      out += `<text x="${pad.left - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#78716c" font-size="11">${val.toFixed(0)}s</text>`;
    }
    for (let i = 0; i <= xTicks; i++) {
      const val = (maxX / xTicks) * i;
      const x = sx(val);
      out += `<line x1="${x.toFixed(1)}" y1="${pad.top}" x2="${x.toFixed(1)}" y2="${H - pad.bottom}" stroke="#f2ece2" stroke-width="1"/>`;
      const lbl = xKey === "file_size_mb" ? val.toFixed(2) : Math.round(val);
      out += `<text x="${x.toFixed(1)}" y="${H - pad.bottom + 18}" text-anchor="middle" fill="#78716c" font-size="11">${lbl}</text>`;
    }

    // SLA target line (defaults to 60s, synced with /api/meta)
    const slaLeg = $("scatterSlaLegend");
    if (slaLeg) slaLeg.textContent = `Dashed line = ${slaSec}s SLA target`;
    const slaY = sy(slaSec);
    if (slaY >= pad.top && slaY <= H - pad.bottom) {
      out += `<line x1="${pad.left}" y1="${slaY.toFixed(1)}" x2="${W - pad.right}" y2="${slaY.toFixed(1)}" stroke="#b84238" stroke-width="1.4" stroke-dasharray="5 4"/>`;
      out += `<text x="${W - pad.right - 4}" y="${(slaY - 5).toFixed(1)}" text-anchor="end" fill="#b84238" font-size="10.5" font-weight="700">${slaSec}s SLA</text>`;
    }

    // Axis borders & titles
    out += `<line x1="${pad.left}" y1="${pad.top}" x2="${pad.left}" y2="${H - pad.bottom}" stroke="#c9bfb0" stroke-width="1.2"/>`;
    out += `<line x1="${pad.left}" y1="${H - pad.bottom}" x2="${W - pad.right}" y2="${H - pad.bottom}" stroke="#c9bfb0" stroke-width="1.2"/>`;
    out += `<text x="${pad.left + plotW / 2}" y="${H - 8}" text-anchor="middle" fill="#1c1917" font-size="12" font-weight="700">${esc(xLabel)}</text>`;
    out += `<text x="16" y="${pad.top + plotH / 2}" text-anchor="middle" fill="#1c1917" font-size="12" font-weight="700" transform="rotate(-90 16 ${pad.top + plotH / 2})">Latency (seconds)</text>`;

    // Gentle deterministic collision separation so overlapping per-file dots stay individually visible & hoverable
    const placed = [];
    const coords = pts.map((r, idx) => {
      let cx = sx(xValOf(r));
      let cy = sy(Number(r.total_latency_sec || 0));
      let tries = 0;
      while (tries < 12 && placed.some((p) => Math.hypot(p.cx - cx, p.cy - cy) < 11)) {
        tries += 1;
        const angle = tries * 1.15;
        const dist = 5 + tries * 1.8;
        cx = Math.min(W - pad.right - 6, Math.max(pad.left + 6, cx + Math.cos(angle) * dist));
        cy = Math.min(H - pad.bottom - 6, Math.max(pad.top + 6, cy + Math.sin(angle) * dist));
      }
      const pt = { idx, r, cx, cy };
      placed.push(pt);
      return pt;
    });

    // Draw non-overlapping per-file labels (always draw highlighted file label last on top)
    const labelBoxes = [];
    const orderedForLabels = [...coords].sort((a, b) => {
      const aHi = state.highlightedFile === a.r.filename ? 1 : 0;
      const bHi = state.highlightedFile === b.r.filename ? 1 : 0;
      return bHi - aHi || Number(b.r.total_latency_sec || 0) - Number(a.r.total_latency_sec || 0);
    });
    const labelsHtml = [];
    orderedForLabels.forEach(({ r, cx, cy }) => {
      const isHi = state.highlightedFile === r.filename;
      const text = shortName(r.filename);
      const estW = text.length * 5.8 + 6;
      const placeLeft = cx + 10 + estW > W - pad.right;
      const lx = placeLeft ? cx - 9 : cx + 9;
      const ly = cy + 3.5;
      const box = {
        x1: placeLeft ? lx - estW : lx,
        x2: placeLeft ? lx : lx + estW,
        y1: ly - 10,
        y2: ly + 3,
      };
      const overlaps = labelBoxes.some(
        (b) => !(box.x2 < b.x1 || box.x1 > b.x2 || box.y2 < b.y1 || box.y1 > b.y2)
      );
      if (!overlaps || isHi) {
        labelBoxes.push(box);
        labelsHtml.push(
          `<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="${placeLeft ? "end" : "start"}" fill="${isHi ? "#1c1917" : "#78716c"}" font-size="${isHi ? "11" : "10"}" font-weight="${isHi ? "750" : "550"}" pointer-events="none">${esc(text)}</text>`
        );
      }
    });

    // Data points (1 dot = 1 file)
    coords.forEach(({ idx, r, cx, cy }) => {
      const col = colorOf(r);
      const isHi = state.highlightedFile === r.filename;
      out += `<circle class="scatter-dot" data-idx="${idx}" cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${isHi ? 8 : 6}" fill="${col}" fill-opacity="0.88" stroke="${isHi ? "#1c1917" : "#ffffff"}" stroke-width="${isHi ? 2.5 : 1.5}" style="cursor:pointer;"/>`;
    });
    out += labelsHtml.join("");

    svg.innerHTML = out;
    svg.querySelectorAll(".scatter-dot").forEach((dot) => {
      const r = pts[Number(dot.dataset.idx)];
      dot.addEventListener("mouseenter", (e) => {
        tooltip.innerHTML = `
          <div style="font-weight:750;margin-bottom:3px;">${esc(r.filename)}</div>
          <div>Status: <b>${esc(r.status)}</b> · Kind: ${esc(r.file_kind)}</div>
          <div>Size: <b>${Number(r.file_size_mb || 0).toFixed(3)} MB</b> · Pages: <b>${maxPageOf(r)}</b> · Rows: <b>${r.records_count}</b></div>
          <div>Total Latency: <b>${Number(r.total_latency_sec || 0).toFixed(2)}s</b></div>
          <div style="color:#cbd5e1;margin-top:2px;">Parse ${Number(r.parse_sec || 0).toFixed(2)}s · OCR ${Number(r.ocr_sec || 0).toFixed(2)}s · Triage ${Number(r.triage_sec || 0).toFixed(2)}s · LLM ${Number(r.llm_sec || 0).toFixed(2)}s · Ver ${Number(r.verify_sec || 0).toFixed(2)}s</div>
          ${r.error ? `<div style="color:#fca5a5;margin-top:2px;">Error: ${esc(r.error)}</div>` : ""}
        `;
        tooltip.style.display = "block";
        const wrapRect = svg.parentElement.getBoundingClientRect();
        const left = Math.min(wrapRect.width - 290, Math.max(8, e.clientX - wrapRect.left + 12));
        const top = Math.max(8, e.clientY - wrapRect.top - 90);
        tooltip.style.left = `${left}px`;
        tooltip.style.top = `${top}px`;
      });
      dot.addEventListener("mouseleave", () => { tooltip.style.display = "none"; });
      dot.addEventListener("click", () => {
        state.highlightedFile = r.filename;
        renderScatterChart(rows);
        renderReportTable(rows);
        const rowEl = document.querySelector(`tr[data-rep-file="${CSS.escape(r.filename)}"]`);
        if (rowEl) rowEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
      });
    });
  }

  function reportNumericVal(r, key) {
    if (key === "total_pages") {
      return Math.max(Number(r.total_pages || 0), Number(r.selected_pages || 0));
    }
    return Number(r[key] || 0);
  }

  function updateReportSortHeaders() {
    const tbl = $("reportTable");
    if (!tbl) return;
    tbl.querySelectorAll("th.sortable-th[data-sort-key]").forEach((th) => {
      const active = th.dataset.sortKey === state.reportSortKey;
      th.classList.toggle("is-sorted", active);
      const ind = th.querySelector(".sort-ind");
      if (ind) {
        ind.textContent = active ? (state.reportSortDir === "desc" ? "▼" : "▲") : "↕";
      }
      th.setAttribute("aria-sort", active ? (state.reportSortDir === "desc" ? "descending" : "ascending") : "none");
    });
  }

  function renderReportTable(rows) {
    const tbody = $("reportTableBody");
    const countEl = $("reportTableCount");
    updateReportSortHeaders();
    if (!rows.length) {
      if (countEl) countEl.textContent = "";
      tbody.innerHTML = '<tr><td colspan="13" style="text-align:center;color:var(--muted);padding:20px;">No file metrics in this output folder yet.</td></tr>';
      return;
    }

    const q = (state.reportTableSearch || "").trim().toLowerCase();
    let displayRows = rows;
    if (q) {
      const terms = q.split(/\s+/).filter(Boolean);
      displayRows = rows.filter((r) => {
        const hay = `${r.filename || ""} ${r.file_kind || ""} ${r.status || ""} ${r.error || ""}`.toLowerCase();
        return terms.every((t) => hay.includes(t));
      });
    }

    if (state.reportSortKey) {
      const key = state.reportSortKey;
      const mult = state.reportSortDir === "asc" ? 1 : -1;
      displayRows = [...displayRows].sort((a, b) => {
        const diff = reportNumericVal(a, key) - reportNumericVal(b, key);
        if (diff !== 0) return diff * mult;
        if (key === "total_pages") {
          const selDiff = Number(a.selected_pages || 0) - Number(b.selected_pages || 0);
          if (selDiff !== 0) return selDiff * mult;
        }
        return String(a.filename || "").localeCompare(String(b.filename || ""));
      });
    }

    if (countEl) {
      countEl.textContent = q ? `${displayRows.length} / ${rows.length} files` : `${rows.length} files`;
    }

    if (!displayRows.length) {
      tbody.innerHTML = `<tr><td colspan="13" style="text-align:center;color:var(--muted);padding:20px;">No files match "<b>${esc(q)}</b>".</td></tr>`;
      return;
    }

    tbody.innerHTML = displayRows
      .map((r) => {
        const stCls = r.status === "ok" ? "st-ok" : r.status === "error" ? "st-error" : r.status === "running" ? "st-running" : "st-pending";
        const hi = state.highlightedFile === r.filename ? "rep-highlight" : "";
        const ts = (r.updated_at || "").replace("T", " ").replace("Z", "");
        return `
          <tr class="${hi}" data-rep-file="${esc(r.filename)}" style="cursor:pointer;" title="${esc(r.error || "Click to highlight this file on scatter chart")}">
            <td><b>${esc(r.filename)}</b>${r.error ? `<div style="color:var(--bad);font-size:11px;white-space:normal;max-width:260px;">${esc(r.error)}</div>` : ""}</td>
            <td><code>${esc(r.file_kind)}</code></td>
            <td><span class="st-pill ${stCls}">${esc(r.status)}</span></td>
            <td>${Number(r.file_size_mb || 0).toFixed(3)}</td>
            <td>${r.selected_pages}/${r.total_pages}</td>
            <td>${r.records_count}</td>
            <td>${Number(r.parse_sec || 0).toFixed(2)}</td>
            <td>${Number(r.ocr_sec || 0).toFixed(2)}</td>
            <td>${Number(r.triage_sec || 0).toFixed(2)}</td>
            <td>${Number(r.llm_sec || 0).toFixed(2)}</td>
            <td>${Number(r.verify_sec || 0).toFixed(2)}</td>
            <td><b>${Number(r.total_latency_sec || 0).toFixed(2)}</b></td>
            <td style="color:var(--muted);font-size:11px;">${esc(ts)}</td>
          </tr>
        `;
      })
      .join("");
    tbody.querySelectorAll("tr[data-rep-file]").forEach((tr) => {
      tr.onclick = () => {
        state.highlightedFile = tr.dataset.repFile;
        renderScatterChart(rows);
        renderReportTable(rows);
      };
    });
  }

  const reportTableSearchInput = $("reportTableSearchInput");
  const reportTableSearchClearBtn = $("reportTableSearchClearBtn");
  if (reportTableSearchInput) {
    const syncReportSearch = (val) => {
      state.reportTableSearch = val;
      if (reportTableSearchClearBtn) reportTableSearchClearBtn.style.display = val ? "inline-flex" : "none";
      if (state.outputReport) renderReportTable(state.outputReport.rows || []);
    };
    reportTableSearchInput.addEventListener("input", (e) => syncReportSearch(e.target.value));
    reportTableSearchInput.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        reportTableSearchInput.value = "";
        syncReportSearch("");
        reportTableSearchInput.blur();
      }
    });
    if (reportTableSearchClearBtn) {
      reportTableSearchClearBtn.addEventListener("click", () => {
        reportTableSearchInput.value = "";
        syncReportSearch("");
        reportTableSearchInput.focus();
      });
    }
  }

  const reportTableEl = $("reportTable");
  if (reportTableEl) {
    reportTableEl.querySelectorAll("th.sortable-th[data-sort-key]").forEach((th) => {
      th.addEventListener("click", () => {
        const key = th.dataset.sortKey;
        if (state.reportSortKey !== key) {
          state.reportSortKey = key;
          state.reportSortDir = "desc";
        } else if (state.reportSortDir === "desc") {
          state.reportSortDir = "asc";
        } else {
          state.reportSortKey = "";
          state.reportSortDir = "desc";
        }
        if (state.outputReport) renderReportTable(state.outputReport.rows || []);
        else updateReportSortHeaders();
      });
    });
  }

  $("viewReviewBtn").onclick = () => switchView("review");
  $("viewReportBtn").onclick = () => switchView("report");
  $("outputFolderSelect").onchange = (e) => {
    state.highlightedFile = "";
    loadOutputReport(e.target.value);
  };
  $("loadCustomFolderBtn").onclick = () => {
    const val = $("customFolderInput").value.trim();
    if (val) {
      state.highlightedFile = "";
      loadOutputReport(val);
    }
  };
  $("refreshReportBtn").onclick = () => loadOutputFolders(state.currentOutputFolder);
  $("collapseReportLeftBtn").onclick = () => {
    state.reportLeftCollapsed = true;
    applyReportPaneCollapse();
  };
  $("toggleReportLeftBtn").onclick = () => {
    state.reportLeftCollapsed = !state.reportLeftCollapsed;
    applyReportPaneCollapse();
  };
  $("collapseReportRightBtn").onclick = () => {
    state.reportRightCollapsed = true;
    applyReportPaneCollapse();
  };
  $("toggleReportRightBtn").onclick = () => {
    state.reportRightCollapsed = !state.reportRightCollapsed;
    applyReportPaneCollapse();
  };
  $("autoRefreshChk").onchange = syncReportPolling;
  $("axisSizeBtn").onclick = () => {
    state.scatterXAxis = "file_size_mb";
    $("axisSizeBtn").classList.add("active");
    $("axisPagesBtn").classList.remove("active");
    if (state.outputReport) renderScatterChart(state.outputReport.rows || []);
  };
  $("axisPagesBtn").onclick = () => {
    state.scatterXAxis = "total_pages";
    $("axisPagesBtn").classList.add("active");
    $("axisSizeBtn").classList.remove("active");
    if (state.outputReport) renderScatterChart(state.outputReport.rows || []);
  };
  $("downloadMetaCsvBtn").onclick = () => {
    if (!state.currentOutputFolder) return;
    window.location.href = apiUrl(`/api/outputs/meta-csv?folder=${encodeURIComponent(state.currentOutputFolder)}`);
  };
  $("openLinkedRunBtn").onclick = async () => {
    if (!state.outputReport?.run_id) return;
    await switchView("review");
    await loadRuns(state.outputReport.run_id);
  };

  async function loadRuns(preferRunId = null) {
    const [data, outData] = await Promise.all([
      api("/api/runs"),
      api("/api/outputs").catch(() => null),
    ]);
    state.runs = data.runs || [];
    if (outData && Array.isArray(outData.folders)) {
      state.outputFolders = outData.folders;
    }
    const params = new URLSearchParams(window.location.search);
    const urlRun = params.get("run");

    renderRunSelect();
    const target =
      preferRunId ||
      (urlRun && state.runs.some((r) => r.run_id === urlRun) ? urlRun : null) ||
      (state.currentRunId && state.runs.some((r) => r.run_id === state.currentRunId) ? state.currentRunId : null) ||
      (state.runs[0]?.run_id || null);

    if (target) {
      await selectRun(target);
    } else {
      state.currentRunId = null;
      state.currentRun = null;
      state.currentFileId = null;
      state.fileDetail = null;
      renderQueue();
      renderPreview();
      renderReview();
      updateExportButtons();
    }
  }

  function formatRunOptionLabel(r, folderByRunId) {
    const folder = folderByRunId[r.run_id];
    const tot = r.file_count || 0;
    const rows = r.total_records || 0;
    const shortTs = String(r.run_id || "").replace(/^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2}).*$/, "$2-$3 $4:$5");
    if (folder) {
      return `${folder} · ${tot}f · ${rows}r (${shortTs})`;
    }
    const base = r.label || r.run_id;
    return `${base} · ${shortTs}`;
  }

  function renderRunSelect() {
    const selects = [$("runSelect"), $("queueRunSelect")].filter(Boolean);
    if (!state.runs.length) {
      selects.forEach((sel) => {
        sel.innerHTML = `<option value="">No runs yet</option>`;
        sel.disabled = true;
      });
      $("deleteRunBtn").disabled = true;
      return;
    }
    const folderByRunId = {};
    (state.outputFolders || []).forEach((f) => {
      if (f.run_id && !folderByRunId[f.run_id]) folderByRunId[f.run_id] = f.label || f.folder;
    });
    const optionsHtml = state.runs
      .map((r) => {
        const label = formatRunOptionLabel(r, folderByRunId);
        return `<option value="${esc(r.run_id)}" ${r.run_id === state.currentRunId ? "selected" : ""}>${esc(label)}</option>`;
      })
      .join("");
    selects.forEach((sel) => {
      sel.disabled = false;
      sel.innerHTML = optionsHtml;
      if (state.currentRunId) sel.value = state.currentRunId;
    });
    $("deleteRunBtn").disabled = false;
  }

  function updateExportButtons() {
    const hasRun = Boolean(state.currentRunId && state.currentRun?.files?.length);
    $("exportCsvAllBtn").disabled = !hasRun;
  }

  function applyPaneCollapse() {
    const shell = $("reviewShell");
    shell.classList.toggle("left-collapsed", state.leftCollapsed);
    shell.classList.toggle("right-collapsed", state.rightCollapsed);
    const fileCount = state.currentRun?.file_count || 0;
    $("toggleLeftPaneBtn").textContent = state.leftCollapsed
      ? `Files (${fileCount}) ›`
      : "‹ Files";
    const totalRows = (state.fileDetail?.effective_records || []).filter((r) => r._state !== "deleted").length;
    $("toggleRightPaneBtn").textContent = state.rightCollapsed
      ? `‹ Show Output (${totalRows})`
      : "Hide Output ›";
  }

  async function selectRun(runId, preferFileId = null) {
    const runChanged = state.currentRunId !== runId;
    state.currentRunId = runId;
    if (runChanged) {
      state.fileSearch = "";
      const sInput = $("fileSearchInput");
      if (sInput) sInput.value = "";
      const sClear = $("fileSearchClearBtn");
      if (sClear) sClear.style.display = "none";
    }
    const url = new URL(window.location.href);
    url.searchParams.set("run", runId);
    window.history.replaceState({}, "", url);

    state.currentRun = await api(`/api/runs/${encodeURIComponent(runId)}`);
    renderRunSelect();
    updateExportButtons();
    renderQueue();

    const files = state.currentRun.files || [];
    const targetFile =
      (preferFileId && files.some((f) => f.file_id === preferFileId) ? preferFileId : null) ||
      (state.currentFileId && files.some((f) => f.file_id === state.currentFileId) ? state.currentFileId : null) ||
      (files[0]?.file_id || null);

    if (targetFile) {
      await selectFile(targetFile);
    } else {
      state.currentFileId = null;
      state.fileDetail = null;
      renderPreview();
      renderReview();
    }
  }

  function filteredFiles() {
    let files = state.currentRun?.files || [];
    if (state.queueFilter === "has_output") {
      files = files.filter((f) => (f.records_count || 0) > 0 && f.extract_status !== "error");
    } else if (state.queueFilter === "no_output") {
      files = files.filter((f) => (f.records_count || 0) === 0 || f.extract_status === "error");
    }
    const q = (state.fileSearch || "").trim().toLowerCase();
    if (q) {
      const terms = q.split(/\s+/).filter(Boolean);
      files = files.filter((f) => {
        const hay = `${f.filename || ""} ${f.file_kind || ""} ${f.file_id || ""}`.toLowerCase();
        return terms.every((t) => hay.includes(t));
      });
    }
    return files;
  }

  function renderQueue() {
    const run = state.currentRun;
    const list = $("fileList");
    if (!run) {
      $("runMetaSmall").textContent = "";
      list.innerHTML = `<div class="empty"><h3>No runs yet</h3><p>Click <b>+ Upload &amp; Run</b> above or run <code>batch_run.py</code> to inspect files here.</p></div>`;
      return;
    }

    const totalFiles = run.file_count || (run.files || []).length;
    const files = filteredFiles();
    const isFiltered = state.queueFilter !== "all" || Boolean((state.fileSearch || "").trim());
    $("runMetaSmall").textContent = isFiltered
      ? `${files.length}/${totalFiles} files · ${run.total_records || 0} rows`
      : `${totalFiles} files · ${run.total_records || 0} rows`;

    if (!files.length) {
      const q = (state.fileSearch || "").trim();
      list.innerHTML = q
        ? `<div class="empty"><p>No files match "<b>${esc(q)}</b>".</p></div>`
        : `<div class="empty"><p>No files match this filter.</p></div>`;
      return;
    }

    list.innerHTML = files
      .map((f) => {
        const active = f.file_id === state.currentFileId ? "active" : "";
        const kind = (f.file_kind || "doc").slice(0, 4);
        const hasOut = (f.records_count || 0) > 0 && f.extract_status !== "error";
        const pillCls = f.extract_status === "error" ? "rejected" : hasOut ? "approved" : "pending";
        const pillTxt = f.extract_status === "error" ? "error" : hasOut ? `${f.records_count} rows` : "no output";
        return `
          <div class="file-card ${active}" data-file-id="${esc(f.file_id)}">
            <div class="file-card-top">
              <span class="file-name" title="${esc(f.filename)}">${esc(f.filename)}</span>
              <span class="kind-badge">${esc(kind)}</span>
            </div>
            <div class="file-meta">
              <span class="status-pill ${pillCls}">${esc(pillTxt)}</span>
              <span>${(f.elapsed_sec || 0).toFixed(1)}s</span>
            </div>
          </div>
        `;
      })
      .join("");

    list.querySelectorAll(".file-card").forEach((el) => {
      el.addEventListener("click", () => selectFile(el.dataset.fileId));
    });
  }

  async function loadFeedbackForCurrentFile() {
    if (!state.fileDetail) {
      state.feedbackItems = [];
      return;
    }
    try {
      const resp = await api(`/api/feedback?filename=${encodeURIComponent(state.fileDetail.filename)}`);
      state.feedbackItems = resp.items || [];
    } catch (_) {
      state.feedbackItems = [];
    }
  }

  async function selectFile(fileId) {
    state.currentFileId = fileId;
    state.excelData = null;
    state.excelSheetIdx = 0;
    state.recordSearch = "";
    state.rowScope = "page";
    renderQueue();

    state.fileDetail = await api(
      `/api/runs/${encodeURIComponent(state.currentRunId)}/files/${encodeURIComponent(fileId)}`
    );

    const preview = state.fileDetail.preview || {};
    if (preview.kind === "pdf") {
      const firstSelected = (preview.pages || []).find((p) => p.selected);
      state.currentPage = firstSelected ? firstSelected.page_number : 1;
    } else {
      state.currentPage = 1;
    }

    $("feedbackInput").value = "";
    $("feedbackMsg").textContent = "";
    await Promise.all([renderPreview(), loadFeedbackForCurrentFile()]);
    renderReview();
  }

  // ---------------- Center Pane: Source Preview ----------------
  async function renderPreview() {
    const body = $("previewBody");
    const ctrls = $("previewControls");
    const strip = $("pageStrip");
    const d = state.fileDetail;
    body.classList.remove("is-zoomed", "is-dragging");

    if (!d) {
      ctrls.innerHTML = "";
      strip.style.display = "none";
      body.innerHTML = `<div class="empty"><h3>Source preview</h3><p>Select a file from the left queue to view pages, images, or Excel tables side-by-side.</p></div>`;
      return;
    }

    $("tabVisual").classList.toggle("active", state.previewMode === "visual");
    $("tabText").classList.toggle("active", state.previewMode === "text");

    const preview = d.preview || {};
    const runId = encodeURIComponent(state.currentRunId);
    const fileId = encodeURIComponent(d.file_id);
    const rawUrl = apiUrl(`/api/runs/${runId}/files/${fileId}/source`);

    if (state.previewMode === "text") {
      strip.style.display = "none";
      ctrls.innerHTML = `<a class="btn btn-sm" href="${rawUrl}" target="_blank" rel="noopener">Open Raw</a>`;
      const units = d.units || [];
      if (!units.length) {
        body.innerHTML = `<div class="empty"><p>No extracted OCR/text units captured for this file.</p></div>`;
        return;
      }
      body.innerHTML = units
        .map((u) => {
          const meta = [
            u.section_or_sheet || `Page ${u.page_number || "?"}`,
            u.ocr_used ? "PaddleOCR" : "Native text",
            u.parse_tier ? `tier: ${u.parse_tier}` : "",
            u.signal_score ? `score: ${u.signal_score}` : "",
          ].filter(Boolean).join(" · ");
          return `
            <div style="width:100%;margin-bottom:10px;">
              <div style="font-size:11px;font-weight:700;color:var(--muted);margin-bottom:4px;">${esc(meta)}</div>
              <div class="raw-text-box">${esc(u.text || "(empty)")}</div>
            </div>
          `;
        })
        .join("");
      return;
    }

    if (preview.kind === "pdf" || (preview.kind === "image" && (preview.total_pages || 1) > 1)) {
      const total = preview.total_pages || 1;
      const p = Math.min(Math.max(1, state.currentPage), total);
      state.currentPage = p;
      const rawLabel = preview.kind === "pdf" ? "PDF" : "Raw";
      ctrls.innerHTML = `
        <button class="btn btn-sm" id="prevPageBtn" ${p <= 1 ? "disabled" : ""} title="Previous page">←</button>
        <span style="font-size:11.5px;font-weight:700;font-variant-numeric:tabular-nums;">p.${p} / ${total}</span>
        <button class="btn btn-sm" id="nextPageBtn" ${p >= total ? "disabled" : ""} title="Next page">→</button>
        ${renderZoomControlsHtml()}
        <button class="btn btn-sm" id="expandPreviewBtn" title="Fullscreen zoom viewer">⛶</button>
        <a class="btn btn-sm" href="${rawUrl}" target="_blank" rel="noopener">${rawLabel}</a>
      `;
      $("prevPageBtn").onclick = () => { state.currentPage = Math.max(1, p - 1); renderPreview(); renderReview(); };
      $("nextPageBtn").onclick = () => { state.currentPage = Math.min(total, p + 1); renderPreview(); renderReview(); };
      bindZoomControls(ctrls);
      $("expandPreviewBtn").onclick = () => openLightbox();

      const imgUrl = apiUrl(`/api/runs/${runId}/files/${fileId}/preview?page=${p}`);
      renderZoomableImage(body, imgUrl, `Page ${p}`);

      // Page triage strip
      const pages = preview.pages || [];
      if (pages.length > 1) {
        strip.style.display = "flex";
        strip.innerHTML = pages
          .map((pg) => {
            const cls = [
              "page-chip",
              pg.selected ? "selected" : "",
              pg.page_number === p ? "active" : "",
            ].filter(Boolean).join(" ");
            const tip = pg.selected
              ? `Selected by pipeline (score ${pg.signal_score}${pg.ocr_used ? ", OCR" : ""})`
              : "Skipped by large-PDF triage";
            return `
              <button class="${cls}" data-page="${pg.page_number}" title="${esc(tip)}">
                <i class="dot ${pg.selected ? "ok" : ""}" style="width:6px;height:6px;"></i>
                p.${pg.page_number}
              </button>
            `;
          })
          .join("");
        strip.querySelectorAll(".page-chip").forEach((btn) => {
          btn.onclick = () => {
            state.currentPage = Number(btn.dataset.page);
            renderPreview();
            renderReview();
          };
        });
      } else {
        strip.style.display = "none";
      }
      if (state.lightboxOpen) renderLightbox();
      return;
    }

    if (preview.kind === "image") {
      strip.style.display = "none";
      ctrls.innerHTML = `
        ${renderZoomControlsHtml()}
        <button class="btn btn-sm" id="expandPreviewBtn" title="Fullscreen zoom viewer">⛶</button>
        <a class="btn btn-sm" href="${rawUrl}" target="_blank" rel="noopener">Raw</a>
      `;
      bindZoomControls(ctrls);
      $("expandPreviewBtn").onclick = () => openLightbox();
      const imgUrl = apiUrl(`/api/runs/${runId}/files/${fileId}/preview`);
      renderZoomableImage(body, imgUrl, d.filename || "Image");
      if (state.lightboxOpen) renderLightbox();
      return;
    }

    if (preview.kind === "excel") {
      strip.style.display = "none";
      ctrls.innerHTML = `<a class="btn btn-sm" href="${rawUrl}" target="_blank" rel="noopener">Download .xlsx</a>`;
      if (!state.excelData) {
        body.innerHTML = `<div class="empty"><p>Loading spreadsheet preview...</p></div>`;
        try {
          state.excelData = await api(`/api/runs/${runId}/files/${fileId}/preview`);
        } catch (err) {
          body.innerHTML = `<div class="empty"><p>Spreadsheet preview unavailable: ${esc(err.message)}</p></div>`;
          return;
        }
      }
      const sheets = state.excelData.sheets || [];
      if (!sheets.length) {
        body.innerHTML = `<div class="empty"><p>Empty workbook.</p></div>`;
        return;
      }
      const idx = Math.min(state.excelSheetIdx, sheets.length - 1);
      const sheet = sheets[idx];
      const tabsHtml = sheets
        .map((s, i) => `<button class="sheet-tab ${i === idx ? "active" : ""}" data-idx="${i}">${esc(s.name)} (${s.row_count})</button>`)
        .join("");
      const rowsHtml = (sheet.rows || [])
        .map((row) => `<tr>${row.map((c) => `<td title="${esc(c)}">${esc(c)}</td>`).join("")}</tr>`)
        .join("");
      body.innerHTML = `
        <div class="excel-wrap">
          <div class="sheet-tabs">${tabsHtml}</div>
          <div class="excel-scroll"><table class="excel-table"><tbody>${rowsHtml}</tbody></table></div>
        </div>
      `;
      body.querySelectorAll(".sheet-tab").forEach((btn) => {
        btn.onclick = () => {
          state.excelSheetIdx = Number(btn.dataset.idx);
          renderPreview();
          renderReview();
        };
      });
      return;
    }

    strip.style.display = "none";
    ctrls.innerHTML = preview.has_source ? `<a class="btn btn-sm" href="${rawUrl}" target="_blank" rel="noopener">Download</a>` : "";
    body.innerHTML = `<div class="empty"><p>No inline preview for this file format.</p></div>`;
  }

  const ZOOM_LEVELS = ["fit", 75, 100, 125, 150, 200, 250];

  function zoomPixelWidth(zoomVal, containerWidth) {
    if (zoomVal === "fit") return null;
    const base = Math.max(680, Math.round((containerWidth || 720) - 36));
    return Math.round((base * Number(zoomVal)) / 100);
  }

  function renderZoomControlsHtml() {
    const idx = ZOOM_LEVELS.indexOf(state.zoom);
    const label = state.zoom === "fit" ? "Fit" : `${state.zoom}%`;
    const isZoomed = state.zoom !== "fit";
    return `
      <span class="zoom-group" role="group" aria-label="Zoom controls">
        <button class="btn btn-sm" data-zoom-action="out" ${idx <= 0 ? "disabled" : ""} title="Zoom out (−)">−</button>
        <button class="btn btn-sm zoom-label ${isZoomed ? "is-zoomed" : ""}" data-zoom-action="toggle" title="Toggle Fit / 150% (double-click image)">${label}</button>
        <button class="btn btn-sm" data-zoom-action="in" ${idx >= ZOOM_LEVELS.length - 1 ? "disabled" : ""} title="Zoom in (+)">+</button>
      </span>
    `;
  }

  function stepZoom(delta) {
    let idx = ZOOM_LEVELS.indexOf(state.zoom);
    if (idx < 0) idx = 0;
    const nextIdx = Math.max(0, Math.min(ZOOM_LEVELS.length - 1, idx + delta));
    if (ZOOM_LEVELS[nextIdx] === state.zoom) return;
    state.zoom = ZOOM_LEVELS[nextIdx];
    renderPreview();
  }

  function toggleFitZoom() {
    state.zoom = state.zoom === "fit" ? 150 : "fit";
    renderPreview();
  }

  function bindZoomControls(rootEl) {
    if (!rootEl) return;
    const outBtn = rootEl.querySelector('[data-zoom-action="out"]');
    const togBtn = rootEl.querySelector('[data-zoom-action="toggle"]');
    const inBtn = rootEl.querySelector('[data-zoom-action="in"]');
    if (outBtn) outBtn.onclick = () => stepZoom(-1);
    if (togBtn) togBtn.onclick = () => toggleFitZoom();
    if (inBtn) inBtn.onclick = () => stepZoom(1);
  }

  function attachPanAndWheel(containerEl) {
    if (!containerEl || containerEl._panBound) return;
    containerEl._panBound = true;
    let dragging = false;
    let startX = 0;
    let startY = 0;
    let scrollL = 0;
    let scrollT = 0;

    containerEl.addEventListener("mousedown", (e) => {
      if (state.zoom === "fit" || e.button !== 0) return;
      dragging = true;
      startX = e.clientX;
      startY = e.clientY;
      scrollL = containerEl.scrollLeft;
      scrollT = containerEl.scrollTop;
      containerEl.classList.add("is-dragging");
      e.preventDefault();
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      containerEl.scrollLeft = scrollL - (e.clientX - startX);
      containerEl.scrollTop = scrollT - (e.clientY - startY);
    });
    window.addEventListener("mouseup", () => {
      if (!dragging) return;
      dragging = false;
      containerEl.classList.remove("is-dragging");
    });
    containerEl.addEventListener("wheel", (e) => {
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      stepZoom(e.deltaY < 0 ? 1 : -1);
    }, { passive: false });
  }

  function renderZoomableImage(containerEl, imgUrl, altText) {
    const isZoomed = state.zoom !== "fit";
    containerEl.classList.toggle("is-zoomed", isZoomed);
    const widthPx = zoomPixelWidth(state.zoom, containerEl.clientWidth);
    const imgStyle = widthPx ? `style="width:${widthPx}px;"` : "";
    containerEl.innerHTML = `
      <div class="preview-img-wrap ${isZoomed ? "is-zoomed" : ""}">
        <img src="${imgUrl}" alt="${esc(altText)}" ${imgStyle} />
      </div>
    `;
    const img = containerEl.querySelector("img");
    if (img) {
      img.ondblclick = () => toggleFitZoom();
    }
    attachPanAndWheel(containerEl);
  }

  function ensureLightboxEl() {
    let el = $("previewLightbox");
    if (el) return el;
    el = document.createElement("div");
    el.id = "previewLightbox";
    el.className = "lightbox-backdrop";
    el.innerHTML = `
      <div class="lightbox-toolbar">
        <span class="lightbox-title" id="lightboxTitle"></span>
        <div class="preview-controls" id="lightboxControls"></div>
      </div>
      <div class="lightbox-body" id="lightboxBody"></div>
    `;
    el.addEventListener("click", (e) => {
      if (e.target === el) closeLightbox();
    });
    document.body.appendChild(el);
    document.addEventListener("keydown", (e) => {
      if (!state.lightboxOpen) return;
      if (e.key === "Escape") { closeLightbox(); return; }
      if (e.key === "+" || e.key === "=") { e.preventDefault(); stepZoom(1); return; }
      if (e.key === "-") { e.preventDefault(); stepZoom(-1); return; }
      if (e.key === "0") { e.preventDefault(); state.zoom = "fit"; renderPreview(); return; }
      const preview = state.fileDetail?.preview || {};
      const total = preview.total_pages || 1;
      const isMulti = preview.kind === "pdf" || (preview.kind === "image" && total > 1);
      if (isMulti && e.key === "ArrowLeft" && state.currentPage > 1) {
        e.preventDefault();
        state.currentPage -= 1;
        renderPreview();
        renderReview();
      } else if (isMulti && e.key === "ArrowRight" && state.currentPage < total) {
        e.preventDefault();
        state.currentPage += 1;
        renderPreview();
        renderReview();
      }
    });
    return el;
  }

  function openLightbox() {
    state.lightboxOpen = true;
    const el = ensureLightboxEl();
    el.classList.add("open");
    renderLightbox();
  }

  function closeLightbox() {
    state.lightboxOpen = false;
    const el = $("previewLightbox");
    if (el) el.classList.remove("open");
  }

  function renderLightbox() {
    const d = state.fileDetail;
    const el = ensureLightboxEl();
    if (!d) { closeLightbox(); return; }
    const preview = d.preview || {};
    const runId = encodeURIComponent(state.currentRunId);
    const fileId = encodeURIComponent(d.file_id);
    const isMulti = preview.kind === "pdf" || (preview.kind === "image" && (preview.total_pages || 1) > 1);
    const total = preview.total_pages || 1;
    const p = Math.min(Math.max(1, state.currentPage), total);
    const imgUrl = isMulti
      ? apiUrl(`/api/runs/${runId}/files/${fileId}/preview?page=${p}`)
      : apiUrl(`/api/runs/${runId}/files/${fileId}/preview`);

    $("lightboxTitle").textContent = isMulti ? `${d.filename} — p.${p} / ${total}` : d.filename;
    const ctrls = $("lightboxControls");
    ctrls.innerHTML = `
      ${isMulti ? `
        <button class="btn btn-sm" id="lbPrevBtn" ${p <= 1 ? "disabled" : ""}>←</button>
        <span style="font-size:11.5px;font-weight:700;font-variant-numeric:tabular-nums;">p.${p} / ${total}</span>
        <button class="btn btn-sm" id="lbNextBtn" ${p >= total ? "disabled" : ""}>→</button>
      ` : ""}
      ${renderZoomControlsHtml()}
      <button class="btn btn-sm btn-primary" id="lbCloseBtn">Close (Esc)</button>
    `;
    if (isMulti) {
      $("lbPrevBtn").onclick = () => { state.currentPage = Math.max(1, p - 1); renderPreview(); renderReview(); };
      $("lbNextBtn").onclick = () => { state.currentPage = Math.min(total, p + 1); renderPreview(); renderReview(); };
    }
    bindZoomControls(ctrls);
    $("lbCloseBtn").onclick = closeLightbox;

    const lbBody = $("lightboxBody");
    renderZoomableImage(lbBody, imgUrl, isMulti ? `Page ${p}` : d.filename);
  }

  // ---------------- Right Pane: Minimalist Extracted Output & Feedback ----------------
  function getCurrentPageRows(d) {
    const allRows = (d?.effective_records || []).filter((r) => r._state !== "deleted");
    const kind = d?.preview?.kind;
    if (kind === "pdf" || (kind === "image" && (d?.preview?.total_pages || 1) > 1)) {
      return allRows.filter((r) => Number(r.page_number) === Number(state.currentPage));
    }
    if (kind === "excel" && state.excelData?.sheets?.length) {
      const sheetName = (state.excelData.sheets[state.excelSheetIdx]?.name || "").toLowerCase();
      if (sheetName) {
        const matched = allRows.filter((r) => {
          const sec = (r.section_or_sheet || "").toLowerCase();
          return sec === sheetName || sec.startsWith(sheetName);
        });
        return matched;
      }
    }
    return allRows;
  }

  function renderFeedbackHistory() {
    const box = $("feedbackHistory");
    if (!state.feedbackItems.length) {
      box.innerHTML = "";
      return;
    }
    box.innerHTML = state.feedbackItems
      .slice(0, 6)
      .map((item) => {
        const pg = item.page_number ? `p.${item.page_number} · ` : "";
        return `<div class="fb-item"><small>${esc(item.local_timestamp || item.timestamp)}</small>${esc(pg)}${esc(item.feedback)}</div>`;
      })
      .join("");
  }

  function renderReview() {
    const scroll = $("reviewScroll");
    const fbBox = $("feedbackBox");
    const d = state.fileDetail;
    applyPaneCollapse();

    if (!d) {
      $("reviewFileTitle").textContent = "Extracted Output";
      fbBox.style.display = "none";
      scroll.innerHTML = `<div class="empty"><h3>Select a document</h3><p>View extracted key-value pairs for the current page and save findings to <code>outputs/feedback/</code>.</p></div>`;
      return;
    }

    const res = d.result || {};
    const stats = res.stats || {};
    const allRows = (d.effective_records || []).filter((r) => r._state !== "deleted");
    const pageRows = getCurrentPageRows(d);
    const kind = d.preview?.kind;
    const isPagedMedia = kind === "pdf" || (kind === "image" && (d.preview?.total_pages || 1) > 1);
    const isMultiUnit = (isPagedMedia && (d.preview?.total_pages || 1) > 1) || (kind === "excel" && (state.excelData?.sheets?.length || 0) > 1);
    const unitLabel = isPagedMedia
      ? `p.${state.currentPage}`
      : (kind === "excel" && state.excelData?.sheets?.[state.excelSheetIdx]?.name)
      ? state.excelData.sheets[state.excelSheetIdx].name
      : "this file";

    $("reviewFileTitle").textContent = `${allRows.length} rows · ${(stats.elapsed_sec || 0).toFixed(2)}s`;
    fbBox.style.display = "flex";
    renderFeedbackHistory();

    const activeScope = isMultiUnit ? state.rowScope : "all";
    const baseRows = activeScope === "page" ? pageRows : allRows;
    const q = state.recordSearch.trim().toLowerCase();
    const visibleRows = q
      ? baseRows.filter((r) =>
          [r.document_type, r.entity_or_ticker, r.metric_key, r.value_raw, r.currency, r.section_or_sheet, r.notes]
            .join(" ")
            .toLowerCase()
            .includes(q)
        )
      : baseRows;

    const hasOnPage = pageRows.length > 0;
    const statusPill = d.error
      ? `<span class="has-out-pill err">✕ Extraction error</span>`
      : hasOnPage
      ? `<span class="has-out-pill yes">✓ Extracted output on ${esc(unitLabel)} (${pageRows.length} rows)</span>`
      : `<span class="has-out-pill no">— No extracted output on ${esc(unitLabel)}</span>`;

    const scopeHtml = isMultiUnit
      ? `
        <div class="scope-toggle">
          <button class="scope-btn ${activeScope === "page" ? "active" : ""}" data-scope="page">This Page (${pageRows.length})</button>
          <button class="scope-btn ${activeScope === "all" ? "active" : ""}" data-scope="all">All (${allRows.length})</button>
        </div>
      `
      : "";

    let bodyHtml = "";
    if (d.error) {
      bodyHtml = `<div style="padding:14px;color:var(--bad);font-size:12.5px;"><b>Error:</b> ${esc(d.error)}</div>`;
    } else if (!baseRows.length) {
      const switchHint = activeScope === "page" && allRows.length > 0
        ? `<button class="btn btn-sm" id="showAllRowsBtn" style="margin-top:8px;">Show all ${allRows.length} rows in file</button>`
        : "";
      bodyHtml = `
        <div class="empty">
          <h3>No extracted output</h3>
          <p>No key-value rows were extracted for <b>${esc(unitLabel)}</b>.</p>
          ${switchHint}
        </div>
      `;
    } else {
      const rowsHtml = visibleRows
        .map((r) => {
          const loc = r.page_number ? `p.${r.page_number}` : (r.section_or_sheet || "-").slice(0, 12);
          const valWithCcy = r.currency && !String(r.value_raw || "").toUpperCase().includes(r.currency)
            ? `${r.value_raw} ${r.currency}`
            : r.value_raw;
          return `
            <tr>
              <td><span class="page-jump" data-jump-page="${r.page_number || ""}" data-jump-sheet="${esc(r.section_or_sheet || "")}">${esc(loc)}</span></td>
              <td><b>${esc(r.entity_or_ticker || "—")}</b>${r.notes ? `<div style="font-size:10.8px;color:var(--muted);max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(r.notes)}">${esc(r.notes)}</div>` : ""}</td>
              <td class="key-cell">${esc(r.metric_key)}</td>
              <td class="val-cell">${esc(valWithCcy)}</td>
            </tr>
          `;
        })
        .join("");

      const filterBar = baseRows.length > 6 || state.recordSearch
        ? `<div class="records-bar"><input type="search" class="records-search" id="recSearchInput" value="${esc(state.recordSearch)}" placeholder="Filter key / value..." style="width:100%;" /></div>`
        : "";

      bodyHtml = `
        ${filterBar}
        <table class="rec-table">
          <thead>
            <tr>
              <th>Loc</th>
              <th>Entity</th>
              <th>Key</th>
              <th>Value</th>
            </tr>
          </thead>
          <tbody>
            ${rowsHtml || `<tr><td colspan="4" style="text-align:center;color:var(--muted);padding:20px;">No rows match filter.</td></tr>`}
          </tbody>
        </table>
      `;
    }

    scroll.innerHTML = `
      <div class="output-status-bar">
        ${statusPill}
        ${scopeHtml}
      </div>
      ${bodyHtml}
    `;

    scroll.querySelectorAll("[data-scope]").forEach((btn) => {
      btn.onclick = () => {
        state.rowScope = btn.dataset.scope;
        renderReview();
      };
    });

    const showAllBtn = $("showAllRowsBtn");
    if (showAllBtn) {
      showAllBtn.onclick = () => {
        state.rowScope = "all";
        renderReview();
      };
    }

    const searchEl = $("recSearchInput");
    if (searchEl) {
      searchEl.oninput = () => {
        state.recordSearch = searchEl.value;
        renderReview();
        const again = $("recSearchInput");
        if (again) { again.focus(); again.setSelectionRange(again.value.length, again.value.length); }
      };
    }

    scroll.querySelectorAll("[data-jump-page]").forEach((el) => {
      el.onclick = () => {
        const pnum = Number(el.dataset.jumpPage);
        const sheetName = el.dataset.jumpSheet;
        if ((d.preview?.kind === "pdf" || (d.preview?.kind === "image" && (d.preview?.total_pages || 1) > 1)) && pnum > 0) {
          state.previewMode = "visual";
          state.currentPage = pnum;
          renderPreview();
          renderReview();
        } else if (d.preview?.kind === "excel" && state.excelData?.sheets && sheetName) {
          const idx = state.excelData.sheets.findIndex(
            (s) => s.name.toLowerCase() === sheetName.toLowerCase() || sheetName.toLowerCase().startsWith(s.name.toLowerCase())
          );
          if (idx >= 0) {
            state.excelSheetIdx = idx;
            renderPreview();
            renderReview();
          }
        }
      };
    });
  }

  // ---------------- Feedback Save & Panel Fold Wiring ----------------
  $("toggleLeftPaneBtn").onclick = () => {
    state.leftCollapsed = !state.leftCollapsed;
    applyPaneCollapse();
  };
  $("collapseLeftBtn").onclick = () => {
    state.leftCollapsed = true;
    applyPaneCollapse();
  };
  $("toggleRightPaneBtn").onclick = () => {
    state.rightCollapsed = !state.rightCollapsed;
    applyPaneCollapse();
  };
  $("collapseRightBtn").onclick = () => {
    state.rightCollapsed = true;
    applyPaneCollapse();
  };

  $("saveFeedbackBtn").onclick = async () => {
    const text = $("feedbackInput").value.trim();
    if (!text || !state.fileDetail) {
      $("feedbackMsg").textContent = text ? "" : "Enter findings before saving";
      return;
    }
    const btn = $("saveFeedbackBtn");
    btn.disabled = true;
    $("feedbackMsg").textContent = "Saving...";
    try {
      const d = state.fileDetail;
      const allRows = (d.effective_records || []).filter((r) => r._state !== "deleted");
      const pageRows = getCurrentPageRows(d);
      const resp = await api("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          feedback: text,
          filename: d.filename,
          run_id: state.currentRunId || "",
          file_id: d.file_id || "",
          page_number: d.preview?.kind === "pdf" ? state.currentPage : null,
          has_output_on_page: pageRows.length > 0,
          page_rows_count: pageRows.length,
          total_rows_count: allRows.length,
        }),
      });
      $("feedbackInput").value = "";
      $("feedbackMsg").textContent = `Saved: ${resp.entry.saved_file}`;
      await loadFeedbackForCurrentFile();
      renderFeedbackHistory();
    } catch (err) {
      $("feedbackMsg").textContent = `Error: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  };

  // ---------------- Global Event Wiring ----------------
  $("runSelect").addEventListener("change", (e) => {
    if (e.target.value) selectRun(e.target.value);
  });
  $("queueRunSelect").addEventListener("change", (e) => {
    if (e.target.value) selectRun(e.target.value);
  });
  $("refreshRunsBtn").addEventListener("click", () => loadRuns(state.currentRunId));

  $("deleteRunBtn").addEventListener("click", async () => {
    if (!state.currentRunId) return;
    if (!confirm(`Delete run ${state.currentRunId}?`)) return;
    await api(`/api/runs/${encodeURIComponent(state.currentRunId)}`, { method: "DELETE" });
    state.currentRunId = null;
    await loadRuns();
  });

  $("queueFilters").querySelectorAll(".qfilter").forEach((btn) => {
    btn.onclick = () => {
      state.queueFilter = btn.dataset.filter;
      $("queueFilters").querySelectorAll(".qfilter").forEach((b) => b.classList.toggle("active", b === btn));
      renderQueue();
    };
  });

  const fileSearchInput = $("fileSearchInput");
  const fileSearchClearBtn = $("fileSearchClearBtn");
  if (fileSearchInput) {
    const syncSearch = (val) => {
      state.fileSearch = val;
      if (fileSearchClearBtn) fileSearchClearBtn.style.display = val ? "inline-flex" : "none";
      renderQueue();
    };
    fileSearchInput.addEventListener("input", (e) => syncSearch(e.target.value));
    fileSearchInput.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        fileSearchInput.value = "";
        syncSearch("");
        fileSearchInput.blur();
      } else if (e.key === "Enter") {
        const matches = filteredFiles();
        if (matches.length) selectFile(matches[0].file_id);
      }
    });
    if (fileSearchClearBtn) {
      fileSearchClearBtn.addEventListener("click", () => {
        fileSearchInput.value = "";
        syncSearch("");
        fileSearchInput.focus();
      });
    }
  }

  $("tabVisual").onclick = () => { state.previewMode = "visual"; renderPreview(); };
  $("tabText").onclick = () => { state.previewMode = "text"; renderPreview(); };

  $("exportCsvAllBtn").onclick = () => {
    window.location.href = apiUrl(`/api/runs/${encodeURIComponent(state.currentRunId)}/export/csv?approved_only=false`);
  };

  // ---------------- Upload Modal ----------------
  function setUploadFiles(fileList) {
    state.selectedUploadFiles = Array.from(fileList || []);
    $("startUploadBtn").disabled = !state.selectedUploadFiles.length;
    $("uploadFileList").innerHTML = state.selectedUploadFiles
      .map((f) => `<div>• <b>${esc(f.name)}</b> <span style="color:var(--muted);">(${Math.max(1, Math.round(f.size / 1024))} KB)</span></div>`)
      .join("");
  }

  function closeModal() {
    $("uploadModal").classList.remove("open");
    $("uploadError").style.display = "none";
    $("uploadStatus").textContent = "";
  }

  $("openUploadBtn").onclick = () => {
    $("uploadModal").classList.add("open");
    $("appendToRunChk").disabled = !state.currentRunId;
    if (!state.currentRunId) $("appendToRunChk").checked = false;
  };
  $("closeUploadBtn").onclick = closeModal;
  $("cancelUploadBtn").onclick = closeModal;
  $("uploadModal").onclick = (e) => { if (e.target === $("uploadModal")) closeModal(); };

  const dz = $("dropzone");
  dz.onclick = () => $("fileInput").click();
  $("fileInput").onchange = (e) => setUploadFiles(e.target.files);
  dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("drag"); };
  dz.ondragleave = () => dz.classList.remove("drag");
  dz.ondrop = (e) => {
    e.preventDefault();
    dz.classList.remove("drag");
    setUploadFiles(e.dataTransfer.files);
  };

  $("startUploadBtn").onclick = async () => {
    if (!state.selectedUploadFiles.length) return;
    const btn = $("startUploadBtn");
    btn.disabled = true;
    $("uploadError").style.display = "none";
    $("uploadStatus").textContent = `Extracting ${state.selectedUploadFiles.length} file(s)...`;

    try {
      const fd = new FormData();
      for (const f of state.selectedUploadFiles) fd.append("files", f);
      fd.append("name", $("uploadClientName").value.trim() || "Client");
      fd.append("label", $("uploadLabel").value.trim());
      if ($("uploadDocType").value) fd.append("document_type", $("uploadDocType").value);
      if ($("appendToRunChk").checked && state.currentRunId) fd.append("run_id", state.currentRunId);

      const resp = await api("/api/runs/upload", { method: "POST", body: fd });
      setUploadFiles([]);
      $("fileInput").value = "";
      closeModal();
      await loadRuns(resp.run_id);
    } catch (err) {
      $("uploadError").textContent = err.message;
      $("uploadError").style.display = "block";
      $("uploadStatus").textContent = "";
    } finally {
      btn.disabled = !state.selectedUploadFiles.length;
    }
  };

  // ---------------- Keyboard Shortcuts ----------------
  document.addEventListener("keydown", (e) => {
    const tag = (e.target?.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select" || $("uploadModal").classList.contains("open")) return;

    const k = e.key.toLowerCase();
    if (state.activeView === "report") {
      if (k === "[") {
        state.reportLeftCollapsed = !state.reportLeftCollapsed;
        applyReportPaneCollapse();
      } else if (k === "]") {
        state.reportRightCollapsed = !state.reportRightCollapsed;
        applyReportPaneCollapse();
      }
      return;
    }
    if (!state.fileDetail) return;

    if (k === "[") {
      state.leftCollapsed = !state.leftCollapsed;
      applyPaneCollapse();
    } else if (k === "]") {
      state.rightCollapsed = !state.rightCollapsed;
      applyPaneCollapse();
    } else if (k === "j" || e.key === "ArrowDown") {
      e.preventDefault();
      stepFile(1);
    } else if (k === "k" || e.key === "ArrowUp") {
      e.preventDefault();
      stepFile(-1);
    } else if (e.key === "ArrowLeft" && (state.fileDetail.preview?.kind === "pdf" || (state.fileDetail.preview?.kind === "image" && (state.fileDetail.preview?.total_pages || 1) > 1))) {
      e.preventDefault();
      state.currentPage = Math.max(1, state.currentPage - 1);
      renderPreview();
      renderReview();
    } else if (e.key === "ArrowRight" && (state.fileDetail.preview?.kind === "pdf" || (state.fileDetail.preview?.kind === "image" && (state.fileDetail.preview?.total_pages || 1) > 1))) {
      e.preventDefault();
      const tot = state.fileDetail.preview.total_pages || 1;
      state.currentPage = Math.min(tot, state.currentPage + 1);
      renderPreview();
      renderReview();
    }
  });

  function stepFile(delta) {
    const files = filteredFiles();
    const idx = files.findIndex((f) => f.file_id === state.currentFileId);
    if (idx < 0) return;
    const next = files[idx + delta];
    if (next) selectFile(next.file_id);
  }

  init();
})();
