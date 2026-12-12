"""
aicommunity_webapp_ui.py
------------------------
Telegram Mini App + Web Dashboard для мониторинга и управления дебатами
Antigravity (MODEL=0) <-> Claude Code Pro (MODEL=1) внутри Кристины (`/aicommunity`).
"""

COUNCIL_MINIAPP_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>Antigravity ↔ Claude | AI Council</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg: #0b0f19;
      --panel: #131a2a;
      --panel2: #0e1524;
      --border: #23304d;
      --text: #e6edff;
      --muted: #8ea0c8;
      --agy: #38bdf8;
      --claude: #c084fc;
      --ok: #34d399;
      --warn: #fbbf24;
      --danger: #f87171;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      padding: 14px 14px calc(24px + env(safe-area-inset-bottom));
    }
    .wrap { max-width: 1120px; margin: 0 auto; }
    header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 10px; padding-bottom: 12px; border-bottom: 1px solid var(--border);
    }
    h1 { font-size: 1.12rem; margin: 0; line-height: 1.3; }
    .sub { color: var(--muted); font-size: 0.8rem; margin-top: 3px; }
    .badges { display: flex; gap: 6px; flex-wrap: wrap; }
    .pill {
      padding: 4px 10px; border-radius: 999px; font-size: 0.74rem;
      background: var(--panel); border: 1px solid var(--border); white-space: nowrap;
    }
    .pill.ok { border-color: rgba(52,211,153,.45); color: #a7f3d0; }
    .pill.cloud { border-color: rgba(56,189,248,.45); color: #bae6fd; }
    .grid { display: grid; grid-template-columns: 330px 1fr; gap: 14px; margin-top: 14px; }
    @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
    .card {
      background: var(--panel); border: 1px solid var(--border);
      border-radius: 14px; padding: 14px; margin-bottom: 12px;
    }
    .card h2 {
      margin: 0 0 10px; font-size: 0.94rem; display: flex;
      justify-content: space-between; align-items: center; gap: 8px;
    }
    textarea, input, select {
      width: 100%; border-radius: 10px; border: 1px solid var(--border);
      background: #0c1220; color: var(--text); padding: 9px 10px;
      font-family: inherit; font-size: 0.88rem; outline: none;
    }
    textarea { min-height: 78px; resize: vertical; }
    textarea:focus, input:focus, select:focus { border-color: var(--agy); }
    .cfg-row { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
    .cfg-lbl { font-size: 0.73rem; color: var(--muted); margin-bottom: 3px; display: block; }
    .btn {
      padding: 9px 13px; border-radius: 10px; border: none;
      background: linear-gradient(135deg, #2563eb, #7c3aed); color: #fff;
      font-weight: 600; font-size: 0.86rem; cursor: pointer; text-align: center;
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      text-decoration: none;
    }
    .btn.full { width: 100%; margin-top: 10px; }
    .btn.sec { background: #1c263d; border: 1px solid var(--border); font-weight: 500; }
    .btn.warn { background: rgba(251,191,36,.16); color: #fde68a; border: 1px solid rgba(251,191,36,.4); }
    .btn.danger { background: rgba(248,113,113,.16); color: #fecaca; border: 1px solid rgba(248,113,113,.4); }
    .btn:disabled { opacity: 0.5; cursor: default; }
    .sess-list { max-height: 280px; overflow-y: auto; display: flex; flex-direction: column; gap: 7px; }
    .sess-item {
      padding: 9px 11px; border-radius: 10px; border: 1px solid var(--border);
      background: var(--panel2); cursor: pointer; transition: border-color .15s;
    }
    .sess-item.active { border-color: var(--agy); background: #132038; }
    .sess-top { display: flex; justify-content: space-between; font-size: 0.75rem; color: var(--muted); }
    .sess-goal { margin-top: 4px; font-size: 0.84rem; line-height: 1.35; }
    .ctrl-bar {
      background: #10192d; border: 1px solid var(--border); border-radius: 12px;
      padding: 10px; margin-bottom: 12px; display: flex; flex-direction: column; gap: 8px;
    }
    .ctrl-actions { display: flex; gap: 7px; flex-wrap: wrap; }
    .steer-box { display: flex; gap: 7px; }
    .steer-box input { flex: 1; }
    .turn {
      border: 1px solid var(--border); border-radius: 12px; padding: 13px;
      margin-bottom: 12px; background: var(--panel2);
    }
    .turn.antigravity { border-left: 4px solid var(--agy); }
    .turn.claude { border-left: 4px solid var(--claude); }
    .turn-head {
      display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px;
      font-size: 0.79rem; color: var(--muted); margin-bottom: 8px;
    }
    .agent-tag { font-weight: 700; color: var(--text); }
    .turn.antigravity .agent-tag { color: var(--agy); }
    .turn.claude .agent-tag { color: var(--claude); }
    .sec-title { font-size: 0.77rem; font-weight: 700; color: var(--muted); text-transform: uppercase; margin: 10px 0 4px; }
    .prose {
      white-space: pre-wrap; word-break: break-word; font-size: 0.88rem;
      line-height: 1.48; margin: 0;
    }
    .issue-list { margin: 4px 0 0; padding-left: 18px; font-size: 0.84rem; line-height: 1.42; color: #fcd34d; }
    .crit {
      background: #141e33; padding: 8px 10px; border-radius: 8px; margin-top: 6px; font-size: 0.81rem;
    }
    .crit-top { display: flex; justify-content: space-between; font-weight: 600; margin-bottom: 3px; }
    .bar-wrap { height: 5px; background: #0a0f1c; border-radius: 4px; overflow: hidden; margin: 4px 0 5px; }
    .bar-fill { height: 100%; background: linear-gradient(90deg, var(--agy), var(--ok)); }
    .file-chip {
      display: inline-block; padding: 3px 8px; margin: 2px 4px 2px 0; border-radius: 6px;
      background: #17233b; font-family: monospace; font-size: 0.78rem; color: #93c5fd;
    }
    .toast {
      position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%);
      background: #1e293b; border: 1px solid var(--agy); color: #fff;
      padding: 8px 16px; border-radius: 999px; font-size: 0.82rem; z-index: 999;
      display: none; box-shadow: 0 8px 24px rgba(0,0,0,.45);
    }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>🪐 Antigravity ↔ 🧠 Claude Code</h1>
        <div class="sub">Совет двух ИИ внутри Кристины • 5-критериальная взаимная проверка</div>
      </div>
      <div class="badges" id="statusBadges">
        <span class="pill">Загрузка...</span>
      </div>
    </header>

    <div class="grid">
      <div>
        <div class="card">
          <h2>🚀 Новая задача совету</h2>
          <textarea id="goalInput" placeholder="Опиши задачу: архитектура, новый проект, скрипт, рефакторинг или исследование..."></textarea>
          <div class="cfg-row">
            <div>
              <label class="cfg-lbl">Порог согласия (%)</label>
              <input type="number" id="cfgThreshold" min="50" max="98" step="1" value="85" onchange="saveConfig()" />
            </div>
            <div>
              <label class="cfg-lbl">Макс. раундов</label>
              <input type="number" id="cfgMaxTurns" min="2" max="24" step="1" value="8" onchange="saveConfig()" />
            </div>
            <div>
              <label class="cfg-lbl">Кто начинает</label>
              <select id="cfgFirst" onchange="saveConfig()">
                <option value="0">🪐 Antigravity</option>
                <option value="1">🧠 Claude</option>
              </select>
            </div>
            <div>
              <label class="cfg-lbl">Режим запуска</label>
              <select id="cfgMode" onchange="saveConfig()">
                <option value="auto">⚡ Гибрид (ПК → Облако)</option>
                <option value="local">💻 Только ПК (Claude CLI)</option>
                <option value="cloud">☁️ Облако (Render)</option>
              </select>
            </div>
          </div>
          <button class="btn full" id="btnStart" onclick="startSession()">⚡ Запустить Antigravity ↔ Claude</button>
        </div>

        <div class="card">
          <h2>📜 Сессии <button class="btn sec" style="padding:4px 9px;font-size:0.75rem;" onclick="refreshAll()">↻</button></h2>
          <div class="sess-list" id="sessionList">
            <div class="sub">Сессий пока нет.</div>
          </div>
        </div>
      </div>

      <div>
        <div class="card">
          <h2 id="detailTitle">Полный лог дебатов и оценки по 5 критериям</h2>
          <div id="activeControls"></div>
          <div id="turnStream">
            <div class="sub">Выбери сессию слева или отправь задачу Кристине в чате (например: «дай задачу антигравити и клоду: ...»).</div>
          </div>
        </div>
      </div>
    </div>
  </div>
  <div class="toast" id="toastBox"></div>

  <script>
    const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
    if (tg) { tg.ready(); tg.expand(); }

    const params = new URLSearchParams(location.search);
    const urlToken = params.get('token') || '';
    let selectedSid = params.get('sid') || null;
    let configLoaded = false;

    function apiHeaders() {
      const h = { 'Content-Type': 'application/json' };
      if (tg && tg.initData) h['X-Telegram-Init-Data'] = tg.initData;
      if (urlToken) h['X-Council-Token'] = urlToken;
      return h;
    }

    function apiUrl(path) {
      if (!urlToken) return path;
      const sep = path.includes('?') ? '&' : '?';
      return path + sep + 'token=' + encodeURIComponent(urlToken);
    }

    function showToast(msg) {
      const el = document.getElementById('toastBox');
      el.textContent = msg;
      el.style.display = 'block';
      setTimeout(() => { el.style.display = 'none'; }, 2800);
    }

    function esc(s) {
      return String(s || '').replace(/[&<>"']/g, m => ({
        '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
      }[m]));
    }

    async function refreshStatus() {
      const r = await fetch(apiUrl('/api/aicommunity/status'), { headers: apiHeaders() });
      if (!r.ok) {
        document.getElementById('statusBadges').innerHTML = '<span class="pill">🔒 Открой Mini App из кнопки в Кристине</span>';
        return;
      }
      const d = await r.json();
      const w = d.worker;
      const workerPill = w && w.online
        ? `<span class="pill ok">💻 ПК Онлайн (${esc(w.hostname)} • Claude CLI)</span>`
        : `<span class="pill cloud">☁️ Облако Render (${esc(d.cloud_claude_backend)})</span>`;
      document.getElementById('statusBadges').innerHTML = `
        ${workerPill}
        <span class="pill">🪐 AGY: <b>${d.antigravity_ready ? 'OK' : 'CFG'}</b></span>
        <span class="pill">🧠 Claude: <b>${d.claude_ready ? 'OK' : 'CFG'}</b></span>
      `;
      if (!configLoaded && d.config) {
        document.getElementById('cfgThreshold').value = Math.round((d.config.threshold || 0.85) * 100);
        document.getElementById('cfgMaxTurns').value = d.config.max_turns || 8;
        document.getElementById('cfgFirst').value = String(d.config.starting_model_idx || 0);
        document.getElementById('cfgMode').value = d.config.exec_mode || 'auto';
        configLoaded = true;
      }
    }

    async function saveConfig() {
      const body = {
        threshold: parseFloat(document.getElementById('cfgThreshold').value || '85') / 100.0,
        max_turns: parseInt(document.getElementById('cfgMaxTurns').value || '8', 10),
        starting_model_idx: parseInt(document.getElementById('cfgFirst').value || '0', 10),
        exec_mode: document.getElementById('cfgMode').value || 'auto'
      };
      const r = await fetch(apiUrl('/api/aicommunity/config'), {
        method: 'POST', headers: apiHeaders(), body: JSON.stringify(body)
      });
      if (r.ok) showToast('⚙️ Настройки сохранены');
    }

    async function refreshSessions() {
      const r = await fetch(apiUrl('/api/aicommunity/sessions'), { headers: apiHeaders() });
      if (!r.ok) return;
      const list = await r.json();
      const box = document.getElementById('sessionList');
      if (!list.length) {
        box.innerHTML = '<div class="sub">Сессий пока нет.</div>';
        return;
      }
      if (!selectedSid) selectedSid = list[0].id;
      else if (selectedSid.length === 8) {
        const found = list.find(x => x.id.startsWith(selectedSid) || x.short_id === selectedSid);
        if (found) selectedSid = found.id;
      }
      box.innerHTML = list.map(s => {
        const avg = s.avg_satisfaction != null ? (s.avg_satisfaction * 100).toFixed(1) + '%' : '—';
        const activeCls = s.id === selectedSid ? 'active' : '';
        return `<div class="sess-item ${activeCls}" onclick="selectSession('${esc(s.id)}')">
          <div class="sess-top">
            <span>#${esc(s.short_id)} • <b>${esc(s.status.toUpperCase())}</b></span>
            <span>Avg: <b>${avg}</b></span>
          </div>
          <div class="sess-goal">${esc(s.goal_prompt.slice(0, 115))}</div>
        </div>`;
      }).join('');
      if (selectedSid) await loadDetail(selectedSid);
    }

    function selectSession(id) {
      selectedSid = id;
      refreshSessions();
    }

    async function loadDetail(id) {
      const r = await fetch(apiUrl('/api/aicommunity/sessions/' + encodeURIComponent(id)), { headers: apiHeaders() });
      if (!r.ok) return;
      const data = await r.json();
      const s = data.session;
      const turns = data.turns || [];
      const avg = s.avg_satisfaction != null ? (s.avg_satisfaction * 100).toFixed(1) + '%' : 'ожидание';
      document.getElementById('detailTitle').innerHTML =
        `<span>#${esc(s.short_id)} [${esc(s.status.toUpperCase())}] • Avg: ${avg}</span>` +
        `<span style="font-size:0.75rem;color:var(--muted);">${esc(s.exec_owner || s.exec_target)}</span>`;

      const isActive = ['queued', 'debating', 'synthesizing', 'implementing'].includes(s.status);
      const ctrlBox = document.getElementById('activeControls');
      let ctrlHtml = '';
      if (isActive) {
        ctrlHtml += `<div class="ctrl-bar">
          <div class="steer-box">
            <input type="text" id="steerInput" placeholder="Направить спор на ходу (доп. условие агентам)..." />
            <button class="btn sec" onclick="sendSteer('${esc(s.id)}')">🧭 Направить</button>
          </div>
          <div class="ctrl-actions">
            ${s.status === 'debating' ? `<button class="btn warn" onclick="forceImpl('${esc(s.id)}')">⚡ Сразу к финалке</button>` : ''}
            <button class="btn danger" onclick="stopSess('${esc(s.id)}')">🛑 Стоп</button>
          </div>
        </div>`;
      } else if (s.has_artifact_zip) {
        const zipHref = apiUrl('/api/aicommunity/sessions/' + encodeURIComponent(s.id) + '/zip');
        ctrlHtml += `<div class="ctrl-bar"><div class="ctrl-actions">
          <a class="btn" href="${zipHref}" target="_blank">📦 Скачать ZIP созданных файлов</a>
        </div></div>`;
      }
      ctrlBox.innerHTML = ctrlHtml;

      const stream = document.getElementById('turnStream');
      let goalBanner = `<div style="padding:10px 12px;background:#0f172a;border-radius:10px;border:1px solid var(--border);margin-bottom:12px;font-size:0.86rem;">
        <b>🎯 Задача:</b> ${esc(s.goal_prompt)}
        ${s.target_workspace ? `<div class="sub" style="margin-top:4px;">📂 Workspace: <code>${esc(s.target_workspace)}</code></div>` : ''}
        ${s.error_message ? `<div style="color:var(--danger);margin-top:6px;">❌ ${esc(s.error_message)}</div>` : ''}
      </div>`;

      if (!turns.length) {
        stream.innerHTML = goalBanner + `<div class="sub">⏳ Агент готовит Раунд #1 (${esc(s.status)})... обновление каждые 3 сек.</div>`;
        return;
      }

      const turnsHtml = turns.map(t => {
        const badge = t.agent_name === 'antigravity' ? '🪐 ANTIGRAVITY (MODEL=0)' : '🧠 CLAUDE CODE (MODEL=1)';
        const sat = t.normalized_satisfaction != null ? (t.normalized_satisfaction * 100).toFixed(1) + '%' : '—';
        const issues = (t.controversies || []).length
          ? `<div class="sec-title">⚡ Найденные проблемы и спорные места</div><ul class="issue-list">${t.controversies.map(i => `<li>${esc(i)}</li>`).join('')}</ul>`
          : '';
        const crits = (t.criteria_scores || []).length
          ? `<div class="sec-title">📏 Оценка по 5 критериям (Скор: ${sat})</div>` + t.criteria_scores.map(c => {
              const pct = Math.max(0, Math.min(100, (parseFloat(c.score_out_of_10 || 0) * 10)));
              return `<div class="crit">
                <div class="crit-top"><span>${esc(c.name)}</span><span>${Number(c.score_out_of_10 || 0).toFixed(1)} / 10</span></div>
                <div class="bar-wrap"><div class="bar-fill" style="width:${pct}%"></div></div>
                ${c.issues_and_controversies ? `<div style="color:#fde68a;">⚠️ ${esc(c.issues_and_controversies)}</div>` : ''}
                ${c.professional_advice ? `<div style="color:#a7f3d0;margin-top:2px;">🛠️ ${esc(c.professional_advice)}</div>` : ''}
              </div>`;
            }).join('')
          : '';
        const raw = t.raw_output || {};
        const propCrits = (raw.proposed_five_criteria || []).length
          ? `<div class="sec-title">📋 Предложенные 5 критериев</div><ul class="issue-list" style="color:#bae6fd;">${raw.proposed_five_criteria.map(c => `<li>${esc(c)}</li>`).join('')}</ul>`
          : '';
        const filesList = (raw.files_created_or_modified || []).length
          ? `<div class="sec-title">🗂️ Созданные / изменённые файлы</div><div>${raw.files_created_or_modified.map(f => `<span class="file-chip">${esc(f)}</span>`).join('')}</div>`
          : '';
        const howTo = raw.how_to_run_or_use
          ? `<div class="sec-title">🚀 Как запустить / использовать</div><p class="prose">${esc(raw.how_to_run_or_use)}</p>`
          : '';

        return `<div class="turn ${esc(t.agent_name)}">
          <div class="turn-head">
            <span class="agent-tag">${badge} • Раунд #${t.turn_number} (${esc(t.phase)})</span>
            <span>${esc(t.backend_label || '')} • ${t.duration_seconds || 0}s</span>
          </div>
          ${t.specialist_role ? `<div class="sub" style="margin-bottom:6px;">👤 ${esc(t.specialist_role)}</div>` : ''}
          ${issues}
          <div class="sec-title">💡 Решение / Архитектура</div>
          <p class="prose">${esc(t.what_do_i_think)}</p>
          ${propCrits}
          ${crits}
          ${filesList}
          ${howTo}
        </div>`;
      }).join('');

      stream.innerHTML = goalBanner + turnsHtml;
    }

    async function startSession() {
      const inp = document.getElementById('goalInput');
      const goal = inp.value.trim();
      if (!goal) { showToast('Введи описание задачи'); return; }
      const btn = document.getElementById('btnStart');
      btn.disabled = true;
      try {
        const r = await fetch(apiUrl('/api/aicommunity/sessions/start'), {
          method: 'POST', headers: apiHeaders(), body: JSON.stringify({ goal_prompt: goal })
        });
        const d = await r.json();
        if (r.ok && d.id) {
          inp.value = '';
          selectedSid = d.id;
          showToast('🚀 Сессия запущена!');
          await refreshSessions();
        } else {
          showToast('❌ ' + (d.detail || d.error || 'Не удалось запустить'));
        }
      } finally {
        btn.disabled = false;
      }
    }

    async function sendSteer(id) {
      const el = document.getElementById('steerInput');
      if (!el || !el.value.trim()) return;
      const note = el.value.trim();
      el.value = '';
      const r = await fetch(apiUrl('/api/aicommunity/sessions/' + encodeURIComponent(id) + '/steer'), {
        method: 'POST', headers: apiHeaders(), body: JSON.stringify({ note })
      });
      if (r.ok) { showToast('🧭 Указание добавлено в следующий раунд!'); loadDetail(id); }
    }

    async function forceImpl(id) {
      const r = await fetch(apiUrl('/api/aicommunity/sessions/' + encodeURIComponent(id) + '/force'), {
        method: 'POST', headers: apiHeaders()
      });
      if (r.ok) showToast('⚡ Переход к финальному ТЗ и реализации поставлен в очередь!');
    }

    async function stopSess(id) {
      const r = await fetch(apiUrl('/api/aicommunity/sessions/' + encodeURIComponent(id) + '/stop'), {
        method: 'POST', headers: apiHeaders()
      });
      if (r.ok) { showToast('🛑 Сессия остановлена'); refreshSessions(); }
    }

    async function refreshAll() {
      await refreshStatus();
      await refreshSessions();
    }

    refreshAll();
    setInterval(refreshAll, 3500);
  </script>
</body>
</html>
"""
