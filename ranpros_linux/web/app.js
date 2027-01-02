(() => {
  "use strict";

  const POLL_MS = 2000;
  const STATUS_LABELS = {
    pending: "Pendiente",
    executing: "Enviando",
    executed: "Ejecutada",
    failed: "Fallida",
    rejected: "Rechazada",
    expired: "Caducada",
    safe_mode: "Modo seguro",
  };
  const REASON_LABELS = {
    signal: "señal",
    below_threshold: "prob. < umbral",
    body_below_threshold: "cuerpo insuficiente",
    invalid_sl_distance: "SL inválido",
    stale_bar: "vela vencida",
    no_entry_price: "sin precio",
    features_invalid: "features inválidas",
    no_candles: "sin velas",
  };

  const $ = (id) => document.getElementById(id);
  const dom = {
    loginView: $("login-view"),
    appView: $("app-view"),
    loginForm: $("login-form"),
    loginUser: $("login-user"),
    loginPassword: $("login-password"),
    loginError: $("login-error"),
    loginSubmit: $("login-submit"),
    logoutBtn: $("logout-btn"),
    connectionPill: $("connection-pill"),
    balanceValue: $("balance-value"),
    modeValue: $("mode-value"),
    nextScan: $("next-scan"),
    accountValue: $("account-value"),
    modelValue: $("model-value"),
    pendingBadge: $("pending-badge"),
    pendingList: $("pending-list"),
    pendingEmpty: $("pending-empty"),
    manualDisabledNote: $("manual-disabled-note"),
    historyBody: $("history-body"),
    historyEmpty: $("history-empty"),
    refreshBtn: $("refresh-btn"),
    scanTime: $("scan-time"),
    scanEvaluated: $("scan-evaluated"),
    scanSignals: $("scan-signals"),
    scanProb: $("scan-prob"),
    symbolsList: $("symbols-list"),
    reasonsLine: $("reasons-line"),
    configList: $("config-list"),
    contractsList: $("contracts-list"),
    contractsEmpty: $("contracts-empty"),
    contractsBadge: $("contracts-badge"),
    lastUpdate: $("last-update"),
    confirmModal: $("confirm-modal"),
    confirmSummary: $("confirm-summary"),
    confirmWarning: $("confirm-warning"),
    confirmError: $("confirm-error"),
    confirmCancel: $("confirm-cancel"),
    confirmSend: $("confirm-send"),
    toast: $("toast"),
  };

  let currentState = null;
  let currentCapabilities = null;
  let pollTimer = null;
  let toastTimer = null;
  let modalSignalId = null;
  let sending = false;
  let lastStateKey = "";

  // ------------------------------------------------------------------ utils
  function fmtMoney(value, digits = 2) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
    return `$${Number(value).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
  }

  function fmtNumber(value, digits = 2) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
    return Number(value).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function fmtProb(value) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
    return `${(Number(value) * 100).toFixed(1)}%`;
  }

  function fmtTime(isoOrTs) {
    if (!isoOrTs) return "—";
    const d = typeof isoOrTs === "number" ? new Date(isoOrTs * 1000) : new Date(isoOrTs);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function fmtDateTime(tsSeconds) {
    if (!tsSeconds) return "—";
    const d = new Date(tsSeconds * 1000);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toLocaleString("es-ES", {
      day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
  }

  function fmtCountdown(expiresAtTs) {
    if (!expiresAtTs) return "—";
    const left = Math.max(0, Math.ceil(Number(expiresAtTs) - Date.now() / 1000));
    const mm = String(Math.floor(left / 60)).padStart(2, "0");
    const ss = String(left % 60).padStart(2, "0");
    return `${mm}:${ss}`;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showToast(message, kind = "ok") {
    clearTimeout(toastTimer);
    dom.toast.textContent = message;
    dom.toast.className = `toast ${kind === "error" ? "toast-error" : "toast-ok"}`;
    dom.toast.hidden = false;
    toastTimer = setTimeout(() => { dom.toast.hidden = true; }, 4200);
  }

  function showError(node, message) {
    if (!message) {
      node.hidden = true;
      node.textContent = "";
      return;
    }
    node.textContent = message;
    node.hidden = false;
  }

  // ------------------------------------------------------------------ auth
  function showLogin() {
    $("av-dialog").close();
    $("av-symbol").value = $("history-symbol").value = "";
    switchView(false);
    stopPolling();
    currentState = null;
    currentCapabilities = null;
    dom.appView.hidden = true;
    dom.loginView.hidden = false;
    closeModal();
    dom.loginPassword.value = "";
    setTimeout(() => dom.loginUser.focus(), 30);
  }

  function showApp() {
    dom.loginView.hidden = true;
    dom.appView.hidden = false;
    showError(dom.loginError, "");
  }

  async function apiFetch(url, options = {}) {
    const opts = { credentials: "same-origin", ...options };
    opts.headers = { ...(options.headers || {}) };
    if (opts.method === "POST") opts.headers["X-Requested-With"] = "ranpros-dashboard";
    if (opts.body && !opts.headers["Content-Type"]) {
      opts.headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(url, opts);
    let data = null;
    try { data = await resp.json(); } catch (_) { data = null; }
    if (resp.status === 401 && url !== "/api/login") {
      showLogin();
      const err = new Error("auth_required");
      err.auth = true;
      throw err;
    }
    if (!resp.ok) {
      const message = (data && data.error) || `Error HTTP ${resp.status}`;
      const err = new Error(message);
      err.status = resp.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  dom.loginForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    showError(dom.loginError, "");
    dom.loginSubmit.disabled = true;
    dom.loginSubmit.textContent = "Entrando…";
    try {
      await apiFetch("/api/login", {
        method: "POST",
        body: JSON.stringify({
          username: dom.loginUser.value.trim(),
          password: dom.loginPassword.value,
        }),
      });
      dom.loginPassword.value = "";
      showApp();
      await loadState();
      startPolling();
    } catch (err) {
      showError(dom.loginError, err.message || "No se pudo iniciar sesión");
    } finally {
      dom.loginSubmit.disabled = false;
      dom.loginSubmit.textContent = "Entrar al panel";
    }
  });

  dom.logoutBtn.addEventListener("click", async () => {
    try { await apiFetch("/api/logout", { method: "POST" }); } catch (_) { /* ignorar */ }
    showLogin();
  });

  const labels = {
    compatible: "Compatible al consultar", incompatible: "Incompatible con los mínimos",
    unverifiable: "Sin verificar", win: "Ganadora", loss: "Perdedora", draw: "Empate",
    yes: "Sí", no: "No", unknown: "No sé",
  };
  let pages = [null], nextPage, generation = 0, lastPage = "", edited, reading = false;
  let feedSymbols = [];
  function symbolOptions(select, names) {
    const key = JSON.stringify(names);
    if (select.dataset.names === key) return;
    const selected = select.value;
    select.dataset.names = key;
    select.replaceChildren(new Option("Todos los índices", ""),
      ...names.map(name => new Option(name.replace(/ Index$/, ""), name)));
    select.value = names.includes(selected) ? selected : "";
  }
  function updateFeedSymbols() {
    const view = $("av-filter").value;
    symbolOptions($("av-symbol"), feedSymbols.filter(name => {
      const volatility = name.startsWith("Volatility ");
      if (view === "shadow" || view === "volatility") return volatility;
      return view !== "boom_crash" || !volatility;
    }));
  }
  function switchView(alerts) {
    $("radar-view").hidden = alerts;
    $("alerts").hidden = !alerts;
    $("radar-tab").setAttribute("aria-pressed", String(!alerts));
    $("alerts-tab").setAttribute("aria-pressed", String(alerts));
    pages = [null];
    loadAlerts(true);
  }
  $("radar-tab").onclick = () => switchView(false);
  $("alerts-tab").onclick = () => switchView(true);
  $("av-filter").onchange = () => { updateFeedSymbols(); switchView(true); };
  $("av-symbol").onchange = () => switchView(true);
  $("history-symbol").onchange = renderHistory;
  $("av-next").onclick = () => { pages.push(nextPage); loadAlerts(true); };
  $("av-prev").onclick = () => { pages.pop(); loadAlerts(true); };

  const actions = { BUY: "Comprar", SELL: "Vender", ABSTAIN: "Abstenerse" };
  const shadowReasons = {
    invalid_history: "Historial incompleto o vela inválida", stale: "Vela desactualizada",
    neither: "Riesgo de fallo en ambos sentidos", insufficient_edge: "Ventaja insuficiente",
    close_scores: "Diferencia insuficiente", edge: "Supera el filtro de simulación",
  };
  function shadowRow(r) {
    const row = el("article", "av-row");
    const title = el("div", "", r.symbol);
    title.append(el("small", "", fmtDateTime(r.time)));
    const action = el("div", "av-caution", actions[r.action]);
    action.append(el("small", "", shadowReasons[r.reason]));
    const values = el("div", "mono");
    const outcome = {tp:"TP", sl:"SL", ambiguous:"Ambiguo", timeout:"Sin toque", gap:"Sin datos"};
    if (r.scores) {
      values.append(el("div", "", `Compra ${fmtProb(r.scores[0])} · Venta ${fmtProb(r.scores[1])}`),
        el("small", "", `Ninguna ${fmtProb(r.scores[2])}`));
    }
    const result = el("div", "", r.buy ? `Compra: ${outcome[r.buy]} · Venta: ${outcome[r.sell]}`
      : r.scores ? "Pendiente · 60 M1" : "Sin evaluación");
    row.append(title, action, values, result);
    return row;
  }

  function pathRow(r) {
    const row = el("article", "av-row path-row");
    const title = el("div");
    title.append(el("strong", "", r.symbol), el("small", "", `Cierre ${fmtDateTime(r.time)}`),
      el("div", "", `Inicio ${fmtTime(r.start)}`), el("small", "", `1 R = ${fmtNumber(r.risk, 5)} puntos`));
    row.append(title);
    const profiles = {long:"Largo", short:"Corto", uncertain:"Indefinido"};
    const outcome = v => v === 1 ? "Sí" : v === 0 ? "No" : "Ambiguo";
    for (const [side, offset, label] of [["buy", 0, "Compra"], ["sell", 2, "Venta"]]) {
      const block = el("div");
      const results = r.actual === "gap" ? "Sin datos" : !r.actual ? "Pendiente"
        : `${outcome(r.actual[offset])} / ${outcome(r.actual[offset+1])}`;
      block.append(el("strong", "", `${label} · ${profiles[r[side]]}`),
        el("div", "", `1,5 R en 5 min · ${fmtProb(r.scores[offset])}`),
        el("div", "", `3 R en 30 min · ${fmtProb(r.scores[offset+1])}`),
        el("small", "", `Alcanzado: ${results}`));
      row.append(block);
    }
    if (r.spike) {
      const spike = el("div");
      const observed = !r.spike_actual ? "Pendiente" : r.spike_actual[0] < 0 ? "Sin ticks completos"
        : r.spike_actual[0] ? "Sí, primer minuto" : r.spike_actual[1] ? "Sí, minutos 2–5" : "No";
      spike.append(el("strong", "av-caution", `Spike ${r.up ? "alcista" : "bajista"}`),
        el("div", "", `1 min ${fmtProb(r.spike[0])} · 5 min ${fmtProb(r.spike[1])}`),
        el("small", "", `Base histórica: ${fmtProb(r.base[0])} / ${fmtProb(r.base[1])}`),
        el("small", "", `Observado: ${observed}`));
      row.append(spike);
    }
    return row;
  }

  function alertRow(r) {
    const row = el("article", "av-row");
    const title = el("div");
    title.append(el("small", "", fmtDateTime(r.time)), el("strong", "", r.symbol),
      el("b", "", `${r.direction} · ${r.contract} ×${r.multiplier}`));
    const caution = r.experiment === "volatility" ? "Experimental · modelo sin validar en Volatility"
      : r.experiment === "zero_wick" ? "Experimental · sin mecha de riesgo" : "";
    if (caution) title.append(el("small", "av-caution", caution));
    const check = el("div", r.outcome === "compatible" ? "av-good" : "av-caution", labels[r.outcome]);
    check.append(el("small", "", `Mín. ${r.currency} · SL ${r.sl_min ?? "—"} · TP ${r.tp_min ?? "—"}`));
    const prices = el("div", "", `Referencia ${r.reference}`);
    prices.append(el("strong", "", `SL ${r.sl} · TP ${r.tp}`),
      el("small", "", `${r.currency} · Stake ${r.stake} · SL ${r.sl_amount} · TP ${r.tp_amount}`));
    const log = el("div", "", !r.decision ? "Sin registrar" : r.decision === "skipped" ? "No tomada" : "Tomada");
    if (r.decision === "taken") log.append(el("small", "", `Entrada ${r.entry ?? "—"}`),
      el("b", "", `${labels[r.result] || "Pendiente"} · TP: ${labels[r.touched] || "Pendiente"}`));
    const button = el("button", "btn btn-ghost", r.decision ? "Editar" : "Registrar");
    button.onclick = () => {
      edited = r;
      $("av-title").textContent = `${r.symbol} · ${r.direction}`;
      $("av-info").textContent = [fmtDateTime(r.time), labels[r.outcome], caution].filter(Boolean).join(" · ");
      $("av-error").textContent = "";
      $("av-choice").value = r.decision || "";
      $("av-entry").value = r.entry ?? "";
      $("av-result").value = r.result || "";
      $("av-tp").value = r.touched || "";
      $("av-choice").onchange();
      $("av-dialog").showModal();
    };
    row.append(title, check, prices, log, button);
    return row;
  }

  async function loadAlerts(reset = false) {
    const id = ++generation;
    reading = false;
    if (reset) {
      lastPage = "";
      $("av-list").replaceChildren();
      $("av-status").textContent = "Consultando…";
      $("av-next").disabled = $("av-prev").disabled = true;
    }
    if ($("alerts").hidden) return;
    reading = true;
    const before = pages.at(-1);
    try {
      const query = new URLSearchParams({view: $("av-filter").value});
      if ($("av-symbol").value) query.set("symbol", $("av-symbol").value);
      if (before) query.set("before", before);
      const data = await apiFetch(`/api/avisador?${query}`);
      if (id !== generation || lastPage === JSON.stringify(data)) return;
      feedSymbols = data.symbols || [];
      updateFeedSymbols();
      lastPage = JSON.stringify(data);
      nextPage = data.next;
      $("av-prev").disabled = pages.length < 2;
      $("av-next").disabled = !nextPage;
      const simulation = $("av-filter").value === "shadow";
      const paths = $("av-filter").value === "paths";
      $("av-status").textContent = (data.connected ? "" : "Deriv desconectado. ") +
        (!data.items.length ? "Sin registros en esta vista." : paths
          ? "Simulación experimental · Alcance antes del SL. Largo: ≥50 % de llegar a 3 R; corto: solo 1,5 R supera o iguala el 50 %. Spikes solo en Boom/Crash. Sin órdenes."
          : simulation
          ? "Simulación v2 sin validar · TP antes del SL para cada lado. «Ninguna» estima que ambos fallan. Sin órdenes ni alertas."
          : "Hora local · Compatibilidad al observar la señal. Comprueba los límites actuales en Deriv.");
      $("av-list").replaceChildren(...data.items.map(paths ? pathRow : simulation ? shadowRow : alertRow));
    } catch (err) {
      if (id !== generation) return;
      lastPage = "";
      $("av-list").replaceChildren();
      $("av-status").textContent = err.message;
    } finally {
      if (id === generation) reading = false;
    }
  }
  $("av-choice").onchange = () => {
    $("av-fields").hidden = $("av-entry").disabled = $("av-choice").value !== "taken";
    $("av-warning").hidden = edited.decision !== "taken" || $("av-choice").value !== "skipped";
  };
  $("av-cancel").onclick = () => $("av-dialog").close();
  $("av-form").onsubmit = async (event) => {
    event.preventDefault();
    const decision = $("av-choice").value;
    const taken = decision === "taken";
    const entry = taken && $("av-entry").value ? $("av-entry").valueAsNumber : null;
    const body = { key: edited.key, revision: edited.revision, decision, entry,
      result: (taken && $("av-result").value) || null, touched: (taken && $("av-tp").value) || null };
    $("av-save").disabled = true;
    try {
      await apiFetch("/api/avisador", {method:"POST", body:JSON.stringify(body)});
      $("av-dialog").close();
      showToast("Guardado en el diario");
      loadAlerts();
    } catch (err) {
      $("av-error").textContent = err.message;
      if (err.status === 409) loadAlerts();
    } finally { $("av-save").disabled = false; }
  };

  dom.refreshBtn.addEventListener("click", () => { loadState(); });

  // ------------------------------------------------------------------ polling
  function startPolling() {
    stopPolling();
    pollTimer = setInterval(() => {
      if (!document.hidden) loadState();
    }, POLL_MS);
  }

  function stopPolling() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !dom.appView.hidden && currentState) loadState();
  });

  async function loadState() {
    if (!$("alerts").hidden && !reading) loadAlerts();
    try {
      const data = await apiFetch("/api/state");
      currentCapabilities = data.capabilities || {};
      currentState = data.state || {};
      render();
      dom.lastUpdate.textContent = `Actualizado ${fmtTime(currentState.server_time)}`;
      dom.lastUpdate.classList.remove("text-error");
    } catch (err) {
      if (!err.auth) {
        dom.lastUpdate.textContent = "Sin conexión con el panel; reintentando…";
      }
    }
  }

  // ------------------------------------------------------------------ render
  function render() {
    if (!currentState) return;
    const key = JSON.stringify([currentState, currentCapabilities]);
    if (key === lastStateKey) {
      updateCountdowns();
      return;
    }
    lastStateKey = key;
    renderHeader();
    renderPending();
    renderHistory();
    renderScan();
    renderConfig();
    renderContracts();
    updateCountdowns();
  }

  function renderHeader() {
    if (!currentState) return;
    const conn = currentState.connection || {};
    const cfg = currentState.config || {};
    const ctrl = currentCapabilities || {};
    const pill = dom.connectionPill;
    if (!conn.connected) {
      pill.textContent = "Desconectado";
      pill.className = "pill pill-danger";
    } else if (conn.mode === "demo") {
      pill.textContent = "Cuenta demo conectada";
      pill.className = "pill pill-live";
    } else if (conn.mode === "real") {
      pill.textContent = "Cuenta real conectada";
      pill.className = "pill pill-warn";
    } else {
      pill.textContent = "WebSocket público";
      pill.className = "pill pill-warn";
    }

    dom.balanceValue.textContent = conn.balance === null || conn.balance === undefined ? "—" : fmtMoney(conn.balance);
    if (cfg.compatibility_audit_enabled) {
      dom.modeValue.textContent = "Medición de compatibilidad · sin órdenes";
    } else if (cfg.execute_enabled) {
      dom.modeValue.textContent = "Ejecución automática";
    } else if (cfg.manual_execution_enabled || ctrl.manual_execution_enabled) {
      dom.modeValue.textContent = "Confirmación manual";
    } else {
      dom.modeValue.textContent = "Seguro (solo lectura)";
    }
    dom.accountValue.textContent = conn.account_id ? `${conn.account_id} · ${conn.environment || cfg.environment || "demo"}` : "público";
    const model = currentState.model || {};
    dom.modelValue.textContent = model.version
      ? `${model.version} · sha ${String(model.sha256 || "").slice(0, 10)} · umbral ${fmtNumber(model.threshold, 2)}`
      : "—";
  }

  function renderManualNotes() {
    const ctrl = currentCapabilities || {};
    const notes = [];
    if (!ctrl.manual_execution_enabled) {
      dom.manualDisabledNote.className = "notice";
      notes.push("La ejecución manual está deshabilitada (DASHBOARD_MANUAL_EXECUTION=false). El radar solo registra señales; no se pueden confirmar órdenes.");
    } else if ((ctrl.environment || "demo") !== "demo" && !ctrl.allow_real) {
      dom.manualDisabledNote.className = "notice notice-danger";
      notes.push("La cuenta real está bloqueada desde el dashboard (DASHBOARD_ALLOW_REAL=false). Solo se permiten confirmaciones en demo.");
    }
    if (notes.length) {
      dom.manualDisabledNote.textContent = notes.join(" ");
      dom.manualDisabledNote.hidden = false;
    } else {
      dom.manualDisabledNote.hidden = true;
    }
  }

  function contractCells(sig) {
    const c = sig.contract || {};
    const rows = [
      ["Entrada", fmtNumber(sig.entry ?? c.entry_spot, 3)],
      ["Stop loss", fmtNumber(sig.sl ?? c.stop_barrier, 3)],
      ["Take profit", fmtNumber(sig.tp ?? c.target_barrier, 3)],
      ["Stake", fmtMoney(c.amount)],
      ["Multiplicador", c.multiplier ? `${c.multiplier}x` : "—"],
      ["Pérdida al SL", fmtMoney(sig.estimated_loss)],
      ["SL servidor", fmtMoney(c.stop_loss_amount)],
      ["TP servidor", fmtMoney(c.take_profit_amount)],
    ];
    const grid = el("div", "contract-grid");
    for (const [k, v] of rows) {
      const cell = el("div", "contract-cell");
      cell.appendChild(el("span", "k", k));
      cell.appendChild(el("span", "v", v));
      grid.appendChild(cell);
    }
    return grid;
  }

  function directionTag(sig) {
    const isLong = sig.direction === "BUY";
    const text = isLong ? "COMPRA · MULTUP" : "VENTA · MULTDOWN";
    return el("span", `tag ${isLong ? "tag-long" : "tag-short"}`, text);
  }

  function confidenceTag(conf) {
    const cls = conf === "HIGH" ? "tag tag-conf-high" : "tag";
    return el("span", cls, `conf. ${conf || "LOW"}`);
  }

  function renderPending() {
    const signals = currentState.signals || [];
    const pending = signals.filter((s) => s.status === "pending");
    const ctrl = currentCapabilities || {};
    renderManualNotes();
    dom.pendingBadge.textContent = String(pending.length);
    dom.pendingList.replaceChildren();
    dom.pendingEmpty.hidden = pending.length > 0;

    const canConfirm = Boolean(ctrl.manual_execution_enabled && !(ctrl.environment !== "demo" && !ctrl.allow_real));
    for (const sig of pending) {
      const card = el("article", `pending-card ${sig.direction === "BUY" ? "is-long" : "is-short"}`);
      const top = el("div", "pending-top");
      const identity = el("div", "pending-identity");
      identity.appendChild(el("span", "symbol-title", sig.symbol));
      const tags = el("div", "tags");
      tags.appendChild(directionTag(sig));
      tags.appendChild(confidenceTag(sig.confidence));
      tags.appendChild(el("span", "tag", `SL ${sig.sl_source === "atr_fallback" ? "ATR" : "mecha"}`));
      tags.appendChild(el("span", "tag mono", sig.deriv_symbol || ""));
      identity.appendChild(tags);
      top.appendChild(identity);

      const prob = el("div", "pending-prob");
      prob.appendChild(el("span", "prob-number", fmtProb(sig.probability)));
      prob.appendChild(el("span", "prob-caption", "probabilidad estimada"));
      top.appendChild(prob);
      card.appendChild(top);

      card.appendChild(contractCells(sig));

      const foot = el("div", "pending-foot");
      const expiry = el("span", "expiry");
      expiry.appendChild(document.createTextNode("Caduca en "));
      const cd = el("strong", "mono countdown", fmtCountdown(sig.expires_at_ts));
      cd.dataset.expires = String(sig.expires_at_ts || "");
      expiry.appendChild(cd);
      foot.appendChild(expiry);

      const actions = el("div", "pending-actions");
      const rejectBtn = el("button", "btn btn-danger btn-small", "Rechazar");
      rejectBtn.type = "button";
      rejectBtn.disabled = !canConfirm || sending;
      rejectBtn.addEventListener("click", () => rejectSignal(sig.id, rejectBtn));
      const confirmBtn = el("button", "btn btn-confirm btn-small", "Revisar y confirmar");
      confirmBtn.type = "button";
      confirmBtn.disabled = !canConfirm;
      confirmBtn.addEventListener("click", () => openConfirmModal(sig.id));
      actions.appendChild(rejectBtn);
      actions.appendChild(confirmBtn);
      foot.appendChild(actions);
      card.appendChild(foot);
      dom.pendingList.appendChild(card);
    }
  }

  function renderHistory() {
    const signals = currentState.signals || [];
    const select = $("history-symbol");
    const sources = [...(currentState.symbols || []), ...signals];
    symbolOptions(select, [...new Set(sources.map(s => s.symbol).filter(Boolean))]);
    const rows = signals.filter(s => !select.value || s.symbol === select.value).slice(0, 60);
    dom.historyBody.replaceChildren();
    dom.historyEmpty.textContent = select.value
      ? "Sin señales para este índice en el historial de la sesión."
      : "Todavía no hay señales registradas en esta sesión.";
    dom.historyEmpty.hidden = rows.length > 0;
    for (const sig of rows) {
      const tr = el("tr");
      const tdTime = el("td", "cell-muted mono", fmtTime(sig.created_at));
      tr.appendChild(tdTime);

      const tdSym = el("td");
      tdSym.appendChild(el("div", "cell-strong", sig.symbol));
      tdSym.appendChild(el("div", "cell-muted mono", sig.deriv_symbol || ""));
      tr.appendChild(tdSym);

      const tdDir = el("td");
      tdDir.appendChild(directionTag(sig));
      tr.appendChild(tdDir);

      const tdProb = el("td", "mono", sig.experiment ? `Experimental · ${fmtNumber(sig.probability, 3)}` : fmtProb(sig.probability));
      tr.appendChild(tdProb);

      const tdContract = el("td", "cell-muted");
      const c = sig.contract || {};
      tdContract.textContent = `${c.contract_type ? c.contract_type.toUpperCase() : ""} · stake ${fmtMoney(c.amount)} · SL ${fmtNumber(sig.sl, 3)} · TP ${fmtNumber(sig.tp, 3)}`;
      tr.appendChild(tdContract);

      const tdStatus = el("td");
      const chip = el("span", `status-chip status-${sig.status || "unknown"}`, STATUS_LABELS[sig.status] || sig.status || "—");
      tdStatus.appendChild(chip);
      if (sig.status_detail) {
        const detail = el("span", "error-detail", sig.status_detail);
        tdStatus.appendChild(detail);
      }
      if (sig.result && sig.result.contract_id) {
        const cid = el("span", "error-detail", `contrato ${sig.result.contract_id}`);
        cid.classList.remove("error-detail");
        cid.classList.add("cell-muted", "mono");
        tdStatus.appendChild(cid);
      }
      tr.appendChild(tdStatus);
      dom.historyBody.appendChild(tr);
    }
  }

  function renderScan() {
    const scan = currentState.last_scan || {};
    dom.scanTime.textContent = scan.at ? `Último escaneo ${fmtTime(scan.at)}${scan.duration_ms ? ` · ${fmtNumber(scan.duration_ms, 0)} ms` : ""}` : "Sin datos todavía.";
    dom.scanEvaluated.textContent = scan.at ? String(scan.evaluated ?? "—") : "—";
    dom.scanSignals.textContent = scan.at ? String(scan.signals ?? "—") : "—";
    dom.scanProb.textContent = scan.at ? fmtProb(scan.max_probability) : "—";

    dom.symbolsList.replaceChildren();
    const rows = scan.symbols || [];
    if (!rows.length) {
      dom.symbolsList.appendChild(el("p", "muted-note", "Aún no hay evaluaciones de símbolos."));
    }
    for (const row of rows) {
      const wrap = el("div", "symbol-row");
      const head = el("div", "symbol-row-head");
      head.appendChild(el("span", "symbol-row-name", row.symbol));
      const prob = row.probability === null || row.probability === undefined
        ? "—"
        : fmtProb(row.probability);
      const score = row.experimental ? `Experimental · ${row.probability == null ? "—" : fmtNumber(row.probability, 3)}` : prob;
      head.appendChild(el("span", "symbol-row-meta", `${row.direction || "—"} · ${score}`));
      wrap.appendChild(head);

      const bar = document.createElement("progress");
      bar.className = "prob-bar";
      bar.max = 1;
      bar.value = Math.max(0, Math.min(1, Number(row.probability) || 0));
      wrap.appendChild(bar);

      const foot = el("div", "symbol-row-foot");
      const reason = REASON_LABELS[row.reason] || row.reason || "—";
      const body = row.body_atr_ratio === null || row.body_atr_ratio === undefined ? "—" : fmtNumber(row.body_atr_ratio, 2);
      foot.appendChild(el("span", "", `motivo: ${reason}`));
      foot.appendChild(el("span", "mono", `cuerpo ${body} · ${row.sl_source ? `SL ${row.sl_source === "atr_fallback" ? "ATR" : "mecha"}` : ""}`));
      wrap.appendChild(foot);
      if (row.shadow) {
        wrap.appendChild(el("small", "av-caution", `Simulación v2 sin validar: ${actions[row.shadow.action]} · ${shadowReasons[row.shadow.reason]}`));
      }
      dom.symbolsList.appendChild(wrap);
    }

    const reasons = scan.reasons || {};
    const parts = Object.entries(reasons).map(([k, v]) => `${k}=${v}`);
    dom.reasonsLine.textContent = parts.length ? `Motivos del último escaneo: ${parts.join(" · ")}` : "Sin motivos de descarte registrados.";
  }

  function renderConfig() {
    const cfg = currentState.config || {};
    const conn = currentState.connection || {};
    const model = currentState.model || {};
    const ctrl = currentCapabilities || {};
    const rows = [
      ["Entorno", cfg.environment || conn.environment || "—"],
      ["Cuenta", conn.account_id || "público"],
      ["Ejecución manual", cfg.manual_execution_enabled ? "activada" : "desactivada"],
      ["Auto-trade", cfg.execute_enabled ? "activado" : "desactivado"],
      ["Cuenta real", ctrl.allow_real ? "permitida" : "bloqueada"],
      ["Piso SL ATR", `${fmtNumber(cfg.sl_fallback_atr, 2)} × ATR`],
      ["Riesgo objetivo", fmtMoney(cfg.risk_amount)],
      ["Cooldown señales", `${cfg.cooldown_seconds ?? "—"} s`],
      ["Máx. contratos", cfg.max_open_contracts ?? "—"],
      ["Caducidad confirmación", `${cfg.confirm_ttl_seconds ?? ctrl.confirm_ttl_seconds ?? "—"} s`],
      ["Modelo", model.version || "—"],
      ["Umbral / RR", `${fmtNumber(model.threshold, 2)} / ${fmtNumber(model.rr, 1)}`],
    ];
    dom.configList.replaceChildren();
    for (const [k, v] of rows) {
      dom.configList.appendChild(el("dt", "", k));
      dom.configList.appendChild(el("dd", "", v));
    }
  }

  function renderContracts() {
    const contracts = currentState.active_contracts || [];
    dom.contractsBadge.textContent = String(contracts.length);
    dom.contractsList.replaceChildren();
    dom.contractsEmpty.hidden = contracts.length > 0;
    for (const item of contracts) {
      const box = el("div", "contract-item");
      const c = item.contract || {};
      box.appendChild(el("strong", "", `${c.symbol || "—"} · ${String(c.contract_type || "").toUpperCase()}`));
      box.appendChild(el("span", "", `id ${item.cid || "—"} · stake ${fmtMoney(c.amount)} · mult ${c.multiplier || "—"}x`));
      box.appendChild(el("span", "", `SL ${fmtNumber(c.stop_barrier, 3)} · TP ${fmtNumber(c.target_barrier, 3)}`));
      box.appendChild(el("span", "", `abierto ${fmtTime(item.opened_at)} · ${item.status || "—"} · SL servidor: ${item.server_sl ? "sí" : "no"}`));
      dom.contractsList.appendChild(box);
    }
  }

  function updateCountdowns() {
    document.querySelectorAll(".countdown").forEach((node) => {
      const expires = Number(node.dataset.expires || 0);
      if (expires) node.textContent = fmtCountdown(expires);
    });
    updateNextScan();
  }

  function updateNextScan() {
    if (!currentState) return;
    const next = currentState.next_scan_at;
    if (!next) {
      dom.nextScan.textContent = "—";
      return;
    }
    const left = Math.max(0, Math.ceil(Number(next) - Date.now() / 1000));
    dom.nextScan.textContent = left > 0 ? `en ${left}s` : "en curso…";
  }

  // ------------------------------------------------------------------ modal
  function openConfirmModal(signalId) {
    const sig = (currentState.signals || []).find((s) => s.id === signalId);
    if (!sig) return;
    modalSignalId = signalId;
    showError(dom.confirmError, "");
    dom.confirmSummary.replaceChildren();
    dom.confirmSummary.appendChild(el("div", "symbol-title", `${sig.symbol} · ${sig.direction === "BUY" ? "COMPRA (MULTUP)" : "VENTA (MULTDOWN)"}`));
    const meta = el("p", "panel-sub", `Probabilidad ${fmtProb(sig.probability)} · confianza ${sig.confidence || "LOW"} · señal ${fmtTime(sig.created_at)}`);
    dom.confirmSummary.appendChild(meta);
    dom.confirmSummary.appendChild(contractCells(sig));
    const conn = currentState.connection || {};
    const ctrl = currentCapabilities || {};
    const isReal = (conn.environment || ctrl.environment || "demo") !== "demo";
    dom.confirmWarning.className = `notice ${isReal ? "notice-danger" : "notice-warn"}`;
    dom.confirmWarning.textContent = isReal
      ? `ATENCIÓN: esta acción enviará una orden a la cuenta REAL ${conn.account_id || ""}. Revisa el contrato y el riesgo.`
      : `Se enviará una orden a la cuenta demo ${conn.account_id || ""}. La pérdida estimada si toca el SL es ${fmtMoney(sig.estimated_loss)}.`;
    dom.confirmSend.disabled = false;
    dom.confirmSend.textContent = "Confirmar y enviar";
    dom.confirmModal.hidden = false;
    setTimeout(() => dom.confirmSend.focus(), 30);
  }

  function closeModal() {
    dom.confirmModal.hidden = true;
    modalSignalId = null;
    sending = false;
    dom.confirmSend.disabled = false;
    dom.confirmSend.textContent = "Confirmar y enviar";
    showError(dom.confirmError, "");
  }

  dom.confirmModal.addEventListener("click", (ev) => {
    const closeEl = ev.target.closest("[data-close-modal]");
    if (closeEl && !sending) closeModal();
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !dom.confirmModal.hidden && !sending) closeModal();
  });

  dom.confirmSend.addEventListener("click", async () => {
    if (!modalSignalId || sending) return;
    sending = true;
    showError(dom.confirmError, "");
    dom.confirmSend.disabled = true;
    dom.confirmSend.textContent = "Enviando orden…";
    dom.confirmCancel.disabled = true;
    try {
      const result = await apiFetch(`/api/signals/${encodeURIComponent(modalSignalId)}/confirm`, {
        method: "POST",
        headers: { "X-Requested-With": "ranpros-dashboard" },
        body: JSON.stringify({}),
      });
      if (result && result.ok) {
        const cid = result.result && result.result.contract_id ? ` · contrato ${result.result.contract_id}` : "";
        showToast(`Orden demo confirmada y enviada${cid}`);
        sending = false;
        closeModal();
        await loadState();
      } else {
        const msg = (result && result.error) || "La orden fue rechazada";
        showError(dom.confirmError, msg);
        showToast(msg, "error");
        dom.confirmSend.disabled = true;
        dom.confirmSend.textContent = "No enviada";
        sending = false;
        await loadState();
      }
    } catch (err) {
      if (!err.auth) {
        showError(dom.confirmError, err.message || "Error enviando la orden");
        showToast(err.message || "Error enviando la orden", "error");
        sending = false;
        dom.confirmSend.disabled = false;
        dom.confirmSend.textContent = "Confirmar y enviar";
      }
    } finally {
      dom.confirmCancel.disabled = false;
      sending = false;
    }
  });

  async function rejectSignal(signalId, button) {
    button.disabled = true;
    try {
      const result = await apiFetch(`/api/signals/${encodeURIComponent(signalId)}/reject`, {
        method: "POST",
        headers: { "X-Requested-With": "ranpros-dashboard" },
        body: JSON.stringify({}),
      });
      if (result && result.ok) {
        showToast("Señal rechazada");
      } else {
        showToast((result && result.error) || "No se pudo rechazar", "error");
      }
      await loadState();
    } catch (err) {
      if (!err.auth) showToast(err.message || "No se pudo rechazar", "error");
      button.disabled = false;
    }
  }

  // ------------------------------------------------------------------ boot
  setInterval(updateCountdowns, 500);

  (async function boot() {
    try {
      const data = await apiFetch("/api/state");
      currentCapabilities = data.capabilities || {};
      currentState = data.state || {};
      showApp();
      render();
      dom.lastUpdate.textContent = `Actualizado ${fmtTime(currentState.server_time)}`;
      startPolling();
    } catch (err) {
      if (err.auth) showLogin();
    }
  })();
})();
