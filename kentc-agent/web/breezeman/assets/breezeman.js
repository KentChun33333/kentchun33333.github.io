/* Breezeman: chat over kentc-agent. One WebSocket per open chat (ws/<key>); REST for tree, uploads, chats,
   transcript and context. No build step. */
(() => {
  'use strict';

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmtTok = n => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n || 0));
  const fmtSize = n => (n == null ? '' : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(0)} KB` : `${(n / 1048576).toFixed(1)} MB`);
  const clock = t => new Date(t * 1000).toLocaleTimeString([], { hour12: false });
  const oneLine = (s, n = 120) => { const t = String(s || '').replace(/\s+/g, ' ').trim(); return t.length > n ? `${t.slice(0, n)}…` : t; };
  const pretty = v => { try { return typeof v === 'string' ? JSON.stringify(JSON.parse(v), null, 2) : JSON.stringify(v, null, 2); } catch { return String(v); } };
  const argLine = args => {
    if (typeof args === 'string') { try { args = JSON.parse(args); } catch { return oneLine(args, 90); } }
    if (!args || typeof args !== 'object') return String(args ?? '');
    const first = args.command ?? args.path ?? args.query ?? args.url ?? Object.values(args)[0];
    return oneLine(typeof first === 'string' ? first : JSON.stringify(first ?? ''), 90);
  };
  const SUB_AGENTS = ['document', 'subagent', 'web', 'web-screen'];

  // ---------------------------------------------------------------- API
  const params = new URLSearchParams(location.search);
  let token = params.get('token') || sessionStorage.getItem('kentc-breezeman-token') || '';
  if (params.get('token')) {
    sessionStorage.setItem('kentc-breezeman-token', token);
    history.replaceState(null, '', location.pathname + location.hash);
  }
  async function api(path, opts = {}, retried = false) {
    const headers = new Headers(opts.headers || {});
    if (token) headers.set('x-api-token', token);
    const res = await fetch(path, { ...opts, headers });
    if (res.status === 401 && !retried) {
      const entered = prompt('Breezeman API token');
      if (entered) {
        token = entered;
        sessionStorage.setItem('kentc-breezeman-token', token);
        return api(path, opts, true);
      }
    }
    const body = res.headers.get('content-type')?.includes('json') ? await res.json() : await res.text();
    if (!res.ok) {
      const err = new Error(typeof body === 'object' ? body.detail || res.statusText : body || res.statusText);
      err.status = res.status;
      throw err;
    }
    return body;
  }

  let toastTimer;
  function toast(msg, err = false) {
    const t = $('#toast');
    t.textContent = msg;
    t.className = `toast show${err ? ' err' : ''}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = 'toast'; }, err ? 5200 : 2600);
  }

  // ---------------------------------------------------------------- markdown (escaped first: model text never becomes HTML)
  function inline(s) {
    const codes = [];
    s = s.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, '$1<em>$2</em>')
      .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
      .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
    return s.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[i]}</code>`);
  }
  const LIST = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
  const TABLE_RULE = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/;
  const cells = l => l.trim().replace(/^\||\|$/g, '').split('|').map(c => inline(c.trim()));
  function blocks(lines) {
    const out = [];
    let i = 0;
    const isBlockStart = l => /^\s*```/.test(l) || /^#{1,6}\s/.test(l) || /^\s*&gt;/.test(l) || LIST.test(l);
    while (i < lines.length) {
      const l = lines[i];
      let m;
      if (/^\s*```/.test(l)) {
        const lang = l.replace(/^\s*```/, '').trim().toLowerCase();
        const buf = [];
        i++;
        while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) buf.push(lines[i++]);
        i++;
        const previewBtn = (lang === 'html' || lang === 'htm') ? '<button class="preview-html" type="button">preview</button>' : '';
        out.push(`<pre><div class="pre-actions">${previewBtn}<button class="copy" type="button">copy</button></div><code>${buf.join('\n')}</code></pre>`);
      } else if (!l.trim()) {
        i++;
      } else if ((m = l.match(/^(#{1,6})\s+(.*)$/))) {
        const n = Math.min(4, m[1].length);
        out.push(`<h${n}>${inline(m[2])}</h${n}>`);
        i++;
      } else if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(l)) {
        out.push('<hr>');
        i++;
      } else if (/^\s*&gt;/.test(l)) {
        const buf = [];
        while (i < lines.length && /^\s*&gt;/.test(lines[i])) buf.push(lines[i++].replace(/^\s*&gt;\s?/, ''));
        out.push(`<blockquote>${blocks(buf)}</blockquote>`);
      } else if (l.includes('|') && i + 1 < lines.length && TABLE_RULE.test(lines[i + 1])) {
        const head = cells(l);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes('|') && lines[i].trim()) rows.push(cells(lines[i++]));
        out.push(`<table><thead><tr>${head.map(c => `<th>${c}</th>`).join('')}</tr></thead><tbody>${
          rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>`);
      } else if ((m = l.match(LIST))) {
        const ordered = /\d/.test(m[2]);
        const items = [];
        while (i < lines.length && (m = lines[i].match(LIST))) {
          const depth = Math.floor(m[1].replace(/\t/g, '  ').length / 2);
          let text = m[3];
          i++;
          while (i < lines.length && lines[i].trim() && !LIST.test(lines[i]) && !isBlockStart(lines[i]) && /^\s+/.test(lines[i])) text += ` ${lines[i++].trim()}`;
          items.push(`<li${depth ? ` style="margin-left:${depth * 16}px"` : ''}>${inline(text)}</li>`);
        }
        out.push(ordered ? `<ol>${items.join('')}</ol>` : `<ul>${items.join('')}</ul>`);
      } else {
        const buf = [];
        while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i]) &&
               !(lines[i].includes('|') && i + 1 < lines.length && TABLE_RULE.test(lines[i + 1]))) buf.push(inline(lines[i++]));
        out.push(`<p>${buf.join('<br>')}</p>`);
      }
    }
    return out.join('');
  }
  const md = src => blocks(esc(src).split('\n'));
  document.addEventListener('click', e => {
    const copyBtn = e.target.closest('pre .copy');
    if (copyBtn) {
      const code = copyBtn.closest('pre')?.querySelector('code')?.textContent ?? '';
      navigator.clipboard?.writeText(code).then(() => toast('Copied'));
      return;
    }
    const pvBtn = e.target.closest('pre .preview-html');
    if (pvBtn) {
      const html = pvBtn.closest('pre')?.querySelector('code')?.textContent ?? '';
      showHtmlDialog('HTML output', fmtSize(html.length), html);
    }
  });

  // ---------------------------------------------------------------- state
  const S = {
    key: null, ws: null, wsWanted: false, retry: 0, busy: null, seq: 0, tokens: 0, window: 0,
    attachments: [], selectedDir: '', treeScope: 'task',
    openDirsByScope: { root: new Set(JSON.parse(localStorage.getItem('breezeman-open-dirs') || '[]')) },
    block: null, lastUserText: null, tasks: [], activeTaskId: null, ctx: null, ctxStale: true, unread: 0,
    pending: {}, lastFeed: null, liveFilter: 'all', ctxFilter: 'all', runStart: 0,
    selectedSkills: [], skills: null, modelProfiles: [], defaultModelProfile: 'default', modelProfile: 'default',
  };

  // ---------------------------------------------------------------- panels
  const compactLayout = matchMedia('(max-width: 860px)');
  function setPanel(side, open) {
    const panel = side === 'left' ? $('#leftPanel') : $('#rightPanel');
    if (open && compactLayout.matches) {
      const other = side === 'left' ? 'right' : 'left';
      if (panelOpen(other)) setPanel(other, false);
    }
    panel.classList.toggle('closed', !open);
    $('#shell').classList.toggle(`${side}-closed`, !open);
    localStorage.setItem(`breezeman-${side}`, open ? '1' : '0');
    const fold = side === 'left' ? $('#leftFold') : $('#rightFold');
    fold.textContent = side === 'left' ? (open ? '«' : '»') : (open ? '»' : '«');
    if (side === 'left') fold.setAttribute('aria-expanded', String(open));
    if (side === 'right' && open) { clearUnread(); if (activeTab() === 'context' && S.ctxStale) loadContext(); }
  }
  const panelOpen = side => !(side === 'left' ? $('#leftPanel') : $('#rightPanel')).classList.contains('closed');
  $('#leftFold').onclick = () => setPanel('left', !panelOpen('left'));
  $('#rightFold').onclick = () => setPanel('right', !panelOpen('right'));
  $$('.rail-label').forEach(r => { r.onclick = () => setPanel(r.closest('.side').id === 'leftPanel' ? 'left' : 'right', true); });

  // Resizable left sidebar (drag handle, persisted in localStorage, double-click resets)
  (() => {
    const resizer = $('#leftResizer');
    if (!resizer) return;
    const MIN_W = 260, MAX_W = 560;
    const applyWidth = w => {
      if (w == null) {
        document.documentElement.style.removeProperty('--left');
        localStorage.removeItem('breezeman-left-width');
        return;
      }
      const clamped = Math.max(MIN_W, Math.min(MAX_W, Math.round(w)));
      document.documentElement.style.setProperty('--left', `${clamped}px`);
      localStorage.setItem('breezeman-left-width', String(clamped));
    };
    const saved = Number(localStorage.getItem('breezeman-left-width'));
    if (Number.isFinite(saved) && saved >= MIN_W && saved <= MAX_W) {
      document.documentElement.style.setProperty('--left', `${Math.round(saved)}px`);
    }
    resizer.addEventListener('dblclick', () => applyWidth(null));
    resizer.addEventListener('pointerdown', e => {
      if (compactLayout.matches || !panelOpen('left')) return;
      e.preventDefault();
      resizer.setPointerCapture(e.pointerId);
      const shell = $('#shell');
      shell.classList.add('resizing');
      const onMove = ev => applyWidth(ev.clientX);
      const onUp = () => {
        shell.classList.remove('resizing');
        resizer.removeEventListener('pointermove', onMove);
        resizer.removeEventListener('pointerup', onUp);
        resizer.removeEventListener('pointercancel', onUp);
      };
      resizer.addEventListener('pointermove', onMove);
      resizer.addEventListener('pointerup', onUp);
      resizer.addEventListener('pointercancel', onUp);
    });
  })();

  const filesView = $('#filesView');
  const toggleFilesBtn = $('#toggleFilesBtn');
  function showFiles(open) {
    filesView.hidden = !open;
    const gm = !$('#graphStage').hidden;
    $('#tasksView').hidden = open || gm;
    const gv = $('#graphsView');
    if (gv) gv.hidden = open || !gm;
    toggleFilesBtn.textContent = open ? (gm ? '← Graphs' : '← Tasks') : '+ Files';
    toggleFilesBtn.setAttribute('aria-expanded', String(open));
    if (open) renderTree();
  }
  toggleFilesBtn.onclick = () => showFiles(filesView.hidden);

  const activeTab = () => $('.tab.active').dataset.tab;
  function showTab(tab) {
    $$('.tab').forEach(t => t.classList.toggle('active', t.dataset.tab === tab));
    $('#liveTab').hidden = tab !== 'live';
    $('#contextTab').hidden = tab !== 'context';
    $('#skillsTab').hidden = tab !== 'skills';
    $('#scheduleTab').hidden = tab !== 'schedule';
    if (tab === 'live') clearUnread();
    if (tab === 'context' && S.ctxStale) loadContext();
    if (tab === 'skills') loadSkills();
    if (tab === 'schedule') renderSchedule();
  }
  $$('.tab').forEach(t => { t.onclick = () => showTab(t.dataset.tab); });
  function bumpUnread() {
    if (panelOpen('right') && activeTab() === 'live') return;
    S.unread++;
    $('#liveBadge').hidden = false;
    $('#liveBadge').textContent = S.unread > 99 ? '99+' : S.unread;
  }
  function clearUnread() { if (activeTab() !== 'live') return; S.unread = 0; $('#liveBadge').hidden = true; }
  const initialPanelOpen = side => {
    const saved = localStorage.getItem(`breezeman-${side}`);
    return saved == null ? !compactLayout.matches : saved === '1';
  };
  const startLeftOpen = initialPanelOpen('left');
  setPanel('right', initialPanelOpen('right') && !(compactLayout.matches && startLeftOpen));
  setPanel('left', startLeftOpen);

  function navigateFromSidebar(showView) {
    showView();
    if (compactLayout.matches) setPanel('left', false);
  }

  // ---------------------------------------------------------------- health & model switcher
  function applyModelHealth(m) {
    const pill = $('#modelPill');
    const txt = $('#modelPillText');
    if (!pill || !txt) return;
    if (m?.profile) S.modelProfile = m.profile;
    const prefix = m?.label ? `${m.label} · ` : '';
    if (m?.online) {
      pill.className = 'pill model-btn ok';
      txt.textContent = `${prefix}${m.id} · ${fmtTok(m.context)}`;
      pill.title = `${txt.textContent} (click to switch profile)`;
      if (m.context) { S.window = m.context; meter(); }
    } else {
      pill.className = 'pill model-btn bad';
      txt.textContent = m?.label ? `${m.label} · offline` : 'model offline';
      pill.title = m?.error || 'model offline (click to switch profile)';
    }
    renderModelPopover();
  }
  async function health() {
    const pill = $('#modelPill');
    const txt = $('#modelPillText');
    try {
      const qs = S.key ? `?chat=${encodeURIComponent(S.key)}` : '';
      const h = await api(`api/health${qs}`);
      applyModelHealth(h.model);
    } catch (e) {
      pill.className = 'pill model-btn bad';
      txt.textContent = 'server unreachable';
      pill.title = e.message;
    }
  }
  async function loadModels(reload = false) {
    try {
      const data = await api(reload ? 'api/models/reload' : 'api/models', reload ? { method: 'POST' } : {});
      S.modelProfiles = data.profiles || [];
      S.defaultModelProfile = data.default || 'default';
      if (!S.modelProfiles.some(p => p.id === S.modelProfile)) S.modelProfile = S.defaultModelProfile;
      renderModelPopover();
    } catch (e) {
      if (reload) toast(e.message, true);
    }
  }
  function renderModelPopover() {
    const list = $('#modelList');
    if (!list) return;
    if (!S.modelProfiles.length) {
      list.innerHTML = '<div class="placeholder">No model profiles loaded.</div>';
      return;
    }
    list.innerHTML = S.modelProfiles.map(p => {
      const on = p.id === S.modelProfile;
      const isDef = p.id === S.defaultModelProfile;
      const meta = p.model || p.base_url || p.provider;
      return `<div class="model-opt${on ? ' on' : ''}${S.busy ? ' disabled' : ''}" role="radio" tabindex="0" aria-checked="${on}" data-profile="${esc(p.id)}" title="${esc(p.base_url || p.provider)}">
        <div class="model-opt-top">
          <strong>${esc(p.label)}</strong>
          <span class="provider-badge ${esc(p.provider)}">${esc(p.provider)}</span>
        </div>
        <div class="model-opt-meta">
          <span>${esc(meta)}</span>
          ${isDef ? '<span class="model-def-tag">default</span>' : `<button class="model-def-btn" type="button" data-set-default="${esc(p.id)}" title="Set as default for new chats">Set default</button>`}
        </div>
      </div>`;
    }).join('');
  }
  function setModelPopoverOpen(open) {
    const pop = $('#modelPopover');
    const btn = $('#modelPill');
    if (!pop || !btn) return;
    pop.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
    if (open) loadModels(false);
  }
  $('#modelPill').onclick = () => setModelPopoverOpen($('#modelPopover').hidden);
  $('#modelReloadBtn').onclick = async () => {
    await loadModels(true);
    await health();
    toast('Reloaded models.yaml');
  };
  $('#modelList').addEventListener('click', async e => {
    const defBtn = e.target.closest('[data-set-default]');
    if (defBtn) {
      e.stopPropagation();
      const pid = defBtn.dataset.setDefault;
      try {
        const r = await api('api/models/default', {
          method: 'PUT', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ profile: pid }),
        });
        S.defaultModelProfile = r.default;
        renderModelPopover();
        toast(`Default model profile set to “${pid}”`);
      } catch (err) { toast(err.message, true); }
      return;
    }
    const row = e.target.closest('.model-opt');
    if (!row || row.classList.contains('disabled') || !S.key) return;
    const pid = row.dataset.profile;
    if (!pid || pid === S.modelProfile) { setModelPopoverOpen(false); return; }
    try {
      const r = await api(`api/chats/${encodeURIComponent(S.key)}/model`, {
        method: 'PUT', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ profile: pid }),
      });
      S.modelProfile = r.profile;
      applyModelHealth(r.model);
      setModelPopoverOpen(false);
      toast(`Switched chat model to “${r.model?.label || r.profile}”`);
    } catch (err) { toast(err.message, true); }
  });
  $('#modelList').addEventListener('keydown', e => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const row = e.target.closest('.model-opt');
    if (row && !e.target.closest('button')) { e.preventDefault(); row.click(); }
  });
  document.addEventListener('click', e => {
    const pop = $('#modelPopover');
    if (!pop || pop.hidden) return;
    if (!e.target.closest('#modelPopover') && !e.target.closest('#modelPill')) setModelPopoverOpen(false);
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && $('#modelPopover') && !$('#modelPopover').hidden) setModelPopoverOpen(false);
  });

  // ---------------------------------------------------------------- task manager
  const activeTask = () => S.tasks.find(t => t.id === S.activeTaskId) || null;
  const hasScopedTask = () => { const t = activeTask(); return !!(t && t.folder && t.folder !== '.'); };
  const effectiveTreeScope = () => (inDreamMode() ? 'dream' : (hasScopedTask() && S.treeScope === 'task' ? 'task' : 'root'));
  const taskQuery = (prefix = '?') => (
    effectiveTreeScope() === 'task' && S.activeTaskId ? `${prefix}task=${encodeURIComponent(S.activeTaskId)}` : ''
  );
  function syncWorkspaceHeader(task = activeTask()) {
    const label = $('#wsLabel');
    const sw = $('#treeScopeSwitch');
    const dream = inDreamMode();
    const scoped = !dream && !!(task && task.folder && task.folder !== '.');
    if (sw) {
      sw.hidden = !scoped;
      if (scoped) {
        $$('.scope-btn', sw).forEach(b => {
          const on = b.dataset.scope === S.treeScope;
          b.classList.toggle('active', on);
          b.setAttribute('aria-pressed', String(on));
        });
      }
    }
    if (!label) return;
    if (dream) label.textContent = 'MEMORY · memory/';
    else if (scoped) label.textContent = S.treeScope === 'task' ? `WORKSPACE · ${task.folder}` : 'WORKSPACE · root';
    else label.textContent = task ? `WORKSPACE · ${task.folder}` : 'WORKSPACE';
  }
  const collapsedGraphs = new Set(JSON.parse(localStorage.getItem('breezeman-collapsed-graphs') || '[]'));
  const saveCollapsedGraphs = () => localStorage.setItem('breezeman-collapsed-graphs', JSON.stringify([...collapsedGraphs]));
  function renderTaskRow(t, inGroup = false) {
    const current = t.id === S.activeTaskId || t.chat_key === S.key;
    const schedOn = !!t.schedule?.enabled;
    const status = schedOn ? 'active' : t.status;
    const schedTitle = schedOn ? `Scheduled every ${t.schedule.interval_min}m` : 'Set schedule for this task';
    const roleTag = inGroup && t.graph_role
      ? `<span class="task-role-dot ${esc(t.graph_role)}" title="${esc(t.graph_role)}">${t.graph_role === 'reducer' ? 'R' : 'E'}</span>`
      : '';
    return `<tr class="task-row${current ? ' current' : ''}${inGroup ? ' in-graph' : ''}" data-id="${esc(t.id)}" title="${esc(t.name)} (${esc(t.folder)})">
      <td><div class="task-name">${t.busy ? '<i class="task-busy" title="Agent running"></i>' : ''}${roleTag}<span>${esc(t.name)}</span></div></td>
      <td><select class="task-status ${esc(status)}" data-id="${esc(t.id)}" aria-label="Task status">
        <option value="open"${status === 'open' ? ' selected' : ''}>open</option>
        <option value="active"${status === 'active' ? ' selected' : ''}>active</option>
        <option value="done"${status === 'done' ? ' selected' : ''}>done</option>
      </select></td>
      <td><button class="task-sched${schedOn ? ' on' : ''}" type="button" data-id="${esc(t.id)}" title="${esc(schedTitle)}">⏱</button><button class="task-del" type="button" data-id="${esc(t.id)}" title="Remove task from list (keeps folder)">×</button></td>
    </tr>`;
  }
  function renderTasks() {
    const tbody = $('#taskList');
    if (!S.tasks.length) {
      tbody.innerHTML = '<tr><td colspan="3" class="task-empty">No tasks yet. Click <b>+ Task</b> or <b>+ Graph</b> to start.</td></tr>';
      return;
    }
    const standalone = [];
    const groups = new Map();
    for (const t of S.tasks) {
      if (t.graph) {
        if (!groups.has(t.graph)) groups.set(t.graph, []);
        groups.get(t.graph).push(t);
      } else {
        standalone.push(t);
      }
    }
    let html = standalone.map(t => renderTaskRow(t, false)).join('');
    for (const [gname, members] of groups.entries()) {
      const collapsed = collapsedGraphs.has(gname);
      const activeCount = members.filter(m => m.schedule?.enabled).length;
      const anyBusy = members.some(m => m.busy);
      html += `<tr class="task-group-row${collapsed ? ' collapsed' : ''}" data-graph-group="${esc(gname)}" title="Toggle graph group ${esc(gname)}">
        <td colspan="2">
          <div class="task-group-head">
            <span class="task-group-chev">${collapsed ? '▸' : '▾'}</span>
            ${anyBusy ? '<i class="task-busy" title="Pod running"></i>' : ''}
            <span class="graph-pill">GRAPH</span>
            <strong class="mono task-group-name">${esc(gname)}</strong>
            <span class="task-group-count mono">${activeCount}/${members.length}</span>
          </div>
        </td>
        <td><button class="task-group-open" type="button" data-graph-open="${esc(gname)}" title="Open ${esc(gname)} in Graph Visualizer">↗</button></td>
      </tr>`;
      if (!collapsed) {
        html += members.map(t => renderTaskRow(t, true)).join('');
      }
    }
    tbody.innerHTML = html;
  }
  async function refreshTasks() {
    try { S.tasks = await api('api/tasks'); } catch { return; }
    const match = S.tasks.find(t => t.chat_key === S.key);
    const prev = S.activeTaskId;
    S.activeTaskId = match ? match.id : null;
    if (prev !== S.activeTaskId) {
      S.treeScope = 'task';
      syncWorkspaceHeader(match || null);
      setTarget('');
      renderTree();
    } else {
      syncWorkspaceHeader(match || null);
    }
    renderTasks();
    renderSchedule();
  }
  async function selectTask(task) {
    closeDreamStage();
    closeGraphStage();
    const changed = S.activeTaskId !== task.id;
    S.activeTaskId = task.id;
    if (changed) {
      S.treeScope = 'task';
      S.attachments = [];
      renderAttachments();
      syncWorkspaceHeader(task);
      setTarget('');
      renderTree();
    } else {
      syncWorkspaceHeader(task);
    }
    renderTasks();
    renderSchedule();
    if (task.chat_key && task.chat_key !== S.key) await openChat(task.chat_key);
  }

  // Task folder picker inside + Task form
  let pickerGen = 0;
  const pickerOpenDirs = new Set();
  function syncPickerDisplay() {
    const val = $('#taskFolderInput').value.trim();
    const pathEl = $('#taskFolderPickPath');
    if (pathEl) pathEl.textContent = val ? (val === '.' ? '. (workspace root)' : val) : 'default: tasks/<name>';
    $$('#taskFolderTree .node.dir').forEach(n => n.classList.toggle('selected', n.dataset.path === val));
  }
  async function renderPickerDir(path, container, gen) {
    let entries;
    try {
      entries = await api(`api/tree?path=${encodeURIComponent(path)}&dirs_only=true`);
    } catch (e) {
      if (gen !== pickerGen) return;
      pickerOpenDirs.delete(path);
      container.innerHTML = `<div class="picker-empty">${esc(e.message)}</div>`;
      return;
    }
    if (gen !== pickerGen) return;
    container.innerHTML = '';
    if (!entries.length) {
      container.innerHTML = `<div class="picker-empty">${path ? 'No subfolders' : 'No subfolders yet'}</div>`;
      return;
    }
    const cur = $('#taskFolderInput').value.trim();
    for (const e of entries) {
      const open = pickerOpenDirs.has(e.path);
      const row = document.createElement('div');
      row.className = `node dir${open ? ' open' : ''}${e.path === cur ? ' selected' : ''}`;
      row.dataset.path = e.path;
      row.setAttribute('role', 'treeitem');
      row.title = e.path;
      row.innerHTML = `<button class="chev" type="button" aria-label="${open ? 'Collapse' : 'Expand'} ${esc(e.name)}" tabindex="-1">▶</button><span class="ico">▰</span><span class="nm">${esc(e.name)}</span>`;
      container.append(row);
      const kids = document.createElement('div');
      kids.className = 'children';
      kids.hidden = !open;
      container.append(kids);
      if (open) renderPickerDir(e.path, kids, gen);
    }
  }
  function renderPickerTree() {
    const tree = $('#taskFolderTree');
    if (!tree) return;
    const gen = ++pickerGen;
    const cur = $('#taskFolderInput').value.trim();
    tree.innerHTML = '';
    const rootRow = document.createElement('div');
    rootRow.className = `node dir root-node${cur === '.' ? ' selected' : ''}`;
    rootRow.dataset.path = '.';
    rootRow.setAttribute('role', 'treeitem');
    rootRow.title = 'Workspace root (.)';
    rootRow.innerHTML = '<span class="chev"></span><span class="ico">▰</span><span class="nm">. (workspace root)</span>';
    const entriesBox = document.createElement('div');
    entriesBox.className = 'tree';
    tree.append(rootRow, entriesBox);
    syncPickerDisplay();
    renderPickerDir('', entriesBox, gen);
  }
  function setPickerOpen(open) {
    const picker = $('#taskFolderPicker');
    const btn = $('#taskFolderPickBtn');
    if (!picker || !btn) return;
    picker.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
    if (open) renderPickerTree();
  }
  function togglePickerDir(row, forceOpen = null) {
    if (row.classList.contains('root-node')) return;
    const path = row.dataset.path;
    const kids = row.nextElementSibling;
    if (!kids || !kids.classList.contains('children')) return;
    const open = forceOpen === null ? kids.hidden : forceOpen;
    kids.hidden = !open;
    row.classList.toggle('open', open);
    const chev = row.querySelector('.chev');
    if (chev) chev.setAttribute('aria-label', `${open ? 'Collapse' : 'Expand'} ${path.split('/').pop()}`);
    if (open) { pickerOpenDirs.add(path); renderPickerDir(path, kids, pickerGen); }
    else pickerOpenDirs.delete(path);
  }
  function applyNewSubfolder() {
    const input = $('#taskNewSubfolderInput');
    const raw = input.value.trim().replace(/^\/+|\/+$/g, '');
    if (!raw) return;
    const base = $('#taskFolderInput').value.trim().replace(/\/+$/, '');
    $('#taskFolderInput').value = (!base || base === '.') ? raw : `${base}/${raw}`;
    input.value = '';
    syncPickerDisplay();
    $('#taskFolderInput').focus();
  }
  function openTaskFormWithFolder(folder = '') {
    closeDreamStage();
    closeGraphStage();
    showFiles(false);
    const form = $('#taskForm');
    form.hidden = false;
    $('#taskFolderInput').value = folder;
    setPickerOpen(false);
    syncPickerDisplay();
    $('#taskNameInput').focus();
  }
  $('#taskFolderPickBtn').onclick = () => setPickerOpen($('#taskFolderPicker').hidden);
  $('#taskFolderRefresh').onclick = () => renderPickerTree();
  $('#taskFolderUseDefault').onclick = () => { $('#taskFolderInput').value = ''; syncPickerDisplay(); };
  $('#taskFolderInput').addEventListener('input', syncPickerDisplay);
  $('#taskNewSubfolderApply').onclick = applyNewSubfolder;
  $('#taskNewSubfolderInput').addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); applyNewSubfolder(); }
  });
  $('#taskFolderTree').addEventListener('click', e => {
    const row = e.target.closest('.node.dir');
    if (!row) return;
    if (e.target.closest('.chev')) { togglePickerDir(row); return; }
    $('#taskFolderInput').value = row.dataset.path;
    syncPickerDisplay();
    if (!row.classList.contains('root-node') && row.nextElementSibling?.hidden) {
      togglePickerDir(row, true);
    }
  });
  $('#taskFolderTree').addEventListener('dblclick', e => {
    const row = e.target.closest('.node.dir');
    if (!row || row.classList.contains('root-node') || e.target.closest('.chev')) return;
    togglePickerDir(row);
  });

  $('#newTaskBtn').onclick = () => {
    const form = $('#taskForm');
    form.hidden = filesView.hidden && !form.hidden;
    showFiles(false);
    if (form.hidden) setPickerOpen(false);
    else { syncPickerDisplay(); $('#taskNameInput').focus(); }
  };
  $('#taskCancelBtn').onclick = () => { $('#taskForm').reset(); setPickerOpen(false); syncPickerDisplay(); $('#taskForm').hidden = true; };
  $('#taskForm').onsubmit = async e => {
    e.preventDefault();
    const name = $('#taskNameInput').value.trim();
    const folder = $('#taskFolderInput').value.trim();
    if (!name) return;
    try {
      const task = await api('api/tasks', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, folder }),
      });
      $('#taskForm').reset();
      setPickerOpen(false);
      syncPickerDisplay();
      $('#taskForm').hidden = true;
      await refreshTasks();
      await selectTask(task);
      toast(`Task “${task.name}” created (${task.folder})`);
    } catch (err) { toast(err.message, true); }
  };

  function renderSchedule() {
    const task = S.tasks.find(t => t.id === S.activeTaskId);
    $('#schedDot').hidden = !task?.schedule?.enabled;
    $('#schedEmpty').hidden = !!task;
    $('#taskSchedForm').hidden = !task;
    if (!task) return;
    if (!S.skills) loadSkills();
    const sel = $('#schedSkill');
    const wanted = task.schedule?.skill || '';
    sel.innerHTML = '<option value="">(keep chat skill)</option>' +
      (S.skills || []).map(s => `<option value="${esc(s.name)}" title="${esc(s.description || '')}">${esc(s.name)}</option>`).join('');
    sel.value = wanted;

    $('#schedTitle').textContent = task.name;
    $('#schedFolder').textContent = task.folder;
    $('#schedEnabled').checked = !!task.schedule?.enabled;
    $('#schedInterval').value = task.schedule?.interval_min || 60;
    $('#schedPrompt').value = task.schedule?.prompt || '';
    const parts = [];
    if (task.schedule?.last_status) parts.push(`status: ${task.schedule.last_status}`);
    if (task.schedule?.last_run) parts.push(`last: ${clock(task.schedule.last_run)}`);
    if (task.schedule?.enabled && task.schedule?.next_run) parts.push(`next: ${clock(task.schedule.next_run)}`);
    if (task.schedule?.consecutive_errors) parts.push(`errors: ${task.schedule.consecutive_errors}`);
    if (task.schedule?.last_error) parts.push(`err: ${task.schedule.last_error}`);
    $('#schedMeta').textContent = parts.join(' · ') || 'Not scheduled yet';
  }

  // ---------------------------------------------------------------- dataflow graph stage
  let graphActiveName = '';
  let graphActiveFile = 'graph.yaml';
  let graphDraft = { yaml: '', prompts: {}, parsed: null };
  const GRAPH_STARTER_YAML = `name: my-graph
version: 2
description: Declarative Loop x Loop dataflow graph (explorer -> post_hook -> event-driven reducer).

contracts:
  verifier_cmd: "python3 scripts/verify.py {latest_dir}"
  feedback_board: out/LEADERBOARD.md
  auto_revert_violations: true

nodes:
  - id: worker-a
    role: explorer
    prompt_file: worker-a.prompt.md
    workspace: "."
    inputs:
      leaderboard: out/LEADERBOARD.md
      data: data/
    write_scope: [out/worker-a/]
    outputs: [out/worker-a/*/result.json]
    post_hook:
      cmd: "python3 scripts/verify.py {latest_dir}"
      verdict_file: "{latest_dir}/result.json"
    budget: { max_daily_runs: 12, stale_cooldown_after: 4 }
    schedule: { enabled: false, interval_min: 45, context_mode: fresh, trigger: interval }

  - id: reducer
    role: reducer
    depends_on: [worker-a]
    prompt_file: reducer.prompt.md
    workspace: "."
    inputs:
      upstream: out/worker-a/
    write_scope: [out/reducer/, out/LEADERBOARD.md]
    outputs: [out/LEADERBOARD.md]
    budget: { max_daily_runs: 12 }
    schedule:
      enabled: false
      interval_min: 30
      context_mode: fresh
      trigger: on_event
      when: "verdict == 'KEEP'"
      debounce_sec: 5
`;

  const inGraphMode = () => !$('#graphStage').hidden;
  let graphLiveStatus = null;
  let graphStatusTimer = null;
  function setGraphEditorOpen(open) {
    $('#graphEditorForm').hidden = !open;
    const btn = $('#graphToggleEditorBtn');
    if (btn) btn.setAttribute('aria-pressed', open ? 'true' : 'false');
  }
  function stopGraphStatusPoll() {
    if (graphStatusTimer) { clearInterval(graphStatusTimer); graphStatusTimer = null; }
  }
  async function loadGraphStatus(name) {
    const gname = name || graphActiveName;
    if (!gname) { graphLiveStatus = null; renderGraphEvents([]); return; }
    try {
      graphLiveStatus = await api(`api/graphs/${encodeURIComponent(gname)}/status`);
      if (graphDraft.parsed) renderGraphViz(graphDraft.parsed);
      renderGraphEvents(graphLiveStatus.events || []);
    } catch { /* ignore transient poll errors */ }
  }
  function renderGraphEvents(events) {
    const el = $('#graphEventsList');
    if (!el) return;
    if (!events || !events.length) {
      el.innerHTML = '<div class="placeholder">No graph events recorded yet. Run a node or wait for a scheduled cycle.</div>';
      return;
    }
    el.innerHTML = events.slice(0, 15).map(ev => {
      const v = String(ev.verdict || ev.kind || 'done').toUpperCase();
      const vcls = v === 'KEEP' ? 'keep' : (v === 'ERROR' ? 'error' : 'reject');
      const t = ev.ts ? clock(ev.ts) : '';
      return `<div class="graph-ev-row">
        <span class="muted">${esc(t)}</span>
        <strong>${esc(ev.node || '')}</strong>
        <span class="verdict-pill ${vcls}">${esc(v)}</span>
        <span class="muted">${esc(ev.artifact || ev.status || '')}</span>
      </div>`;
    }).join('');
  }
  function openGraphStage() {
    closeDreamStage();
    $('#shell').classList.add('graph-mode');
    $('#graphStage').hidden = false;
    $('#messages').hidden = true;
    $('#composer').hidden = true;
    $('#graphBtn').setAttribute('aria-pressed', 'true');
    // Switch left sidebar to Graph selector view
    filesView.hidden = true;
    toggleFilesBtn.textContent = '+ Files';
    toggleFilesBtn.setAttribute('aria-expanded', 'false');
    $('#tasksView').hidden = true;
    if ($('#graphsView')) $('#graphsView').hidden = false;
    stopGraphStatusPoll();
    loadGraphs().then(() => {
      if (!graphActiveName && S.graphs?.length) selectGraph(S.graphs[0].name);
      else if (graphActiveName) loadGraphStatus(graphActiveName);
      else startNewGraph();
    });
    graphStatusTimer = setInterval(() => {
      if (inGraphMode() && graphActiveName) loadGraphStatus(graphActiveName);
    }, 5000);
  }
  function closeGraphStage() {
    stopGraphStatusPoll();
    if ($('#graphStage').hidden) return;
    $('#shell').classList.remove('graph-mode');
    $('#graphStage').hidden = true;
    $('#graphBtn').setAttribute('aria-pressed', 'false');
    if ($('#graphsView')) $('#graphsView').hidden = true;
    if (filesView.hidden) $('#tasksView').hidden = false;
    else toggleFilesBtn.textContent = '← Tasks';
    if ($('#dreamStage').hidden) {
      $('#messages').hidden = false;
      $('#composer').hidden = false;
    }
  }
  async function loadGraphs() {
    try { S.graphs = await api('api/graphs'); }
    catch { S.graphs = S.graphs || []; }
    renderGraphList();
  }
  function renderGraphList() {
    const list = $('#graphList');
    const items = S.graphs || [];
    if (!items.length) {
      list.innerHTML = '<div class="placeholder">No graphs found under graphs/*/graph.yaml. Click + New Graph.</div>';
      return;
    }
    list.innerHTML = items.map(g => `
      <button class="dream-node-row${g.name === graphActiveName ? ' pl-row-active' : ''}" type="button" data-graph="${esc(g.name)}">
        <div class="dream-node-top">
          <span class="dream-node-title"><strong class="mono">${esc(g.name)}</strong></span>
          <span class="caption mono muted">${g.nodes.length} nodes</span>
        </div>
        <div class="caption mono muted">${esc(g.nodes.map(n => n.id).join(' · '))}</div>
      </button>
    `).join('');
  }
  function renderGraphViz(parsed) {
    const viz = $('#graphViz');
    if (!parsed || !parsed.nodes?.length) {
      $('#graphVizTitle').textContent = 'Topology Visualizer';
      $('#graphVizMeta').textContent = '';
      viz.innerHTML = '<div class="placeholder">Save a valid graph.yaml to visualize nodes, dependencies, and schedules.</div>';
      return;
    }
    $('#graphVizTitle').textContent = parsed.name || graphActiveName || 'Topology';
    const verifier = parsed.contracts?.verifier_cmd || '';
    const feedback = parsed.contracts?.feedback_board || '';
    $('#graphVizMeta').textContent = `${parsed.nodes.length} nodes`;

    const explorers = parsed.nodes.filter(n => !(n.depends_on && n.depends_on.length) && n.role !== 'reducer');
    const reducers = parsed.nodes.filter(n => (n.depends_on && n.depends_on.length) || n.role === 'reducer');
    const liveNodes = graphLiveStatus?.nodes || {};
    const renderNode = n => {
      const live = liveNodes[n.id] || {};
      const on = live.enabled !== undefined ? !!live.enabled : !!n.schedule?.enabled;
      const state = live.state || (on ? 'idle' : 'paused');
      const trig = n.schedule?.trigger || 'interval';
      const trigLabel = trig === 'on_event'
        ? `⚡ on_event${n.schedule?.when ? ` (${n.schedule.when})` : ''}`
        : (trig === 'on_upstream_change' ? `⚡ upstream ${n.schedule?.interval_min || 30}m` : `⏱ ${n.schedule?.interval_min || 60}m`);
      const scope = (n.write_scope || []).join(', ') || n.workspace || '.';
      const srcLabel = n.skill ? `skill:${n.skill}` : (n.prompt_file || '');
      const verdict = live.last_verdict ? `<span class="verdict-pill ${String(live.last_verdict).toLowerCase()}">${esc(live.last_verdict)}</span>` : '';
      const budgetTxt = live.max_daily_runs ? `${live.daily_runs || 0}/${live.max_daily_runs}` : (live.daily_runs ? `${live.daily_runs} runs` : '');
      return `<div class="graph-node${n.role === 'reducer' ? ' reducer' : ''}" data-node-id="${esc(n.id)}" data-task-id="${esc(live.task_id || '')}" data-open-prompt="${esc(n.prompt_file || '')}">
        <div class="graph-node-head">
          <strong class="mono"><span class="gdot ${esc(state)}" title="State: ${esc(state)}"></span>${esc(n.id)}</strong>
          <span class="graph-sched-pill${on ? ' on' : ''}">${esc(trigLabel)}</span>
        </div>
        <div class="graph-node-meta mono">
          <span class="dream-type-badge ${n.role === 'reducer' ? 'fact' : 'pattern'}">${esc(n.role)}</span>
          <span>${esc(srcLabel)}</span>
          ${verdict}
        </div>
        <div class="caption mono muted">write: ${esc(scope)}</div>
        ${n.depends_on?.length ? `<div class="caption mono muted">← ${esc(n.depends_on.join(', '))}</div>` : ''}
        <div class="graph-node-live mono">
          <span class="caption muted">${esc(state.toUpperCase())}${budgetTxt ? ` · ${esc(budgetTxt)}` : ''}${live.pending_rerun ? ' · rerun queued' : ''}</span>
          <div class="graph-node-actions">
            <button class="graph-mini-btn" type="button" data-node-run="${esc(n.id)}" title="Run 1 cycle now">▶ Run</button>
            <button class="graph-mini-btn" type="button" data-node-toggle="${esc(n.id)}" data-node-enabled="${on ? '1' : '0'}" title="${on ? 'Pause node' : 'Enable node'}">${on ? '⏸' : '▶ On'}</button>
          </div>
        </div>
      </div>`;
    };

    let html = '<div class="graph-flow">';
    if (explorers.length) {
      html += `<div class="graph-col"><div class="graph-col-title">Explorers (${explorers.length})</div>${explorers.map(renderNode).join('')}</div>`;
    }
    if (explorers.length && reducers.length) {
      html += `<div class="graph-gate-col">
        <span>───►</span>
        ${verifier ? `<div class="graph-gate-box mono" title="${esc(verifier)}">✓ Verifier Gate</div>` : ''}
        <span>───►</span>
      </div>`;
    }
    if (reducers.length) {
      html += `<div class="graph-col"><div class="graph-col-title">Reducers / Integrators (${reducers.length})</div>${reducers.map(renderNode).join('')}</div>`;
    }
    html += '</div>';
    if (feedback) {
      html += `<div class="graph-feedback mono"><span>↺ Closed-loop steering feedback:</span><strong>${esc(feedback)}</strong><span>→ explorers</span></div>`;
    }
    viz.innerHTML = html;
  }
  function renderGraphFileTabs() {
    const tabs = $('#graphFileTabs');
    const files = ['graph.yaml', ...Object.keys(graphDraft.prompts || {}).sort()];
    tabs.innerHTML = files.map(f =>
      `<button class="seg${f === graphActiveFile ? ' active' : ''}" type="button" data-gfile="${esc(f)}">${esc(f)}</button>`
    ).join('');
    $('#graphFileLabel').textContent = graphActiveFile;
    $('#graphContentInput').value = graphActiveFile === 'graph.yaml'
      ? graphDraft.yaml
      : (graphDraft.prompts[graphActiveFile] ?? '');
  }
  function stashGraphEditorBuffer() {
    const val = $('#graphContentInput').value;
    if (graphActiveFile === 'graph.yaml') graphDraft.yaml = val;
    else graphDraft.prompts[graphActiveFile] = val;
  }
  async function selectGraph(name) {
    graphActiveName = name;
    graphActiveFile = 'graph.yaml';
    renderGraphList();
    $('#graphStatusMsg').textContent = 'Loading…';
    try {
      const g = await api(`api/graphs/${encodeURIComponent(name)}`);
      graphDraft = { yaml: g.content, prompts: { ...(g.prompts || {}) }, parsed: g.parsed };
      $('#graphEditorTitle').textContent = g.title || g.name;
      $('#graphEditorFolder').textContent = g.folder;
      $('#graphNameInput').value = g.name;
      $('#graphSyncBtn').hidden = true;
      $('#graphDeleteBtn').hidden = false;
      setGraphEditorOpen(false);
      await loadGraphStatus(g.name);
      renderGraphViz(g.parsed);
      renderGraphFileTabs();
      $('#graphStatusMsg').textContent = `Loaded ${g.folder}/graph.yaml + ${Object.keys(g.prompts || {}).length} prompt file(s).`;
    } catch (err) {
      $('#graphStatusMsg').textContent = err.message;
      toast(err.message, true);
    }
  }
  function startNewGraph() {
    graphActiveName = '';
    graphActiveFile = 'graph.yaml';
    graphLiveStatus = null;
    graphDraft = { yaml: GRAPH_STARTER_YAML, prompts: {}, parsed: null };
    renderGraphList();
    $('#graphEditorTitle').textContent = 'New Dataflow Graph';
    $('#graphEditorFolder').textContent = 'graphs/<name>/graph.yaml';
    $('#graphNameInput').value = 'my-research-graph';
    $('#graphSyncBtn').hidden = true;
    $('#graphDeleteBtn').hidden = true;
    setGraphEditorOpen(true);
    renderGraphViz(null);
    renderGraphEvents([]);
    renderGraphFileTabs();
    $('#graphStatusMsg').textContent = 'Edit graph.yaml and click Validate & Apply.';
    $('#graphNameInput').focus();
  }

  let dreamTrack = '';
  const inDreamMode = () => !$('#dreamStage').hidden;
  function openDreamStage() {
    closeGraphStage();
    $('#shell').classList.add('dream-mode');
    $('#dreamStage').hidden = false;
    $('#messages').hidden = true;
    $('#composer').hidden = true;
    $('#dreamBtn').setAttribute('aria-pressed', 'true');
    setTarget('');
    renderTree();
    loadDream();
    loadDreamNodes();
  }
  function closeDreamStage() {
    if ($('#dreamStage').hidden) return;
    $('#shell').classList.remove('dream-mode');
    $('#dreamStage').hidden = true;
    $('#dreamBtn').setAttribute('aria-pressed', 'false');
    if ($('#graphStage').hidden) {
      $('#messages').hidden = false;
      $('#composer').hidden = false;
    }
    setTarget('');
    renderTree();
  }
  function renderDream(d) {
    if (!d) return;
    const btn = $('#dreamBtn');
    btn.classList.toggle('on', !!d.enabled);
    btn.classList.toggle('busy', !!d.busy);
    $('#dreamEnabled').checked = !!d.enabled;
    $('#dreamInterval').value = d.interval_min || 60;
    const c = d.counts || {};
    const v = d.volumes || {};
    const items = [
      ['fact', 'Facts', c.fact || 0, v.fact || 0],
      ['pattern', 'Patterns', c.pattern || 0, v.pattern || 0],
      ['sim', 'SIM', c.sim || 0, v.sim || 0],
      ['archived', 'Archived', c.archived || 0, v.archived || 0],
    ];
    const totalNodes = items.reduce((a, x) => a + x[2], 0);
    const totalBytes = items.reduce((a, x) => a + x[3], 0);
    $('#dreamTotalVol').textContent = `${totalNodes} nodes · ${fmtSize(totalBytes)}`;
    $('#dreamVolumeBar').innerHTML = totalBytes
      ? items.filter(x => x[3] > 0).map(([k, lbl, , bytes]) =>
          `<div class="dream-vol-seg ${k}" style="width:${Math.max(3, (bytes / totalBytes) * 100)}%" title="${lbl}: ${fmtSize(bytes)}"></div>`
        ).join('')
      : '';
    $('#dreamCounts').innerHTML = items.map(([k, lbl, cnt, bytes]) =>
      `<div class="dream-vol-item"><span class="lbl"><i class="${k}"></i>${lbl}</span><span class="val">${cnt}</span><span class="mono caption muted">${fmtSize(bytes)}</span></div>`
    ).join('');
    $('#dreamIndexBtn').hidden = !d.index_exists;
    const runBtn = $('#dreamRunBtn');
    runBtn.disabled = !!d.busy;
    runBtn.textContent = d.busy ? 'Dreaming…' : 'Run now';
    const meta = [];
    if (d.last_run) meta.push(`last: ${clock(d.last_run)}`);
    if (d.enabled && d.next_run) meta.push(`next: ${clock(d.next_run)}`);
    if (d.last_summary) {
      const s = d.last_summary;
      meta.push(`+${s.created || 0} ~${s.updated || 0} sup:${s.superseded || 0} arch:${s.archived || 0}`);
    }
    if (d.last_error) meta.push(`err: ${d.last_error}`);
    $('#dreamMeta').textContent = meta.join(' · ') || 'Not dreamed yet';
  }
  async function loadDreamNodes() {
    const q = ($('#dreamSearch').value || '').trim();
    const archived = dreamTrack === 'archived';
    const qs = new URLSearchParams({ q, track: dreamTrack, archived: String(archived) });
    try {
      const nodes = await api(`api/dream/nodes?${qs.toString()}`);
      const list = $('#dreamNodeList');
      if (!nodes.length) {
        list.innerHTML = `<div class="placeholder">${q ? 'No matching memory nodes.' : 'No memory nodes yet. Click “Run now” to distill sessions.'}</div>`;
        return;
      }
      list.innerHTML = nodes.map(n => `
        <button class="dream-node-row" type="button" data-path="${esc(n.rel_path)}">
          <div class="dream-node-top">
            <span class="dream-node-title">
              <span class="dream-type-badge ${esc(n.type)}">${esc(n.type)}</span>
              <strong class="mono">${esc(n.id)}</strong>
            </span>
            <span class="mono caption muted">${esc(n.status)} · ${esc(n.updated_at)} · ${fmtSize(n.size)}</span>
          </div>
          <div class="dream-node-summary">${esc(n.summary)}</div>
        </button>`).join('');
    } catch (err) { toast(err.message, true); }
  }
  async function loadDream() {
    try { renderDream(await api('api/dream')); }
    catch (err) { toast(err.message, true); }
  }
  $('#dreamSchedForm').onsubmit = async e => {
    e.preventDefault();
    const enabled = $('#dreamEnabled').checked;
    const interval_min = Number($('#dreamInterval').value);
    try {
      const d = await api('api/dream', {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled, interval_min }),
      });
      renderDream(d);
      toast(d.enabled ? `Dreaming scheduled every ${d.interval_min}m` : 'Dreaming schedule paused');
    } catch (err) { toast(err.message, true); }
  };
  $('#dreamRunBtn').onclick = async () => {
    const btn = $('#dreamRunBtn');
    btn.disabled = true;
    btn.textContent = 'Dreaming…';
    try {
      const res = await api('api/dream/run', { method: 'POST' });
      renderDream(res.status);
      loadDreamNodes();
      renderTree();
      const r = res.report || {};
      toast(`Dreamed ${r.sessions_processed || 0} session(s): +${r.created || 0} ~${r.updated || 0}`);
    } catch (err) {
      toast(err.message, true);
      loadDream();
    }
  };
  $('#dreamIndexBtn').onclick = () => openPreview('memory/INDEX.md', true);
  $('#dreamBackChat').onclick = closeDreamStage;
  $('#dreamSearch').oninput = () => loadDreamNodes();
  $('#dreamFilters').addEventListener('click', e => {
    const btn = e.target.closest('[data-track]');
    if (!btn) return;
    dreamTrack = btn.dataset.track || '';
    $$('#dreamFilters .seg').forEach(b => b.classList.toggle('active', b === btn));
    loadDreamNodes();
  });
  $('#dreamNodeList').addEventListener('click', e => {
    const row = e.target.closest('.dream-node-row');
    if (row) openPreview(`memory/${row.dataset.path}`, true);
  });

  $('#taskSchedForm').onsubmit = async e => {
    e.preventDefault();
    if (!S.activeTaskId) return;
    const enabled = $('#schedEnabled').checked;
    const interval_min = Number($('#schedInterval').value);
    const payload = { enabled, interval_min, prompt: $('#schedPrompt').value.trim(), skill: $('#schedSkill').value || null };
    try {
      const updated = await api(`api/tasks/${encodeURIComponent(S.activeTaskId)}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ schedule: payload }),
      });
      await refreshTasks();
      renderSchedule();
      toast(updated.schedule?.enabled ? `Scheduled every ${updated.schedule.interval_min}m` : 'Schedule saved (paused)');
    } catch (err) { toast(err.message, true); }
  };

  $('#taskList').addEventListener('click', async e => {
    if (e.target.closest('.task-status')) return;
    const sched = e.target.closest('.task-sched');
    if (sched) {
      e.stopPropagation();
      const task = S.tasks.find(t => t.id === sched.dataset.id);
      if (task) {
        await selectTask(task);
        setPanel('right', true);
        showTab('schedule');
        $('#schedPrompt').focus();
      }
      return;
    }
    const del = e.target.closest('.task-del');
    if (del) {
      e.stopPropagation();
      try {
        await api(`api/tasks/${encodeURIComponent(del.dataset.id)}`, { method: 'DELETE' });
        if (S.activeTaskId === del.dataset.id) S.activeTaskId = null;
        await refreshTasks();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const gopen = e.target.closest('.task-group-open');
    if (gopen) {
      e.stopPropagation();
      const gname = gopen.dataset.graphOpen;
      if (gname) { openGraphStage(); selectGraph(gname); }
      return;
    }
    const grow = e.target.closest('.task-group-row');
    if (grow) {
      const gname = grow.dataset.graphGroup;
      if (gname) {
        if (collapsedGraphs.has(gname)) collapsedGraphs.delete(gname);
        else collapsedGraphs.add(gname);
        saveCollapsedGraphs();
        renderTasks();
      }
      return;
    }
    const row = e.target.closest('.task-row');
    if (!row) return;
    const task = S.tasks.find(t => t.id === row.dataset.id);
    if (task) await selectTask(task);
  });
  $('#taskList').addEventListener('change', async e => {
    const sel = e.target.closest('.task-status');
    if (!sel) return;
    try {
      await api(`api/tasks/${encodeURIComponent(sel.dataset.id)}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: sel.value }),
      });
      await refreshTasks();
    } catch (err) { toast(err.message, true); await refreshTasks(); }
  });

  // ---------------------------------------------------------------- workspace tree
  const EXT = { pdf: 'pdf', doc: 'doc', docx: 'doc', ppt: 'doc', pptx: 'doc', xls: 'xls', xlsx: 'xls', csv: 'xls', png: 'img', jpg: 'img', jpeg: 'img',
    gif: 'img', webp: 'img', md: 'txt', txt: 'txt', json: 'txt', yaml: 'txt', yml: 'txt', py: 'txt', js: 'txt', html: 'txt', eml: 'doc', msg: 'doc' };
  const extOf = name => (name.includes('.') ? name.split('.').pop().toLowerCase() : '');
  let treeGen = 0;
  function openDirsKey() {
    const scope = effectiveTreeScope();
    if (scope === 'dream') return 'dream';
    return scope === 'task' && S.activeTaskId ? `task:${S.activeTaskId}` : 'root';
  }
  function activeOpenDirs() {
    const k = openDirsKey();
    return (S.openDirsByScope[k] ||= new Set());
  }
  function saveOpenDirs() {
    localStorage.setItem('breezeman-open-dirs', JSON.stringify([...(S.openDirsByScope.root || [])]));
  }
  function attachablePath(entryPath) {
    if (inDreamMode()) return null;
    const scope = effectiveTreeScope();
    const task = activeTask();
    if (scope === 'task' || !hasScopedTask()) return entryPath;
    const prefix = `${task.folder}/`;
    return entryPath.startsWith(prefix) ? entryPath.slice(prefix.length) : null;
  }
  function selectedRootRelativeFolder() {
    const scope = effectiveTreeScope();
    const task = activeTask();
    if (scope === 'task' && task && task.folder && task.folder !== '.') {
      return S.selectedDir ? `${task.folder}/${S.selectedDir}` : task.folder;
    }
    return S.selectedDir || '.';
  }

  async function renderDir(path, container, gen = treeGen) {
    let entries;
    const openDirs = activeOpenDirs();
    try {
      const tq = taskQuery('&');
      entries = await api(`api/tree?path=${encodeURIComponent(path)}${tq}`);
    } catch (e) {
      if (gen !== treeGen) return;
      openDirs.delete(path);
      saveOpenDirs();
      container.innerHTML = `<div class="caption">${esc(e.message)}</div>`;
      return;
    }
    if (gen !== treeGen) return;
    container.innerHTML = '';
    if (!entries.length && (!path || (inDreamMode() && path === 'memory'))) {
      container.innerHTML = '<div class="placeholder">This folder is empty. Drop files here.</div>';
    }
    for (const e of entries) {
      const row = document.createElement('div');
      const ext = extOf(e.name);
      const isOpen = e.dir && openDirs.has(e.path);
      const attPath = e.dir ? null : attachablePath(e.path);
      row.className = `node ${e.dir ? 'dir' : 'file'}${isOpen ? ' open' : ''}${e.dir && e.path === S.selectedDir ? ' selected' : ''}`;
      row.dataset.path = e.path;
      row.setAttribute('role', 'treeitem');
      row.draggable = !!attPath;
      if (attPath) row.dataset.attachPath = attPath;
      row.title = e.path;
      row.innerHTML = e.dir
        ? `<button class="chev" type="button" aria-label="${isOpen ? 'Collapse' : 'Expand'} ${esc(e.name)}" tabindex="-1">▶</button><span class="ico">▰</span><span class="nm">${esc(e.name)}</span>`
        : `<span class="chev"></span><span class="ico ${EXT[ext] || ''}">${esc((ext || 'file').slice(0, 4).toUpperCase())}</span><span class="nm">${esc(e.name)}</span><span class="sz">${fmtSize(e.size)}</span>${attPath ? '<button class="att" type="button" title="Attach to the next message">+ attach</button>' : ''}`;
      container.append(row);
      if (e.dir) {
        const kids = document.createElement('div');
        kids.className = 'children';
        kids.hidden = !isOpen;
        container.append(kids);
        if (!kids.hidden) renderDir(e.path, kids, gen);
      }
    }
  }
  const renderTree = () => {
    const gen = ++treeGen;
    syncWorkspaceHeader();
    const tree = $('#tree');
    const scope = effectiveTreeScope();
    const task = activeTask();
    const rootLabel = scope === 'dream'
      ? 'memory/'
      : (scope === 'task' && task ? `${task.folder}/` : '. (workspace root)');
    tree.innerHTML = '';
    const rootRow = document.createElement('div');
    rootRow.className = `node dir root-node${S.selectedDir === '' ? ' selected' : ''}`;
    rootRow.dataset.path = '';
    rootRow.setAttribute('role', 'treeitem');
    rootRow.title = `Select ${rootLabel}`;
    rootRow.innerHTML = `<span class="chev"></span><span class="ico">▰</span><span class="nm">${esc(rootLabel)}</span>`;
    const entriesBox = document.createElement('div');
    entriesBox.className = 'tree';
    tree.append(rootRow, entriesBox);
    setTarget(S.selectedDir);
    return renderDir(scope === 'dream' ? 'memory' : '', entriesBox, gen);
  };
  function setTarget(dir) {
    S.selectedDir = dir;
    $$('#tree .node.dir').forEach(n => n.classList.toggle('selected', n.dataset.path === dir));
    const el = $('#uploadTarget');
    const clearBtn = $('#treeClearTarget');
    const taskBtn = $('#treeTaskHere');
    const scope = effectiveTreeScope();
    const task = activeTask();
    if (scope === 'dream') {
      el.textContent = dir ? `folder: ${dir}` : 'folder: memory/';
    } else if (scope === 'task' && task) {
      el.textContent = `folder: ${task.folder}${dir ? `/${dir}` : ''}`;
    } else {
      el.textContent = `folder: ${dir || '.'}`;
    }
    el.title = el.textContent;
    if (clearBtn) clearBtn.hidden = !dir;
    if (taskBtn) taskBtn.hidden = scope === 'dream';
  }
  function toggleTreeDir(row, forceOpen = null) {
    if (row.classList.contains('root-node')) return;
    const path = row.dataset.path;
    const kids = row.nextElementSibling;
    if (!kids || !kids.classList.contains('children')) return;
    const openDirs = activeOpenDirs();
    const open = forceOpen === null ? kids.hidden : forceOpen;
    kids.hidden = !open;
    row.classList.toggle('open', open);
    const chev = row.querySelector('.chev');
    if (chev) chev.setAttribute('aria-label', `${open ? 'Collapse' : 'Expand'} ${path.split('/').pop()}`);
    if (open) { openDirs.add(path); renderDir(path, kids, treeGen); }
    else openDirs.delete(path);
    saveOpenDirs();
  }
  $('#treeScopeSwitch').addEventListener('click', e => {
    const btn = e.target.closest('.scope-btn');
    if (!btn || btn.dataset.scope === S.treeScope) return;
    S.treeScope = btn.dataset.scope;
    setTarget('');
    renderTree();
  });
  $('#treeClearTarget').onclick = () => setTarget('');
  $('#treeTaskHere').onclick = () => openTaskFormWithFolder(selectedRootRelativeFolder());
  $('#tree').addEventListener('click', e => {
    const row = e.target.closest('.node');
    if (!row) return;
    const path = row.dataset.path;
    if (e.target.closest('.att')) {
      if (row.dataset.attachPath) attach(row.dataset.attachPath);
      return;
    }
    if (row.classList.contains('dir')) {
      if (e.target.closest('.chev')) {
        toggleTreeDir(row);
        return;
      }
      setTarget(path);
      if (!row.classList.contains('root-node') && row.nextElementSibling?.hidden) {
        toggleTreeDir(row, true);
      }
    } else openPreview(path);
  });
  $('#tree').addEventListener('dblclick', e => {
    const row = e.target.closest('.node.dir');
    if (!row || row.classList.contains('root-node') || e.target.closest('.chev')) return;
    toggleTreeDir(row);
  });
  $('#tree').addEventListener('dragstart', e => {
    const row = e.target.closest('.node.file');
    if (row?.dataset.attachPath) e.dataTransfer.setData('text/x-breezeman-path', row.dataset.attachPath);
  });
  $('#treeRefresh').onclick = renderTree;

  async function upload(files, folder = S.selectedDir, { forChat = false } = {}) {
    files = [...files];
    if (!files.length) return [];
    const form = new FormData();
    const useTask = forChat ? !!S.activeTaskId : (effectiveTreeScope() === 'task' && !!S.activeTaskId);
    const targetFolder = (forChat && effectiveTreeScope() !== 'task') ? '' : folder;
    form.append('folder', targetFolder);
    if (useTask) form.append('task', S.activeTaskId);
    files.forEach(f => form.append('files', f, f.name));
    toast(`Uploading ${files.length} file${files.length > 1 ? 's' : ''}…`);
    try {
      const r = await api('api/upload', { method: 'POST', body: form });
      toast(`Uploaded ${r.saved.join(', ')}`);
      if (targetFolder && !forChat) { activeOpenDirs().add(targetFolder); saveOpenDirs(); }
      renderTree();
      return r.saved;
    } catch (e) {
      toast(`Upload failed: ${e.message}`, true);
      return [];
    }
  }
  $('#uploadInput').onchange = e => { upload(e.target.files); e.target.value = ''; };
  const zone = $('#treeZone');
  const hasFiles = e => [...(e.dataTransfer?.types || [])].includes('Files');
  zone.addEventListener('dragover', e => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    zone.classList.add('drag');
    $$('#tree .node.drop').forEach(n => n.classList.remove('drop'));
    e.target.closest('.node.dir')?.classList.add('drop');
  });
  zone.addEventListener('dragleave', e => { if (!zone.contains(e.relatedTarget)) { zone.classList.remove('drag'); $$('#tree .node.drop').forEach(n => n.classList.remove('drop')); } });
  zone.addEventListener('drop', e => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    zone.classList.remove('drag');
    const dir = e.target.closest('.node.dir');
    $$('#tree .node.drop').forEach(n => n.classList.remove('drop'));
    upload(e.dataTransfer.files, dir ? dir.dataset.path : S.selectedDir);
  });

  // preview
  let previewPath = null;
  let previewHtml = null;
  function renderPreviewHtml(mode) {
    const body = $('#pvBody');
    $$('#pvTabs .seg').forEach(b => b.classList.toggle('active', b.dataset.mode === mode));
    if (mode === 'render') {
      body.classList.add('html-mode');
      body.innerHTML = '';
      const frame = document.createElement('iframe');
      frame.className = 'html-frame';
      frame.sandbox = 'allow-scripts';
      frame.srcdoc = previewHtml ?? '';
      body.append(frame);
    } else {
      body.classList.remove('html-mode');
      body.innerHTML = `<pre>${esc(previewHtml ?? '')}</pre>`;
    }
  }
  async function openPreview(path, rootOnly = false) {
    try {
      const useRoot = rootOnly || effectiveTreeScope() !== 'task';
      const tq = useRoot ? '' : taskQuery('&');
      const attPath = rootOnly ? null : attachablePath(path);
      const f = await api(`api/file?path=${encodeURIComponent(path)}${tq}`);
      if (!f.binary && (f.ext === '.html' || f.ext === '.htm')) {
        const html = f.truncated ? await api(`api/file/raw?path=${encodeURIComponent(path)}${tq}`) : f.text;
        showHtmlDialog(f.path, fmtSize(f.size), html, attPath);
        return;
      }
      showDialog(f.path, `${fmtSize(f.size)}${f.truncated ? ' · preview truncated' : ''}`,
        f.binary ? `<div class="placeholder">${esc(f.ext || 'binary')} file · ${fmtSize(f.size)}<br>No text preview. Attach it: the agent reads PDFs, Office files, images and e-mail through its document sub-agent.</div>`
          : f.ext === '.md' ? `<div class="md">${md(f.text)}</div>` : `<pre>${esc(f.text)}</pre>`, attPath);
    } catch (e) { toast(e.message, true); }
  }
  function showHtmlDialog(title, meta, html, attachPath = null) {
    previewPath = attachPath;
    previewHtml = html;
    $('#pvName').textContent = title;
    $('#pvMeta').textContent = meta;
    $('#pvTabs').hidden = false;
    $('#pvAttach').hidden = !attachPath;
    $('#preview').classList.add('is-html');
    renderPreviewHtml('render');
    $('#preview').showModal();
  }
  function showDialog(title, meta, html, attachPath = null) {
    previewPath = attachPath;
    previewHtml = null;
    $('#pvName').textContent = title;
    $('#pvMeta').textContent = meta;
    $('#pvTabs').hidden = true;
    $('#preview').classList.remove('is-html');
    $('#pvBody').classList.remove('html-mode');
    $('#pvBody').innerHTML = html;
    $('#pvAttach').hidden = !attachPath;
    $('#preview').showModal();
  }
  $('#pvTabs').onclick = e => {
    const b = e.target.closest('button[data-mode]');
    if (b && previewHtml != null) renderPreviewHtml(b.dataset.mode);
  };
  $('#pvClose').onclick = () => $('#preview').close();
  $('#preview').addEventListener('click', e => { if (e.target === $('#preview')) $('#preview').close(); });
  $('#pvAttach').onclick = () => { if (previewPath) attach(previewPath); $('#preview').close(); };

  // ---------------------------------------------------------------- composer
  function attach(path) {
    if (!S.attachments.includes(path)) S.attachments.push(path);
    renderAttachments();
    $('#prompt').focus();
  }
  function renderAttachments() {
    $('#attachRow').innerHTML = S.attachments.map((p, i) =>
      `<span class="doc-chip" title="${esc(p)}"><em>${esc((extOf(p) || 'file').slice(0, 4).toUpperCase())}</em>${esc(p.split('/').pop())}<button type="button" data-i="${i}" aria-label="Remove">×</button></span>`).join('');
  }
  $('#attachRow').onclick = e => {
    const b = e.target.closest('button[data-i]');
    if (b) { S.attachments.splice(Number(b.dataset.i), 1); renderAttachments(); }
  };
  const prompt_ = $('#prompt');
  const autosize = () => { prompt_.style.height = 'auto'; prompt_.style.height = `${Math.min(240, prompt_.scrollHeight)}px`; };
  prompt_.addEventListener('input', autosize);
  prompt_.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('#composer').requestSubmit(); }
  });
  $('#composer').addEventListener('submit', e => {
    e.preventDefault();
    const text = prompt_.value.trim();
    if (!text) return;
    if (S.busy) { toast('The agent is still working; stop it or wait.', true); return; }
    if (!send({ type: 'chat', text, attachments: S.attachments })) return;
    prompt_.value = '';
    autosize();
    S.attachments = [];
    renderAttachments();
  });
  $('#stopBtn').onclick = () => send({ type: 'stop' });
  $('#compactBtn').onclick = () => {
    if (S.busy) { toast('Wait for the current run to finish.', true); return; }
    const focus = prompt('Compact older history into topic notes. Optional focus:', '');
    if (focus !== null) send({ type: 'compact', focus });
  };
  $('#suggestions').onclick = e => {
    const b = e.target.closest('.seg');
    if (b) { prompt_.value = b.textContent; autosize(); prompt_.focus(); }
  };
  const composer = $('#composer');
  composer.addEventListener('dragover', e => { e.preventDefault(); $('.composer-box').style.borderColor = 'var(--red)'; });
  composer.addEventListener('dragleave', () => { $('.composer-box').style.borderColor = ''; });
  composer.addEventListener('drop', async e => {
    e.preventDefault();
    $('.composer-box').style.borderColor = '';
    const path = e.dataTransfer.getData('text/x-breezeman-path');
    if (path) { attach(path); return; }
    if (hasFiles(e)) (await upload(e.dataTransfer.files, S.selectedDir, { forChat: true })).forEach(attach);
  });

  function setBusy(kind) {
    S.busy = kind || null;
    $('#stopBtn').hidden = !S.busy;
    $('#sendBtn').hidden = !!S.busy;
    $('#compactBtn').disabled = !!S.busy;
    renderSkills();
    renderModelPopover();
    connState();
  }
  function meter() {
    const pct = S.window ? Math.min(100, (100 * S.tokens) / S.window) : 0;
    const bar = $('#meterBar');
    bar.style.width = `${pct}%`;
    bar.className = pct > 85 ? 'hot' : pct > 65 ? 'warn' : '';
    $('#meterText').textContent = S.window ? `context ${fmtTok(S.tokens)} / ${fmtTok(S.window)} (${pct.toFixed(0)}%)` : 'context –';
  }

  // ---------------------------------------------------------------- chat view
  const messages = $('#messages');
  const nearBottom = el => el.scrollHeight - el.scrollTop - el.clientHeight < 120;
  const scrollChat = (force = false) => { if (force || nearBottom(messages)) messages.scrollTop = messages.scrollHeight; };
  function clearChat() {
    messages.querySelectorAll('.msg, .divider').forEach(n => n.remove());
    $('#emptyState').hidden = false;
    S.block = null;
  }
  function addUser(text, attachments = []) {
    $('#emptyState').hidden = true;
    const el = document.createElement('div');
    el.className = 'msg user';
    const long = text.length > 1200 || text.split('\n').length > 16;
    el.innerHTML = `${attachments.length ? `<div class="att-chips">${attachments.map(p => `<span class="doc-chip"><em>${esc((extOf(p) || 'file').slice(0, 4).toUpperCase())}</em>${esc(p.split('/').pop())}</span>`).join('')}</div>` : ''}<div class="bubble${long ? ' long' : ''}">${esc(text)}</div>`;
    if (long) el.querySelector('.bubble').onclick = ev => ev.currentTarget.classList.add('expanded');
    messages.append(el);
    scrollChat(true);
  }
  function addDivider(text, err = false) {
    $('#emptyState').hidden = true;
    const d = document.createElement('div');
    d.className = `divider${err ? ' err' : ''}`;
    d.textContent = text;
    messages.append(d);
    scrollChat();
  }
  function newBlock(live) {
    $('#emptyState').hidden = true;
    const el = document.createElement('div');
    el.className = 'msg agent';
    el.innerHTML = `<div class="avatar">B</div><div class="agent-body"><div class="meta"><span>AGENT</span><span class="state"></span></div><div class="work"></div><div class="md answer"></div></div>`;
    messages.append(el);
    const b = { el, work: el.querySelector('.work'), answer: el.querySelector('.answer'), state: el.querySelector('.state'), text: '',
      chipRow: null, chips: [], byId: {}, live, raf: 0 };
    if (live) setState(b, '<span class="spinner"></span> working…');
    scrollChat(true);
    return b;
  }
  function setState(b, html, err = false) { b.state.innerHTML = html; b.state.classList.toggle('err', err); }
  function addChip(b, name, args, id) {
    if (!b.chipRow || b.work.lastElementChild !== b.chipRow) {
      b.chipRow = document.createElement('div');
      b.chipRow.className = 'chip-row';
      b.work.append(b.chipRow);
    }
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'tool-chip';
    chip.innerHTML = `<span class="st"><span class="spinner"></span></span><b>${esc(name)}</b><span>${esc(argLine(args))}</span>`;
    const rec = { el: chip, name, args, result: null, error: false };
    chip.onclick = () => showDialog(`${name}`, rec.error ? 'tool call · error' : 'tool call',
      `<h4 class="mono">arguments</h4><pre>${esc(pretty(rec.args))}</pre><h4 class="mono">result</h4><pre>${esc(rec.result ?? '(running…)')}</pre>`);
    b.chipRow.append(chip);
    b.chips.push(rec);
    if (id) b.byId[id] = rec;
    return rec;
  }
  function endChip(rec, result, error) {
    rec.result = result;
    rec.error = error;
    rec.el.classList.add(error ? 'err' : 'ok');
    rec.el.querySelector('.st').textContent = error ? '✗' : '✓';
  }
  function renderAnswer(b, final = false) {
    b.raf = 0;
    b.answer.innerHTML = md(b.text) + (final ? '' : '<span class="cursor"></span>');
    scrollChat();
  }
  function flushNote(b) {
    if (!b.text.trim()) { b.text = ''; return; }
    const n = document.createElement('div');
    n.className = 'note md';
    n.innerHTML = md(b.text);
    b.work.append(n);
    b.text = '';
    b.answer.innerHTML = '';
  }

  // events of a live run, in the chat (final LLM output only; thinking, tools, and sub-agents live in the right panel)
  function chatEvent(ev) {
    if (ev.type === 'run_start') {
      // replaying a running chat: the transcript may already hold this prompt (it ends the journaled user message)
      const dup = S.replaying && S.lastUserText != null && S.lastUserText.endsWith(ev.text);
      if (dup) {         // the replay rebuilds this run's journaled turns: drop their transcript rendering
        const users = $$('.msg.user', messages);
        let n = users[users.length - 1]?.nextElementSibling;
        while (n) { const next = n.nextElementSibling; n.remove(); n = next; }
      } else if (ev.run !== 'compact') addUser(ev.text, ev.attachments || []);
      S.block = newBlock(true);
      if (ev.run === 'compact') setState(S.block, '<span class="spinner"></span> compacting history into topic notes…');
      S.runStart = ev.t;
      return;
    }
    if (ev.type === 'compaction' && ev.agent === 'main') { addDivider(`CONTEXT COMPACTED · ${fmtTok(ev.before)} → ${fmtTok(ev.after)}`); return; }
    const b = S.block;
    if (!b) return;
    const elapsed = () => (ev.t && S.runStart ? ` · ${(ev.t - S.runStart).toFixed(1)}s` : '');
    switch (ev.type) {
      case 'delta':
        if (ev.agent !== 'main') { setState(b, '<span class="spinner"></span> working…'); break; }
        if (ev.kind === 'reasoning') { setState(b, '<span class="spinner"></span> working…'); break; }
        if (ev.kind === 'content') {
          b.text += ev.text;
          setState(b, '<span class="spinner"></span> writing…');
          if (!b.raf) b.raf = requestAnimationFrame(() => renderAnswer(b));
        }
        scrollChat();
        break;
      case 'tool_start':
        if (ev.agent !== 'main') break;
        // Tool calls and results are shown in the Live panel; drop any pre-tool preamble from main chat.
        if (b.raf) { cancelAnimationFrame(b.raf); b.raf = 0; }
        b.text = '';
        b.answer.innerHTML = '';
        setState(b, '<span class="spinner"></span> working…');
        break;
      case 'tool_end':
        break;
      case 'done':
        if (b.raf) cancelAnimationFrame(b.raf);
        b.text = ev.answer || b.text;
        renderAnswer(b, true);
        setState(b, ev.stopped === 'max_turns' ? `stopped at the model-call limit${elapsed()}` : `done${elapsed()}`, ev.stopped === 'max_turns');
        S.block = null;
        break;
      case 'paused':
        if (b.raf) cancelAnimationFrame(b.raf);
        b.text = ev.answer || b.text;
        if (b.text) renderAnswer(b, true);
        setState(b, ev.status === 'waiting_human' ? 'waiting for human input' : 'workflow paused');
        S.block = null;
        break;
      case 'compacted':
        b.el.remove();
        addDivider(ev.compacted ? 'HISTORY COMPACTED INTO TOPIC NOTES' : 'NOTHING TO COMPACT');
        S.block = null;
        break;
      case 'aborted':
        if (b.raf) cancelAnimationFrame(b.raf);
        if (b.text) renderAnswer(b, true);
        setState(b, `stopped by you${elapsed()}`, true);
        S.block = null;
        break;
      case 'status':
        if (ev.agent === 'fsm' && ev.text) {
          setState(b, `<span class="spinner"></span> ${esc(ev.text)}`);
        }
        break;
      case 'error':
        if (ev.run) {
          if (b.raf) cancelAnimationFrame(b.raf);
          b.text = ev.answer || b.text;
          if (b.text) renderAnswer(b, true);
          setState(b, `error: ${esc(ev.message)}`, true);
          S.block = null;
        }
        break;
      case 'stopping':
        setState(b, '<span class="spinner"></span> stopping…', true);
        break;
      default:
    }
  }

  // the journal as a conversation (final assistant outputs only; tools & thinking are in the Live/Context panels)
  function renderTranscript(items) {
    clearChat();
    let b = null;
    for (const m of items) {
      if (m.role === 'user') { addUser(m.content, m.attachments || []); b = null; }
      else if (m.role === 'compaction') { addDivider('CONTEXT COMPACTED · EARLIER TURNS NOW IN TOPIC NOTES'); }
      else if (m.role === 'assistant') {
        if (m.tool_calls?.length) continue;
        if (m.content) {
          b = b || newBlock(false);
          b.text = m.content;
          renderAnswer(b, true);
          b = null;
        }
      }
    }
    scrollChat(true);
    return items.filter(m => m.role === 'user').pop()?.content ?? null;
  }

  // ---------------------------------------------------------------- live panel (reverse chronological: newest on top)
  const feed = $('#feed');
  const liveBody = $('#liveTab');
  const KIND = { thinking: 'thinking', writing: 'thinking', tool: 'tool', big: 'tool', status: 'status', compaction: 'status', error: 'status', run: 'status', done: 'status' };
  const nearTop = el => el.scrollTop <= 40;
  function feedCard(cls, ev, what, inner = '') {
    $('#feedEmpty')?.remove();
    const pin = nearTop(liveBody);
    const el = document.createElement('div');
    el.className = `ev ${cls}`;
    el.dataset.k = KIND[cls] || 'status';
    const who = ev.agent ? `<span class="who${SUB_AGENTS.includes(ev.agent) ? ' sub' : ''}">${esc(ev.agent)}</span>` : '';
    el.innerHTML = `<div class="ev-head"><time>${ev.t ? clock(ev.t) : ''}</time>${who}<span class="what">${what}</span><span class="dur"></span></div>${inner}`;
    applyFilter(el);
    feed.prepend(el);
    while (feed.children.length > 1500) feed.lastElementChild.remove();
    if (pin) liveBody.scrollTop = 0;
    if (cls === 'tool' || cls === 'thinking' || cls === 'error') bumpUnread();
    return el;
  }
  function applyFilter(el) { el.classList.toggle('hide', S.liveFilter !== 'all' && el.dataset.k !== S.liveFilter); }
  $('#liveFilters').onclick = e => {
    const b = e.target.closest('.seg');
    if (!b) return;
    S.liveFilter = b.dataset.f;
    $$('#liveFilters .seg').forEach(s => s.classList.toggle('active', s === b));
    $$('.ev', feed).forEach(applyFilter);
    liveBody.scrollTop = 0;
  };
  $('#liveClear').onclick = () => { feed.innerHTML = ''; S.lastFeed = null; };

  function feedEvent(ev) {
    const last = S.lastFeed;
    if (ev.type === 'delta') {
      if (ev.kind === 'tool') return;
      const cls = ev.kind === 'reasoning' ? 'thinking' : 'writing';
      if (last && last.cls === cls && last.agent === ev.agent && feed.contains(last.el)) {
        const t = last.el.querySelector('.txt');
        t.textContent += ev.text;
        if (t.textContent.length > 60000) t.textContent = `…${t.textContent.slice(-50000)}`;
        t.scrollTop = t.scrollHeight;
        if (nearTop(liveBody)) liveBody.scrollTop = 0;
        return;
      }
      const el = feedCard(cls, ev, cls === 'thinking' ? 'THINKING' : 'WRITING', '<div class="txt"></div>');
      el.querySelector('.txt').textContent = ev.text;
      S.lastFeed = { cls, agent: ev.agent, el };
      return;
    }
    S.lastFeed = null;
    switch (ev.type) {
      case 'run_start':
        feedCard('run', ev, `RUN · ${esc(oneLine(ev.text, 60))}`);
        S.pending = {};
        break;
      case 'tool_start': {
        const el = feedCard('tool', ev, `<span class="spinner"></span> ${esc(ev.name)}`,
          `<pre>${esc(pretty(ev.args))}</pre>`);
        (S.pending[ev.agent] ||= []).push({ el, name: ev.name, t: ev.t });
        break;
      }
      case 'tool_end': {
        const pin = nearTop(liveBody);
        const list = S.pending[ev.agent] || [];
        const i = list.findIndex(p => p.name === ev.name);
        const p = i >= 0 ? list.splice(i, 1)[0] : { el: feedCard('tool', ev, esc(ev.name)), t: ev.t };
        p.el.classList.toggle('err', ev.error);
        p.el.querySelector('.what').innerHTML = `${ev.error ? '✗' : '✓'} ${esc(ev.name)}`;
        p.el.querySelector('.dur').textContent = `${(ev.t - p.t).toFixed(1)}s · ${fmtTok(ev.chars)} ch`;
        const det = document.createElement('details');
        det.open = ev.error;
        det.innerHTML = `<summary>RESULT${ev.chars > ev.result.length ? ` (first ${ev.result.length} of ${ev.chars} characters)` : ''}</summary><pre>${esc(ev.result)}</pre>`;
        p.el.append(det);
        feed.prepend(p.el);
        if (pin) liveBody.scrollTop = 0;
        break;
      }
      case 'compaction':
        feedCard('compaction', ev, `◆ context compacted · ${fmtTok(ev.before)} → ${fmtTok(ev.after)} tokens`);
        break;
      case 'big_result': {
        const r = ev.routed || {};
        feedCard('big', ev, `⇢ ${esc(ev.tool)} result stored · ${fmtTok(r.tokens)} tokens → digest ${fmtTok(ev.shown)}`,
          `<pre>${esc(`digest by ${r.by || '?'} · ${r.rule || ''}\n${r.folder || ''}`)}</pre>`);
        break;
      }
      case 'status':
        feedCard('status', ev, esc(ev.text));
        break;
      case 'turn_end':
        if (ev.agent === 'main') { S.tokens = ev.tokens; S.window = ev.window || S.window; meter(); }
        break;
      case 'done':
        feedCard('done', ev, `✓ DONE${ev.stopped ? ` · ${esc(ev.stopped)}` : ''} · context ${fmtTok(ev.tokens)}`);
        break;
      case 'paused':
        feedCard('status', ev, ev.status === 'waiting_human' ? 'WAITING FOR HUMAN INPUT' : 'WORKFLOW PAUSED',
          ev.waiting?.message ? `<pre>${esc(ev.waiting.message)}</pre>` : '');
        break;
      case 'compacted':
        feedCard('done', ev, ev.compacted ? '✓ COMPACTED' : 'nothing to compact');
        break;
      case 'aborted':
        feedCard('error', ev, '■ STOPPED BY USER');
        break;
      case 'stopping':
        feedCard('status', ev, 'stop requested · ends at the next token or tool call');
        break;
      case 'skill': {
        const list = Array.isArray(ev.skills) ? ev.skills : (ev.skill ? [ev.skill] : []);
        feedCard('status', ev, list.length ? `◇ skills enabled · ${esc(list.join(', '))}` : '◇ skills cleared');
        break;
      }
      case 'model':
        feedCard('status', ev, `◈ model switched · ${esc(ev.model?.label || ev.profile || '')}`);
        break;
      case 'error':
        if (ev.run) feedCard('error', ev, `ERROR · ${esc(ev.message)}`);
        break;
      default:
    }
  }

  // ---------------------------------------------------------------- context panel
  const approxTok = s => Math.ceil(String(s || '').length / 4);
  function contextItems(c) {
    const items = [{ group: 'system', role: 'system', title: 'System prompt', text: c.system }];
    if (c.persona) items.push({ group: 'system', role: 'system', title: 'Persona', text: c.persona });
    const skillNames = Array.isArray(c.skills) ? c.skills : (c.skill ? [c.skill] : []);
    if (c.instructions) items.push({ group: 'system', role: 'system', title: skillNames.length ? `Skills (${skillNames.length}) · ${skillNames.join(', ')}` : 'Instructions', text: c.instructions });
    if (c.checkpoint) items.push({ group: 'memory', role: 'memory', title: 'Checkpoint (compacted history)', text: c.checkpoint });
    c.topics.forEach(t => items.push({ group: 'memory', role: 'memory', title: `topic · ${t.slug}`, text: t.text }));
    if (c.topics_error) items.push({ group: 'memory', role: 'memory', title: 'topic notes unavailable', text: c.topics_error });
    c.messages.forEach((m, i) => {
      const calls = (m.tool_calls || []).map(t => `→ ${t.name}(${t.arguments})`).join('\n');
      const text = [m.reasoning ? `[thinking]\n${m.reasoning}` : '', m.content, calls].filter(Boolean).join('\n\n');
      const title = m.content ? oneLine(m.content, 90) : calls ? oneLine(calls, 90) : m.reasoning ? '(thinking only)' : '(empty)';
      items.push({ group: 'messages', role: m.role, title: `#${i + 1} ${title}`, text });
    });
    c.tools.forEach(t => items.push({ group: 'tools', role: 'def', title: t.name, text: `${t.description}\n\n${JSON.stringify(t.parameters, null, 2)}` }));
    return items;
  }
  async function loadContext() {
    if (!S.key) return;
    try {
      const c = await api(`api/chats/${encodeURIComponent(S.key)}/context`);
      if (c.key !== S.key) return;
      S.ctx = { ...c, items: contextItems(c) };
      S.ctxStale = false;
      S.tokens = c.tokens;
      if (c.window) S.window = c.window;
      meter();
      renderContext();
    } catch (e) { $('#ctxList').innerHTML = `<div class="placeholder">${esc(e.message)}</div>`; }
  }
  const countHits = (text, q) => { if (!q) return 0; const t = text.toLowerCase(); let n = 0; let i = t.indexOf(q); while (i >= 0) { n++; i = t.indexOf(q, i + q.length); } return n; };
  function highlight(text, q) {
    if (!q) return esc(text);
    const t = text.toLowerCase();
    let out = ''; let from = 0; let i = t.indexOf(q);
    while (i >= 0) { out += `${esc(text.slice(from, i))}<mark>${esc(text.slice(i, i + q.length))}</mark>`; from = i + q.length; i = t.indexOf(q, from); }
    return out + esc(text.slice(from));
  }
  const GROUPS = { system: 'SYSTEM', memory: 'MEMORY · CHECKPOINT & TOPIC NOTES', messages: 'LIVE MESSAGES', tools: 'TOOLS' };
  function renderContext() {
    const c = S.ctx;
    if (!c) return;
    const q = $('#ctxSearch').value.trim().toLowerCase();
    const list = $('#ctxList');
    list.innerHTML = '';
    let shown = 0; let hits = 0; let group = null; let autoOpen = 3;
    for (const it of c.items) {
      if (S.ctxFilter !== 'all' && it.group !== S.ctxFilter) continue;
      const n = countHits(`${it.title}\n${it.text}`, q);
      if (q && !n) continue;
      if (it.group !== group) {
        group = it.group;
        const h = document.createElement('div');
        h.className = 'ctx-group';
        h.textContent = GROUPS[group];
        list.append(h);
      }
      shown++;
      hits += n;
      const d = document.createElement('details');
      d.className = 'ctx-item';
      d.innerHTML = `<summary><span class="role ${esc(it.role)}">${esc(it.role === 'def' ? 'tool' : it.role)}</span><span class="ttl">${highlight(it.title, q)}</span>${n ? `<span class="hits">${n}</span>` : ''}<span class="tok">~${fmtTok(approxTok(it.text))}</span></summary><div class="body"></div>`;
      const fill = () => { if (!d.dataset.filled) { d.querySelector('.body').innerHTML = highlight(it.text || '(empty)', q); d.dataset.filled = '1'; } };
      d.addEventListener('toggle', () => { if (d.open) fill(); });
      if (q && autoOpen > 0) { d.open = true; fill(); autoOpen--; }
      list.append(d);
    }
    if (!shown) list.innerHTML = `<div class="placeholder">${q ? `No match for “${esc(q)}”.` : 'Nothing in this view yet.'}</div>`;
    const total = c.items.length;
    $('#ctxSummary').innerHTML = q
      ? `<b>${hits}</b> match${hits === 1 ? '' : 'es'} in <b>${shown}</b> of ${total} items · Enter jumps to the next`
      : `<b>${total}</b> items · <b>${fmtTok(c.tokens)}</b> / ${fmtTok(c.window)} tokens · ${c.messages.length} live messages · ${c.topics.length} topic notes · session <span class="mono">${esc(c.session_id)}</span>`;
    markIndex = -1;
  }
  let ctxTimer;
  let markIndex = -1;
  $('#ctxActions').addEventListener('click', async e => {
    const btn = e.target.closest('[data-clear]');
    if (!btn || !S.key) return;
    const scope = btn.dataset.clear;
    const label = scope === 'all' ? 'live messages and checkpoint' : scope;
    if (!confirm(`Clear ${label} from live context? (Session journal on disk is preserved.)`)) return;
    try {
      const c = await api(`api/chats/${encodeURIComponent(S.key)}/context/clear`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ scope }),
      });
      S.ctx = { ...c, items: contextItems(c) };
      S.ctxStale = false;
      S.tokens = c.tokens;
      if (c.window) S.window = c.window;
      meter();
      renderContext();
      toast(`Cleared ${label} (${fmtTok(c.tokens)} tokens remaining)`);
    } catch (err) { toast(err.message, true); }
  });
  $('#ctxSearch').addEventListener('input', () => { clearTimeout(ctxTimer); ctxTimer = setTimeout(renderContext, 140); });
  $('#ctxSearch').addEventListener('keydown', e => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    // open every matching item on demand so all marks exist, then step through them
    $$('#ctxList .ctx-item').forEach(d => { if (!d.open && d.querySelector('.hits')) d.open = true; });
    const marks = $$('#ctxList .body mark');
    if (!marks.length) return;
    marks[markIndex]?.classList.remove('cur');
    markIndex = (markIndex + (e.shiftKey ? -1 : 1) + marks.length) % marks.length;
    marks[markIndex].classList.add('cur');
    marks[markIndex].scrollIntoView({ block: 'center', behavior: 'smooth' });
  });
  $('#ctxFilters').onclick = e => {
    const b = e.target.closest('.seg');
    if (!b) return;
    S.ctxFilter = b.dataset.f;
    $$('#ctxFilters .seg').forEach(s => s.classList.toggle('active', s === b));
    renderContext();
  };
  $('#ctxRefresh').onclick = loadContext;
  document.addEventListener('keydown', e => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      setPanel('right', true);
      showTab('context');
      $('#ctxSearch').focus();
      $('#ctxSearch').select();
    }
  });
  function contextChanged() {
    S.ctxStale = true;
    if (panelOpen('right') && activeTab() === 'context') loadContext();
  }

  // ---------------------------------------------------------------- skill panel (multi-select pointers)
  async function loadSkills() {
    try { S.skills = await api('api/skills'); } catch (e) { $('#skillList').innerHTML = `<div class="placeholder">${esc(e.message)}</div>`; return; }
    renderSkills();
    renderSchedule();
  }
  function renderSkills() {
    const badge = $('#skillBadge');
    const count = S.selectedSkills.length;
    if (badge) {
      badge.hidden = !count;
      badge.textContent = String(count);
    }
    const clearBtn = $('#skillClearBtn');
    if (clearBtn) { clearBtn.hidden = !count; clearBtn.disabled = !!S.busy; }
    if (!S.skills) return;
    const q = ($('#skillSearch')?.value || '').trim().toLowerCase();
    const filtered = S.skills.filter(o => !q || `${o.name} ${o.description || ''} ${o.source || ''}`.toLowerCase().includes(q));
    if (!filtered.length) {
      $('#skillList').innerHTML = `<div class="placeholder">${S.skills.length ? `No skills match “${esc(q)}”.` : 'No skills found in workspace or kentc-agent skills folders.'}</div>`;
      return;
    }
    const selectedSet = new Set(S.selectedSkills);
    $('#skillList').innerHTML = filtered.map(o => {
      const on = selectedSet.has(o.name);
      return `<div class="skill-opt${on ? ' on' : ''}${S.busy ? ' disabled' : ''}" role="checkbox" tabindex="0" aria-checked="${on}" data-name="${esc(o.name)}" title="${esc(o.path || o.name)}">`
        + `<span class="check" aria-hidden="true">✓</span>`
        + `<div class="skill-opt-head"><b>${esc(o.name)}</b>`
        + (o.source ? `<span class="skill-src ${esc(o.source)}">${esc(o.source)}</span>` : '')
        + `<button class="skill-view" type="button" data-preview-skill="${esc(o.name)}" title="Preview ${esc(o.filename || o.name)}">View</button></div>`
        + `<small>${esc(o.description || o.filename || '')}</small></div>`;
    }).join('');
  }
  async function saveSelectedSkills(names) {
    if (!S.key) return;
    try {
      const r = await api(`api/chats/${encodeURIComponent(S.key)}/skill`, {
        method: 'PUT', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ names }),
      });
      S.selectedSkills = Array.isArray(r.skills) ? r.skills : (r.skill ? [r.skill] : []);
      renderSkills();
      contextChanged();
      toast(S.selectedSkills.length ? `Enabled ${S.selectedSkills.length} skill pointer${S.selectedSkills.length > 1 ? 's' : ''}` : 'Cleared enabled skills');
    } catch (err) { toast(err.message, true); }
  }
  $('#skillSearch').addEventListener('input', renderSkills);
  $('#skillClearBtn').onclick = () => { if (!S.busy && S.selectedSkills.length) saveSelectedSkills([]); };
  $('#skillRefreshBtn').onclick = async () => { await loadSkills(); toast('Rescanned skills folders'); };
  $('#skillList').addEventListener('click', async e => {
    const viewBtn = e.target.closest('[data-preview-skill]');
    if (viewBtn) {
      e.stopPropagation();
      try {
        const s = await api(`api/skills/${encodeURIComponent(viewBtn.dataset.previewSkill)}`);
        showDialog(s.name, `${s.source} · ${s.path} · ${fmtSize(s.size)}`, `<div class="md">${md(s.text)}</div>`, null);
      } catch (err) { toast(err.message, true); }
      return;
    }
    const row = e.target.closest('.skill-opt');
    if (!row || row.classList.contains('disabled') || !S.key) return;
    const name = row.dataset.name;
    if (!name) return;
    const next = S.selectedSkills.includes(name)
      ? S.selectedSkills.filter(x => x !== name)
      : [...S.selectedSkills, name];
    await saveSelectedSkills(next);
  });
  $('#skillList').addEventListener('keydown', e => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const row = e.target.closest('.skill-opt');
    if (row && !e.target.closest('button')) { e.preventDefault(); row.click(); }
  });

  // ---------------------------------------------------------------- socket
  function connState() {
    const c = $('#connState');
    const open = S.ws && S.ws.readyState === WebSocket.OPEN;
    c.className = `conn ${!open ? 'bad' : S.busy ? 'busy' : 'ok'}`;
    c.lastElementChild.textContent = !open ? 'reconnecting…' : S.busy ? `agent ${S.busy === 'compact' ? 'compacting' : 'working'}` : 'agent ready';
  }
  function send(msg) {
    if (!S.ws || S.ws.readyState !== WebSocket.OPEN) { toast('Not connected to the agent yet.', true); return false; }
    S.ws.send(JSON.stringify(msg));
    return true;
  }
  function connect(key) {
    if (S.ws) { S.wsWanted = false; S.ws.close(); }
    const ws = new WebSocket(`ws/${encodeURIComponent(key)}${token ? `?token=${encodeURIComponent(token)}` : ''}`);
    S.ws = ws;
    S.wsWanted = true;
    ws.onopen = () => { S.retry = 0; connState(); };
    ws.onmessage = m => {
      if (ws !== S.ws) return;
      const ev = JSON.parse(m.data);
      if (ev.type === 'hello') { hello(ev); return; }
      if (ev.seq && ev.seq <= S.seq) return;
      if (ev.seq) S.seq = ev.seq;
      handle(ev);
    };
    ws.onclose = e => {
      if (ws !== S.ws) return;
      connState();
      if (e.code === 4404) { toast('That chat no longer exists; starting a new one.', true); newChat(); return; }
      if (S.wsWanted) setTimeout(() => { if (ws === S.ws) openChat(key, { reconnect: true }); }, Math.min(10000, 800 * 2 ** S.retry++));
    };
  }
  function hello(h) {
    S.seq = h.seq;
    S.selectedSkills = Array.isArray(h.skills) ? h.skills : (h.skill ? [h.skill] : []);
    if (h.model_profile) S.modelProfile = h.model_profile;
    renderSkills();
    renderModelPopover();
    health();
    S.tokens = h.tokens || S.tokens;
    S.window = h.window || S.window;
    meter();
    feed.innerHTML = '';
    S.lastFeed = null;
    S.pending = {};
    // a running chat: rebuild its live block from the buffered events of the current run
    const lastRun = h.busy ? h.activity.map(e => e.type).lastIndexOf('run_start') : -1;
    S.replaying = true;
    h.activity.forEach((ev, i) => { feedEvent(ev); if (lastRun >= 0 && i >= lastRun) chatEvent(ev); });
    S.replaying = false;
    S.lastUserText = null;
    if (!h.activity.length) feed.innerHTML = '<div class="placeholder" id="feedEmpty">Agent activity appears here: thinking, tool calls, compaction, sub-agents.</div>';
    liveBody.scrollTop = 0;
    S.unread = 0;
    $('#liveBadge').hidden = true;
    setBusy(h.busy);
  }
  function handle(ev) {
    feedEvent(ev);
    chatEvent(ev);
    if (ev.type === 'run_start') { setBusy(ev.run); refreshTasks(); }
    if (['done', 'paused', 'aborted', 'compacted'].includes(ev.type) || (ev.type === 'error' && ev.run)) {
      setBusy(null);
      if (ev.tokens != null) { S.tokens = ev.tokens; meter(); }
      contextChanged();
      renderTree();      // the agent may have created or changed files
      refreshTasks();
      loadDream();
    }
    if (ev.type === 'error' && !ev.run) toast(ev.message, true);
    if (ev.type === 'error' && ev.run) toast(`Agent error: ${ev.message}`, true);
    if (ev.type === 'compaction' || ev.type === 'tool_end') S.ctxStale = true;
    if (ev.type === 'skill') {
      S.selectedSkills = Array.isArray(ev.skills) ? ev.skills : (ev.skill ? [ev.skill] : []);
      renderSkills();
      contextChanged();
    }
    if (ev.type === 'model') {
      if (ev.profile) S.modelProfile = ev.profile;
      if (ev.model) applyModelHealth(ev.model);
      if (ev.tokens != null) S.tokens = ev.tokens;
      if (ev.window) S.window = ev.window;
      meter();
    }
  }

  // ---------------------------------------------------------------- chats
  async function openChat(key, { reconnect = false } = {}) {
    let items;
    try {
      items = await api(`api/chats/${encodeURIComponent(key)}/transcript`);
    } catch (e) {
      if (e.status === 404 && !reconnect) { await newChat(); return; }
      if (reconnect) { setTimeout(() => openChat(key, { reconnect: true }), Math.min(10000, 800 * 2 ** S.retry++)); connState(); return; }
      toast(e.message, true);
      return;
    }
    S.key = key;
    S.seq = 0;
    localStorage.setItem('breezeman-chat', key);
    if (location.hash !== `#${key}`) history.replaceState(null, '', `#${key}`);
    S.lastUserText = renderTranscript(items);
    S.ctx = null;
    S.ctxStale = true;
    $('#ctxList').innerHTML = '';
    $('#ctxSummary').textContent = '';
    if (!reconnect) { S.tokens = 0; meter(); }
    connect(key);
    contextChanged();
    const task = S.tasks.find(t => t.chat_key === key);
    const prev = S.activeTaskId;
    S.activeTaskId = task ? task.id : null;
    if (prev !== S.activeTaskId) {
      S.treeScope = 'task';
      S.attachments = [];
      renderAttachments();
      syncWorkspaceHeader(task || null);
      setTarget('');
      renderTree();
    } else {
      syncWorkspaceHeader(task || null);
    }
    renderTasks();
    renderSchedule();
    if (!reconnect) prompt_.focus();
  }
  async function newChat() {
    closeDreamStage();
    closeGraphStage();
    try {
      const { key } = await api('api/chats', { method: 'POST' });
      await openChat(key);
    } catch (e) { toast(e.message, true); }
  }
  $('#graphBtn').onclick = () => navigateFromSidebar(inGraphMode() ? closeGraphStage : openGraphStage);
  $('#graphBackChat').onclick = closeGraphStage;
  $('#graphToggleEditorBtn').onclick = () => setGraphEditorOpen($('#graphEditorForm').hidden);
  $('#graphNewBtn').onclick = startNewGraph;
  $('#graphRefreshBtn').onclick = () => { loadGraphs(); if (graphActiveName) loadGraphStatus(graphActiveName); };
  $('#graphList').addEventListener('click', e => {
    const row = e.target.closest('.dream-node-row');
    if (row?.dataset.graph) selectGraph(row.dataset.graph);
  });
  $('#graphViz').addEventListener('click', async e => {
    const runBtn = e.target.closest('[data-node-run]');
    if (runBtn && graphActiveName) {
      e.stopPropagation();
      const nid = runBtn.dataset.nodeRun;
      try {
        const res = await api(`api/graphs/${encodeURIComponent(graphActiveName)}/nodes/${encodeURIComponent(nid)}/run`, { method: 'POST' });
        toast(res.already_running ? `“${nid}” already running — rerun queued` : `Triggered “${nid}” (1 cycle)`);
        await refreshTasks();
        await loadGraphStatus(graphActiveName);
      } catch (err) { toast(err.message, true); }
      return;
    }
    const togBtn = e.target.closest('[data-node-toggle]');
    if (togBtn && graphActiveName) {
      e.stopPropagation();
      const nid = togBtn.dataset.nodeToggle;
      const nextEnabled = togBtn.dataset.nodeEnabled !== '1';
      try {
        graphLiveStatus = await api(`api/graphs/${encodeURIComponent(graphActiveName)}/nodes/${encodeURIComponent(nid)}/toggle`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: nextEnabled }),
        });
        toast(`“${nid}” ${nextEnabled ? 'enabled' : 'paused'} (graph.yaml updated)`);
        await refreshTasks();
        const g = await api(`api/graphs/${encodeURIComponent(graphActiveName)}`);
        graphDraft.yaml = g.content; graphDraft.parsed = g.parsed;
        renderGraphViz(g.parsed);
        renderGraphFileTabs();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const node = e.target.closest('[data-node-id]');
    if (!node) return;
    if (!$('#graphEditorForm').hidden && node.dataset.openPrompt) {
      const pf = node.dataset.openPrompt;
      stashGraphEditorBuffer();
      if (!(pf in graphDraft.prompts)) graphDraft.prompts[pf] = '';
      graphActiveFile = pf;
      renderGraphFileTabs();
      $('#graphContentInput').focus();
      return;
    }
    if (node.dataset.taskId) {
      const t = (S.tasks || []).find(x => x.id === node.dataset.taskId);
      if (t) openChat(t.chat_key);
    }
  });
  $('#graphFileTabs').addEventListener('click', e => {
    const btn = e.target.closest('[data-gfile]');
    if (!btn) return;
    stashGraphEditorBuffer();
    graphActiveFile = btn.dataset.gfile;
    renderGraphFileTabs();
  });
  $('#graphEditorForm').onsubmit = async e => {
    e.preventDefault();
    stashGraphEditorBuffer();
    const name = $('#graphNameInput').value.trim();
    $('#graphStatusMsg').textContent = 'Validating & saving…';
    try {
      const saved = await api(`api/graphs/${encodeURIComponent(name)}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content: graphDraft.yaml, prompts: graphDraft.prompts }),
      });
      graphActiveName = saved.name;
      graphDraft = { yaml: saved.content, prompts: { ...(saved.prompts || {}) }, parsed: saved.parsed };
      await loadGraphs();
      await refreshTasks();
      await loadGraphStatus(saved.name);
      renderGraphViz(saved.parsed);
      renderGraphFileTabs();
      $('#graphSyncBtn').hidden = true;
      $('#graphDeleteBtn').hidden = false;
      $('#graphStatusMsg').textContent = `Applied ${saved.folder}/graph.yaml (${saved.parsed.nodes.length} live nodes).`;
      toast(`Graph “${saved.name}” applied live`);
    } catch (err) {
      $('#graphStatusMsg').textContent = `Validation error: ${err.message}`;
      toast(err.message, true);
    }
  };
  $('#graphSyncBtn').onclick = async () => {
    const name = $('#graphNameInput').value.trim() || graphActiveName;
    if (!name) return;
    $('#graphStatusMsg').textContent = 'Syncing nodes to Breezeman tasks…';
    try {
      const res = await api(`api/graphs/${encodeURIComponent(name)}/sync`, { method: 'POST' });
      await refreshTasks();
      const created = res.synced.filter(s => s.created).length;
      const updated = res.synced.length - created;
      $('#graphStatusMsg').textContent = `Synced ${res.synced.length} task(s) (${created} created, ${updated} updated).`;
      toast(`Synced “${res.graph}”: ${res.synced.length} scheduled task(s) ready`);
    } catch (err) {
      $('#graphStatusMsg').textContent = err.message;
      toast(err.message, true);
    }
  };
  $('#graphDeleteBtn').onclick = async () => {
    const name = $('#graphNameInput').value.trim();
    if (!name || !confirm(`Delete graph folder graphs/${name}/?`)) return;
    try {
      await api(`api/graphs/${encodeURIComponent(name)}`, { method: 'DELETE' });
      graphActiveName = '';
      await loadGraphs();
      if (S.graphs?.length) selectGraph(S.graphs[0].name);
      else startNewGraph();
      toast(`Deleted graph “${name}”`);
    } catch (err) { toast(err.message, true); }
  };
  $('#dreamBtn').onclick = () => navigateFromSidebar($('#dreamStage').hidden ? openDreamStage : closeDreamStage);
  window.addEventListener('hashchange', () => {
    const key = decodeURIComponent(location.hash.slice(1));
    if (key && key !== S.key) openChat(key);
  });

  // ---------------------------------------------------------------- theme (light / dark)
  const THEME_KEY = 'breezeman-theme';
  function resolveTheme() {
    const cur = document.documentElement.dataset.theme;
    if (cur === 'dark' || cur === 'light') return cur;
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === 'dark' || saved === 'light') return saved;
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  function applyTheme(theme, persist = false) {
    const mode = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.dataset.theme = mode;
    if (persist) {
      try { localStorage.setItem(THEME_KEY, mode); } catch {}
    }
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', mode === 'dark' ? '#0f1714' : '#FDFEFD');
    const btn = $('#themeToggle');
    if (btn) {
      const next = mode === 'dark' ? 'light' : 'dark';
      btn.textContent = mode === 'dark' ? '☀' : '☾';
      btn.title = `Switch to ${next} theme`;
      btn.setAttribute('aria-label', `Switch to ${next} theme`);
      btn.setAttribute('aria-pressed', String(mode === 'dark'));
    }
  }
  const themeBtn = $('#themeToggle');
  if (themeBtn) {
    themeBtn.onclick = () => {
      const next = resolveTheme() === 'dark' ? 'light' : 'dark';
      applyTheme(next, true);
    };
  }
  window.addEventListener('storage', e => {
    if (e.key === THEME_KEY && (e.newValue === 'dark' || e.newValue === 'light')) {
      applyTheme(e.newValue, false);
    }
  });
  applyTheme(resolveTheme(), false);

  // ---------------------------------------------------------------- start
  setTarget('');
  renderTree();
  loadModels();
  health();
  setInterval(health, 30000);
  refreshTasks();
  loadDream();
  const initial = decodeURIComponent(location.hash.slice(1)) || localStorage.getItem('breezeman-chat');
  if (initial) openChat(initial); else newChat();
})();
