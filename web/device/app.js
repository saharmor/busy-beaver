(() => {
  "use strict";

  const tapMs = 300;
  const holdMs = 1500;
  const wavDownloadMs = 10000;
  const maxSeconds = 15;
  const pcmRate = 16000;
  const startBufferSamples = pcmRate * 0.15;
  const rebufferSamples = pcmRate * 0.1;
  const recorderName = "beaver-voice";

  // This file also loads as the AudioWorklet module, keeping the client build-free.
  if (typeof AudioWorkletProcessor === "function") {
    const frameSamples = pcmRate / 10;
    class VoiceRecorder extends AudioWorkletProcessor {
      constructor() {
        super();
        this.frame = new DataView(new ArrayBuffer(frameSamples * 2));
        this.length = 0;
        this.total = 0;
        this.weight = 0;
        this.sum = 0;
        this.port.onmessage = () => this.finish();
      }

      flush() {
        // Keep even the last frame within the protocol's 20–200 ms range.
        const size = Math.max(this.length, pcmRate / 50) * 2;
        const full = this.frame.buffer;
        const buffer = size === full.byteLength ? full : full.slice(0, size);
        this.port.postMessage(buffer, [buffer]);
        this.frame = new DataView(new ArrayBuffer(frameSamples * 2));
        this.length = 0;
      }

      finish() {
        if (!this.frame) return;
        if (this.length) this.flush();
        this.frame = null;
        this.port.postMessage(null);
      }

      process(inputs) {
        if (!this.frame) return false;
        const input = inputs[0]?.[0];
        if (!input) return true;

        // Average each output interval, carrying partial samples across render blocks.
        for (const sample of input) {
          let remaining = pcmRate;
          while (remaining > 0) {
            const weight = Math.min(remaining, sampleRate - this.weight);
            this.sum += sample * weight;
            this.weight += weight;
            remaining -= weight;
            if (this.weight < sampleRate) continue;
            const value = Math.max(-1, Math.min(1, this.sum / sampleRate));
            this.frame.setInt16(this.length * 2, Math.round(value * (value < 0 ? 32768 : 32767)), true);
            this.sum = this.weight = 0;
            this.length++;
            this.total++;
            if (this.length === frameSamples) this.flush();
            if (this.total === maxSeconds * pcmRate) {
              this.finish();
              return false;
            }
          }
        }
        return true;
      }
    }

    registerProcessor(recorderName, VoiceRecorder);
    return;
  }

  const scriptUrl = document.currentScript.src;
  const byId = (id) => document.getElementById(id);
  const screen = byId("screen");
  // Lab only (a copy of the repo's web/ client): show the agent's logo while the server's card is up.
  const agentLogo = byId("agent-logo");
  const LOGOS = { "Claude Code": "claude", Codex: "openai", Devin: "devin", Antigravity: "antigravity" };
  function showAgentLogo(card) {
    const name = card && LOGOS[card.agent];
    agentLogo.hidden = !name;
    if (name) agentLogo.src = `/logos/${name}.png`;
  }
  // Lab only: the voice-task card from "card" messages. Its bar arms only once this page has played the card's
  // readback (the speak_done it sent), and a 1.5 s hold sends confirm_hold with the card's id, like the order card.
  const labCardPanel = byId("lab-card");
  const labHold = byId("lab-hold");
  const labCancel = byId("lab-cancel");
  const labPlayed = new Set(); // speech ids this page reported played
  let labCard = null;
  let labFrame = 0;
  const moodLabel = byId("mood");
  const captionLabel = byId("caption");
  const captionText = document.createElement("span");
  const elapsedLabel = document.createElement("span");
  elapsedLabel.setAttribute("aria-hidden", "true");
  captionLabel.replaceChildren(captionText, elapsedLabel);
  const hintLabel = byId("hint");
  const talkButton = byId("talk");
  const cartPanel = byId("cart");
  const result = byId("result");
  const resultBadge = byId("result-badge");
  const resultTitle = byId("result-title");
  const storeLabel = byId("store");
  const methodLabel = byId("method");
  // How the cart comes and where, before its place (Dec 9). One constant holds the wording, as the firmware's
  // kCartPill does, so its variants can be tried in one place.
  const METHOD_LINE = { pickup: "Pickup at ", delivery: "Delivery to " };
  const itemList = byId("items");
  const itemCount = byId("item-count");
  const totalLabel = byId("total");
  const etaLabel = byId("eta");
  const cartActions = byId("cart-actions");
  const orderButton = byId("order");
  const cancelButton = byId("cancel");
  const tokenForm = byId("connect");
  const tokenInput = byId("token");
  const changeToken = byId("change-token");
  const enableAudio = byId("enable-audio");
  const canvas = byId("face").getContext("2d");
  const storageKey = "busy-beaver-token";
  const moodNames = {
    asleep: "Asleep",
    idle: "Ready",
    listening: "Listening",
    thinking: "Devin is working",
    speaking: "Speaking",
    confirm: "Confirm your order",
    ordered: "Ordered",
    tracking: "Tracking",
    error: "Error",
    no_backend: "No backend",
  };

  // Dec 15: forget the old persistent copy. Only this tab needs the token.
  try { localStorage.removeItem(storageKey); } catch {}
  const params = new URLSearchParams(location.search);
  let token = params.get("token") || "";
  if (params.has("token")) history.replaceState(null, "", location.pathname);
  try {
    if (token) sessionStorage.setItem(storageKey, token);
    else token = sessionStorage.getItem(storageKey) || "";
  } catch {}
  let socket = null;
  let legacyVoice = false;
  let retryTimer = 0;
  let retryDelay = 500;
  let state = null;
  let thinkingSince = null;
  let elapsedTimer = 0;
  let textOnlyCaption = null;
  let feedback = "";
  let presentation = null;
  let cartKey = null;
  let autoReplayRequested = false;
  let cancelSent = false;
  let talkPressed = false;
  let thinkingAfterRelease = false;
  let orderFrame = 0;
  let audio = null;
  let recorderModule = null;
  let mic = null;
  let turn = 0;
  let activeSpeech = null;
  let playing = false;
  let playbackTimer = 0;
  const speeches = new Map(); // In speak-message order, keyed by the binary frame header.
  const chimes = new Set();

  function connected() {
    return socket?.readyState === WebSocket.OPEN;
  }

  function send(message, connection = socket) {
    if (!connected() || socket !== connection) return false;
    socket.send(JSON.stringify(message));
    return true;
  }

  function acknowledgeSpeech(message, connection) {
    if (!send({ type: "speak_done", id: message.id }, connection)) return;
    if (message.stream !== true && message.audio_url == null) return;
    if (presentation?.id === message.id) presentation.heard = true;
    labPlayed.add(message.id);
    if (labPlayed.size > 64) labPlayed.delete(labPlayed.values().next().value);
    if (labCard?.speak_id === message.id) renderLabCard();
  }

  function hasCartTotal(payload) {
    return payload.items_count > 0 && payload.total !== null;
  }

  function validState(message) {
    return typeof message.mood === "string" && Object.hasOwn(moodNames, message.mood)
      && typeof message.caption === "string"
      && typeof message.dry_run === "boolean"
      && Number.isInteger(message.items_count) && message.items_count >= 0 && message.items_count <= 99
      && (message.total === null || (typeof message.total === "string" && /^\$\d+\.\d{2}$/.test(message.total)))
      && (message.store === null || typeof message.store === "string")
      && (message.eta === null || typeof message.eta === "string")
      && Array.isArray(message.items) && message.items.length <= 4
      && message.items.every((item) => typeof item === "string");
  }

  // The lab's checked reorder names how it comes ("pickup" or "delivery") and where: pickup_from, or the delivery
  // address label (Dec 9). Anything else reads as none.
  function cartMethod(payload) {
    return payload?.fulfillment === "pickup" || payload?.fulfillment === "delivery" ? payload.fulfillment : null;
  }

  function cartPlace(payload) {
    const method = cartMethod(payload);
    const place = method === "pickup" ? payload.pickup_from : method === "delivery" ? payload.address : null;
    return typeof place === "string" && place ? place : null;
  }

  function updateCart(nextState) {
    // The wire has a speech ID, but no cart ID. The ETA can change on a replay. A new method or place is a new cart:
    // what was heard was for the old one.
    const key = nextState.mood !== "ordered" && hasCartTotal(nextState)
      ? JSON.stringify([nextState.store, nextState.total, nextState.items_count,
        [...nextState.items].sort(), nextState.fulfillment ?? null, nextState.pickup_from ?? null,
        nextState.address ?? null])
      : null;
    if (key !== cartKey) {
      cartKey = key;
      autoReplayRequested = false;
      clearPresentation();
    }
  }

  // Only a cart that names its method and place can be held (the firmware's ui::orderable).
  function canOrder() {
    return connected() && state?.mood === "confirm" && Boolean(cartPlace(state)) && !talkPressed && !cancelSent
      && presentation?.heard && !presentation.sent && presentation.total === totalLabel.textContent;
  }

  function renderCart() {
    const ordered = state.mood === "ordered";
    cartPanel.setAttribute("aria-label", ordered ? "Order result" : "Order confirmation");
    resultBadge.textContent = state.dry_run ? "Dry run" : "✓";
    resultBadge.setAttribute("aria-hidden", String(!state.dry_run));
    resultTitle.textContent = state.dry_run ? "Nothing ordered" : "Ordered";
    result.hidden = !ordered;
    storeLabel.textContent = state.store ?? "";
    storeLabel.hidden = !storeLabel.textContent;
    const method = cartMethod(state);
    const place = cartPlace(state);
    methodLabel.textContent = place ? METHOD_LINE[method] + place : "";
    methodLabel.hidden = !methodLabel.textContent;
    totalLabel.textContent = state.total ?? "";
    totalLabel.hidden = !totalLabel.textContent;
    etaLabel.textContent = state.eta ? `${method === "pickup" ? "Ready in" : "ETA"} ${state.eta}` : "";
    etaLabel.hidden = !etaLabel.textContent;
    orderButton.textContent = method ? `Hold to order ${method}` : "Hold to order";

    const items = ordered ? [] : state.items;
    itemList.hidden = !items.length;
    itemList.replaceChildren(...items.map((text) => {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    itemCount.hidden = ordered || Boolean(items.length) || !state.items_count;
    itemCount.textContent = `${state.items_count} ${state.items_count === 1 ? "item" : "items"}`;
    cartActions.hidden = ordered;
  }

  function syncPlaybackClock() {
    clearTimeout(playbackTimer);
    playing = false;
    if (!activeSpeech?.sources.size || audio.state !== "running") return;
    const now = audio.currentTime;
    if (now >= activeSpeech.nextTime) return;

    // A source may be scheduled behind the alert chime or on a suspended clock.
    playing = now >= activeSpeech.startTime;
    const boundary = playing ? activeSpeech.nextTime : activeSpeech.startTime;
    playbackTimer = setTimeout(render, Math.ceil((boundary - now) * 1000));
    if (playing) textOnlyCaption = null;
  }

  function updateElapsed() {
    const elapsed = performance.now() - thinkingSince;
    const seconds = Math.floor(elapsed / 1000);
    elapsedLabel.textContent = ` · ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
    elapsedTimer = setTimeout(updateElapsed, 1000 - elapsed % 1000);
  }

  function render() {
    syncPlaybackClock();
    const online = connected();
    // Keeping the talk control visible until release preserves focus and pointer capture.
    const confirm = online && state?.mood === "confirm" && !talkPressed;
    const ordered = online && state?.mood === "ordered";
    const dryRun = ordered && state.dry_run;
    const listening = Boolean(mic?.node && !mic.released);
    let mood = "no_backend";
    if (online) {
      if (listening && !ordered) mood = "listening";
      else if (state?.mood === "confirm" && talkPressed) mood = "idle";
      else if (playing && activeSpeech?.message.stream && !confirm && !ordered) mood = "speaking";
      else mood = state?.mood ?? "thinking";
    }
    const faceMood = online && thinkingAfterRelease ? "thinking" : mood;
    const faceChanged = screen.dataset.faceMood !== faceMood;
    const enteringConfirm = confirm && screen.dataset.mood !== "confirm";
    document.documentElement.classList.toggle("confirming", confirm);
    screen.dataset.faceMood = faceMood;
    // The server mood still determines the layout when the cart is visible.
    screen.dataset.mood = confirm || ordered ? mood : faceMood;
    screen.toggleAttribute("data-dry-run", dryRun);
    moodLabel.textContent = dryRun ? "Dry run" : moodNames[screen.dataset.mood];
    moodLabel.hidden = ordered;
    moodLabel.toggleAttribute("data-connected", online);

    const resultCaption = dryRun ? "Dry run, nothing ordered" : "Ordered";
    const stateCaption = ordered && state.caption === resultCaption ? "" : state?.caption;
    const caption = playing ? activeSpeech.message.text : textOnlyCaption ?? stateCaption;
    captionText.textContent = online ? caption ?? "" : "";
    const thinking = online && state?.mood === "thinking";
    if (thinking && thinkingSince === null) {
      thinkingSince = performance.now();
      updateElapsed();
    } else if (!thinking && thinkingSince !== null) {
      clearTimeout(elapsedTimer);
      thinkingSince = null;
      elapsedLabel.textContent = "";
    }
    captionLabel.hidden = !captionText.textContent && !thinking;
    talkButton.hidden = confirm;
    talkButton.disabled = !online || (!state && !talkPressed) || confirm || Boolean(mic?.released);
    cartPanel.hidden = !confirm && !ordered;
    orderButton.setAttribute("aria-disabled", String(!canOrder()));
    cancelButton.disabled = !confirm || cancelSent;

    const audioLocked = activeSpeech && audio?.state !== "running";
    tokenForm.hidden = Boolean(token);
    changeToken.hidden = online || !token;
    enableAudio.hidden = !online || confirm || !audioLocked;

    let hint = feedback;
    if (!online) {
      hint = token ? "Reconnecting automatically." : "";
    } else if (confirm) {
      if (cancelSent) hint = "Cancel sent.";
      else if (presentation?.sent) hint = "Confirmation sent.";
      else if (canReplayCart()) {
        hint = "Tap Hold to order to hear the cart again.";
      } else if (audioLocked) hint = "Press Hold to order to enable audio.";
      else if (!hint && !presentation?.heard) hint = "Waiting for the cart presentation.";
    } else if (labCard) {
      if (!hint && !labCard.sent && !labHeard()) hint = "Waiting for the beaver to read the card.";
    } else if (!hint) {
      if (listening) hint = "Release to send.";
      else if (mic && !mic.released) hint = "Opening microphone…";
      else if (audioLocked) hint = "Enable audio to hear the beaver.";
      else hint = "Hold the beaver to talk. Tap to repeat.";
    }
    hintLabel.textContent = hint;
    renderLabCard();
    if (faceChanged) draw();
    if (enteringConfirm) window.scrollTo(0, 0);
  }

  function clearPresentation() {
    cancelOrderPress();
    presentation = null;
    cancelSent = false;
    orderButton.style.setProperty("--hold", 0);
  }

  function removeSpeech(speech) {
    speeches.delete(speech.message.id);
    if (activeSpeech === speech) activeSpeech = null;
    speech.controller?.abort();
    for (const node of speech.sources) node.stop();
    if (chimes.delete(speech.chime)) speech.chime.stop();
  }

  function cancelSpeech(id) {
    const speech = speeches.get(id);
    if (speech) removeSpeech(speech);
    if (presentation?.id === id) {
      cancelOrderPress();
      presentation.heard = false;
      presentation.audioUnavailable = true;
    }
  }

  function clearSpeech() {
    for (const id of speeches.keys()) cancelSpeech(id);
    for (const tone of chimes) tone.stop();
  }

  function recoverState(connection) {
    state = null;
    thinkingAfterRelease = false;
    textOnlyCaption = null;
    feedback = "Waiting for the relay to resend the state.";
    clearPresentation();
    clearSpeech();
    send({ type: "tap" }, connection);
    render();
  }

  function endsOrder(previous, next) {
    if (!previous) return false;
    const cartEmpty = next.items_count === 0 && next.total === null;
    return (previous.mood === "ordered" && next.mood !== "ordered")
      || (cartEmpty && (previous.items_count > 0 || previous.total !== null))
      || (cartEmpty && next.mood === "idle" && !next.caption
        && (previous.mood !== "idle" || Boolean(previous.caption)))
      || (previous.mood !== "error" && next.mood === "error");
  }

  function receiveSpeech(message, connection) {
    if (presentation?.id === message.id || speeches.has(message.id)) return;
    const streamed = message.stream === true;
    // In confirm mood the relay alerts specifically for the armed cart presentation.
    const cartSpeech = streamed
      ? message.source === "relay" && message.alert === true : message.source !== "agent";
    const silent = !streamed && message.audio_url == null;
    const holding = Boolean(mic && !mic.released);
    thinkingAfterRelease = false;
    feedback = "";
    if (state.mood === "confirm" && cartSpeech && !cancelSent) {
      clearPresentation();
      if (hasCartTotal(state)) {
        presentation = {
          id: message.id, total: state.total, audioUnavailable: silent || holding,
          heard: false, sent: false, retryRequested: false,
        };
      }
    }
    // A speak header can already be in flight when this browser starts a turn.
    if (holding) return;
    if (silent) {
      if (state.mood !== "ordered") textOnlyCaption = message.text;
      acknowledgeSpeech(message, connection);
      return;
    }
    speeches.set(message.id, {
      message, connection, pending: [], pendingSamples: 0,
      sources: new Set(), nextTime: 0, ended: false, hasAudio: false,
    });
    playSpeech();
  }

  function connect() {
    if (!token) return;
    const url = new URL("/ws", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    url.searchParams.set("token", token);
    const connection = new WebSocket(url);
    connection.binaryType = "arraybuffer";
    socket = connection;
    connection.addEventListener("open", () => {
      if (!legacyVoice) send({ type: "hello", stream: true }, connection);
    });

    connection.addEventListener("message", (event) => {
      if (socket !== connection) return;
      if (typeof event.data !== "string") {
        receiveSpeechChunk(event.data);
        return;
      }
      let message;
      try {
        message = JSON.parse(event.data);
      } catch {
        recoverState(connection);
        return;
      }

      if (message?.type === "state") {
        if (!validState(message)) {
          recoverState(connection);
          return;
        }
        retryDelay = 500;
        if (state?.mood === "confirm" && message.mood !== "confirm") clearPresentation();
        if (endsOrder(state, message)) {
          for (const [id, speech] of speeches) {
            if (speech.message.source !== "agent") cancelSpeech(id);
          }
          playSpeech();
        }
        updateCart(message);
        state = message;
        thinkingAfterRelease = false;
        textOnlyCaption = null;
        feedback = "";
        if (state.mood === "confirm" || state.mood === "ordered") renderCart();
        render();
      } else if (message?.type === "agent_card") {
        showAgentLogo(message.agent ? message : null);
      } else if (message?.type === "card") {
        setLabCard(message.id ? message : null);
      } else if (message?.type === "transcript" && typeof message.text === "string") {
        textOnlyCaption = message.text;
        if (!message.text) thinkingAfterRelease = false;
        render();
      } else if (message?.type === "speak_cancel") {
        if (message.id === undefined) {
          clearSpeech();
          clearPresentation();
        } else {
          cancelSpeech(message.id);
          playSpeech();
        }
        render();
      } else if (message?.type === "speak_end") {
        const speech = speeches.get(message.id);
        if (speech?.message.stream === true) {
          speech.ended = true;
          playPendingStream(speech);
        }
      } else if (state && message?.type === "speak" && Number.isSafeInteger(message.id)) {
        receiveSpeech(message, connection);
        render();
      }
    });

    connection.addEventListener("close", (event) => {
      if (socket !== connection) return;
      legacyVoice = !legacyVoice && event.code === 1003;
      disconnect();
      retryTimer = setTimeout(connect, retryDelay);
      retryDelay = Math.min(retryDelay * 2, 8000);
    });
  }

  function disconnect() {
    const connection = socket;
    socket = null;
    state = null;
    thinkingAfterRelease = false;
    textOnlyCaption = null;
    feedback = "";
    cancelTalkPress();
    discardMic();
    clearPresentation();
    clearSpeech();
    setLabCard(null);
    labPlayed.clear(); // the lab counts speech played per connection, so a new one starts unheard
    connection?.close();
    render();
  }

  tokenForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const value = tokenInput.value.trim();
    if (!value) return;
    token = value;
    tokenInput.value = "";
    try { sessionStorage.setItem(storageKey, token); } catch {}
    unlockAudio();
    render();
    connect();
  });

  changeToken.addEventListener("click", () => {
    clearTimeout(retryTimer);
    token = "";
    try { sessionStorage.removeItem(storageKey); } catch {}
    cartKey = null;
    autoReplayRequested = false;
    disconnect();
    tokenInput.focus();
  });

  function audioContext() {
    if (!audio) {
      audio = new AudioContext();
      audio.addEventListener("statechange", render);
    }
    return audio;
  }

  function unlockAudio() {
    try {
      void audioContext().resume().catch(() => {
        feedback = "Audio could not start. Try enabling it again.";
        render();
      });
    } catch {
      feedback = "Audio is unavailable in this browser.";
      render();
    }
  }

  enableAudio.addEventListener("click", unlockAudio);

  function playReleaseChime() {
    if (audio?.state !== "running") return;
    playChime(audio);
  }

  function playChime(context, speech) {
    const start = context.currentTime;
    try {
      const end = start + 0.12;
      const tone = context.createOscillator();
      const volume = context.createGain();
      tone.type = "sine";
      tone.frequency.setValueAtTime(660, start);
      tone.frequency.exponentialRampToValueAtTime(880, start + 0.045);
      volume.gain.setValueAtTime(0, start);
      volume.gain.linearRampToValueAtTime(0.06, start + 0.012);
      volume.gain.linearRampToValueAtTime(0, end);
      tone.connect(volume);
      volume.connect(context.destination);
      tone.addEventListener("ended", () => {
        chimes.delete(tone);
        tone.disconnect();
        volume.disconnect();
      }, { once: true });
      tone.start(start);
      tone.stop(end);
      chimes.add(tone);
      if (speech) speech.chime = tone;
      return end;
    } catch {
      return start;
    }
  }

  function waitForAudio(context, signal) {
    if (context.state === "running" || signal.aborted) return Promise.resolve();
    return new Promise((resolve) => {
      function ready() {
        if (context.state !== "running" && !signal.aborted) return;
        context.removeEventListener("statechange", ready);
        signal.removeEventListener("abort", ready);
        resolve();
      }
      context.addEventListener("statechange", ready);
      signal.addEventListener("abort", ready, { once: true });
    });
  }

  async function downloadSpeech(url, controller) {
    const deadline = setTimeout(() => controller.abort(), wavDownloadMs);
    try {
      const response = await fetch(url, {
        headers: { "X-Beaver-Token": token },
        cache: "no-store",
        redirect: "error",
        signal: controller.signal,
      });
      if (!response.ok) throw new Error("Could not download speech");
      return await response.arrayBuffer();
    } finally {
      clearTimeout(deadline);
    }
  }

  async function playWav(speech) {
    speech.controller = new AbortController();
    const { signal } = speech.controller;
    try {
      const url = new URL(speech.message.audio_url, location.href);
      if (url.origin !== location.origin) throw new Error("Invalid audio origin");
      const context = audioContext();
      const wav = await downloadSpeech(url, speech.controller);
      if (signal.aborted) return;
      const buffer = await context.decodeAudioData(wav);
      await waitForAudio(context, signal);
      if (signal.aborted) return;
      speech.ended = true;
      scheduleBuffer(speech, buffer);
    } catch {
      speechFailed(speech);
    }
  }

  function receiveSpeechChunk(frame) {
    if (frame.byteLength < 4) return;
    const data = new DataView(frame);
    const speech = speeches.get(data.getUint32(0, true));
    if (speech?.message.stream !== true || speech.ended) return;
    const samples = (frame.byteLength - 4) / 2;
    if (!Number.isInteger(samples) || !samples) {
      speechFailed(speech);
      return;
    }
    try {
      const buffer = audioContext().createBuffer(1, samples, pcmRate);
      const channel = buffer.getChannelData(0);
      for (let i = 0; i < samples; i++) channel[i] = data.getInt16(4 + i * 2, true) / 32768;
      speech.pending.push(buffer);
      speech.pendingSamples += samples;
    } catch {
      speechFailed(speech);
      return;
    }
    playPendingStream(speech);
  }

  function playPendingStream(speech) {
    if (activeSpeech !== speech) return;
    // The audio clock can pass the last sample before its ended event is delivered.
    const hasAudioAhead = speech.sources.size > 0 && speech.nextTime > audio.currentTime;
    const minimumSamples = speech.hasAudio ? rebufferSamples : startBufferSamples;
    if (!hasAudioAhead && !speech.ended && speech.pendingSamples < minimumSamples) return;

    try {
      for (const buffer of speech.pending) scheduleBuffer(speech, buffer);
    } catch {
      speechFailed(speech);
      return;
    }
    speech.pending.length = 0;
    speech.pendingSamples = 0;
    finishIfPlayed(speech);
  }

  function scheduleBuffer(speech, buffer) {
    const context = audioContext();
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(context.destination);
    const startsPlayback = !speech.sources.size || speech.nextTime <= context.currentTime;
    if (!speech.hasAudio && speech.message.alert) speech.nextTime = playChime(context, speech);
    const start = Math.max(context.currentTime, speech.nextTime);
    source.addEventListener("ended", () => {
      source.disconnect();
      speech.sources.delete(source);
      if (activeSpeech !== speech || speech.sources.size) return;
      textOnlyCaption = null;
      if (speech.ended) finishIfPlayed(speech);
      else render();
    }, { once: true });
    try {
      source.start(start);
    } catch (error) {
      source.disconnect();
      throw error;
    }
    speech.nextTime = start + buffer.duration;
    speech.sources.add(source);
    speech.hasAudio = true;
    if (startsPlayback) {
      speech.startTime = start;
      render();
    }
  }

  function finishIfPlayed(speech) {
    if (activeSpeech !== speech || !speech.ended || speech.pending.length || speech.sources.size) return;
    if (!speech.hasAudio) {
      speechFailed(speech);
      return;
    }
    acknowledgeSpeech(speech.message, speech.connection);
    removeSpeech(speech);
    playSpeech();
    render();
  }

  function speechFailed(speech) {
    if (speeches.get(speech.message.id) !== speech) return;
    feedback = "Couldn’t play the beaver’s audio.";
    if (presentation?.id === speech.message.id) {
      presentation.audioUnavailable = true;
      if (!autoReplayRequested && send({ type: "tap" }, speech.connection)) {
        autoReplayRequested = true;
        presentation.retryRequested = true;
      }
    }
    removeSpeech(speech);
    playSpeech();
    render();
  }

  function playSpeech() {
    if (activeSpeech || !speeches.size) return;
    const speech = speeches.values().next().value;
    activeSpeech = speech;
    if (speech.message.stream === true) playPendingStream(speech);
    else void playWav(speech);
  }

  // A press ends on release, departure from the target, or loss of focus.
  function bindPress(button, start, { pointerOnly = false } = {}) {
    let press = null;
    function finish(canceled) {
      if (!press) return;
      const current = press;
      press = null;
      if (current.pointer != null && button.hasPointerCapture(current.pointer)) {
        button.releasePointerCapture(current.pointer);
      }
      current.end(canceled);
    }

    button.addEventListener("pointerdown", (event) => {
      if (press || !event.isPrimary || event.button !== 0) return;
      event.preventDefault();
      const current = { pointer: event.pointerId, x: event.clientX, y: event.clientY };
      // A mood change can move the talk button while the finger stays in place.
      if (!pointerOnly) current.bounds = button.getBoundingClientRect();
      current.end = start(performance.now(), () => press === current
        && button.hasPointerCapture(current.pointer)
        && document.elementFromPoint(current.x, current.y) === button);
      if (!current.end) return;
      press = current;
      button.setPointerCapture(event.pointerId);
    });
    button.addEventListener("pointermove", (event) => {
      if (press?.pointer !== event.pointerId) return;
      press.x = event.clientX;
      press.y = event.clientY;
      const rect = press.bounds ?? button.getBoundingClientRect();
      if (!(event.buttons & 1) || press.x < rect.left || press.x > rect.right
        || press.y < rect.top || press.y > rect.bottom) finish(true);
    });
    button.addEventListener("pointerup", (event) => {
      if (press?.pointer === event.pointerId) finish(false);
    });
    for (const type of ["pointercancel", "lostpointercapture"]) {
      button.addEventListener(type, (event) => {
        if (press?.pointer === event.pointerId) finish(true);
      });
    }

    if (!pointerOnly) {
      button.addEventListener("keydown", (event) => {
        if (event.key !== " " && event.key !== "Enter") return;
        event.preventDefault();
        if (press || event.repeat) return;
        const end = start(performance.now());
        if (end) press = { key: event.key, end };
      });
      button.addEventListener("keyup", (event) => {
        if (press?.key === event.key) finish(false);
      });
    }
    button.addEventListener("blur", () => finish(true));
    return () => finish(true);
  }

  const cancelTalkPress = bindPress(talkButton, (started) => {
    if (!connected() || !state || state.mood === "confirm" || mic) return;
    const recording = { connection: socket, turn: ++turn, uploadFrames: legacyVoice ? [] : null };
    mic = recording;
    talkPressed = true;
    thinkingAfterRelease = false;
    feedback = "";
    clearSpeech();
    if (!recording.uploadFrames) send({ type: "ptt_start", turn: recording.turn }, recording.connection);
    unlockAudio();
    void startMic(recording);
    render();
    return (canceled) => {
      talkPressed = false;
      if (canceled || performance.now() - started < tapMs) {
        if (mic === recording) finishTurn("ptt_cancel");
        if (!canceled) send({ type: "tap" }, recording.connection);
      } else if (mic === recording) {
        thinkingAfterRelease = true;
        recording.released = true;
        feedback = "";
        if (recording.node) recording.node.port.postMessage("stop");
        else {
          if (!recording.full) {
            feedback = "Hold again when the microphone is ready.";
            thinkingAfterRelease = false;
          }
          finishTurn("ptt_end");
        }
        playReleaseChime();
      }
      render();
    };
  });

  async function startMic(recording) {
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("Microphone requires localhost or HTTPS");
      }
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true },
      });
      if (mic !== recording) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      recording.stream = stream;
      const context = audioContext();
      recorderModule ??= context.audioWorklet.addModule(scriptUrl).catch((error) => {
        recorderModule = null;
        throw error;
      });
      await recorderModule;
      if (mic !== recording) return;
      if (context.state !== "running") throw new Error("Audio context is suspended");

      recording.source = context.createMediaStreamSource(stream);
      const node = new AudioWorkletNode(context, recorderName, {
        channelCount: 1,
        channelCountMode: "explicit",
      });
      recording.node = node;
      node.port.onmessage = ({ data }) => {
        if (mic !== recording) return;
        if (data !== null) {
          if (recording.uploadFrames) recording.uploadFrames.push(data);
          else if (connected() && socket === recording.connection) recording.connection.send(data);
          return;
        }
        if (recording.released) finishTurn("ptt_end");
        else {
          closeMic(recording);
          recording.full = true;
          feedback = "15-second limit reached. Release to send.";
        }
        render();
      };
      node.addEventListener("processorerror", () => micFailed(recording));
      recording.source.connect(node);
      node.connect(context.destination); // The worklet outputs silence.
      render();
    } catch (error) {
      micFailed(recording, error);
    }
  }

  function closeMic(recording) {
    recording.source?.disconnect();
    recording.node?.disconnect();
    recording.node?.port.close();
    recording.stream?.getTracks().forEach((track) => track.stop());
    recording.source = recording.node = recording.stream = null;
  }

  function discardMic() {
    if (!mic) return;
    closeMic(mic);
    mic = null;
  }

  function finishTurn(type) {
    const recording = mic;
    discardMic();
    if (!recording.uploadFrames) {
      send({ type, turn: recording.turn }, recording.connection);
    } else if (type === "ptt_end" && recording.uploadFrames.length) {
      void postAudio(recording);
    } else {
      thinkingAfterRelease = false;
    }
  }

  async function postAudio(recording) {
    try {
      const response = await fetch("/audio", {
        method: "POST",
        headers: { "X-Beaver-Token": token, "Content-Type": "application/octet-stream" },
        body: new Blob(recording.uploadFrames),
        redirect: "error",
      });
      if (!response.ok) throw new Error("Recording upload failed");
    } catch {
      if (socket === recording.connection && turn === recording.turn) {
        thinkingAfterRelease = false;
        feedback = "Couldn’t send the recording. Hold to try again.";
        render();
      }
    }
  }

  function micFailed(recording, error) {
    if (mic !== recording) return;
    finishTurn("ptt_cancel");
    thinkingAfterRelease = false;
    feedback = error?.name === "NotAllowedError"
      ? "Allow microphone access in your browser, then try again."
      : "Microphone unavailable. Open on localhost or HTTPS and try again.";
    render();
  }

  function canReplayCart() {
    if (state?.mood !== "confirm" || !hasCartTotal(state) || cancelSent) return false;
    return presentation ? presentation.audioUnavailable && !presentation.retryRequested : !activeSpeech;
  }

  const cancelOrderPress = bindPress(orderButton, (started, pointerOnTarget) => {
    if (!canOrder()) {
      if (canReplayCart()) {
        const cart = presentation;
        return (canceled) => {
          if (!canceled && performance.now() - started < tapMs && cart === presentation
            && canReplayCart() && send({ type: "tap" })) {
            if (cart) cart.retryRequested = true;
            render();
          }
        };
      }
      if (activeSpeech) unlockAudio();
      return;
    }

    const armed = presentation;
    function fill(now) {
      if (document.hidden || !canOrder() || presentation !== armed) {
        cancelOrderPress();
        return;
      }
      const progress = Math.min(1, (now - started) / holdMs);
      orderButton.style.setProperty("--hold", progress);
      if (progress < 1) {
        orderFrame = requestAnimationFrame(fill);
      } else if (!pointerOnTarget()) {
        cancelOrderPress();
      } else if (send({ type: "confirm_hold", id: armed.id, total: totalLabel.textContent })) {
        armed.sent = true;
        render();
      }
    }
    orderFrame = requestAnimationFrame(fill);
    return () => {
      cancelAnimationFrame(orderFrame);
      if (!armed.sent) orderButton.style.setProperty("--hold", 0);
    };
  }, { pointerOnly: true });

  cancelButton.addEventListener("click", () => {
    cancelOrderPress();
    if (state?.mood === "confirm" && !cancelSent && send({ type: "cancel" })) {
      clearPresentation();
      cancelSent = true;
      render();
    }
  });

  function labHeard() {
    return labCard?.speak_id != null && labPlayed.has(labCard.speak_id);
  }

  function canHoldLabCard() {
    return connected() && Boolean(labCard) && !labCard.sent && labHeard();
  }

  function setLabCard(next) {
    if (labCard?.id !== next?.id) {
      cancelLabPress();
      labHold.style.setProperty("--hold", 0);
    }
    labCard = next && { ...next, sent: labCard?.id === next.id && labCard.sent };
    render();
  }

  function renderLabCard() {
    labCardPanel.hidden = !labCard;
    screen.toggleAttribute("data-lab-card", Boolean(labCard));
    if (!labCard) return;
    byId("lab-card-title").textContent = labCard.title ?? "";
    byId("lab-card-detail").textContent = labCard.detail ?? "";
    byId("lab-card-text").textContent = labCard.text ?? "";
    labHold.textContent = labCard.bar ?? "Hold to start";
    labHold.setAttribute("aria-disabled", String(!canHoldLabCard()));
    labCancel.textContent = labCard.cancel ?? "Cancel";
    labCancel.disabled = !connected() || labCard.sent;
  }

  // A press that began before the readback was played can never become a hold: the bar checks at touch-down.
  const cancelLabPress = bindPress(labHold, (started, pointerOnTarget) => {
    if (!canHoldLabCard()) return;
    const armed = labCard.id;
    function fill(now) {
      if (document.hidden || labCard?.id !== armed || !canHoldLabCard()) {
        cancelLabPress();
        return;
      }
      const progress = Math.min(1, (now - started) / holdMs);
      labHold.style.setProperty("--hold", progress);
      if (progress < 1) {
        labFrame = requestAnimationFrame(fill);
      } else if (!pointerOnTarget()) {
        cancelLabPress();
      } else if (send({ type: "confirm_hold", id: armed })) {
        labCard.sent = true;
        renderLabCard();
      }
    }
    labFrame = requestAnimationFrame(fill);
    return () => {
      cancelAnimationFrame(labFrame);
      if (!labCard?.sent) labHold.style.setProperty("--hold", 0);
    };
  }, { pointerOnly: true });

  labCancel.addEventListener("click", () => {
    cancelLabPress();
    if (labCard && !labCard.sent && send({ type: "cancel", id: labCard.id })) {
      labCard.sent = true;
      renderLabCard();
    }
  });

  function cancelPresses() {
    cancelTalkPress();
    cancelOrderPress();
    cancelLabPress();
  }

  window.addEventListener("blur", cancelPresses);
  document.addEventListener("visibilitychange", cancelPresses);
  window.addEventListener("scroll", cancelOrderPress, { capture: true });
  window.addEventListener("scroll", cancelLabPress, { capture: true });
  window.addEventListener("resize", cancelOrderPress);
  window.visualViewport?.addEventListener("scroll", cancelOrderPress);
  window.visualViewport?.addEventListener("resize", cancelOrderPress);

  // 64×48 pixel poses and palette ported from docs/preview.html.
  const palette = {
    fur: "#8A5A35", darkFur: "#5B3A22", belly: "#DDB98E", tooth: "#F6A23A",
    darkTooth: "#E48A22", nose: "#2A1A12", white: "#FFF8EC",
    log: "#A9743F", darkLog: "#74491F", lightLog: "#C08A52",
  };
  const skies = {
    asleep: "#1C2A4A", idle: "#C5DECF", listening: "#BFE3DC",
    thinking: "#BFE3DC", speaking: "#C5DECF", confirm: "#FFD98A",
    ordered: "#FFE680", tracking: "#9FB4C4", error: "#E3B1A6", no_backend: "#66737E",
  };
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
  let frame = 0;

  function rect(x, y, width, height, color) {
    canvas.fillStyle = color;
    canvas.fillRect(x, y, width, height);
  }

  function roundRect(x, y, width, height, color) {
    rect(x + 2, y, width - 4, height, color);
    rect(x + 1, y + 1, width - 2, height - 2, color);
    rect(x, y + 2, width, height - 4, color);
  }

  function eye(x, y, pose) {
    const { nose, darkFur, white } = palette;
    if (pose === "closed") {
      rect(x - 1, y + 1, 4, 1, nose);
    } else if (pose === "happy") {
      rect(x - 1, y + 1, 1, 1, nose);
      rect(x, y, 2, 1, nose);
      rect(x + 2, y + 1, 1, 1, nose);
    } else if (pose === "focused") {
      rect(x, y + 1, 2, 2, nose);
      rect(x - 1, y - 1, 4, 1, darkFur);
    } else if (pose === "cross") {
      rect(x - 1, y, 1, 1, nose);
      rect(x + 2, y, 1, 1, nose);
      rect(x, y + 1, 2, 1, nose);
      rect(x - 1, y + 2, 1, 1, nose);
      rect(x + 2, y + 2, 1, 1, nose);
    } else {
      rect(x, y, 2, 3, nose);
      rect(x, y, 1, 1, white);
    }
  }

  function draw() {
    const mood = screen.dataset.faceMood;
    const tick = reduceMotion.matches ? 0 : frame;
    const { fur, darkFur, belly, tooth, darkTooth, nose, white, log, darkLog, lightLog } = palette;
    rect(0, 0, 64, 48, skies[mood]);
    if (mood === "asleep") {
      for (const [x, y] of [[6, 5], [15, 12], [38, 4], [58, 17], [10, 24], [30, 9]]) {
        if ((tick + x) % 7) rect(x, y, 1, 1, white);
      }
      roundRect(50, 4, 8, 8, "#F4EBC8");
    }
    if (mood === "thinking") roundRect(6, 14, 8, 8, "#FFD45E");
    rect(0, 41, 64, 7, log);
    rect(0, 41, 64, 1, lightLog);
    rect(0, 43, 64, 1, darkLog);
    rect(0, 46, 64, 1, darkLog);
    for (let i = 0; i < 6; i++) {
      rect(4 + i * 11, 41, 1, 2, darkLog);
      rect(9 + i * 11, 44, 1, 2, darkLog);
    }

    const bob = mood === "asleep" ? (tick >> 3) % 2 : 0;
    const head = 9 + bob;
    const tail = 33 + bob + (mood === "thinking" ? (tick >> 2) % 2 : 0);
    roundRect(40, tail, 11, 7, darkFur);
    for (let i = 0; i < 3; i++) {
      rect(43 + i * 3, tail + 2, 1, 1, fur);
      rect(42 + i * 3, tail + 4, 1, 1, fur);
    }
    rect(25, 40, 4, 1, darkFur);
    rect(35, 40, 4, 1, darkFur);
    roundRect(23, 26 + bob, 18, 14 - bob, fur);
    roundRect(27, 29 + bob, 10, 10 - bob, belly);
    roundRect(20, head - 2, 6, 6, darkFur);
    roundRect(38, head - 2, 6, 6, darkFur);
    rect(22, head - 1, 2, 2, "#C99072");
    rect(40, head - 1, 2, 2, "#C99072");
    roundRect(21, head, 22, 17, fur);
    roundRect(26, head + 9, 12, 8, belly);
    rect(30, head + 9, 4, 2, nose);
    const open = (playing && frame % 2 === 1) || mood === "ordered";
    if (open) rect(29, head + 12, 6, 4, nose);
    else rect(29, head + 11, 6, 1, darkFur);
    rect(30, head + 12, 2, open ? 2 : 3, tooth);
    rect(32, head + 12, 2, open ? 2 : 3, darkTooth);

    const pose = { asleep: "closed", no_backend: "closed", thinking: "focused",
      error: "cross", ordered: "happy" }[mood];
    eye(26, head + 5, pose);
    eye(36, head + 5, pose);

    if (mood === "thinking") {
      roundRect(24, 32, 16, 8, "#D5DEE0");
      rect(31, 35, 2, 2, white);
      rect(21, 32 + (tick % 2), 4, 3, darkFur);
      rect(39, 32 + ((tick + 1) % 2), 4, 3, darkFur);
    } else {
      rect(21, 29 + bob, 3, 5, darkFur);
      rect(40, 29 + bob, 3, 5, darkFur);
    }

    if (mood === "listening") {
      for (let i = 0; i < 3; i++) {
        const height = 2 + ((tick + i * 2) % 4) * 2;
        rect(5 + i * 3, 24 - height / 2, 2, height, nose);
        rect(51 + i * 3, 24 - height / 2, 2, height, nose);
      }
    }
  }

  render();
  setInterval(() => {
    frame++;
    draw();
  }, 125);
  connect();
})();
