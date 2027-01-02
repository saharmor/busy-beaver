(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const token = new URLSearchParams(location.search).get("token");
  if (token) history.replaceState(null, "", location.pathname);
  const logos = {"Claude Code": "claude", Codex: "codex", Devin: "devin", Antigravity: "antigravity"};
  const states = {
    working: ["↻", "working"], waiting: ["!", "needs you"],
    finished: ["✓", "done"], error: ["!", "error"],
  };
  const answer = $("answer");
  const question = $("question");
  const aside = new Map();
  const waiting = new Map(), hiddenWaits = new Map();
  let socket, retry = 500, board, listing = false;
  let choice, status, shown, fold, dismissed, held, renewal;
  // A native reconnect loads a fresh document. Carry only card identities across that reload.
  let previous;
  try {
    previous = JSON.parse(sessionStorage.getItem("beaver-reconnect"));
    sessionStorage.removeItem("beaver-reconnect");
    for (const [key, wait] of previous?.hidden || []) hiddenWaits.set(key, wait);
  } catch {}
  let mode = "chime";
  try { mode = localStorage.getItem("beaver-sound") || mode; } catch {}

  function send(type, fields = {}) {
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({type, ...fields}));
  }

  function size() {
    const box = $("widget").getBoundingClientRect();
    const width = Math.ceil(box.width), height = Math.ceil(box.height);
    window.webkit?.messageHandlers?.beaver?.postMessage({width, height});
  }

  // The service queues both questions and status cards. A status already in flight can arrive
  // during an answer. Keep its place here, and hold the next one until this one has had its 8 s.
  function hold() {
    const busy = !!status || document.activeElement === answer;
    if (!board?.card_queue || held === busy) return;
    held = busy;
    clearInterval(renewal);
    send("card_hold", {on: busy});
    if (busy) renewal = setInterval(() => send("card_hold", {on: true}), 30000);
  }

  function editing(on) {
    window.webkit?.messageHandlers?.beaver?.postMessage({editing: on});
    hold();
  }
  answer.onfocus = () => editing(true);
  answer.onblur = () => editing(false);
  // A non-key panel can receive the first mouse click before WebKit gives its input focus.
  answer.onpointerdown = () => window.webkit?.messageHandlers?.beaver?.postMessage({editing: true});
  // Keep the panel key through mouse-up. The button action releases it after the click.
  $("widget").onmousedown = event => {
    if (document.activeElement === answer && event.target.closest("button")) event.preventDefault();
  };
  window.addEventListener("blur", () => answer.blur());

  function setLogo(img, agent) {
    img.hidden = !logos[agent];
    if (!img.hidden) img.src = "/logos/" + logos[agent] + ".png";
  }

  function rowButton(row) {
    const button = document.createElement("button");
    const icon = document.createElement("b");
    const logo = document.createElement("img");
    const name = document.createElement("span");
    const state = document.createElement("small");
    icon.className = state.className = row.state;
    [icon.textContent, state.textContent] = states[row.state];
    logo.className = "logo";
    logo.alt = row.agent;
    setLogo(logo, row.agent);
    name.className = "truncate";
    name.textContent = button.title = row.title;
    button.append(icon, logo, name, state);
    button.onclick = () => {
      listing = false;
      send("open_row", {key: row.key});
      if (aside.has(row.key)) send("bring", {id: aside.get(row.key).id});
      render();
    };
    return button;
  }

  function away() {
    dismissed = status.id;
    status = null;
    if (board.card_queue) send("card_away", {id: dismissed});
    render();
  }

  function later() {
    answer.blur();
    if (shown === status) return away();
    if (shown.fallback) {
      hiddenWaits.set(shown.key, shown.wait);
      return render();
    }
    if (shown.key) {
      aside.set(shown.key, shown);
      send("later", {id: shown.id});
      if (board?.card_queue && board.card?.state === "waiting" && board.card.key === shown.key) {
        send("card_away", {id: board.card.id});
      }
    } else {
      send("choose", {id: shown.id, index: -1});
    }
  }
  $("close").onclick = later;
  $("open").onclick = () => {
    send("open_row", {key: shown.key});
    later();
  };
  $("reply").onsubmit = event => {
    event.preventDefault();
    if (!shown?.answer_limit || !answer.value.trim()) return;
    send("answer_text", {id: shown.id, text: answer.value});
    answer.blur();
  };
  $("pill").onclick = () => {
    answer.blur();
    listing = !listing;
    render();
  };

  // Some choices omit wait. Bind those once, to the first waiting row we see for that chat.
  function matches(card, row) {
    if (card?.key !== row.key) return false;
    card.wait ??= row.wait;
    return card.wait === row.wait;
  }

  function waitingCard(rows) {
    const unclaimed = rows.filter(row => row.state === "waiting" && !matches(choice, row) &&
      !matches(aside.get(row.key), row) && hiddenWaits.get(row.key) !== row.wait);
    for (const [key, card] of waiting) {
      if (!unclaimed.some(row => row.key === key && row.wait === card.wait)) {
        clearTimeout(card.timer);
        waiting.delete(key);
      }
    }
    // Board refreshes must not restart the grace period. These cards never hold up the service queue.
    for (const row of unclaimed) {
      if (waiting.has(row.key)) continue;
      const card = {key: row.key, wait: row.wait, agent: row.agent, fallback: true};
      card.timer = setTimeout(() => { card.ready = true; render(); }, 2000);
      waiting.set(row.key, card);
    }
    return [...waiting.values()].find(card => card.ready);
  }

  function show(card) {
    // A board refresh must not replace the input, lose the draft or restart the fold timer.
    if (shown === card) return;
    clearTimeout(fold);
    question.onscroll = null;
    answer.blur();
    answer.value = "";
    shown = card;
    if (!card) return;
    listing = false;
    $("card").hidden = false; // Measure the question with the card in layout.
    const isStatus = card === status;
    if (isStatus) fold = setTimeout(away, 8000);
    $("card").classList.toggle("status", isStatus || !!card.fallback);
    setLogo($("logo"), card.agent);
    $("agent").textContent = card.agent;
    $("chip").className = isStatus ? card.state : "waiting";
    $("chip").textContent = isStatus ? card.status : "needs you";
    $("close").hidden = !!card.compact;
    $("open").disabled = !card.key || !!card.compact;
    $("project").hidden = $("open").disabled;
    question.hidden = !card.question;
    question.textContent = card.question || "";
    question.scrollTop = 0;
    const unread = !!card.question && question.scrollHeight > question.clientHeight;
    $("options").hidden = !card.options?.length;
    $("options").replaceChildren(...(card.options || []).map((label, index) => {
      const button = document.createElement("button");
      button.textContent = label;
      button.disabled = unread && !["No", "Later", "OK"].includes(label);
      button.onclick = () => {
        if (button.disabled) return;
        answer.blur();
        send("choose", {id: card.id, index});
      };
      return button;
    }));
    if (unread) question.onscroll = () => {
      if ($("card").hidden || Math.ceil(question.scrollTop) + question.clientHeight < question.scrollHeight) return;
      question.onscroll = null;
      for (const button of $("options").children) button.disabled = false;
    };
    $("reply").hidden = !card.answer_limit;
    if (card.answer_limit) answer.maxLength = card.answer_limit;
  }

  function render() {
    const rows = board?.rows || [];
    const needs = rows.some(row => row.state === "waiting") || !!choice?.answer_limit;
    $("pill").classList.toggle("needs", needs);
    $("pill").setAttribute("aria-expanded", String(listing));
    $("headline").textContent = board?.headline || "Not connected";
    const img = needs ? "/desktop/needs-you.png" : "/desktop/lock-screen.png";
    if ($("beaver").getAttribute("src") !== img) $("beaver").src = img;

    const fallback = waitingCard(rows);
    show(shown && shown === status ? status : choice || status || fallback);
    if (shown) {
      const row = rows.find(row => row.key === shown.key);
      const project = !shown.fallback && (row?.where || shown.where);
      const detail = shown.fallback && row.detail;
      $("title").textContent = $("title").title = shown.fallback ? row.title : shown.title;
      $("detail").hidden = !detail;
      $("detail").textContent = detail || "";
      $("project").textContent = (project ? project + " · " : "") + "click to open";
      $("queued").textContent = choice && status ? "+1" : "";
    }
    $("list").hidden = !listing;
    $("card").hidden = listing || !shown;
    if (listing) {
      $("rows").replaceChildren(...rows.map(rowButton));
      for (const button of $("sound").children) {
        button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
      }
    }
    hold();
    size();
  }

  function updateBoard(frame) {
    const card = frame.card;
    const first = !board;
    board = frame;
    if (previous) {
      // Finish ids start over when the service restarts. Only suppress a finish still on the first board.
      if (card && card.id === previous.finish) announced.add(card.id);
      if (previous.choice) announced.add(previous.choice);
      previous = null;
    }
    if (card?.state === "finished") chime(false, card.id);
    // On hello the current choice can arrive before the board tells us whether sound is muted.
    if (first) chimeChoice();
    if (status) {
      const row = frame.rows.find(row => row.key === status.key);
      if (row && (row.state !== status.state || (status.wait && row.wait !== status.wait))) status = null;
    }
    if (card && card.state !== "waiting" && card.id !== dismissed && card.id !== status?.id) {
      const row = frame.rows.find(row => row.key === card.key);
      status = {...card, where: card.where || row?.where, wait: row?.wait};
    }
    render();
  }

  let audio, nextStart = 0;
  const announced = new Set();
  const speech = new Map();
  const headers = new Set();

  function context() {
    audio ||= new AudioContext();
    if (audio.state === "suspended") audio.resume().catch(() => stopAudio());
    return audio;
  }

  function chimeChoice() {
    // Both agent questions and permissions have a row key. A draft also has one, but is compact.
    if (board && choice?.key && !choice.compact) chime(true, choice.id);
  }

  function chime(twice, id) {
    if (announced.has(id)) return;
    announced.add(id);
    if (announced.size > 64) announced.delete(announced.values().next().value);
    if (mode === "silent" || board.muted) return;
    try {
      const ctx = context();
      const notes = twice ? [659.3, 987.8] : [987.8];
      if (mode === "talk") nextStart = Math.max(nextStart, ctx.currentTime + 0.42);
      notes.forEach((frequency, i) => {
        const tone = ctx.createOscillator(), gain = ctx.createGain();
        const t = ctx.currentTime + i * 0.14;
        tone.frequency.value = frequency;
        gain.gain.setValueAtTime(0.0001, t);
        gain.gain.exponentialRampToValueAtTime(0.12, t + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.7);
        tone.connect(gain).connect(ctx.destination);
        tone.start(t);
        tone.stop(t + 0.75);
      });
    } catch {} // Missing audio should never keep a card from appearing.
  }

  function done(id) {
    send("speak_done", {id});
    speech.delete(id);
  }

  function stopAudio() {
    for (const [id, line] of speech) {
      if (line.source) line.source.onended = null;
      done(id);
    }
    audio?.close();
    audio = null;
    nextStart = 0;
  }

  for (const button of $("sound").children) {
    button.onclick = () => {
      mode = button.dataset.mode;
      try { localStorage.setItem("beaver-sound", mode); } catch {}
      if (mode !== "talk") stopAudio();
      render();
    };
  }

  function speak(frame) {
    if (headers.has(frame.id)) return;
    headers.add(frame.id);
    if (headers.size > 64) headers.delete(headers.values().next().value);
    if (mode !== "talk" || !frame.stream) return done(frame.id);
    speech.set(frame.id, {parts: [], length: 0});
  }

  function pcm(bytes) {
    if (bytes.byteLength <= 4 || bytes.byteLength % 2) return;
    const data = new DataView(bytes);
    const line = speech.get(data.getUint32(0, true));
    if (!line || line.source) return;
    line.parts.push(data);
    line.length += (bytes.byteLength - 4) / 2;
  }

  // The service sends a complete utterance in one burst. Schedule each one after the previous
  // buffer on the audio clock, and acknowledge it only after its own last sample.
  function play(id) {
    const line = speech.get(id);
    if (!line || line.source) return;
    if (!line.length) return done(id);
    try {
      const ctx = context();
      const buffer = ctx.createBuffer(1, line.length, 16000);
      const channel = buffer.getChannelData(0);
      let pos = 0;
      for (const data of line.parts) {
        for (let i = 4; i < data.byteLength; i += 2) channel[pos++] = data.getInt16(i, true) / 32768;
      }
      line.parts = [];
      const source = line.source = ctx.createBufferSource();
      source.buffer = buffer;
      source.connect(ctx.destination);
      source.onended = () => done(id);
      const start = Math.max(ctx.currentTime, nextStart);
      source.start(start);
      nextStart = start + buffer.duration;
    } catch { done(id); }
  }

  function connect() {
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    socket = new WebSocket(scheme + "://" + location.host + "/ws?token=" + encodeURIComponent(token));
    socket.binaryType = "arraybuffer";
    socket.onopen = () => send("hello", {stream: true, board: true});
    socket.onmessage = ({data}) => {
      if (data instanceof ArrayBuffer) return pcm(data);
      const frame = JSON.parse(data);
      switch (frame.type) {
        case "board":
          if (frame.show === false) return;
          retry = 500;
          updateBoard(frame);
          break;
        case "choice":
          if (typeof frame.id === "string" && frame.id.startsWith("task:")) return;
          if (frame.id && frame.id === choice?.id && !frame.instant) return;
          choice = frame.id ? frame : null;
          if (choice) aside.delete(choice.key);
          chimeChoice();
          render();
          break;
        case "later_gone":
          for (const [key, card] of aside) if (card.id === frame.id) aside.delete(key);
          render();
          break;
        case "speak": speak(frame); break;
        case "speak_end": play(frame.id); break;
      }
    };
    socket.onclose = () => {
      const handler = window.webkit?.messageHandlers?.beaver;
      if (board) {
        previous = {finish: board.card?.id, choice: choice?.id, hidden: [...hiddenWaits]};
        if (handler) {
          try { sessionStorage.setItem("beaver-reconnect", JSON.stringify(previous)); } catch {}
        }
      }
      clearInterval(renewal);
      stopAudio();
      headers.clear();
      aside.clear();
      announced.clear();
      board = status = choice = held = dismissed = null;
      listing = false;
      render();
      if (handler) return handler.postMessage({reconnect: true});
      setTimeout(connect, retry);
      retry = Math.min(retry * 2, 15000);
    };
  }

  render();
  if (token) connect();
})();
