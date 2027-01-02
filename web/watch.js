// Busy Beaver Watcher: the browser stand-in for the device screen.
(() => {
  "use strict";
  const byId = (id) => document.getElementById(id);
  const screen = byId("screen"), rows = byId("rows"), detail = byId("detail");
  const caption = byId("caption"), moodLabel = byId("mood"), said = byId("said"), hint = byId("hint");
  const soundButton = byId("sound"), repeatButton = byId("repeat"), connectForm = byId("connect");
  const tally = byId("tally"), tellForm = byId("tell"), words = byId("words");
  const approvalBox = byId("approval"), approveButton = byId("approve"), denyButton = byId("deny");
  let approval = null, approvalTimer = null, focusOn = false;

  const MOODS = { idle: "Idle", working: "Working", waiting: "Needs you", finished: "Done", error: "Error", no_backend: "No backend" };
  const STATE_WORDS = { working: "Working", waiting: "Needs you", finished: "Done", error: "Error" };
  // Each agent's logo; one that is missing (Devin, for now) just leaves the name.
  const LOGOS = { "Claude Code": "claude", "Codex": "codex", "Devin": "devin", "Antigravity": "antigravity" };
  function logoFor(agent) {
    const img = el("img", "logo");
    img.alt = "";
    img.src = `/logos/${LOGOS[agent] || "none"}.png`;
    img.onerror = () => img.remove();
    return img;
  }

  // The token arrives once in the address bar, then lives in this tab only.
  const params = new URLSearchParams(location.search);
  let token = params.get("token") || "";
  try {
    if (token) sessionStorage.setItem("bb-watch-token", token);
    else token = sessionStorage.getItem("bb-watch-token") || "";
  } catch {}
  if (params.has("token")) history.replaceState(null, "", location.pathname);
  byId("device-link").href = `/device?token=${encodeURIComponent(token)}`;

  let socket = null, retry = 1000, sessions = [], clockOffset = 0, playing = false;

  function elapsed(since) {
    const s = Math.max(0, Math.floor(Date.now() / 1000 + clockOffset - since));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  // The beaver's rows, from the same board it gets: an icon for the state, the short title, the time.
  // Two beside the beaver (unless something more important is shown there), three under it; each two lines.
  let board = null, boardAt = 0, besideFree = false;
  function lcdRow(r) {
    const li = el("li");
    li.dataset.state = r.state;
    const age = r.age + Math.floor((Date.now() - boardAt) / 1000);
    const title = el("span", "title");
    title.append(el("span", "t", r.title || r.tag));
    li.append(el("span", `icon icon-${r.state}`), title, el("span", "time", ageText(age)), el("span", "where", r.where || ""));
    return li;
  }
  function ageText(s) {
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  }
  // Like the beaver: a name too long for its row scrolls once, slowly, then the next long one takes its turn.
  const PAUSE = 1500, GAP = 40, SPEED = 24;  // ms, beaver pixels, beaver pixels per second
  let anyLong = false;
  function scrollLongNames() {
    const scale = screen.clientWidth / 320;
    const titles = [...screen.querySelectorAll(".rows .title")];
    const cycles = titles.map((box) => {
      const width = box.firstChild.scrollWidth / scale;
      return width > box.clientWidth / scale ? PAUSE + ((width + GAP) * 1000) / SPEED : 0;
    });
    const total = cycles.reduce((a, b) => a + b, 0);
    anyLong = total > 0;
    titles.forEach((box) => box.classList.remove("scrolling", "long"));
    titles.forEach((box, i) => { if (cycles[i]) box.classList.add("long"); });
    if (!total) return;
    let t = Date.now() % total;
    const i = cycles.findIndex((c) => { if (!c) return false; if (t < c) return true; t -= c; return false; });
    if (i < 0) return;
    const box = titles[i], inner = box.firstChild, name = inner.textContent;
    box.classList.add("scrolling");
    inner.textContent = `${name}\u2003\u2003\u2003${name}`;
    const offset = t < PAUSE ? 0 : ((t - PAUSE) * SPEED * scale) / 1000;
    inner.style.transform = `translateX(${-offset}px)`;
  }

  function renderRows() {
    const list = board && Array.isArray(board.rows) ? board.rows : [];
    const top = byId("rows-top");
    top.hidden = !besideFree;
    caption.hidden = besideFree;
    top.replaceChildren(...(besideFree ? list.slice(0, 2) : []).map(lcdRow));
    rows.replaceChildren(...list.slice(2, 5).map(lcdRow));
    scrollLongNames();
    detail.replaceChildren(...sessions.map((s) => {
      const li = el("li");
      li.dataset.state = s.state;
      const time = s.state === "finished" ? `${elapsed(s.since)} ago` : `for ${elapsed(s.since)}`;
      const name = el("span", "name");
      name.append(logoFor(s.agent), el("span", "agent-name", `${s.agent} · `), s.name);
      li.append(name, el("span", "state", STATE_WORDS[s.state]),
        el("span", "more", s.detail ? `${s.detail} · ${time}` : time));
      return li;
    }));
  }

  // The usage bar exactly as the board gives it to the beaver: logo, then label, percent and a thin meter, colored
  // like the usage monitor (tones decided by the lab).
  function renderUsageBar(groups) {
    const bar = byId("lcd-usage");
    bar.hidden = !groups.length;
    bar.replaceChildren(...groups.flatMap((group) => {
      const img = el("img");
      img.alt = group.logo;
      img.src = `/logos/${group.logo}.png`;
      return [img, ...group.items.map((item) => {
        const tone = group.stale ? "dim" : item.tone;
        const box = el("span", "item"), line = el("span"), meter = el("span", "bar"), fill = el("span", `tone-bg-${tone}`);
        line.append(el("span", "label", `${item.label} `), el("span", `tone-${tone}`, `${item.pct}%`));
        fill.style.width = `${Math.min(Number(item.pct) || 0, 100)}%`;
        meter.append(fill);
        box.append(line, meter);
        return box;
      })];
    }));
  }

  function setMood(mood, text) {
    screen.dataset.mood = mood;
    moodLabel.textContent = MOODS[mood];
    caption.textContent = text;
  }

  function onState(message) {
    clockOffset = message.now - Date.now() / 1000;
    sessions = Array.isArray(message.sessions) ? message.sessions : [];
    setMood(MOODS[message.mood] ? message.mood : "idle", String(message.caption || ""));
    byId("demo").hidden = !message.demo;
    showApproval(message.approval || null);
    showTaskCard(message.tasks ? message.tasks.card : null);
    renderTasks(message.tasks ? message.tasks.list : []);
    showUsage(message.usage || null);
    const card = message.card, box = byId("card");
    box.hidden = !card;
    if (card) {
      box.dataset.state = card.state;
      byId("card-agent").textContent = card.agent;
      const logo = byId("card-logo");
      logo.onerror = () => { logo.hidden = true; };
      logo.onload = () => { logo.hidden = false; };
      logo.src = `/logos/${LOGOS[card.agent] || "none"}.png`;
      byId("card-agent").dataset.source = card.agent === "Devin" ? "devin" : card.agent === "Codex" ? "codex" : "claude";
      byId("card-title").textContent = card.title;
      byId("card-status").textContent = card.status;
      caption.textContent = card.status;  // like the beaver: the status is the headline, the card takes the rows' place
    }
    screen.dataset.cardState = card ? card.state : "";
    rows.hidden = !!card;
    renderUsageBar(message.board && Array.isArray(message.board.usage) ? message.board.usage : []);
    board = message.board || null;
    boardAt = Date.now();
    window.beaverIdle?.render(board);  // the idle carousel (idle.js) when nothing runs
    besideFree = !card && !!board && Array.isArray(board.rows) && board.rows.length > 0;
    if (board && !board.rows.length && !card) caption.textContent = board.headline;
    const today = byId("lcd-today"), shown = board ? board.rows.length : 0;
    today.hidden = !!card || !board || !board.today || shown < 1 || shown > 4;
    today.textContent = board && board.today ? board.today : "";
    focusOn = message.focus === true;
    byId("focus-badge").hidden = !focusOn;
    byId("focus").textContent = focusOn ? "Focus: on" : "Focus: off";
    byId("focus").setAttribute("aria-pressed", String(focusOn));
    screen.dataset.stage = String(message.stage || 0);
    const kept = Math.floor((message.kept_waiting || 0) / 60);
    tally.textContent = kept ? `Agents waited on you ${kept} minute${kept === 1 ? "" : "s"} today.` : "";
    hint.textContent = message.hidden > 0 ? `${message.hidden} more not shown.` : "";
    renderRows();
  }

  // Sound: the browser only plays after a click, so the first click arms it.
  let audio = null;
  const queue = [];
  function chime() {
    const t = audio.currentTime;
    for (const [i, hz] of [[0, 880], [1, 1175]]) {
      const osc = audio.createOscillator(), gain = audio.createGain();
      osc.frequency.value = hz;
      gain.gain.setValueAtTime(0.0001, t + i * 0.16);
      gain.gain.exponentialRampToValueAtTime(0.2, t + i * 0.16 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + i * 0.16 + 0.15);
      osc.connect(gain).connect(audio.destination);
      osc.start(t + i * 0.16);
      osc.stop(t + i * 0.16 + 0.16);
    }
    return new Promise((done) => setTimeout(done, 380));
  }
  async function playNext() {
    if (playing || !audio || !queue.length) return;
    playing = true;
    const message = queue.shift();
    try {
      if (message.alert) await chime();
      if (message.audio_url) {
        const response = await fetch(message.audio_url, { headers: { "X-Beaver-Token": token } });
        if (response.ok) {
          const source = audio.createBufferSource();
          source.buffer = await audio.decodeAudioData(await response.arrayBuffer());
          source.connect(audio.destination);
          await new Promise((done) => { source.onended = done; source.start(); });
        }
      }
    } catch {}
    playing = false;
    playNext();
  }
  function onSpeak(message) {
    said.textContent = message.text;
    repeatButton.disabled = false;
    if (!audio) return;
    queue.push(message);
    playNext();
  }
  soundButton.addEventListener("click", async () => {
    if (!audio) audio = new (window.AudioContext || window.webkitAudioContext)();
    await audio.resume();
    soundButton.textContent = "Sound is on";
    soundButton.setAttribute("aria-pressed", "true");
  });
  function send(message) {
    if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
  }
  const tap = () => send({ type: "tap" });

  // Claude plan usage, from the Coding Agents Monitor.
  function showUsage(u) {
    const box = byId("usage");
    box.hidden = !u;
    if (!u) return;
    byId("usage-fill").style.width = `${Math.min(100, u.used)}%`;
    const top = Math.max(u.used, u.fable ?? 0);  // the colour warns for whichever limit is closest
    box.dataset.level = top >= 95 ? "max" : top >= 80 ? "high" : top >= 70 ? "near" : "ok";
    const window = u.window === "five hour" ? "5h" : "week";
    const parts = [`${u.used}% of ${window}`];
    if (u.week != null && window === "5h") parts.push(`week ${u.week}%`);
    if (u.fable != null) parts.push(`Fable week ${u.fable}%`);
    if (u.resets_in) parts.push(`resets in ${u.resets_in}`);
    byId("usage-text").textContent = parts.join(" · ") + (u.stale ? " (old)" : "");
  }

  // A held Claude Code permission request: hold 1.5 s to approve (the same gesture as the device's hold target), tap Deny.
  function showApproval(next) {
    if (approval && (!next || next.id !== approval.id)) cancelHold();
    approval = next;
    approvalBox.hidden = !approval;
    clearInterval(approvalTimer);
    if (!approval) return;
    byId("approval-what").textContent = approval.what;
    // The whole command, so the button approves what you read, never a shortened line.
    byId("approval-full").textContent = approval.full || approval.what;
    const left = () => {
      const s = Math.max(0, Math.round(approval.expires - (Date.now() / 1000 + clockOffset)));
      byId("approval-left").textContent = s ? `${s}s left, then it waits on your Mac.` : "Waiting on your Mac now.";
    };
    left();
    approvalTimer = setInterval(left, 1000);
  }
  // Hold 1.5 s to fire, the device's gesture. The pointer is captured, so the hold survives the page moving under the
  // finger (the spoken line above can grow). Returns the function that lets go.
  function bindHold(button, fire) {
    let timer = null;
    const cancel = () => { clearTimeout(timer); timer = null; button.classList.remove("holding"); };
    const start = () => {
      if (timer) return;
      button.classList.add("holding");
      timer = setTimeout(() => { timer = null; button.classList.remove("holding"); fire(); }, 1500);
    };
    button.addEventListener("pointerdown", (event) => { event.preventDefault(); button.setPointerCapture(event.pointerId); start(); });
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) button.addEventListener(type, cancel);
    button.addEventListener("keydown", (event) => { if ((event.key === " " || event.key === "Enter") && !event.repeat) { event.preventDefault(); start(); } });
    button.addEventListener("keyup", (event) => { if (event.key === " " || event.key === "Enter") cancel(); });
    button.addEventListener("blur", cancel);
    return cancel;
  }
  const cancelHold = bindHold(approveButton, () => { if (approval) send({ type: "approval", id: approval.id, decision: "allow" }); });
  denyButton.addEventListener("click", () => { if (approval) send({ type: "approval", id: approval.id, decision: "deny" }); });

  // The voice-task card, as the beaver shows it. The lab takes Start only from this Mac's own page; typed text never
  // starts anything.
  const taskBox = byId("task-card");
  let taskCard = null, taskTimer = null;
  const cancelTaskHold = bindHold(byId("task-start"), () => { if (taskCard) send({ type: "task_card", action: "start", id: taskCard.id }); });
  byId("task-cancel").addEventListener("click", () => { if (taskCard) send({ type: "task_card", action: "cancel", id: taskCard.id }); });
  function showTaskCard(next) {
    if (taskCard && (!next || next.id !== taskCard.id)) cancelTaskHold();
    taskCard = next;
    taskBox.hidden = !taskCard;
    clearInterval(taskTimer);
    if (!taskCard) return;
    byId("task-card-title").textContent = taskCard.title;
    byId("task-card-detail").textContent = taskCard.detail;
    byId("task-card-text").textContent = taskCard.text;
    byId("task-card-say").textContent = `Said: ${taskCard.say}`;
    byId("task-start-label").textContent = taskCard.bar;
    byId("task-cancel").textContent = taskCard.cancel;
    const left = () => {
      const s = Math.max(0, Math.round(taskCard.expires - (Date.now() / 1000 + clockOffset)));
      byId("task-card-left").textContent = `${s}s left.`;
    };
    left();
    taskTimer = setInterval(left, 1000);
  }

  // The Tasks panel: what each task heard, how it is going, how it ended, and how to pick it up on this Mac.
  const TASK_STATES = { proposed: "Card up", confirmed: "Starting", starting: "Starting", running: "Running", waiting: "Needs you",
    finished: "Done", failed: "Failed", stopped: "Stopped", expired: "Expired", interrupted: "Interrupted" };
  const TASK_TONES = { confirmed: "working", starting: "working", running: "working", waiting: "waiting", finished: "finished",
    failed: "error", interrupted: "error" };
  function taskButton(label, action, id) {
    const button = el("button", "", label);
    button.type = "button";
    button.addEventListener("click", () => send({ type: "task", action, id }));
    return button;
  }
  function renderTasks(list) {
    byId("tasks").hidden = !list.length;
    byId("task-list").replaceChildren(...list.map((t) => {
      const li = el("li");
      li.dataset.state = TASK_TONES[t.state] || "";
      const name = el("span", "name");
      name.append(logoFor(t.logo), el("span", "agent-name", `Task ${t.id} · ${t.agent} · ${t.alias} · ${t.mode} · `), t.title);
      li.append(name, el("span", "state", TASK_STATES[t.state] || t.state), el("span", "more", `Heard: ${t.task}`));
      const lines = [t.step && `Now: ${t.step}`, t.question && `Asks: ${t.question}`, t.failure,
        t.branch && `Branch ${t.branch}, worktree ${t.worktree}`, t.commit && `Committed ${t.commit.slice(0, 8)}. Nothing was pushed.`];
      for (const line of lines.filter(Boolean)) li.append(el("span", "more", line));
      for (const text of [t.stat, t.result].filter(Boolean)) li.append(el("pre", "task-text", text));
      if (t.resume) li.append(el("code", "more", t.resume));
      if (t.devin_url) {
        const link = el("a", "more", t.devin_url);
        link.href = t.devin_url;
        link.target = "_blank";
        link.rel = "noopener";
        li.append(link);
      }
      const actions = el("span", "task-actions");
      if (t.can_stop) actions.append(taskButton("Stop", "stop", t.id));
      if (t.can_remove) actions.append(taskButton("Remove worktree", "remove", t.id));
      if (actions.childElementCount) li.append(actions);
      return li;
    }));
  }
  byId("brief").addEventListener("click", () => send({ type: "brief" }));
  // Same words as holding the beaver and saying "focus on" or "focus off".
  byId("focus").addEventListener("click", () => send({ type: "say", text: focusOn ? "focus off" : "focus on" }));

  tellForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = words.value.trim();
    if (!text) return;
    send({ type: "say", text });
    words.value = "";
  });
  repeatButton.addEventListener("click", tap);
  screen.addEventListener("click", tap);

  function connect() {
    if (!token) { connectForm.hidden = false; return; }
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    socket = new WebSocket(`${scheme}://${location.host}/watch/ws?token=${encodeURIComponent(token)}`);
    socket.onopen = () => { retry = 1000; connectForm.hidden = true; };
    socket.onmessage = (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message?.type === "state") onState(message);
      else if (message?.type === "speak" && typeof message.text === "string") onSpeak(message);
    };
    socket.onclose = (event) => {
      sessions = [];
      setMood("no_backend", "No backend");
      besideFree = false;  // the beaver shows "No backend" there, not old rows
      renderRows();
      if (event.code === 4401) { connectForm.hidden = false; return; }
      setTimeout(connect, retry);
      retry = Math.min(retry * 2, 5000);
    };
  }
  connectForm.addEventListener("submit", (event) => {
    event.preventDefault();
    token = byId("token").value.trim();
    try { sessionStorage.setItem("bb-watch-token", token); } catch {}
    connect();
  });

  // 64 by 48 pixel beaver, ported from web/app.js (which ported docs/preview.html).
  const canvas = byId("face").getContext("2d");
  const palette = {
    fur: "#8A5A35", darkFur: "#5B3A22", belly: "#DDB98E", tooth: "#F6A23A", darkTooth: "#E48A22",
    nose: "#2A1A12", white: "#FFF8EC", log: "#A9743F", darkLog: "#74491F", lightLog: "#C08A52",
  };
  const skies = { idle: "#C5DECF", working: "#BFE3DC", waiting: "#FFD98A", finished: "#FFE680", error: "#E3B1A6", no_backend: "#66737E" };
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
  let frame = 0;
  const rect = (x, y, w, h, color) => { canvas.fillStyle = color; canvas.fillRect(x, y, w, h); };
  function roundRect(x, y, w, h, color) {
    rect(x + 2, y, w - 4, h, color);
    rect(x + 1, y + 1, w - 2, h - 2, color);
    rect(x, y + 2, w, h - 4, color);
  }
  function eye(x, y, pose) {
    const { nose, darkFur, white } = palette;
    if (pose === "closed") rect(x - 1, y + 1, 4, 1, nose);
    else if (pose === "happy") { rect(x - 1, y + 1, 1, 1, nose); rect(x, y, 2, 1, nose); rect(x + 2, y + 1, 1, 1, nose); }
    else if (pose === "focused") { rect(x, y + 1, 2, 2, nose); rect(x - 1, y - 1, 4, 1, darkFur); }
    else if (pose === "cross") {
      rect(x - 1, y, 1, 1, nose); rect(x + 2, y, 1, 1, nose); rect(x, y + 1, 2, 1, nose);
      rect(x - 1, y + 2, 1, 1, nose); rect(x + 2, y + 2, 1, 1, nose);
    } else { rect(x, y, 2, 3, nose); rect(x, y, 1, 1, white); }
  }
  function draw() {
    const mood = screen.dataset.mood;
    const tick = reduceMotion.matches ? 0 : frame;
    const { fur, darkFur, belly, tooth, darkTooth, nose, white, log, darkLog, lightLog } = palette;
    rect(0, 0, 64, 48, skies[mood]);
    // One exclamation mark per impatience stage: waiting, two minutes, six minutes.
    const stage = mood === "waiting" ? Math.max(1, Number(screen.dataset.stage) || 1) : 0;
    if (stage >= 3) rect(0, 0, 64, 41, "#F7B07A");
    if (stage && (tick >> 2) % 2) {
      for (let i = 0; i < stage; i++) { rect(57 - i * 6, 6, 3, 9, nose); rect(57 - i * 6, 17, 3, 3, nose); }
    }
    rect(0, 41, 64, 7, log); rect(0, 41, 64, 1, lightLog); rect(0, 43, 64, 1, darkLog); rect(0, 46, 64, 1, darkLog);
    for (let i = 0; i < 6; i++) { rect(4 + i * 11, 41, 1, 2, darkLog); rect(9 + i * 11, 44, 1, 2, darkLog); }
    const head = 9;
    const tail = 33 + (mood === "working" ? (tick >> 2) % 2 : 0);
    roundRect(40, tail, 11, 7, darkFur);
    for (let i = 0; i < 3; i++) { rect(43 + i * 3, tail + 2, 1, 1, fur); rect(42 + i * 3, tail + 4, 1, 1, fur); }
    rect(25, 40, 4, 1, darkFur); rect(35, 40, 4, 1, darkFur);
    roundRect(23, 26, 18, 14, fur); roundRect(27, 29, 10, 10, belly);
    roundRect(20, head - 2, 6, 6, darkFur); roundRect(38, head - 2, 6, 6, darkFur);
    rect(22, head - 1, 2, 2, "#C99072"); rect(40, head - 1, 2, 2, "#C99072");
    roundRect(21, head, 22, 17, fur); roundRect(26, head + 9, 12, 8, belly);
    rect(30, head + 9, 4, 2, nose);
    const open = (playing && frame % 2 === 1) || mood === "finished";
    if (open) rect(29, head + 12, 6, 4, nose); else rect(29, head + 11, 6, 1, darkFur);
    rect(30, head + 12, 2, open ? 2 : 3, tooth); rect(32, head + 12, 2, open ? 2 : 3, darkTooth);
    const pose = { no_backend: "closed", working: "focused", error: "cross", finished: "happy" }[mood];
    eye(26, head + 5, pose); eye(36, head + 5, pose);
    if (mood === "working") {
      roundRect(24, 32, 16, 8, "#D5DEE0"); rect(31, 35, 2, 2, white);
      rect(21, 32 + (tick % 2), 4, 3, darkFur); rect(39, 32 + ((tick + 1) % 2), 4, 3, darkFur);
    } else { rect(21, 29, 3, 5, darkFur); rect(40, 29, 3, 5, darkFur); }
  }

  setInterval(() => { frame++; draw(); if ((anyLong || frame % 8 === 0) && sessions.length) renderRows(); }, 125);
  draw();
  connect();
})();
