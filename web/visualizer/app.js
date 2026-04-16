(function () {
  const connEl = document.getElementById("conn");
  const beatPhraseEl = document.getElementById("beatPhrase");
  const beatAbsEl = document.getElementById("beatAbs");
  const bpmEl = document.getElementById("bpm");
  const beatFlashEl = document.getElementById("beatFlash");
  const phraseBarEl = document.getElementById("phraseBar");
  const sceneListEl = document.getElementById("sceneList");
  const bandsEl = document.getElementById("bands");
  const votesEl = document.getElementById("votes");
  const switchToggle = document.getElementById("switchToggle");
  const autoReanchorToggle = document.getElementById("autoReanchorToggle");
  const lockoutBeatsEl = document.getElementById("lockoutBeats");
  const dropOffsetSlider = document.getElementById("dropOffsetSlider");
  const dropOffsetVal = document.getElementById("dropOffsetVal");

  let ws;
  let reconnectTimer;
  const WS_PATH = "/ws";
  // Must not rely on snapshot alone: early WS frames may omit phrase_scenes.
  const PHRASE_SCENE_NAMES = new Set(["ambient", "build", "drop"]);

  function wsUrl() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return proto + "//" + location.host + WS_PATH;
  }

  function send(cmd) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(cmd));
      return true;
    }
    console.warn("Visualizer: WebSocket not open; command not sent:", cmd);
    if (connEl) {
      connEl.textContent = "Not connected — command not sent";
      connEl.classList.remove("ok");
    }
    return false;
  }

  var suppressNextReanchorClick = false;

  function trySendReanchor(ev, btn) {
    if (!btn || !sceneListEl.contains(btn)) {
      return;
    }
    const name = btn.getAttribute("data-scene");
    if (!name) {
      return;
    }
    if (ev.type === "pointerdown" && ev.button !== 0) {
      return;
    }
    const isPhrase = PHRASE_SCENE_NAMES.has(name);
    const strobeExtra = switchToggle ? switchToggle.checked : true;
    const payload = {
      type: "reanchor",
      scene: name,
      switch_scene: isPhrase ? true : strobeExtra,
    };
    const ok = send(payload);
    console.info("Visualizer: Re-anchor", name, ok ? "(sent)" : "(not sent)", payload);
  }

  // Delegation on #sceneList. High-frequency WS updates call renderScenes(), which
  // replaces the list DOM; that can run between mousedown and mouseup and cancel the
  // synthetic click. pointerdown fires first — handle it so the command still sends.
  // Skip rebuild when scene payload unchanged (see renderScenes) to keep clicks stable.
  if (sceneListEl) {
    sceneListEl.addEventListener(
      "pointerdown",
      function (ev) {
        const btn = ev.target.closest("button.reanchor");
        if (!btn) {
          return;
        }
        const pt = ev.pointerType || "";
        if (pt === "mouse" || pt === "pen" || pt === "touch") {
          trySendReanchor(ev, btn);
          suppressNextReanchorClick = true;
        }
      },
      true
    );
    sceneListEl.addEventListener("click", function (ev) {
      const btn = ev.target.closest("button.reanchor");
      if (!btn) {
        return;
      }
      if (suppressNextReanchorClick) {
        suppressNextReanchorClick = false;
        return;
      }
      trySendReanchor(ev, btn);
    });
  }

  function scenesRenderSignature(data) {
    const scenes = data.scenes || {};
    const keys = Object.keys(scenes).sort();
    const ordered = {};
    for (let i = 0; i < keys.length; i++) {
      ordered[keys[i]] = scenes[keys[i]];
    }
    const phraseExtra = (data.phrase_scenes || []).slice().sort();
    return JSON.stringify({
      scenes: ordered,
      current: data.current_scene,
      phrase_scenes: phraseExtra,
    });
  }

  function renderScenes(data) {
    const scenes = data.scenes || {};
    const current = data.current_scene;
    const phraseSet = new Set([
      ...PHRASE_SCENE_NAMES,
      ...(data.phrase_scenes || []),
    ]);

    const sig = scenesRenderSignature(data);
    if (sceneListEl.dataset.sceneSig === sig) {
      return;
    }
    sceneListEl.dataset.sceneSig = sig;

    sceneListEl.innerHTML = "";
    for (const [name, id] of Object.entries(scenes)) {
      const li = document.createElement("li");
      li.className = "scene-item";

      const left = document.createElement("div");
      left.className = "scene-name";
      const label = document.createElement("span");
      label.textContent = name;
      left.appendChild(label);

      const idSpan = document.createElement("span");
      idSpan.className = "scene-id";
      idSpan.textContent = "#" + id;
      left.appendChild(idSpan);

      if (current === name) {
        const badge = document.createElement("span");
        badge.className = "badge on";
        badge.textContent = "Live";
        left.appendChild(badge);
      } else if (name === "strobe") {
        const badge = document.createElement("span");
        badge.className = "badge strobe";
        badge.textContent = "FX";
        left.appendChild(badge);
      }

      const actions = document.createElement("div");
      actions.className = "scene-actions";

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "reanchor";
      btn.setAttribute("data-scene", name);
      if (name === "strobe") {
        btn.textContent = "Re-anchor + pulse";
      } else if (phraseSet.has(name)) {
        btn.textContent = "Re-anchor";
      } else {
        btn.textContent = "Re-anchor";
      }
      actions.appendChild(btn);

      li.appendChild(left);
      li.appendChild(actions);
      sceneListEl.appendChild(li);
    }
  }

  function renderBands(bands) {
    if (!bands || typeof bands !== "object") {
      bandsEl.innerHTML = "";
      return;
    }
    const keys = Object.keys(bands);
    if (!keys.length) {
      bandsEl.innerHTML = "";
      return;
    }
    bandsEl.innerHTML = "";
    for (const key of keys) {
      const v = Number(bands[key]) || 0;
      const pct = Math.min(100, Math.max(0, v * 100));
      const row = document.createElement("div");
      row.className = "band-row";
      row.innerHTML =
        '<span class="band-name"></span>' +
        '<div class="band-track"><div class="band-fill"></div></div>' +
        '<span class="band-val"></span>';
      row.querySelector(".band-name").textContent = key.replace("_", " ");
      row.querySelector(".band-fill").style.width = pct + "%";
      row.querySelector(".band-val").textContent = v.toFixed(2);
      bandsEl.appendChild(row);
    }
  }

  function renderVotes(votes) {
    if (!votes || typeof votes !== "object") {
      votesEl.innerHTML = "";
      return;
    }
    const keys = Object.keys(votes);
    const max = Math.max(1, ...keys.map((k) => Number(votes[k]) || 0));
    votesEl.innerHTML = "";
    for (const key of keys) {
      const n = Number(votes[key]) || 0;
      const pct = (n / max) * 100;
      const row = document.createElement("div");
      row.className = "vote-row";
      row.innerHTML =
        '<span class="vote-name"></span>' +
        '<div class="vote-track"><div class="vote-fill"></div></div>' +
        '<span class="vote-n"></span>';
      row.querySelector(".vote-name").textContent = key;
      row.querySelector(".vote-fill").style.width = pct + "%";
      row.querySelector(".vote-n").textContent = String(n);
      votesEl.appendChild(row);
    }
  }

  let lastBeatFlash = false;

  function onMessage(ev) {
    let data;
    try {
      data = JSON.parse(ev.data);
    } catch (_) {
      return;
    }

    beatPhraseEl.textContent = String(data.beat_phrase ?? 0);
    beatAbsEl.textContent = String(data.beat_absolute ?? 0);
    bpmEl.textContent = (Number(data.bpm) || 0).toFixed(1);

    const phraseBeats = Math.max(1, Number(data.phrase_beats) || 64);
    const pos = Number(data.phrase_position) || 0;
    phraseBarEl.style.width = ((pos / phraseBeats) * 100).toFixed(2) + "%";

    const isBeat = !!data.is_beat;
    if (isBeat && !lastBeatFlash) {
      beatPhraseEl.classList.add("pulse");
      beatFlashEl.classList.add("on");
      setTimeout(function () {
        beatPhraseEl.classList.remove("pulse");
        beatFlashEl.classList.remove("on");
      }, 90);
    }
    lastBeatFlash = isBeat;

    renderBands(data.bands);
    renderVotes(data.votes);
    renderScenes(data);

    if (autoReanchorToggle && data.automatic_reanchor !== undefined) {
      const ar = !!data.automatic_reanchor;
      if (autoReanchorToggle.checked !== ar) {
        autoReanchorToggle.checked = ar;
      }
    }
    if (
      lockoutBeatsEl &&
      data.reanchor_lockout_beats !== undefined &&
      document.activeElement !== lockoutBeatsEl
    ) {
      lockoutBeatsEl.value = String(data.reanchor_lockout_beats);
    }
    if (
      dropOffsetSlider &&
      data.drop_flash_offset !== undefined &&
      document.activeElement !== dropOffsetSlider
    ) {
      var intVal = Math.round(data.drop_flash_offset * 100);
      dropOffsetSlider.value = String(intVal);
      setOffsetLabel(intVal);
    }
  }

  if (autoReanchorToggle) {
    autoReanchorToggle.addEventListener("change", function () {
      send({
        type: "phrase_settings",
        automatic_reanchor: autoReanchorToggle.checked,
      });
    });
  }
  if (lockoutBeatsEl) {
    lockoutBeatsEl.addEventListener("change", function () {
      const n = parseInt(lockoutBeatsEl.value, 10);
      if (!isFinite(n) || n < 1) {
        return;
      }
      send({ type: "phrase_settings", reanchor_lockout_beats: n });
    });
  }
  function setOffsetLabel(intVal) {
    if (!dropOffsetVal) return;
    var seconds = intVal / 100;
    var sign = seconds > 0 ? "+" : "";
    dropOffsetVal.textContent = sign + seconds.toFixed(2) + " s";
    dropOffsetVal.className =
      "offset-val" +
      (seconds < 0 ? " offset-early" : seconds > 0 ? " offset-late" : "");
  }

  if (dropOffsetSlider) {
    dropOffsetSlider.addEventListener("input", function () {
      setOffsetLabel(parseInt(dropOffsetSlider.value, 10));
    });
    dropOffsetSlider.addEventListener("change", function () {
      var seconds = parseInt(dropOffsetSlider.value, 10) / 100;
      send({ type: "drop_flash_offset", offset: seconds });
    });
  }

  if (switchToggle) {
    switchToggle.addEventListener("change", function () {
      console.info(
        "Strobe-only option (applies on next strobe Re-anchor):",
        switchToggle.checked
      );
    });
  }

  function connect() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    connEl.textContent = "Connecting…";
    connEl.classList.remove("ok");

    ws = new WebSocket(wsUrl());
    ws.onopen = function () {
      connEl.textContent = "Connected";
      connEl.classList.add("ok");
    };
    ws.onclose = function () {
      connEl.textContent = "Disconnected — retrying…";
      connEl.classList.remove("ok");
      reconnectTimer = setTimeout(connect, 1500);
    };
    ws.onerror = function () {
      ws.close();
    };
    ws.onmessage = onMessage;
  }

  connect();
})();
