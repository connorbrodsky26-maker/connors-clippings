(() => {
  "use strict";

  const state = {
    snapshot: null,
    wizardStep: 1,
    audioCtx: null,
  };

  const els = {
    headerPill: document.getElementById("header-status-pill"),
    headerText: document.getElementById("header-status-text"),
    powerToggle: document.getElementById("power-toggle"),
    powerLabel: document.getElementById("power-label"),
    chimeBtn: document.getElementById("chime-btn"),
    minBtn: document.getElementById("min-btn"),
    closeBtn: document.getElementById("close-btn"),
    heroCard: document.getElementById("hero-card"),
    heroTitle: document.getElementById("hero-title"),
    heroHotkeyBadge: document.getElementById("hero-hotkey-badge"),
    hotkeyKeyLabel: document.getElementById("hotkey-key-label"),
    hotkeyStateText: document.getElementById("hotkey-state-text"),
    checklistRows: document.getElementById("checklist-rows"),
    lockedGameLabel: document.getElementById("locked-game-label"),
    friendsCountPill: document.getElementById("friends-count-pill"),
    friendsList: document.getElementById("friends-list"),
    footerBuffer: document.getElementById("footer-buffer"),
    openWizardBtn: document.getElementById("open-wizard-btn"),
    openSettingsBtn: document.getElementById("open-settings-btn"),
    wizardModal: document.getElementById("wizard-modal"),
    wizardCloseBtn: document.getElementById("wizard-close-btn"),
    wizardStepCounter: document.getElementById("wizard-step-counter"),
    wizPrevBtn: document.getElementById("wiz-prev-btn"),
    wizNextBtn: document.getElementById("wiz-next-btn"),
    settingsModal: document.getElementById("settings-modal"),
    settingsCloseBtn: document.getElementById("settings-close-btn"),
    settingsCancelBtn: document.getElementById("settings-cancel-btn"),
    settingsForm: document.getElementById("settings-form"),
    settingsWizardBtn: document.getElementById("settings-wizard-btn"),
    testClipBtn: document.getElementById("test-clip-btn"),
    toastContainer: document.getElementById("toast-container"),
  };

  function hasPyApi() {
    return window.pywebview && window.pywebview.api;
  }

  function showToast(message, level = "info") {
    const div = document.createElement("div");
    div.className = `toast ${level}`;
    div.textContent = message;
    els.toastContainer.appendChild(div);
    setTimeout(() => {
      div.remove();
    }, 4200);
  }

  function playChime(kind = "trigger") {
    if (state.snapshot && state.snapshot.config && !state.snapshot.config.chime_enabled) {
      return;
    }
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      if (!state.audioCtx) {
        state.audioCtx = new AudioCtx();
      }
      const ctx = state.audioCtx;
      if (ctx.state === "suspended") {
        ctx.resume();
      }
      const now = ctx.currentTime;
      const notes = kind === "uploaded" ? [659.25, 880.0] : [587.33, 880.0];
      notes.forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(freq, now + idx * 0.08);
        gain.gain.setValueAtTime(0.0001, now + idx * 0.08);
        gain.gain.exponentialRampToValueAtTime(0.08, now + idx * 0.08 + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.08 + 0.22);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + idx * 0.08);
        osc.stop(now + idx * 0.08 + 0.24);
      });
    } catch (_err) {
      // AudioContext unavailable in headless environment
    }
  }

  function renderChecklist(checks) {
    els.checklistRows.innerHTML = "";
    (checks || []).forEach((item) => {
      const row = document.createElement("div");
      row.className = `check-row${item.ok ? "" : " failing"}`;

      const left = document.createElement("div");
      left.className = "check-left";

      const icon = document.createElement("span");
      icon.innerHTML = item.ok
        ? `<svg class="check-icon pass" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>`
        : `<svg class="check-icon fail" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>`;

      const textWrap = document.createElement("div");
      textWrap.className = "check-text";

      const label = document.createElement("span");
      label.className = "check-label";
      label.textContent = item.label;
      textWrap.appendChild(label);

      if (!item.ok && item.hint) {
        const hint = document.createElement("span");
        hint.className = "check-hint";
        hint.textContent = item.hint;
        textWrap.appendChild(hint);
      }

      left.appendChild(icon);
      left.appendChild(textWrap);
      row.appendChild(left);

      if (!item.ok) {
        const fixBtn = document.createElement("button");
        fixBtn.type = "button";
        fixBtn.className = "fix-link";
        fixBtn.textContent = "Fix";
        fixBtn.addEventListener("click", () => {
          if (item.fix_target === "settings") {
            openSettingsModal();
          } else {
            openWizard(Number(item.fix_step || 2));
          }
        });
        row.appendChild(fixBtn);
      }

      els.checklistRows.appendChild(row);
    });
  }

  function renderFriends(friends) {
    const list = friends || [];
    els.friendsCountPill.textContent = String(list.length);
    els.friendsList.innerHTML = "";
    if (!list.length) {
      const empty = document.createElement("div");
      empty.className = "friends-empty";
      empty.textContent = "No friends connected yet";
      els.friendsList.appendChild(empty);
      return;
    }

    const labelMap = {
      ready: "Ready",
      not_ready: "Offline",
      paused: "Paused",
    };

    list.forEach((f) => {
      const row = document.createElement("div");
      row.className = "friend-row";

      const name = document.createElement("span");
      name.className = "friend-name";
      name.textContent = f.player_name;

      const badge = document.createElement("span");
      const status = f.status || "not_ready";
      badge.className = `friend-badge friend-${status}`;
      badge.textContent = labelMap[status] || status;

      row.appendChild(name);
      row.appendChild(badge);
      els.friendsList.appendChild(row);
    });
  }

  function renderAutoSetupStatus(snap) {
    const setup = (snap && snap.obs_setup) || {};
    const obs = (snap && snap.obs) || {};
    const notInstalledCard = document.getElementById("auto-obs-not-installed");
    const installedCard = document.getElementById("auto-obs-installed");
    const statusPill = document.getElementById("auto-setup-status-pill");
    if (!notInstalledCard || !installedCard) return;

    const installed = Boolean(setup.installed || obs.connected);
    notInstalledCard.classList.toggle("hidden", installed);
    installedCard.classList.toggle("hidden", !installed);

    if (statusPill) {
      if (obs.connected && obs.replay_buffer_active && obs.audio_tracks_ready) {
        statusPill.className = "wiz-live-pill pass";
        statusPill.textContent = "OBS is fully configured & ready!";
      } else if (setup.profile_exists) {
        statusPill.className = "wiz-live-pill pass";
        statusPill.textContent = "OBS installed (ConnorsClippings profile found)";
      } else {
        statusPill.className = "wiz-live-pill";
        statusPill.textContent = "OBS Studio detected — ready for 1-Click Setup";
      }
    }
  }

  function renderWizardLiveStatus(snap) {
    const obs = snap.obs || {};
    const cfg = snap.config || {};
    const port = cfg.obs_port || 4455;
    const p1 = document.getElementById("wiz-obs-status-1");
    const p2 = document.getElementById("wiz-obs-status-2");
    const p3 = document.getElementById("wiz-obs-status-3");
    const p4 = document.getElementById("wiz-obs-status-4");
    const hintBox = document.getElementById("wiz-step4-hint");

    p1.className = `wiz-live-pill ${obs.connected ? "pass" : "fail"}`;
    p1.textContent = obs.connected
      ? "OBS Studio detected & running"
      : "Waiting for OBS Studio...";

    p2.className = `wiz-live-pill ${obs.connected ? "pass" : "fail"}`;
    p2.textContent = obs.connected
      ? `Connected to OBS on port ${port}`
      : `Not connected to OBS on port ${port}`;

    if (obs.connected && obs.replay_buffer_active) {
      p3.className = "wiz-live-pill pass";
      p3.textContent = "Replay Buffer enabled & running";
    } else if (obs.connected && obs.replay_buffer_available) {
      p3.className = "wiz-live-pill warn";
      p3.textContent = "Replay Buffer enabled in OBS — click Start Replay Buffer";
    } else if (obs.connected) {
      p3.className = "wiz-live-pill fail";
      p3.textContent = "Replay Buffer not enabled in OBS yet (follow Steps 1–5)";
    } else {
      p3.className = "wiz-live-pill fail";
      p3.textContent = "Connect OBS in Step 2 first";
    }

    if (obs.connected && obs.audio_tracks_ready && obs.replay_buffer_active) {
      p4.className = "wiz-live-pill pass";
      p4.textContent = "ConnorsClippings scene, 2 audio tracks & Replay Buffer ready";
      if (hintBox) hintBox.classList.add("hidden");
    } else if (obs.connected && obs.audio_tracks_ready) {
      p4.className = "wiz-live-pill warn";
      p4.textContent = "Scene & 2 audio tracks ready (Replay Buffer not running yet)";
    } else {
      p4.className = "wiz-live-pill fail";
      p4.textContent = "Scene or Track 1/2 audio routing not configured yet";
    }
  }

  function applySnapshot(snap) {
    if (!snap) return;
    state.snapshot = snap;

    const appState = snap.state || "not_ready"; // ready | not_ready | paused
    const armed = Boolean(snap.armed);
    const cfg = snap.config || {};

    // Header pill
    els.headerPill.classList.remove("status-online", "status-alert", "status-paused");
    if (appState === "ready") {
      els.headerPill.classList.add("status-online");
      els.headerText.textContent = "Online";
    } else if (appState === "paused") {
      els.headerPill.classList.add("status-paused");
      els.headerText.textContent = "Paused";
    } else {
      els.headerPill.classList.add("status-alert");
      els.headerText.textContent = "Alert";
    }

    // Power toggle
    els.powerToggle.classList.toggle("armed", armed);
    els.powerToggle.setAttribute("aria-checked", String(armed));
    els.powerLabel.textContent = armed ? "ARMED" : "OFF";

    // Chime button
    els.chimeBtn.classList.toggle("active", Boolean(cfg.chime_enabled));

    // Hero card
    els.heroCard.classList.remove("state-ready", "state-not_ready", "state-paused");
    els.heroCard.classList.add(`state-${appState}`);

    const hk = cfg.hotkey || "F9";
    els.hotkeyKeyLabel.textContent = hk;
    if (appState === "ready") {
      els.heroTitle.textContent = "READY TO CLIP";
      els.heroHotkeyBadge.classList.remove("muted");
      els.hotkeyStateText.textContent = "Press to clip squad";
    } else if (appState === "paused") {
      els.heroTitle.textContent = "PAUSED";
      els.heroHotkeyBadge.classList.add("muted");
      els.hotkeyStateText.textContent = "Hotkey disabled";
    } else {
      els.heroTitle.textContent = "NOT READY";
      els.heroHotkeyBadge.classList.add("muted");
      els.hotkeyStateText.textContent = "Resolve checks below";
    }

    // Locked game
    els.lockedGameLabel.textContent = snap.locked_game
      ? `Locked: ${snap.locked_game}`
      : "Auto-detect idle";

    // Buffer footer
    els.footerBuffer.textContent = `${cfg.buffer_seconds || 30}s Video Buffer`;

    renderChecklist(snap.checks);
    renderFriends(snap.friends);
    renderAutoSetupStatus(snap);
    renderWizardLiveStatus(snap);
  }

  // Wizard & Auto-Setup Navigation
  function setWizardMode(mode, manualStep = 1) {
    const autoView = document.getElementById("wizard-auto-view");
    const manualView = document.getElementById("wizard-manual-view");
    const modalTitle = document.getElementById("wizard-modal-title");
    const isManual = mode === "manual";

    autoView.classList.toggle("hidden", isManual);
    manualView.classList.toggle("hidden", !isManual);
    els.wizardStepCounter.classList.toggle("hidden", !isManual);
    modalTitle.textContent = isManual ? "Manual Setup Guide" : "OBS 1-Click Setup";
    if (isManual) {
      setWizardStep(manualStep);
    }
  }

  function setWizardStep(step) {
    state.wizardStep = Math.max(1, Math.min(4, step));
    els.wizardStepCounter.textContent = `Step ${state.wizardStep} of 4`;
    document.querySelectorAll(".wiz-tab").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.step) === state.wizardStep);
    });
    document.querySelectorAll(".wiz-pane").forEach((pane) => {
      pane.classList.toggle("hidden", Number(pane.dataset.step) !== state.wizardStep);
    });
    els.wizPrevBtn.disabled = state.wizardStep === 1;
    els.wizNextBtn.textContent = state.wizardStep === 4 ? "Done" : "Next";
  }

  function openWizard(step = 1, manual = false) {
    if (state.snapshot && state.snapshot.config) {
      const cfg = state.snapshot.config;
      document.getElementById("wiz-obs-password").value = cfg.obs_password || "";
      document.getElementById("wiz-wgc-toggle").checked = cfg.capture_mode === "window_capture";
      document.getElementById("wiz-rnnoise-toggle").checked = Boolean(cfg.mic_rnnoise);
      document.getElementById("auto-wgc-toggle").checked = cfg.capture_mode === "window_capture";
      document.getElementById("auto-rnnoise-toggle").checked = Boolean(cfg.mic_rnnoise);
      document.getElementById("auto-launch-toggle").checked =
        cfg.auto_launch_obs !== undefined ? Boolean(cfg.auto_launch_obs) : true;
    }
    setWizardMode(manual ? "manual" : "auto", step || 1);
    els.wizardModal.classList.remove("hidden");
  }

  function closeWizard() {
    els.wizardModal.classList.add("hidden");
  }

  function resetConfirmUI() {
    const panel = document.getElementById("reset-confirm-panel");
    const chk = document.getElementById("reset-disable-ws");
    const confirmBtn = document.getElementById("confirm-reset-btn");
    if (panel) panel.classList.add("hidden");
    if (chk) chk.checked = false;
    if (confirmBtn) {
      confirmBtn.disabled = false;
      confirmBtn.textContent = "Confirm Reset";
    }
  }

  function openSettingsModal() {
    const cfg = (state.snapshot && state.snapshot.config) || {};
    document.getElementById("cfg-player-name").value = cfg.player_name || "";
    document.getElementById("cfg-obs-port").value = cfg.obs_port || 4455;
    document.getElementById("cfg-obs-password").value = cfg.obs_password || "";
    document.getElementById("cfg-relay-url").value = cfg.relay_ws_url || "";
    document.getElementById("cfg-apps-script-url").value = cfg.apps_script_url || "";
    document.getElementById("cfg-room-secret").value = cfg.room_secret || "";
    document.getElementById("cfg-upload-secret").value = cfg.upload_secret || "";
    document.getElementById("cfg-capture-mode").value = cfg.capture_mode || "game_capture";
    document.getElementById("cfg-extra-game-exes").value = cfg.extra_game_exes || "";
    document.getElementById("cfg-auto-lock").checked = Boolean(cfg.auto_lock_game);
    document.getElementById("cfg-auto-launch-obs").checked = Boolean(cfg.auto_launch_obs);
    document.getElementById("cfg-rnnoise").checked = Boolean(cfg.mic_rnnoise);
    document.getElementById("cfg-keep-local").checked = Boolean(cfg.keep_local_copy);
    document.getElementById("cfg-min-tray").checked = Boolean(cfg.minimize_to_tray);
    resetConfirmUI();
    els.settingsModal.classList.remove("hidden");
  }

  function closeSettingsModal() {
    resetConfirmUI();
    els.settingsModal.classList.add("hidden");
  }

  // Event bindings
  els.powerToggle.addEventListener("click", async () => {
    if (!hasPyApi()) return;
    const snap = await window.pywebview.api.toggle_armed();
    applySnapshot(snap);
  });

  els.chimeBtn.addEventListener("click", async () => {
    if (!hasPyApi()) return;
    const snap = await window.pywebview.api.toggle_chime();
    applySnapshot(snap);
    if (snap.config && snap.config.chime_enabled) {
      playChime("trigger");
    }
  });

  els.minBtn.addEventListener("click", () => {
    if (hasPyApi()) window.pywebview.api.minimize_window();
  });

  els.closeBtn.addEventListener("click", () => {
    if (hasPyApi()) window.pywebview.api.close_window();
  });

  els.openWizardBtn.addEventListener("click", () => openWizard(1, false));
  els.wizardCloseBtn.addEventListener("click", closeWizard);
  document.getElementById("auto-done-btn").addEventListener("click", closeWizard);
  document.getElementById("open-manual-wizard-btn").addEventListener("click", () => setWizardMode("manual", 1));
  document.getElementById("back-to-auto-btn").addEventListener("click", () => setWizardMode("auto"));
  els.openSettingsBtn.addEventListener("click", openSettingsModal);
  els.settingsCloseBtn.addEventListener("click", closeSettingsModal);
  els.settingsCancelBtn.addEventListener("click", closeSettingsModal);

  els.settingsWizardBtn.addEventListener("click", () => {
    closeSettingsModal();
    openWizard(1, false);
  });

  document.getElementById("auto-install-obs-btn").addEventListener("click", async () => {
    if (!hasPyApi()) return;
    const res = await window.pywebview.api.install_obs();
    showToast(res.message || "Installing OBS Studio...", "info");
  });

  document.getElementById("auto-download-obs-link").addEventListener("click", () => {
    if (hasPyApi()) window.pywebview.api.open_obs_download();
  });

  document.getElementById("auto-recheck-obs-btn").addEventListener("click", async () => {
    if (!hasPyApi()) return;
    const snap = await window.pywebview.api.get_state();
    applySnapshot(snap);
    if (snap.obs_setup && snap.obs_setup.installed) {
      showToast("OBS Studio detected!", "success");
    } else {
      showToast("OBS Studio still not detected", "info");
    }
  });

  document.getElementById("auto-setup-run-btn").addEventListener("click", async () => {
    if (!hasPyApi()) return;
    const progressList = document.getElementById("auto-progress-list");
    const runBtn = document.getElementById("auto-setup-run-btn");
    progressList.classList.remove("hidden");
    progressList.querySelectorAll(".auto-step-row").forEach((row) => {
      row.classList.remove("running", "done", "error");
    });
    runBtn.disabled = true;
    runBtn.textContent = "Configuring OBS...";

    const useWgc = document.getElementById("auto-wgc-toggle").checked;
    const rnnoise = document.getElementById("auto-rnnoise-toggle").checked;
    const autoLaunch = document.getElementById("auto-launch-toggle").checked;

    const res = await window.pywebview.api.run_one_click_obs_setup(
      useWgc ? "window_capture" : "game_capture",
      rnnoise,
      autoLaunch
    );
    if (!res.ok) {
      runBtn.disabled = false;
      runBtn.textContent = "1-Click Auto-Setup OBS";
      showToast(res.error || "Could not start auto-setup", "error");
    }
  });

  document.querySelectorAll(".wiz-tab").forEach((btn) => {
    btn.addEventListener("click", () => setWizardStep(Number(btn.dataset.step)));
  });

  els.wizPrevBtn.addEventListener("click", () => setWizardStep(state.wizardStep - 1));
  els.wizNextBtn.addEventListener("click", () => {
    if (state.wizardStep >= 4) {
      closeWizard();
    } else {
      setWizardStep(state.wizardStep + 1);
    }
  });

  document.getElementById("download-obs-btn").addEventListener("click", () => {
    if (hasPyApi()) window.pywebview.api.open_obs_download();
  });

  document.getElementById("wiz-save-ws-btn").addEventListener("click", async () => {
    if (!hasPyApi()) return;
    const pwd = document.getElementById("wiz-obs-password").value;
    const snap = await window.pywebview.api.update_obs_password(pwd);
    applySnapshot(snap);
    showToast(snap.obs && snap.obs.connected ? "Connected to OBS WebSocket" : "Saved password; waiting for OBS", "info");
  });

  async function handleStartReplayBuffer() {
    if (!hasPyApi()) return;
    const res = await window.pywebview.api.start_replay_buffer();
    applySnapshot(res.snapshot);
    showToast(
      res.ok ? "OBS Replay Buffer started" : (res.error || "Could not start Replay Buffer"),
      res.ok ? "success" : "error"
    );
  }

  document.getElementById("wiz-start-rb-btn").addEventListener("click", handleStartReplayBuffer);
  document.getElementById("wiz-start-rb-btn-2").addEventListener("click", handleStartReplayBuffer);

  document.getElementById("wiz-auto-config-btn").addEventListener("click", async () => {
    if (!hasPyApi()) return;
    const useWgc = document.getElementById("wiz-wgc-toggle").checked;
    const rnnoise = document.getElementById("wiz-rnnoise-toggle").checked;
    const hintBox = document.getElementById("wiz-step4-hint");
    const res = await window.pywebview.api.auto_configure_obs(
      useWgc ? "window_capture" : "game_capture",
      rnnoise
    );
    applySnapshot(res.snapshot);
    if (!res.ok) {
      if (hintBox) hintBox.classList.add("hidden");
      showToast(`OBS setup failed: ${res.error}`, "error");
      return;
    }
    if (res.replay_buffer_started) {
      if (hintBox) hintBox.classList.add("hidden");
      showToast("Scene configured & Replay Buffer started!", "success");
    } else if (res.replay_buffer_hint) {
      if (hintBox) {
        hintBox.textContent = res.replay_buffer_hint;
        hintBox.classList.remove("hidden");
      }
      showToast("Scene configured! Enable Replay Buffer in Step 3.", "info");
    } else {
      showToast("ConnorsClippings scene configured!", "success");
    }
  });

  els.settingsForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!hasPyApi()) return;
    const payload = {
      player_name: document.getElementById("cfg-player-name").value.trim(),
      obs_port: Number(document.getElementById("cfg-obs-port").value || 4455),
      obs_password: document.getElementById("cfg-obs-password").value,
      relay_ws_url: document.getElementById("cfg-relay-url").value.trim(),
      apps_script_url: document.getElementById("cfg-apps-script-url").value.trim(),
      room_secret: document.getElementById("cfg-room-secret").value,
      upload_secret: document.getElementById("cfg-upload-secret").value,
      capture_mode: document.getElementById("cfg-capture-mode").value,
      extra_game_exes: document.getElementById("cfg-extra-game-exes").value.trim(),
      auto_lock_game: document.getElementById("cfg-auto-lock").checked,
      auto_launch_obs: document.getElementById("cfg-auto-launch-obs").checked,
      mic_rnnoise: document.getElementById("cfg-rnnoise").checked,
      keep_local_copy: document.getElementById("cfg-keep-local").checked,
      minimize_to_tray: document.getElementById("cfg-min-tray").checked,
    };
    const snap = await window.pywebview.api.save_settings(payload);
    applySnapshot(snap);
    closeSettingsModal();
    showToast("Settings saved", "success");
  });

  els.testClipBtn.addEventListener("click", async () => {
    if (!hasPyApi()) return;
    closeSettingsModal();
    showToast("Starting solo Test Clip...", "info");
    const res = await window.pywebview.api.trigger_test_clip();
    if (!res.ok) {
      showToast(res.error || "Test Clip failed", "error");
    }
  });

  document.getElementById("open-reset-confirm-btn").addEventListener("click", () => {
    const panel = document.getElementById("reset-confirm-panel");
    if (panel) {
      panel.classList.remove("hidden");
      panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  });

  document.getElementById("cancel-reset-btn").addEventListener("click", () => {
    resetConfirmUI();
  });

  document.getElementById("confirm-reset-btn").addEventListener("click", async () => {
    if (!hasPyApi()) return;
    const confirmBtn = document.getElementById("confirm-reset-btn");
    const disableWs = Boolean(document.getElementById("reset-disable-ws").checked);
    confirmBtn.disabled = true;
    confirmBtn.textContent = "Resetting...";

    try {
      const res = await window.pywebview.api.reset_setup(disableWs);
      if (!res || !res.ok) {
        confirmBtn.disabled = false;
        confirmBtn.textContent = "Confirm Reset";
        showToast((res && res.error) || "Reset failed", "error");
        return;
      }
      closeSettingsModal();
      if (res.snapshot) {
        applySnapshot(res.snapshot);
      }
      showToast("Setup reset cleanly. Ready for fresh onboarding!", "success");
      openWizard(1, false);
    } catch (err) {
      confirmBtn.disabled = false;
      confirmBtn.textContent = "Confirm Reset";
      showToast(`Reset failed: ${err}`, "error");
    }
  });

  // Global bridge hooks called by Python via window.evaluate_js(...)
  window.__ccUpdateState = applySnapshot;
  window.__ccToast = showToast;
  window.__ccChime = playChime;
  window.__ccSetupProgress = (ev) => {
    if (!ev) return;
    const row = document.querySelector(`.auto-step-row[data-step="${ev.step_id}"]`);
    if (!row) return;
    row.classList.remove("running", "done", "error");
    if (ev.status) row.classList.add(ev.status);
    const textEl = row.querySelector(".auto-step-text");
    if (textEl && ev.detail) {
      textEl.textContent = ev.detail;
    }
  };
  window.__ccSetupComplete = (res) => {
    const runBtn = document.getElementById("auto-setup-run-btn");
    if (runBtn) {
      runBtn.disabled = false;
      runBtn.textContent = "1-Click Auto-Setup OBS";
    }
    const pill = document.getElementById("auto-setup-status-pill");
    if (pill && res) {
      pill.className = `wiz-live-pill ${res.ok ? "pass" : "fail"}`;
      pill.textContent = res.ok
        ? "OBS 1-Click Auto-Setup complete!"
        : (res.error || "OBS Auto-Setup failed");
    }
  };

  window.addEventListener("pywebviewready", async () => {
    if (!hasPyApi()) return;
    const snap = await window.pywebview.api.get_state();
    applySnapshot(snap);
    if (snap.config && !snap.config.player_name) {
      openSettingsModal();
      showToast("Enter your Player Name to join the squad", "info");
    }
  });
})();
