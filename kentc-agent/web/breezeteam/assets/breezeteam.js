/* BreezeTeam 3-pane workspace: Rooms & Folder Tree | Group Chat + Cross-Check | Render (HTML/MD) & Context Inspector */
(() => {
  'use strict';

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmtTime = ts => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
  const fmtSize = n => (n == null ? '' : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);

  const PROVIDER_SHORT = {
    antigravity_cli: 'AGY',
    codex_cli: 'CODEX',
    openai: 'LOCAL',
    qwen38: 'QWEN',
    openrouter: 'OR',
    chatgpt: 'GPT',
  };
  const PERM_SHORT = { read_only: 'RO', workspace_write: 'EDIT', full_auto: 'AUTO' };

  // ---------------------------------------------------------------- Auth & API
  const params = new URLSearchParams(location.search);
  let token = params.get('token') || sessionStorage.getItem('kentc-breezeteam-token') || '';
  if (params.get('token')) {
    sessionStorage.setItem('kentc-breezeteam-token', token);
    history.replaceState(null, '', location.pathname + location.hash);
  }
  async function api(path, opts = {}, retried = false) {
    const headers = new Headers(opts.headers || {});
    if (token) headers.set('x-api-token', token);
    const res = await fetch(path, { ...opts, headers });
    if (res.status === 401 && !retried) {
      const entered = prompt('BreezeTeam API token');
      if (entered) {
        token = entered;
        sessionStorage.setItem('kentc-breezeteam-token', token);
        return api(path, opts, true);
      }
    }
    const body = res.headers.get('content-type')?.includes('json') ? await res.json() : await res.text();
    if (!res.ok) throw new Error(typeof body === 'object' ? (body.detail || res.statusText) : (body || res.statusText));
    return body;
  }

  let toastTimer = null;
  function toast(msg, err = false) {
    const el = $('#toast');
    el.textContent = msg;
    el.className = `toast show${err ? ' err' : ''}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.className = 'toast'; }, err ? 4500 : 2400);
  }

  // ---------------------------------------------------------------- Safe Markdown renderer (supports tables, headings, code, blockquotes, lists)
  function inlineMd(line) {
    const codes = [];
    let s = line.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return `\u0000C${codes.length - 1}\u0000`; });
    s = s
      .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, '$1<em>$2</em>')
      .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
      .replace(/(?<![A-Za-z0-9_.-])(@[a-zA-Z][a-zA-Z0-9_-]{0,31})\b/g, '<code>$1</code>');
    return s.replace(/\u0000C(\d+)\u0000/g, (_, i) => `<code>${codes[Number(i)]}</code>`);
  }

  function renderMd(raw) {
    const lines = esc(raw || '').replace(/\r\n/g, '\n').split('\n');
    const out = [];
    let i = 0;
    const isTableRule = l => /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/.test(l);
    const parseCells = l => l.trim().replace(/^\||\|$/g, '').split('|').map(c => inlineMd(c.trim()));

    while (i < lines.length) {
      const l = lines[i];
      if (/^\s*```/.test(l)) {
        const buf = [];
        i++;
        while (i < lines.length && !/^\s*```/.test(lines[i])) { buf.push(lines[i]); i++; }
        if (i < lines.length) i++;
        out.push(`<pre><code>${buf.join('\n')}</code></pre>`);
        continue;
      }
      const hm = l.match(/^(#{1,4})\s+(.*)$/);
      if (hm) {
        const lvl = hm[1].length;
        out.push(`<h${lvl}>${inlineMd(hm[2])}</h${lvl}>`);
        i++;
        continue;
      }
      if (l.includes('|') && i + 1 < lines.length && isTableRule(lines[i + 1])) {
        const hdr = parseCells(l);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
          rows.push(parseCells(lines[i]));
          i++;
        }
        out.push(
          `<table><thead><tr>${hdr.map(c => `<th>${c}</th>`).join('')}</tr></thead>`
          + `<tbody>${rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>`
        );
        continue;
      }
      if (/^\s*&gt;\s?/.test(l)) {
        const q = [];
        while (i < lines.length && /^\s*&gt;\s?/.test(lines[i])) {
          q.push(inlineMd(lines[i].replace(/^\s*&gt;\s?/, '')));
          i++;
        }
        out.push(`<blockquote>${q.join('<br>')}</blockquote>`);
        continue;
      }
      if (/^\s*([-*+]|\d+[.)])\s+/.test(l)) {
        const ordered = /^\s*\d+[.)]\s+/.test(l);
        const items = [];
        while (i < lines.length && /^\s*([-*+]|\d+[.)])\s+/.test(lines[i])) {
          items.push(`<li>${inlineMd(lines[i].replace(/^\s*([-*+]|\d+[.)])\s+/, ''))}</li>`);
          i++;
        }
        out.push(ordered ? `<ol>${items.join('')}</ol>` : `<ul>${items.join('')}</ul>`);
        continue;
      }
      if (!l.trim()) { i++; continue; }
      const para = [];
      while (
        i < lines.length && lines[i].trim()
        && !/^\s*```/.test(lines[i]) && !/^#{1,4}\s+/.test(lines[i])
        && !/^\s*([-*+]|\d+[.)])\s+/.test(lines[i]) && !/^\s*&gt;\s?/.test(lines[i])
      ) {
        para.push(inlineMd(lines[i]));
        i++;
      }
      out.push(`<p>${para.join('<br>')}</p>`);
    }
    return out.join('');
  }

  // Extract clickable .html/.htm/.md workspace file paths referenced in messages
  const FILE_REF_RE = /(?:^|[\s`("'])((?:\.breezeteam\/[A-Za-z0-9_./-]+\.md)|(?:[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*\.(?:html?|md|markdown)))(?=$|[\s`)"',:;!?])/g;
  function extractFileRefs(text) {
    const found = [];
    const seen = new Set();
    let m;
    FILE_REF_RE.lastIndex = 0;
    while ((m = FILE_REF_RE.exec(text || '')) !== null) {
      const p = m[1].replace(/^\.\//, '');
      if (p.startsWith('http://') || p.startsWith('https://')) continue;
      if (!seen.has(p)) { seen.add(p); found.push(p); }
    }
    return found.slice(0, 6);
  }

  // ---------------------------------------------------------------- State
  const S = {
    team: { name: 'BreezeTeam', max_relay_depth: 3 },
    workspace: '',
    workspaceName: '',
    members: [],
    providers: [],
    rooms: [],
    activeRoom: { id: 'main', name: 'Main Group Chat', folder: '.' },
    messages: [],
    treeScope: 'room',
    openDirs: new Set(),
    treeCache: {},
    activeFilePath: '',
    activeFile: null,
    renderMode: 'render', // render | raw
    rightTab: 'render',   // render | context | team-config
    ctxTarget: 'group',   // group | <member_id>
    ctxData: null,
    teamConfigData: null,
    tcSkillFilter: '',
    crossCheckMode: false,
    editingMemberId: null,
    ws: null,
  };

  const memberById = id => S.members.find(m => m.id === id) || null;

  // ---------------------------------------------------------------- Theme sync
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
    if (persist) { try { localStorage.setItem(THEME_KEY, mode); } catch {} }
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', mode === 'dark' ? '#121514' : '#F5EFE6');
    const btn = $('#themeToggle');
    if (btn) {
      const next = mode === 'dark' ? 'light' : 'dark';
      btn.textContent = mode === 'dark' ? '☀' : '☾';
      btn.title = `Switch to ${next} theme`;
      btn.setAttribute('aria-label', `Switch to ${next} theme`);
      btn.setAttribute('aria-pressed', String(mode === 'dark'));
    }
  }
  $('#themeToggle').onclick = () => applyTheme(resolveTheme() === 'dark' ? 'light' : 'dark', true);
  window.addEventListener('storage', e => {
    if (e.key === THEME_KEY && (e.newValue === 'dark' || e.newValue === 'light')) applyTheme(e.newValue, false);
  });
  applyTheme(resolveTheme(), false);

  // ---------------------------------------------------------------- Panel folding & resizing
  function togglePanel(side) {
    const shell = $('#shell');
    const panel = side === 'left' ? $('#leftPanel') : $('#rightPanel');
    const btn = side === 'left' ? $('#leftFold') : $('#rightFold');
    const closed = panel.classList.toggle('closed');
    shell.classList.toggle(`${side}-closed`, closed);
    if (side === 'left') btn.textContent = closed ? '»' : '«';
    else btn.textContent = closed ? '«' : '»';
  }
  $('#leftFold').onclick = () => togglePanel('left');
  $('#rightFold').onclick = () => togglePanel('right');
  $('#leftRailLabel').onclick = () => togglePanel('left');
  $('#rightRailLabel').onclick = () => togglePanel('right');

  function bindResizer(el, cssVar, minPx, maxPx, fromRight) {
    el.addEventListener('mousedown', e => {
      e.preventDefault();
      $('#shell').classList.add('resizing');
      const onMove = ev => {
        const px = fromRight ? (window.innerWidth - ev.clientX) : ev.clientX;
        const clamped = Math.max(minPx, Math.min(maxPx, px));
        document.documentElement.style.setProperty(cssVar, `${clamped}px`);
      };
      const onUp = () => {
        $('#shell').classList.remove('resizing');
        window.removeEventListener('mousemove', onMove);
        window.removeEventListener('mouseup', onUp);
      };
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
    });
    el.addEventListener('dblclick', () => {
      document.documentElement.style.removeProperty(cssVar);
    });
  }
  bindResizer($('#leftResizer'), '--left', 220, 520, false);
  bindResizer($('#rightResizer'), '--right', 300, 820, true);

  // ---------------------------------------------------------------- Header & Rooms
  function renderHeader() {
    $('#teamName').textContent = S.team.name || 'BreezeTeam';
    $('#wsBadge').textContent = S.workspaceName || S.workspace || 'workspace';
    $('#wsBadge').title = S.workspace;
    $('#relayPill').textContent = `Relay ≤ ${S.team.max_relay_depth ?? 3}`;
    $('#memberCount').textContent = String(S.members.length);
    $('#activeRoomName').textContent = S.activeRoom?.name || 'Main Group Chat';
    $('#activeRoomFolder').textContent = S.activeRoom?.folder || '.';
    $('#stopAllBtn').hidden = !S.members.some(m => m.busy);
  }

  function renderRooms() {
    const list = $('#roomList');
    list.innerHTML = S.rooms.map(r => {
      const active = r.id === S.activeRoom?.id;
      const del = S.rooms.length > 1
        ? `<button class="room-del" type="button" data-del-room="${esc(r.id)}" title="Delete room">✕</button>`
        : '';
      return `<div class="room-row${active ? ' active' : ''}" data-select-room="${esc(r.id)}">
        <div class="room-row-info">
          <strong>${esc(r.name)}</strong>
          <small>${esc(r.folder || '.')}</small>
        </div>
        ${del}
      </div>`;
    }).join('');
  }

  $('#newRoomBtn').onclick = () => {
    const f = $('#roomForm');
    f.hidden = !f.hidden;
    if (!f.hidden) $('#roomNameInput').focus();
  };
  $('#roomCancelBtn').onclick = () => { $('#roomForm').hidden = true; };
  $('#roomForm').onsubmit = async e => {
    e.preventDefault();
    const name = $('#roomNameInput').value.trim();
    const folder = $('#roomFolderInput').value.trim();
    if (!name) return;
    try {
      const res = await api('api/rooms', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ name, folder }),
      });
      S.rooms = res.rooms || S.rooms;
      S.activeRoom = res.active_room || res.room;
      S.messages = Array.isArray(res.messages) ? res.messages : [];
      $('#roomNameInput').value = '';
      $('#roomFolderInput').value = '';
      $('#roomForm').hidden = true;
      renderAll();
      await refreshTree();
      if (S.rightTab === 'context') loadContext();
      if (S.rightTab === 'team-config') loadTeamConfig();
      toast(`Created room “${S.activeRoom.name}” (${S.activeRoom.folder})`);
    } catch (err) { toast(err.message, true); }
  };
  $('#roomList').addEventListener('click', async e => {
    const delBtn = e.target.closest('[data-del-room]');
    if (delBtn) {
      e.stopPropagation();
      const rid = delBtn.dataset.delRoom;
      if (!confirm(`Remove group-chat room “${rid}”? (Files on disk stay untouched.)`)) return;
      try {
        const res = await api(`api/rooms/${encodeURIComponent(rid)}`, { method: 'DELETE' });
        S.rooms = res.rooms;
        S.activeRoom = res.active_room;
        if (Array.isArray(res.messages)) S.messages = res.messages;
        renderAll();
        await refreshTree();
        if (S.rightTab === 'context') loadContext();
        if (S.rightTab === 'team-config') loadTeamConfig();
      } catch (err) { toast(err.message, true); }
      return;
    }
    const row = e.target.closest('[data-select-room]');
    if (!row) return;
    const rid = row.dataset.selectRoom;
    if (rid === S.activeRoom?.id) return;
    try {
      const res = await api(`api/rooms/${encodeURIComponent(rid)}/select`, { method: 'POST' });
      S.rooms = res.rooms;
      S.activeRoom = res.active_room;
      if (Array.isArray(res.messages)) S.messages = res.messages;
      S.openDirs.clear();
      renderAll();
      await refreshTree();
      if (S.rightTab === 'context') loadContext();
      if (S.rightTab === 'team-config') loadTeamConfig();
    } catch (err) { toast(err.message, true); }
  });

  // ---------------------------------------------------------------- Folder Tree (Room | Root)
  function setTreeScope(scope) {
    S.treeScope = scope === 'root' ? 'root' : 'room';
    $$('#treeScopeGroup .seg-btn').forEach(b => {
      const on = b.dataset.scope === S.treeScope;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', String(on));
    });
    S.openDirs.clear();
    refreshTree();
  }
  $('#treeScopeGroup').addEventListener('click', e => {
    const btn = e.target.closest('[data-scope]');
    if (btn) setTreeScope(btn.dataset.scope);
  });
  $('#treeRefreshBtn').onclick = () => refreshTree();

  async function fetchDir(rel = '') {
    const qs = new URLSearchParams({
      scope: S.treeScope,
      room: S.activeRoom?.id || '',
      path: rel,
    });
    const data = await api(`api/tree?${qs}`);
    S.treeCache[rel] = data.entries || [];
    if (!rel) $('#treeBaseLabel').textContent = data.base === '.' ? `${S.workspaceName || '.'}/` : `${data.base}/`;
    return S.treeCache[rel];
  }

  function renderTreeNodes(rel = '') {
    const entries = S.treeCache[rel] || [];
    if (!entries.length && !rel) {
      return '<div class="tree-empty">Folder is empty. Ask an agent to save an .html or .md output here.</div>';
    }
    return entries.map(e => {
      if (e.dir) {
        const open = S.openDirs.has(e.path);
        const kids = open ? `<div class="tchildren">${renderTreeNodes(e.path)}</div>` : '';
        return `<div class="tnode dir${open ? ' open' : ''}" data-dir-path="${esc(e.path)}" title="${esc(e.ws_path)}">
          <span class="chev">▸</span>
          <span class="fbadge dir">📁</span>
          <span class="fnm">${esc(e.name)}</span>
        </div>${kids}`;
      }
      const active = e.ws_path === S.activeFilePath;
      const tag = e.kind === 'html' ? 'HTML' : (e.kind === 'markdown' ? 'MD' : (e.name.split('.').pop() || 'TXT').slice(0, 4).toUpperCase());
      return `<div class="tnode file${active ? ' active' : ''}" data-file-path="${esc(e.ws_path)}" title="${esc(e.ws_path)}">
        <span class="chev"></span>
        <span class="fbadge ${esc(e.kind)}">${esc(tag)}</span>
        <span class="fnm">${esc(e.name)}</span>
        <span class="fsz">${fmtSize(e.size)}</span>
      </div>`;
    }).join('');
  }

  async function refreshTree() {
    S.treeCache = {};
    try {
      await fetchDir('');
      for (const p of [...S.openDirs]) {
        try { await fetchDir(p); } catch { S.openDirs.delete(p); }
      }
      $('#fileTree').innerHTML = renderTreeNodes('');
    } catch (err) {
      $('#fileTree').innerHTML = `<div class="tree-empty">${esc(err.message)}</div>`;
    }
  }

  $('#fileTree').addEventListener('click', async e => {
    const dirNode = e.target.closest('[data-dir-path]');
    if (dirNode) {
      const p = dirNode.dataset.dirPath;
      if (S.openDirs.has(p)) {
        S.openDirs.delete(p);
      } else {
        S.openDirs.add(p);
        if (!S.treeCache[p]) await fetchDir(p);
      }
      $('#fileTree').innerHTML = renderTreeNodes('');
      return;
    }
    const fileNode = e.target.closest('[data-file-path]');
    if (fileNode) openFileInRender(fileNode.dataset.filePath);
  });

  // ---------------------------------------------------------------- Right Panel: Tabs + Render (HTML / MD with Raw | Render switch)
  function switchRightTab(tab) {
    S.rightTab = (tab === 'context' || tab === 'team-config') ? tab : 'render';
    if ($('#rightPanel').classList.contains('closed')) togglePanel('right');
    $$('[data-right-tab]').forEach(b => {
      const on = b.dataset.rightTab === S.rightTab;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', String(on));
    });
    $('#renderTab').hidden = S.rightTab !== 'render';
    $('#contextTab').hidden = S.rightTab !== 'context';
    $('#teamConfigTab').hidden = S.rightTab !== 'team-config';
    if (S.rightTab === 'context') loadContext();
    if (S.rightTab === 'team-config') loadTeamConfig();
  }
  $$('[data-right-tab]').forEach(b => { b.onclick = () => switchRightTab(b.dataset.rightTab); });

  function setRenderMode(mode) {
    S.renderMode = mode === 'raw' ? 'raw' : 'render';
    $$('#renderModeGroup .seg-btn').forEach(b => {
      const on = b.dataset.renderMode === S.renderMode;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', String(on));
    });
    paintActiveFile();
  }
  $('#renderModeGroup').addEventListener('click', e => {
    const btn = e.target.closest('[data-render-mode]');
    if (btn) setRenderMode(btn.dataset.renderMode);
  });
  $('#renderReloadBtn').onclick = () => { if (S.activeFilePath) openFileInRender(S.activeFilePath); };

  async function openFileInRender(wsRelPath, scope = 'root') {
    if (!wsRelPath) return;
    switchRightTab('render');
    try {
      const qs = new URLSearchParams({ path: wsRelPath, scope, room: S.activeRoom?.id || '' });
      const file = await api(`api/file?${qs}`);
      S.activeFilePath = file.path;
      S.activeFile = file;
      // Default to Render for HTML/Markdown
      S.renderMode = (file.kind === 'html' || file.kind === 'markdown') ? 'render' : 'raw';
      $('#renderBar').hidden = false;
      $('#renderPath').textContent = file.path;
      $('#renderPath').title = file.path;
      $('#renderSize').textContent = `${fmtSize(file.size)}${file.truncated ? ' (truncated at 512 KB)' : ''}`;
      const supportsToggle = file.kind === 'html' || file.kind === 'markdown';
      $('#renderModeGroup').hidden = !supportsToggle;
      setRenderMode(S.renderMode);
      $('#fileTree').innerHTML = renderTreeNodes('');
    } catch (err) {
      toast(err.message, true);
    }
  }

  function paintActiveFile() {
    const stage = $('#renderStage');
    const f = S.activeFile;
    if (!f) return;
    stage.classList.remove('iframe-mode');
    if (f.kind === 'binary') {
      stage.innerHTML = `<div class="empty-card"><strong>Binary file</strong><code>${esc(f.path)}</code> (${fmtSize(f.size)}) cannot be previewed as text.</div>`;
      return;
    }
    if (f.kind === 'html' && S.renderMode === 'render') {
      stage.classList.add('iframe-mode');
      stage.innerHTML = '';
      const iframe = document.createElement('iframe');
      iframe.className = 'render-frame';
      iframe.setAttribute('sandbox', 'allow-scripts');
      iframe.srcdoc = f.text || '';
      stage.appendChild(iframe);
      return;
    }
    if (f.kind === 'markdown' && S.renderMode === 'render') {
      stage.innerHTML = `<article class="md-card md-render">${renderMd(f.text || '')}</article>`;
      return;
    }
    stage.innerHTML = `<pre class="raw-pre"><code>${esc(f.text || '')}</code></pre>`;
  }

  // ---------------------------------------------------------------- Right Panel: Context Inspector (Group Chat + AGY + Codex + Local)
  async function loadContext() {
    try {
      S.ctxData = await api('api/context');
      renderContextPanel();
    } catch (err) {
      $('#ctxStage').innerHTML = `<div class="empty-card">${esc(err.message)}</div>`;
    }
  }
  $('#ctxRefreshBtn').onclick = () => loadContext();

  function renderContextPanel() {
    const data = S.ctxData;
    if (!data) return;
    const pills = [
      `<button class="ctx-pill${S.ctxTarget === 'group' ? ' active' : ''}" type="button" data-ctx-target="group">Group Chat</button>`,
      ...(data.members || []).map(m =>
        `<button class="ctx-pill${S.ctxTarget === m.id ? ' active' : ''}" type="button" data-ctx-target="${esc(m.id)}">@${esc(m.id)} · ${PROVIDER_SHORT[m.provider] || esc(m.provider)}</button>`
      ),
    ];
    $('#ctxTargetPills').innerHTML = pills.join('');

    const stage = $('#ctxStage');
    if (S.ctxTarget === 'group') {
      const g = data.group_context || {};
      const ptrs = (g.message_files || []).map(f => `
        <button class="ptr-row" type="button" data-open-file="${esc(f.path)}">
          <div class="ptr-row-main">
            <strong>${esc(f.id)} · ${esc(f.sender_name)}${f.provider ? ` (${PROVIDER_SHORT[f.provider] || esc(f.provider)})` : ''}</strong>
            <small>${esc(f.preview || '')}</small>
          </div>
          <span class="caption mono">${f.chars} ch →</span>
        </button>
      `).join('');

      stage.innerHTML = `
        <div class="ctx-card">
          <div class="ctx-card-head">
            <strong>Shared Group Chat Context</strong>
            <button class="btn secondary xs" type="button" data-open-file="${esc(g.chat_index_path || '')}">Open chat_index.md</button>
          </div>
          <dl class="ctx-kv">
            <dt>Room</dt><dd>${esc(data.room?.name || '')} (${esc(data.room?.folder || '.')})</dd>
            <dt>Messages</dt><dd>${g.total_messages || 0} total · inline budget ${g.shared_budget_chars || 10000} chars</dd>
            <dt>Index</dt><dd>${esc(g.chat_index_path || '')}</dd>
          </dl>
        </div>
        <div class="ctx-card">
          <div class="ctx-card-head"><strong>Saved Message Pointer Files</strong><span class="caption mono">click to render verbatim</span></div>
          <div class="ptr-list">${ptrs || '<div class="caption">No saved agent/user message pointers yet.</div>'}</div>
        </div>
        <details class="ctx-details">
          <summary><span>chat_index.md</span><span class="caption mono">${(g.chat_index_text || '').length} chars</span></summary>
          <pre>${esc(g.chat_index_text || '(empty)')}</pre>
        </details>
      `;
      return;
    }

    const m = (data.members || []).find(x => x.id === S.ctxTarget);
    if (!m) { S.ctxTarget = 'group'; renderContextPanel(); return; }

    let nativeHtml = '';
    if (m.native_session) {
      const ns = m.native_session;
      const turns = (ns.recent_turns || []).map(t => `[${t.role}] (${t.chars} chars)\n${t.preview}`).join('\n\n');
      nativeHtml = `
        <div class="ctx-card">
          <div class="ctx-card-head"><strong>Local kentc-agent Session Journal</strong><span class="caption mono">${ns.messages_count || 0} messages</span></div>
          <dl class="ctx-kv">
            <dt>Journal</dt><dd>${esc(ns.session_file || '')}</dd>
            <dt>Checkpoint</dt><dd>${ns.checkpoint ? `${ns.checkpoint.length} chars` : 'none'}</dd>
          </dl>
        </div>
        ${ns.checkpoint ? `<details class="ctx-details"><summary><span>Compaction Checkpoint</span></summary><pre>${esc(ns.checkpoint)}</pre></details>` : ''}
        <details class="ctx-details" open>
          <summary><span>Recent Session Turns (${(ns.recent_turns || []).length})</span></summary>
          <pre>${esc(turns || '(empty journal)')}</pre>
        </details>
      `;
    }

    stage.innerHTML = `
      <div class="ctx-card">
        <div class="ctx-card-head">
          <div style="display:flex;align-items:center;gap:6px">
            <strong>${esc(m.name)}</strong>
            <span class="pbadge ${esc(m.provider)}">${PROVIDER_SHORT[m.provider] || esc(m.provider)}</span>
            <span class="permbadge ${esc(m.permission)}">${PERM_SHORT[m.permission] || esc(m.permission)}</span>
          </div>
          <button class="btn secondary xs" type="button" data-ctx-reset="${esc(m.id)}">Reset Session</button>
        </div>
        <dl class="ctx-kv">
          <dt>Model</dt><dd>${esc(m.model || 'default')}</dd>
          <dt>Persona</dt><dd>${esc(m.persona || '(none)')}</dd>
          <dt>Native skills</dt><dd>${(m.skills && m.skills.length) ? esc(m.skills.join(', ')) : '(none)'}</dd>
          <dt>Session ID</dt><dd>${esc(m.session_id || '(fresh — starts on next turn)')}</dd>
          <dt>Room folder</dt><dd>${esc(m.room_folder || '.')}</dd>
          <dt>Last turn</dt><dd>${m.last_prompt_ts ? fmtTime(m.last_prompt_ts) : 'not run yet'}</dd>
        </dl>
      </div>
      <details class="ctx-details" open>
        <summary><span>Last Turn Prompt Sent to @${esc(m.id)}</span><span class="caption mono">${(m.last_prompt || '').length} chars</span></summary>
        <pre>${esc(m.last_prompt || '(no turn dispatched to this member yet)')}</pre>
      </details>
      <details class="ctx-details">
        <summary><span>System Instructions</span><span class="caption mono">${(m.system_instructions || '').length} chars</span></summary>
        <pre>${esc(m.system_instructions || '')}</pre>
      </details>
      ${nativeHtml}
    `;
  }

  $('#ctxTargetPills').addEventListener('click', e => {
    const btn = e.target.closest('[data-ctx-target]');
    if (!btn) return;
    S.ctxTarget = btn.dataset.ctxTarget;
    renderContextPanel();
  });
  $('#ctxStage').addEventListener('click', async e => {
    const fBtn = e.target.closest('[data-open-file]');
    if (fBtn && fBtn.dataset.openFile) { openFileInRender(fBtn.dataset.openFile, 'root'); return; }
    const rBtn = e.target.closest('[data-ctx-reset]');
    if (rBtn) {
      try {
        await api(`api/members/${encodeURIComponent(rBtn.dataset.ctxReset)}/reset`, { method: 'POST' });
        toast(`Reset session for @${rBtn.dataset.ctxReset}`);
        loadContext();
      } catch (err) { toast(err.message, true); }
    }
  });

  // ---------------------------------------------------------------- Right Panel: Per-Room Team Config (Native Skills & Personas)
  async function loadTeamConfig() {
    try {
      const qs = new URLSearchParams({ room: S.activeRoom?.id || '' });
      S.teamConfigData = await api(`api/team-config?${qs}`);
      renderTeamConfigPanel();
    } catch (err) {
      $('#teamConfigStage').innerHTML = `<div class="empty-card">${esc(err.message)}</div>`;
    }
  }
  $('#tcRefreshBtn').onclick = () => loadTeamConfig();
  $('#tcSkillFilter').oninput = e => {
    S.tcSkillFilter = (e.target.value || '').trim().toLowerCase();
    renderTeamConfigPanel();
  };

  function renderTeamConfigPanel() {
    const data = S.teamConfigData;
    if (!data) return;
    const room = data.room || S.activeRoom || { id: 'main', name: 'Main Group Chat' };
    const skills = data.catalog?.skills || [];
    const personas = data.catalog?.personas || [];
    const personaById = Object.fromEntries(personas.map(p => [p.id, p]));

    $('#tcRoomLabel').textContent = `Room: ${room.name || room.id}`;
    $('#tcCatalogCount').textContent = `${personas.length} personas · ${skills.length} skills`;

    const q = S.tcSkillFilter;
    const filteredSkills = q
      ? skills.filter(s => s.name.toLowerCase().includes(q) || (s.description || '').toLowerCase().includes(q))
      : skills;

    const members = data.members || [];
    if (!members.length) {
      $('#teamConfigStage').innerHTML = '<div class="empty-card">No team members configured yet.</div>';
      return;
    }

    $('#teamConfigStage').innerHTML = members.map(m => {
      const selectedSkills = new Set(m.skills || []);
      const curPersona = m.persona || '';
      const personaInfo = curPersona ? personaById[curPersona] : null;
      const summaryParts = [];
      if (curPersona) summaryParts.push(curPersona);
      if (selectedSkills.size) summaryParts.push(`${selectedSkills.size} skill${selectedSkills.size > 1 ? 's' : ''}`);
      const summaryText = summaryParts.length ? summaryParts.join(' · ') : 'default';

      const personaOpts = [
        `<option value=""${!curPersona ? ' selected' : ''}>None (default role only)</option>`,
        ...personas.map(p => `<option value="${esc(p.id)}"${curPersona === p.id ? ' selected' : ''}>${esc(p.label)}</option>`),
      ].join('');

      const skillChips = filteredSkills.length
        ? filteredSkills.map(s => {
            const on = selectedSkills.has(s.name);
            return `<button class="tc-skill-chip${on ? ' selected' : ''}" type="button" data-tc-skill="${esc(s.name)}" data-tc-member="${esc(m.id)}" aria-pressed="${on}" title="${esc(s.description || s.name)}">${on ? '✓ ' : ''}${esc(s.name)}</button>`;
          }).join('')
        : `<div class="tc-empty">${skills.length ? 'No skills match filter.' : 'No native skills found in kentc-agent/skills/.'}</div>`;

      return `<div class="tc-card${m.enabled ? '' : ' disabled'}" data-tc-card="${esc(m.id)}">
        <div class="tc-card-head">
          <div class="tc-card-id">
            <i class="mdot" style="background:${esc(m.color)}"></i>
            <strong>${esc(m.name)}</strong>
            <span class="caption mono">@${esc(m.id)}</span>
            <span class="pbadge ${esc(m.provider)}">${PROVIDER_SHORT[m.provider] || esc(m.provider)}</span>
          </div>
          <span class="tc-summary-pill${summaryParts.length ? ' active' : ''}">${esc(summaryText)}</span>
        </div>

        <div class="tc-block">
          <div class="tc-block-head">
            <span class="tc-label">Persona</span>
          </div>
          <select class="input tc-persona-sel" data-tc-persona="${esc(m.id)}" aria-label="Persona for @${esc(m.id)}">
            ${personaOpts}
          </select>
          ${personaInfo && personaInfo.summary ? `<div class="tc-persona-desc">${esc(personaInfo.summary)}</div>` : ''}
        </div>

        <div class="tc-block">
          <div class="tc-block-head">
            <span class="tc-label">Native Skills (${selectedSkills.size} selected)</span>
            ${selectedSkills.size ? `<button class="tc-clear-btn" type="button" data-tc-clear-skills="${esc(m.id)}">Clear</button>` : ''}
          </div>
          <div class="tc-skill-grid">${skillChips}</div>
        </div>
      </div>`;
    }).join('');
  }

  async function saveMemberRoomConfig(memberId, patch) {
    const rid = S.teamConfigData?.room?.id || S.activeRoom?.id || 'main';
    try {
      const updated = await api(`api/team-config/${encodeURIComponent(memberId)}`, {
        method: 'PUT',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ room_id: rid, ...patch }),
      });
      S.teamConfigData = updated;
      renderTeamConfigPanel();
      if (S.rightTab === 'context') loadContext();
      toast(`Updated @${memberId} for room “${updated.room?.name || rid}”`);
    } catch (err) {
      toast(err.message, true);
      loadTeamConfig();
    }
  }

  $('#teamConfigStage').addEventListener('change', e => {
    const sel = e.target.closest('[data-tc-persona]');
    if (!sel) return;
    saveMemberRoomConfig(sel.dataset.tcPersona, { persona: sel.value });
  });
  $('#teamConfigStage').addEventListener('click', e => {
    const clearBtn = e.target.closest('[data-tc-clear-skills]');
    if (clearBtn) {
      saveMemberRoomConfig(clearBtn.dataset.tcClearSkills, { skills: [] });
      return;
    }
    const chip = e.target.closest('[data-tc-skill]');
    if (!chip) return;
    const mid = chip.dataset.tcMember;
    const skill = chip.dataset.tcSkill;
    const m = (S.teamConfigData?.members || []).find(x => x.id === mid);
    if (!m) return;
    const cur = Array.isArray(m.skills) ? [...m.skills] : [];
    const idx = cur.indexOf(skill);
    if (idx >= 0) cur.splice(idx, 1); else cur.push(skill);
    saveMemberRoomConfig(mid, { skills: cur });
  });

  // ---------------------------------------------------------------- Roster & Group Chat
  function renderRoster() {
    $('#rosterStrip').innerHTML = S.members.map(m => {
      const stopBtn = m.busy
        ? `<button class="member-stop-mini" type="button" data-stop-member="${esc(m.id)}" title="Stop @${esc(m.id)}">■</button>`
        : '';
      return `<div class="member-pill${m.busy ? ' busy' : ''}${m.enabled ? '' : ' disabled'}" data-mention="${esc(m.id)}" title="${esc(m.role || m.name)} (${esc(m.provider)} · ${esc(m.permission)})">
        <i class="mdot" style="background:${esc(m.color)}"></i>
        <span>@${esc(m.id)}</span>
        <span class="pbadge ${esc(m.provider)}">${PROVIDER_SHORT[m.provider] || esc(m.provider)}</span>
        <span class="permbadge ${esc(m.permission)}">${PERM_SHORT[m.permission] || ''}</span>
        ${stopBtn}
      </div>`;
    }).join('');

    const enabled = S.members.filter(m => m.enabled);
    $('#mentionBar').innerHTML = `<button class="mention-chip" type="button" data-insert-mention="all">@all</button>` +
      enabled.map(m => `<button class="mention-chip" type="button" data-insert-mention="${esc(m.id)}">@${esc(m.id)}</button>`).join('');

    const opts = enabled.map(m => `<option value="${esc(m.id)}">@${esc(m.id)} · ${PROVIDER_SHORT[m.provider] || m.provider}</option>`).join('');
    const prevA = $('#ccMemberA').value;
    const prevB = $('#ccMemberB').value;
    $('#ccMemberA').innerHTML = opts;
    $('#ccMemberB').innerHTML = opts;
    if (enabled.some(m => m.id === prevA)) $('#ccMemberA').value = prevA;
    else if (enabled[0]) $('#ccMemberA').value = enabled[0].id;
    if (enabled.some(m => m.id === prevB) && prevB !== $('#ccMemberA').value) $('#ccMemberB').value = prevB;
    else {
      const other = enabled.find(m => m.id !== $('#ccMemberA').value);
      if (other) $('#ccMemberB').value = other.id;
    }
  }

  function insertMention(handle) {
    const inp = $('#chatInput');
    const prefix = inp.value && !/\s$/.test(inp.value) ? ' ' : '';
    inp.value = `${inp.value}${prefix}@${handle} `;
    inp.focus();
  }
  $('#rosterStrip').addEventListener('click', async e => {
    const stopBtn = e.target.closest('[data-stop-member]');
    if (stopBtn) {
      e.stopPropagation();
      try {
        await api(`api/members/${encodeURIComponent(stopBtn.dataset.stopMember)}/stop`, { method: 'POST' });
        toast(`Stop requested for @${stopBtn.dataset.stopMember}`);
      } catch (err) { toast(err.message, true); }
      return;
    }
    const pill = e.target.closest('[data-mention]');
    if (pill) insertMention(pill.dataset.mention);
  });
  $('#mentionBar').addEventListener('click', e => {
    const chip = e.target.closest('[data-insert-mention]');
    if (chip) insertMention(chip.dataset.insertMention);
  });

  function renderChat(scrollBottom = true) {
    const feed = $('#chatFeed');
    if (!S.messages.length) {
      feed.innerHTML = `<div class="empty-card">
        <strong>${esc(S.activeRoom?.name || S.team.name)} · Group Chat</strong>
        Mention <code>@agy</code>, <code>@codex</code>, <code>@local</code>, or toggle <b>⇄ Cross-Check</b> to run alternating review loops.
        Ask any agent to output an <code>.html</code> or <code>.md</code> file and click it to preview on the right!
      </div>`;
      return;
    }
    feed.innerHTML = S.messages.map(m => {
      const cls = ['cmsg', m.sender_type, m.status === 'streaming' ? 'streaming' : '', m.status === 'error' ? 'error' : ''].filter(Boolean).join(' ');
      const style = m.color ? ` style="--member-color:${esc(m.color)}"` : '';
      const pBadge = m.provider ? `<span class="pbadge ${esc(m.provider)}">${PROVIDER_SHORT[m.provider] || esc(m.provider)}</span>` : '';
      const permBadge = m.permission ? `<span class="permbadge ${esc(m.permission)}">${PERM_SHORT[m.permission] || esc(m.permission)}</span>` : '';
      const relay = m.relay_depth > 0 ? `<span class="relay-tag">↳ turn ${m.relay_depth + 1}</span>` : '';
      const verdictMatch = m.sender_type === 'agent' ? (m.text || '').match(/^\s*(?:[-*]\s*)?(?:\*\*)?VERDICT(?:\*\*)?\s*:\s*(?:\*\*)?(APPROVE|REVISE)(?:\*\*)?\b/gim) : null;
      const lastVerdict = verdictMatch ? verdictMatch[verdictMatch.length - 1].toUpperCase() : '';
      const verdictTag = lastVerdict.includes('APPROVE')
        ? '<span class="verdict-tag approve">✓ APPROVE</span>'
        : (lastVerdict.includes('REVISE') ? '<span class="verdict-tag revise">↻ REVISE</span>' : '');
      const rid = S.activeRoom?.id || 'main';
      const fullPtr = (m.sender_type === 'agent' && m.status === 'done' && m.id)
        ? `<button class="msg-full-btn" type="button" data-open-file=".breezeteam/rooms/${esc(rid)}/messages/${esc(m.id)}.md" title="Open verbatim message artifact in Render panel">Full .md</button>`
        : '';
      const toolsHtml = (m.tools && m.tools.length)
        ? `<div class="cmsg-tools">${m.tools.map(t => `<span class="tool-tag ${esc(t.status || '')}" title="${esc(t.args || t.preview || '')}">${esc(t.name)}${t.args ? ` · ${esc(t.args.slice(0, 36))}` : ''}</span>`).join('')}</div>`
        : '';
      const fileRefs = m.sender_type !== 'system' ? extractFileRefs(m.text) : [];
      const filesHtml = fileRefs.length
        ? `<div class="cmsg-files">${fileRefs.map(p => `<button class="file-chip${/\.html?$/i.test(p) ? ' html' : ''}" type="button" data-open-file="${esc(p)}" title="Render ${esc(p)} in right panel">📄 ${esc(p)}</button>`).join('')}</div>`
        : '';

      return `<div class="${cls}" data-msg-id="${esc(m.id)}"${style}>
        <div class="cmsg-head">
          <strong>${esc(m.sender_name)}</strong>
          ${m.sender_type === 'agent' ? `<span class="caption mono">@${esc(m.sender_id)}</span>` : ''}
          ${pBadge}${permBadge}${relay}${verdictTag}${fullPtr}
          <span class="cmsg-time">${fmtTime(m.ts)}</span>
        </div>
        ${toolsHtml}
        <div class="cmsg-body">${renderMd(m.text || (m.status === 'streaming' ? '…' : ''))}</div>
        ${filesHtml}
      </div>`;
    }).join('');
    if (scrollBottom) feed.scrollTop = feed.scrollHeight;
  }

  $('#chatFeed').addEventListener('click', e => {
    const fBtn = e.target.closest('[data-open-file]');
    if (!fBtn) return;
    const p = fBtn.dataset.openFile;
    // Try active room scope first if path isn't already workspace-anchored; fallback to root in backend
    const scope = p.startsWith('.breezeteam/') ? 'root' : S.treeScope;
    openFileInRender(p, scope);
  });

  // ---------------------------------------------------------------- Composer & Cross-Check
  function setCrossCheckMode(on) {
    S.crossCheckMode = !!on;
    $('#ccToggleBtn').setAttribute('aria-pressed', String(S.crossCheckMode));
    $('#ccBar').hidden = !S.crossCheckMode;
    $('#sendBtn').textContent = S.crossCheckMode ? '⇄ Run Cross-Check' : 'Send ↵';
    $('#chatInput').placeholder = S.crossCheckMode
      ? 'Describe the task for Member A to do and Member B to cross-check (loops until VERDICT: APPROVE)…'
      : 'Message the team… e.g. @codex build report.html then @agy review it';
  }
  $('#ccToggleBtn').onclick = () => setCrossCheckMode(!S.crossCheckMode);

  async function sendChatMessage() {
    const inp = $('#chatInput');
    const text = inp.value.trim();
    if (!text) return;
    inp.value = '';
    try {
      if (S.crossCheckMode) {
        const memberA = $('#ccMemberA').value;
        const memberB = $('#ccMemberB').value;
        const maxTurns = Number($('#ccMaxTurns').value) || 4;
        if (!memberA || !memberB || memberA === memberB) throw new Error('Pick two distinct members for Cross-Check.');
        await api('api/crosscheck', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ prompt: text, member_a: memberA, member_b: memberB, max_turns: maxTurns }),
        });
        toast(`Cross-Check started: @${memberA} ⇄ @${memberB}`);
      } else {
        await api('api/chat', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ text }),
        });
      }
    } catch (err) {
      inp.value = text;
      toast(err.message, true);
    }
  }
  $('#chatForm').onsubmit = e => { e.preventDefault(); sendChatMessage(); };
  $('#chatInput').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendChatMessage(); }
  });
  $('#stopAllBtn').onclick = async () => {
    try { await api('api/chat/stop', { method: 'POST' }); toast('Stop signal sent'); }
    catch (err) { toast(err.message, true); }
  };
  $('#clearChatBtn').onclick = async () => {
    if (!S.messages.length || !confirm('Clear group chat history?')) return;
    try {
      await api('api/chat', { method: 'DELETE' });
      S.messages = [];
      renderChat(false);
      if (S.rightTab === 'context') loadContext();
    } catch (err) { toast(err.message, true); }
  };

  // ---------------------------------------------------------------- Team & Providers Config Modal
  async function loadProviders() {
    try {
      S.providers = await api('api/providers');
      $('#providerGrid').innerHTML = S.providers.map(p => `<div class="prov-card">
        <div class="prov-card-top">
          <span>${esc(p.label)}</span>
          <span class="prov-status ${p.available ? 'ok' : 'no'}">${p.available ? 'READY' : 'SETUP'}</span>
        </div>
        <div class="caption mono">${esc(p.detail || '')}</div>
      </div>`).join('');
    } catch (err) { toast(err.message, true); }
  }
  function updateProviderFormVisibility() {
    const prov = $('#mProvider').value;
    const isCli = prov === 'antigravity_cli' || prov === 'codex_cli';
    $('#mCliFields').hidden = !isCli;
    $('#mNativeFields').hidden = isCli || prov === 'chatgpt';
    $('#mQwenFields').hidden = prov !== 'qwen38';
  }
  $('#mProvider').onchange = updateProviderFormVisibility;

  function renderConfigMembers() {
    $('#configMemberList').innerHTML = S.members.map(m => `<button class="mcard${m.id === S.editingMemberId ? ' active' : ''}" type="button" data-edit-member="${esc(m.id)}">
      <div class="mcard-top">
        <i class="assignee-dot" style="background:${esc(m.color)}"></i>
        <span>${esc(m.name)}</span>
        <span class="caption mono">@${esc(m.id)}</span>
      </div>
      <div class="mcard-meta">
        <span class="pbadge ${esc(m.provider)}">${PROVIDER_SHORT[m.provider] || esc(m.provider)}</span>
        <span class="permbadge ${esc(m.permission)}">${esc(m.permission)}</span>
        ${m.enabled ? '' : '<span class="caption mono">disabled</span>'}
      </div>
    </button>`).join('');
  }
  function loadMemberIntoForm(memberId = null) {
    S.editingMemberId = memberId;
    const m = memberId ? memberById(memberId) : null;
    $('#memberFormHeading').textContent = m ? `EDIT @${m.id}` : 'NEW TEAM MEMBER';
    $('#memberFormMode').textContent = m ? (m.has_session ? 'session active' : 'fresh session') : '';
    $('#mId').value = m ? m.id : '';
    $('#mId').disabled = !!m;
    $('#mName').value = m ? m.name : '';
    $('#mRole').value = m ? m.role : '';
    $('#mProvider').value = m ? m.provider : 'antigravity_cli';
    $('#mPermission').value = m ? m.permission : 'full_auto';
    $('#mModel').value = m && !m.model.endsWith('-default') ? m.model : '';
    $('#mEffort').value = m ? (m.reasoning_effort || '') : '';
    $('#mBaseUrl').value = m && m.provider === 'openai' ? (m.base_url || '') : '';
    $('#mApiKeyEnv').value = m ? (m.api_key_env || '') : '';
    $('#mCliBin').value = m ? (m.cli_bin || '') : '';
    $('#mColor').value = m ? (m.color || '#1d8a68') : '#1d8a68';
    $('#mQwenBackend').value = m ? (m.qwen_backend || 'coordinator') : 'coordinator';
    $('#mQwenCtx').value = m ? (m.qwen_context_window || 60000) : 60000;
    $('#mPrompt').value = m ? (m.system_prompt || '') : '';
    $('#mEnabled').checked = m ? !!m.enabled : true;
    $('#mDeleteBtn').hidden = !m;
    $('#mResetSessionBtn').hidden = !m;
    updateProviderFormVisibility();
    renderConfigMembers();
  }

  $('#configBtn').onclick = async () => {
    $('#cfgTeamName').value = S.team.name || 'BreezeTeam';
    $('#cfgRelayDepth').value = S.team.max_relay_depth ?? 3;
    loadMemberIntoForm(S.members[0]?.id || null);
    $('#configModal').showModal();
    await loadProviders();
  };
  $('#refreshProvidersBtn').onclick = loadProviders;
  $('#addMemberNewBtn').onclick = () => loadMemberIntoForm(null);
  $('#configMemberList').addEventListener('click', e => {
    const btn = e.target.closest('[data-edit-member]');
    if (btn) loadMemberIntoForm(btn.dataset.editMember);
  });
  $('#teamSettingsForm').onsubmit = async e => {
    e.preventDefault();
    try {
      S.team = await api('api/settings', {
        method: 'PUT',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ name: $('#cfgTeamName').value.trim(), max_relay_depth: Number($('#cfgRelayDepth').value) }),
      });
      renderHeader();
      toast('Team settings saved');
    } catch (err) { toast(err.message, true); }
  };
  $('#reloadTeamBtn').onclick = async () => {
    try {
      S.members = await api('api/members/reload', { method: 'POST' });
      renderAll();
      loadMemberIntoForm(S.members[0]?.id || null);
      toast('Reloaded team.yaml');
    } catch (err) { toast(err.message, true); }
  };
  $('#memberForm').onsubmit = async e => {
    e.preventDefault();
    const id = ($('#mId').value || '').trim().toLowerCase();
    const payload = {
      id,
      name: $('#mName').value.trim(),
      role: $('#mRole').value.trim(),
      provider: $('#mProvider').value,
      permission: $('#mPermission').value,
      model: $('#mModel').value.trim(),
      reasoning_effort: $('#mEffort').value,
      base_url: $('#mBaseUrl').value.trim(),
      api_key_env: $('#mApiKeyEnv').value.trim(),
      cli_bin: $('#mCliBin').value.trim(),
      color: $('#mColor').value,
      qwen_backend: $('#mQwenBackend').value,
      qwen_context_window: Number($('#mQwenCtx').value) || 60000,
      system_prompt: $('#mPrompt').value.trim(),
      enabled: $('#mEnabled').checked,
    };
    try {
      const saved = S.editingMemberId
        ? await api(`api/members/${encodeURIComponent(S.editingMemberId)}`, { method: 'PUT', headers: { 'content-type': 'application/json' }, body: JSON.stringify(payload) })
        : await api('api/members', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(payload) });
      const idx = S.members.findIndex(m => m.id === saved.id);
      if (idx >= 0) S.members[idx] = saved; else S.members.push(saved);
      renderAll();
      loadMemberIntoForm(saved.id);
      toast(`Saved @${saved.id}`);
    } catch (err) { toast(err.message, true); }
  };
  $('#mResetSessionBtn').onclick = async () => {
    if (!S.editingMemberId) return;
    try {
      const saved = await api(`api/members/${encodeURIComponent(S.editingMemberId)}/reset`, { method: 'POST' });
      const idx = S.members.findIndex(m => m.id === saved.id);
      if (idx >= 0) S.members[idx] = saved;
      loadMemberIntoForm(saved.id);
      toast(`Reset session for @${saved.id}`);
    } catch (err) { toast(err.message, true); }
  };
  $('#mDeleteBtn').onclick = async () => {
    const mid = S.editingMemberId;
    if (!mid || !confirm(`Remove @${mid}?`)) return;
    try {
      await api(`api/members/${encodeURIComponent(mid)}`, { method: 'DELETE' });
      S.members = S.members.filter(m => m.id !== mid);
      renderAll();
      loadMemberIntoForm(S.members[0]?.id || null);
      toast(`Removed @${mid}`);
    } catch (err) { toast(err.message, true); }
  };
  $$('[data-close-modal]').forEach(btn => { btn.onclick = () => $(`#${btn.dataset.closeModal}`).close(); });

  // ---------------------------------------------------------------- WebSocket live hub
  function upsertLocalMessage(msg) {
    const idx = S.messages.findIndex(m => m.id === msg.id);
    if (idx >= 0) S.messages[idx] = msg; else S.messages.push(msg);
    renderChat(true);
    if (msg.status === 'done') {
      refreshTree();
      if (S.rightTab === 'context') loadContext();
    }
  }
  function renderAll() {
    renderHeader();
    renderRooms();
    renderRoster();
    renderChat(true);
  }
  function setConn(ok, label) {
    const pill = $('#connPill');
    pill.className = `conn-pill ${ok ? 'ok' : 'bad'}`;
    pill.querySelector('span').textContent = label;
  }

  function connectWS() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const qs = token ? `?token=${encodeURIComponent(token)}` : '';
    const ws = new WebSocket(`${proto}//${location.host}${location.pathname.replace(/\/$/, '')}/ws${qs}`);
    S.ws = ws;
    ws.onopen = () => setConn(true, 'live');
    ws.onclose = () => { setConn(false, 'reconnecting…'); setTimeout(connectWS, 2000); };
    ws.onmessage = ev => {
      let data;
      try { data = JSON.parse(ev.data); } catch { return; }
      if (data.type === 'hello') {
        S.team = data.team || S.team;
        S.workspace = data.workspace || '';
        S.workspaceName = data.workspace_name || '';
        S.members = data.members || [];
        S.rooms = data.rooms || S.rooms;
        S.activeRoom = data.active_room || S.activeRoom;
        S.messages = data.messages || [];
        renderAll();
        refreshTree();
      } else if (data.type === 'message' && data.message) {
        if (!data.room_id || data.room_id === S.activeRoom?.id) upsertLocalMessage(data.message);
      } else if (data.type === 'delta') {
        if (data.room_id && data.room_id !== S.activeRoom?.id) return;
        const msg = S.messages.find(m => m.id === data.message_id);
        if (msg) {
          msg.text = (msg.text || '') + (data.text || '');
          const node = $(`[data-msg-id="${CSS.escape(msg.id)}"] .cmsg-body`);
          if (node) {
            node.innerHTML = renderMd(msg.text);
            const feed = $('#chatFeed');
            feed.scrollTop = feed.scrollHeight;
          } else {
            renderChat(true);
          }
        }
      } else if (data.type === 'tool') {
        if (data.room_id && data.room_id !== S.activeRoom?.id) return;
        const msg = S.messages.find(m => m.id === data.message_id);
        if (msg) { msg.tools = [...(msg.tools || []), data.tool]; renderChat(true); }
      } else if (data.type === 'member_state') {
        const m = memberById(data.member_id);
        if (m) { m.busy = !!data.busy; renderHeader(); renderRoster(); }
      } else if (data.type === 'rooms_updated') {
        S.rooms = data.rooms || S.rooms;
        S.activeRoom = data.active_room || S.activeRoom;
        if (Array.isArray(data.messages)) S.messages = data.messages;
        if (Array.isArray(data.members)) S.members = data.members;
        renderAll();
        refreshTree();
        if (S.rightTab === 'context') loadContext();
        if (S.rightTab === 'team-config') loadTeamConfig();
      } else if (data.type === 'team_config_updated') {
        if (!data.room_id || data.room_id === S.activeRoom?.id) {
          if (data.team_config) {
            S.teamConfigData = data.team_config;
            if (S.rightTab === 'team-config') renderTeamConfigPanel();
          } else if (S.rightTab === 'team-config') {
            loadTeamConfig();
          }
        }
      } else if (data.type === 'roster_updated') {
        S.members = data.members || [];
        renderAll();
        if ($('#configModal').open) renderConfigMembers();
        if (S.rightTab === 'context') loadContext();
        if (S.rightTab === 'team-config') loadTeamConfig();
      } else if (data.type === 'context_updated') {
        if ((!data.room_id || data.room_id === S.activeRoom?.id) && S.rightTab === 'context') loadContext();
      } else if (data.type === 'settings_updated') {
        S.team = data.team || S.team;
        renderHeader();
      } else if (data.type === 'chat_cleared') {
        if (data.room_id && data.room_id !== S.activeRoom?.id) return;
        S.messages = [];
        renderChat(false);
        if (S.rightTab === 'context') loadContext();
      } else if (data.type === 'error') {
        toast(data.message || 'Error', true);
      }
    };
  }

  connectWS();
})();
