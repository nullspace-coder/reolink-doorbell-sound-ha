"use strict";
// Doorbell Sounds web UI. Relative URLs so it works behind Home Assistant ingress.

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
let state = null;
let current = null; // selected doorbell name

async function api(path, { method = "GET", json, form } = {}) {
  const opts = { method, headers: {} };
  if (method !== "GET") opts.headers["X-Requested-With"] = "doorbell-sounds";
  if (json !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(json); }
  if (form) opts.body = form;
  const res = await fetch(path, opts);
  const data = res.headers.get("content-type")?.includes("json") ? await res.json() : null;
  if (!res.ok) throw new Error(data?.error || `${res.status} ${res.statusText}`);
  return data;
}

function show(text, ok = true) {
  const el = $("#message");
  el.textContent = text;
  el.className = "message " + (ok ? "ok" : "bad");
}

let busy = false;
function setBusy(on) {
  busy = on;
  $("#busy").classList.toggle("hidden", !on);
  $$("#now button, .sound .send").forEach(b => (b.disabled = on));
  if (!on && state) renderNow(state.doorbells.find(d => d.name === current));
}

async function waitJob(job) {
  setBusy(true);
  try {
    while (true) {
      const j = await api(`api/jobs/${job.id}`);
      if (j.status !== "running") {
        if (j.status === "error") throw new Error(j.error);
        return j.result;
      }
      await new Promise(r => setTimeout(r, 1000));
    }
  } finally {
    setBusy(false);
  }
}

async function doorbellAction(action, extra = {}) {
  if (!current) return show("Add a doorbell to the config first.", false);
  const dry = $("#dry-run").checked;
  try {
    const job = await api(`api/doorbells/${current}/${action}`, { method: "POST", json: { dry_run: dry, ...extra } });
    const result = await waitJob(job);
    if (action === "compatibility") {
      show(result.supported ? `Verified-audio firmware found (build ${result.build_id.slice(0, 12)}…)` :
        `Not supported: ${result.reason || result.explanation}`, result.supported);
    } else if (result?.status === "dry-run") {
      show(`Dry run OK: firmware verified; would change ${result.current.type} → ${result.target.name}. Nothing changed.`);
    } else if (result?.message) {
      show(result.message);
    } else if (action === "check") {
      show(result.explanation || "Checked.", result.status !== "unconfirmed");
    }
  } catch (e) {
    show(e.message, false);
  }
  await refresh();
}

// ---------------------------------------------------------------- rendering

function drawWave(canvas, peaks) {
  const ctx = canvas.getContext("2d");
  const w = canvas.width, h = canvas.height;
  ctx.clearRect(0, 0, w, h);
  ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--wave");
  if (!peaks?.length) return;
  const bw = w / peaks.length;
  peaks.forEach((p, i) => {
    const bh = Math.max(1, p * h);
    ctx.fillRect(i * bw, (h - bh) / 2, Math.max(1, bw - 1), bh);
  });
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}

function renderNow(db) {
  const a = db?.active;
  $("#active-name").textContent = a ? (a.name || a.status) : "Not checked yet";
  $("#active-detail").textContent = a
    ? `${a.explanation || ""}${a.sha256 ? " · SHA-256 " + a.sha256.slice(0, 12) + "…" : ""}${a.checked_at ? " · checked " + new Date(a.checked_at).toLocaleString() : ""}`
    : "Press Check to read back what the doorbell has.";
  const h = db?.history || {};
  $("#undo-btn").disabled = busy || !h.can_undo;
  $("#redo-btn").disabled = busy || !h.can_redo;
  $("#undo-hint").textContent = [h.undo_target && `Undo restores: ${h.undo_target.name}`,
    h.redo_target && `Redo restores: ${h.redo_target.name}`].filter(Boolean).join(" · ");
  const fw = db?.compatibility;
  if (fw && !fw.supported) show(`Firmware check: ${fw.reason || fw.explanation}`, false);
}

function renderLibrary() {
  const box = $("#library");
  const q = $("#filter").value.trim().toLowerCase();
  const db = state.doorbells.find(d => d.name === current);
  const activeSha = db?.active?.status === "custom" ? db.active.sha256 : null;
  box.replaceChildren();
  const items = state.library.filter(s => !q || s.name.toLowerCase().includes(q) || s.tags.some(t => t.includes(q)));
  if (!items.length) box.append(el("p", { class: "muted small" }, state.library.length ? "No matches." : "No sounds yet — add one above."));
  for (const s of items) {
    const canvas = el("canvas", { width: 600, height: 34 });
    const audio = el("audio", { preload: "none" });
    const row = el("div", { class: "sound" + (s.sha256 === activeSha ? " active" : "") },
      el("div", {},
        el("div", { class: "title" }, s.name, s.sha256 === activeSha ? el("span", { class: "tag" }, "playing") : null),
        el("div", { class: "muted small" }, `${s.seconds.toFixed(1)} s · ${s.origin}${s.tts_text ? ` · “${s.tts_text}”` : ""} `,
          ...s.tags.map(t => el("span", { class: "tag" }, t)))),
      el("div", { class: "actions" },
        el("button", { class: "ghost", onclick: () => { audio.src = `api/library/${s.id}/preview.wav`; audio.play(); } }, "Play"),
        el("button", { class: "send", onclick: () => doorbellAction("send", { sound: s.id }) }, "Send to doorbell"),
        el("button", { class: "ghost", onclick: () => editSound(s) }, "Edit"),
        el("a", { class: "button ghost", href: `api/library/${s.id}/sound.adpcm` }, "Download"),
        el("button", { class: "danger", onclick: () => deleteSound(s) }, "Delete")),
      canvas, audio);
    box.append(row);
    drawWave(canvas, s.peaks);
  }
}

function renderSchedule() {
  $("#sched-enabled").checked = state.schedule_enabled;
  const rules = state.schedule?.rules || [];
  const doorbellState = state.doorbells.find(d => d.name === current)?.scheduler;
  $("#sched-summary").textContent = rules.length
    ? `${rules.length} rule(s): ${rules.map(r => r.name || "rule").join(", ")}.` +
      (doorbellState?.current?.name ? ` Current scheduled sound: ${doorbellState.current.name} (${doorbellState.current.rule}).` : "") +
      (doorbellState?.last_error ? ` Last error: ${doorbellState.last_error}` : "")
    : "No rules yet.";
  if (document.activeElement !== $("#sched-json"))
    $("#sched-json").value = JSON.stringify(state.schedule && Object.keys(state.schedule).length ? state.schedule
      : { enabled: true, interval: 300, default: null, rules: [] }, null, 2);
}

async function renderHistory() {
  if (!current) return;
  const db = state.doorbells.find(d => d.name === current);
  const h = db.history;
  const list = $("#history");
  list.replaceChildren();
  h.entries.slice().reverse().forEach((e, idx) => {
    const i = h.entries.length - 1 - idx;
    list.append(el("li", { class: i === h.cursor - 1 ? "cur" : (i >= h.cursor ? "muted" : "") },
      `${new Date(e.at).toLocaleString()} — ${e.before.name} → ${e.after.name} (${e.reason})`));
  });
  if (!h.entries.length) list.append(el("li", { class: "muted" }, "No changes yet."));
  const backups = await api(`api/doorbells/${current}/backups`);
  const bl = $("#backups");
  bl.replaceChildren();
  for (const b of backups.slice(0, 15)) {
    const audio = el("audio", { preload: "none" });
    bl.append(el("li", {}, `${b.id.slice(0, 15)} · ${b.configuration_type}${b.name ? " · " + b.name : ""}`,
      el("button", { class: "ghost", onclick: () => { audio.src = `api/doorbells/${current}/backups/${b.id}/preview.wav`; audio.play(); } }, "Play"),
      el("button", { class: "ghost", onclick: () => confirm("Restore this backup to the doorbell?") && doorbellAction("restore", { backup: b.id }) }, "Restore"),
      audio));
  }
  if (!backups.length) bl.append(el("li", { class: "muted" }, "Backups appear after the first change."));
}

async function refresh() {
  state = await api("api/state");
  $("#version").textContent = "v" + state.version;
  const sel = $("#doorbell");
  if (!sel.options.length || sel.options.length !== state.doorbells.length) {
    sel.replaceChildren(...state.doorbells.map(d => el("option", { value: d.name }, d.label)));
    current = current || state.doorbells[0]?.name || null;
    try { current = localStorage.getItem("doorbell") || current; } catch {}
    if (!state.doorbells.some(d => d.name === current)) current = state.doorbells[0]?.name || null;
    if (current) sel.value = current;
  }
  renderLibrary();
  setBusy(state.jobs.some(j => j.label.endsWith(" " + current)));
  renderNow(state.doorbells.find(d => d.name === current));
  renderSchedule();
  renderHistory().catch(() => {});
  $("#tts-engines").textContent = state.tts_engines.length ? `Engines: ${state.tts_engines.join(", ")}` : "No TTS engine installed (espeak-ng or piper).";
}

// ---------------------------------------------------------------- library actions

function options() {
  const o = {};
  for (const k of ["start", "duration", "fade_in", "fade_out", "gain_db"]) o[k] = parseFloat($(`#o-${k}`).value) || 0;
  o.duration = o.duration || 10;
  o.normalize = $("#o-normalize").value;
  o.eq = $("#o-eq").value;
  o.compress = $("#o-compress").checked;
  o.trim_silence = $("#o-trim_silence").checked;
  return o;
}

function fileForm(withName = true) {
  const file = $("#file").files[0];
  if (!file) throw new Error("Choose an audio file first.");
  const form = new FormData();
  form.append("file", file);
  form.append("options", JSON.stringify(options()));
  if (withName) { form.append("name", $("#f-name").value.trim()); form.append("tags", $("#f-tags").value); }
  return form;
}

function showPreview(box, data) {
  box.classList.remove("hidden");
  drawWave($("canvas", box), data.peaks);
  const audio = $("audio", box);
  audio.src = "data:audio/wav;base64," + data.wav;
  audio.play().catch(() => {});
  $("span", box).textContent = `${data.seconds.toFixed(2)} s as the doorbell will play it (16 kHz ADPCM)` + (data.engine ? ` · ${data.engine}` : "");
}

async function saveFile(andSend) {
  try {
    const meta = await api("api/library", { method: "POST", form: fileForm() });
    show(`Saved “${meta.name}” to the library.`);
    $("#add-file").reset(); $("#drop-label").textContent = "Drop another file here, or click to choose";
    $("#file-preview").classList.add("hidden");
    await refresh();
    if (andSend) await doorbellAction("send", { sound: meta.id });
  } catch (e) { show(e.message, false); }
}

async function editSound(s) {
  const name = prompt("Name", s.name);
  if (name === null) return;
  const tags = prompt("Tags (space or comma separated)", s.tags.join(", "));
  if (tags === null) return;
  try { await api(`api/library/${s.id}`, { method: "PATCH", json: { name, tags } }); await refresh(); }
  catch (e) { show(e.message, false); }
}

async function deleteSound(s) {
  if (!confirm(`Delete “${s.name}” from this computer? (The doorbell is not changed.)`)) return;
  try { await api(`api/library/${s.id}`, { method: "DELETE" }); await refresh(); } catch (e) { show(e.message, false); }
}

// ---------------------------------------------------------------- wiring

document.addEventListener("DOMContentLoaded", () => {
  $$("[data-act]").forEach(b => b.addEventListener("click", () => doorbellAction(b.dataset.act)));
  $("#doorbell").addEventListener("change", e => {
    current = e.target.value;
    try { localStorage.setItem("doorbell", current); } catch {}
    $("#message").className = "message hidden";
    refresh();
  });
  $$(".tab").forEach(t => t.addEventListener("click", () => {
    $$(".tab").forEach(x => x.classList.toggle("active", x === t));
    $$(".tab-panel").forEach(p => p.classList.toggle("hidden", p.dataset.panel !== t.dataset.tab));
  }));

  const drop = $("#drop");
  const picked = () => {
    const f = $("#file").files[0];
    if (!f) return;
    $("#drop-label").textContent = `${f.name} (${(f.size / 1048576).toFixed(1)} MiB)`;
    if (!$("#f-name").value) $("#f-name").value = f.name.replace(/\.[^.]+$/, "").slice(0, 64);
  };
  $("#file").addEventListener("change", picked);
  drop.addEventListener("dragover", e => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", e => {
    e.preventDefault(); drop.classList.remove("over");
    $("#file").files = e.dataTransfer.files; picked();
  });

  $("#file-preview-btn").addEventListener("click", async () => {
    try { showPreview($("#file-preview"), await api("api/library/preview", { method: "POST", form: fileForm(false) })); }
    catch (e) { show(e.message, false); }
  });
  $("#add-file").addEventListener("submit", e => { e.preventDefault(); saveFile(false); });
  $("#file-save-send").addEventListener("click", () => saveFile(true));

  const ttsBody = preview => ({ text: $("#t-text").value, name: $("#t-name").value || undefined,
    tags: $("#t-tags").value.replace(/,/g, " ").split(/\s+/).filter(Boolean), voice: $("#t-voice").value || undefined, preview });
  $("#tts-preview-btn").addEventListener("click", async () => {
    try { showPreview($("#tts-preview"), await api("api/library/tts", { method: "POST", json: ttsBody(true) })); }
    catch (e) { show(e.message, false); }
  });
  $("#add-tts").addEventListener("submit", async e => {
    e.preventDefault();
    try { const m = await api("api/library/tts", { method: "POST", json: ttsBody(false) }); show(`Saved “${m.name}”.`); $("#add-tts").reset(); await refresh(); }
    catch (err) { show(err.message, false); }
  });

  $("#filter").addEventListener("input", renderLibrary);
  $("#import").addEventListener("change", async e => {
    const form = new FormData(); form.append("file", e.target.files[0]);
    try { const r = await api("api/library/import", { method: "POST", form }); show(`Imported ${r.imported.length} sound(s).`); await refresh(); }
    catch (err) { show(err.message, false); }
    e.target.value = "";
  });

  $("#sched-enabled").addEventListener("change", async e => {
    try { await api("api/schedule/enabled", { method: "POST", json: { enabled: e.target.checked } }); await refresh(); }
    catch (err) { show(err.message, false); }
  });
  $("#sched-save").addEventListener("click", async () => {
    try { await api("api/schedule", { method: "PUT", json: { schedule: JSON.parse($("#sched-json").value) } }); show("Schedule saved."); await refresh(); }
    catch (err) { show(err.message, false); }
  });
  $("#sched-dry").addEventListener("click", async () => {
    try {
      const r = await api("api/schedule/run", { method: "POST", json: { dry_run: true } });
      show(Object.entries(r).map(([d, v]) => `${d}: ${v.status}${v.target ? " → " + v.target.name : ""}${v.error ? " (" + v.error + ")" : ""}`).join("; ") || "Schedule disabled or empty.");
    } catch (err) { show(err.message, false); }
  });
  $("#sched-run").addEventListener("click", async () => {
    try { const r = await waitJob(await api("api/schedule/run", { method: "POST", json: {} }));
      show(Object.entries(r).map(([d, v]) => `${d}: ${v.status}`).join("; ") || "Nothing to do."); }
    catch (err) { show(err.message, false); }
    await refresh();
  });

  refresh().catch(e => show(e.message, false));
  setInterval(() => { if (document.visibilityState === "visible") refresh().catch(() => {}); }, 15000);
});
