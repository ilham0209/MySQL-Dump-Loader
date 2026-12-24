(() => {
"use strict";

/* ---------- helpers ---------- */
const $ = (s) => document.querySelector(s);
function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k != null) e.append(k.nodeType ? k : document.createTextNode(String(k)));
  return e;
}
const fmtInt = (n) => (n == null ? "-" : Number(n).toLocaleString("en-US"));
const fmtMB = (b) => (b / 1048576).toFixed(1) + " MB";
const norm = (s) => s.toLowerCase().replace(/[^a-z0-9]/g, "");

let TOKEN = new URLSearchParams(location.search).get("t") || sessionStorage.getItem("tok") || "";
if (new URLSearchParams(location.search).get("t")) {
  sessionStorage.setItem("tok", TOKEN);
  history.replaceState(null, "", location.pathname);
}

async function api(method, path, body) {
  const r = await fetch("/api" + path, {
    method,
    headers: Object.assign({ "X-Token": TOKEN }, body ? { "Content-Type": "application/json" } : {}),
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await r.json(); } catch (e) { /* not json */ }
  if (r.status === 401) throw new Error("Not authorised. Close this tab and open the page again with Start.bat.");
  if (!r.ok) throw new Error((data && data.error) || `Request failed (${r.status})`);
  return data;
}

function toast(msg) {
  const t = h("div", { class: "toast", text: msg });
  $("#toasts").append(t);
  setTimeout(() => t.remove(), 9000);
}
function banner(msg, bad) {
  const b = $("#banner");
  b.textContent = msg;
  b.className = "banner" + (bad ? " bad" : "");
  if (!msg) b.classList.add("hidden");
}

/* ---------- state ---------- */
const S = {
  cfg: null, connected: false, schemas: [], schema: "",
  files: [], review: null, reviewSeq: 0,
  run: null,          // {status, next, tracker, counts:{before,after}}
  timer: null, uploading: false,
};
const running = () => S.run && S.run.status === "running";

/* ---------- init ---------- */
async function init() {
  if (!TOKEN) { banner("Open this page with Start.bat (the link contains a one-time access key).", true); return; }
  try {
    S.cfg = await api("GET", "/config");
    $("#conn-info").textContent = S.cfg.configured
      ? `Server ${S.cfg.host}:${S.cfg.port}  |  user ${S.cfg.user}  |  SSL ${S.cfg.ssl ? "on" : "off"}  (from the .env file; the password is never shown)`
      : "The .env file is incomplete. Fill DB_HOST, DB_USER and DB_PASSWORD, then restart.";
    $("#btn-connect").disabled = !S.cfg.configured;
    const st = await api("GET", "/state");
    S.files = st.files;
    renderSlots();
    if (st.run) {
      S.schema = st.run.schema;
      showRun();
      S.run = newRun();
      S.run.status = st.run.status;
      renderTracker();
      await connect(true);
      poll();
    }
  } catch (e) { banner(e.message, true); }
}

/* ---------- 1 connect / 2 schema ---------- */
async function connect(quiet) {
  const btn = $("#btn-connect");
  btn.disabled = true; btn.textContent = "Connecting ...";
  try {
    const r = await api("POST", "/connect");
    S.connected = true; S.schemas = r.schemas;
    $("#conn-pill").textContent = "Connected  |  MySQL " + r.version;
    $("#conn-pill").classList.add("on");
    btn.textContent = "Reconnect / refresh schemas";
    renderSchemas();
  } catch (e) {
    if (!quiet) toast(e.message);
    btn.textContent = "Connect and list schemas";
  } finally { btn.disabled = false; }
}

function isProd(name) { return S.cfg.production_schemas.includes(name); }

function renderSchemas() {
  const sel = $("#schema-select");
  sel.innerHTML = "";
  sel.append(h("option", { value: "", text: "-- choose a schema --" }));
  for (const s of S.schemas) {
    sel.append(h("option", { value: s.name, selected: s.name === S.schema },
      `${s.name}   |   ${s.n_present}/${S.cfg.allowed_tables.length} loader tables present${s.production ? "   |   PRODUCTION" : ""}`));
  }
  sel.disabled = false;
  $("#s-schema").classList.remove("locked");
  onSchemaChange(true);
}

function onSchemaChange(silent) {
  S.schema = $("#schema-select").value;
  const note = $("#schema-note"), badge = $("#schema-badge");
  note.innerHTML = "";
  badge.className = "badge hidden";
  if (S.schema) {
    note.append("Exact name: ", h("code", { text: `'${S.schema}'` }), `  (${S.schema.length} characters)`);
    const sim = S.schemas.filter((s) => s.name !== S.schema && norm(s.name) === norm(S.schema));
    if (sim.length) {
      note.append(h("div", { class: "warn", text: "Similar schema names exist: " + sim.map((s) => `'${s.name}'`).join(", ") + ". Check that you picked the right one." }));
    }
    badge.textContent = "Schema: " + S.schema + (isProd(S.schema) ? "  (PRODUCTION)" : "");
    badge.className = "badge" + (isProd(S.schema) ? " prod" : "");
  }
  if (!silent || S.schema) maybeReview();
}

/* ---------- 3 files ---------- */
function renderSlots() {
  const box = $("#slots");
  box.innerHTML = "";
  const by = Object.fromEntries(S.files.map((f) => [f.table, f]));
  const reviewRows = S.review ? Object.fromEntries(S.review.rows.map((r) => [r.table, r])) : {};
  for (const t of S.cfg.allowed_tables) {
    const f = by[t];
    if (!f) {
      box.append(h("div", { class: "slot empty" }, h("span", { class: "t", text: t }), h("span", { text: "waiting for a file" }), h("span")));
      continue;
    }
    const meta = h("div", { class: "meta" },
      h("span", {}, h("b", { text: f.name })), h("span", { text: fmtMB(f.size) }),
      h("span", {}, h("b", { text: fmtInt(f.rows) }), " rows"),
      h("span", { text: `${f.insert_lines} INSERT lines, ${f.batches} batches` }),
      h("span", { text: "dump: " + (f.dump_completed || "unknown") }),
      f.source_db ? h("span", { text: "from: " + f.source_db }) : null,
      h("span", { class: "mono", title: f.sha256, text: "sha256 " + f.sha256.slice(0, 10) }));
    box.append(h("div", { class: "slot filled" }, h("span", { class: "t", text: t }), meta,
      h("button", { class: "x", title: "Remove this file", disabled: running(), onclick: () => removeFile(f.id) }, "✕")));
  }
}

async function removeFile(id) {
  try { await api("DELETE", "/upload/" + id); S.files = S.files.filter((f) => f.id !== id); renderSlots(); maybeReview(); }
  catch (e) { toast(e.message); }
}

function uploadOne(file) {
  return new Promise((resolve) => {
    const bar = h("div", {}), fill = h("div", {});
    bar.className = "bar"; bar.append(fill);
    const stat = h("span", { class: "muted", text: "uploading ..." });
    const row = h("div", { class: "up" }, h("span", { class: "mono", text: file.name }), bar, stat);
    $("#uploads").append(row);
    const x = new XMLHttpRequest();
    x.open("PUT", "/api/upload?name=" + encodeURIComponent(file.name));
    x.setRequestHeader("X-Token", TOKEN);
    x.upload.onprogress = (e) => {
      if (e.lengthComputable) {
        fill.style.width = (100 * e.loaded / e.total).toFixed(0) + "%";
        if (e.loaded >= e.total) stat.textContent = "checking the file ...";
      }
    };
    x.onload = () => {
      let data = {};
      try { data = JSON.parse(x.responseText); } catch (e) { /* ignore */ }
      if (x.status === 200) { S.files.push(data); row.remove(); }
      else { toast(data.error || `Upload failed (${x.status})`); row.remove(); }
      resolve();
    };
    x.onerror = () => { toast(`Upload of ${file.name} failed.`); row.remove(); resolve(); };
    x.send(file);
  });
}

async function uploadFiles(list) {
  if (running() || S.uploading) return;
  S.uploading = true;
  for (const f of Array.from(list)) await uploadOne(f);
  S.uploading = false;
  renderSlots();
  maybeReview();
}

/* ---------- 4 review ---------- */
async function maybeReview() {
  if (running()) return;                       // the running load holds table locks; do not read counts now
  const card = $("#s-review");
  if (!S.schema || !S.files.length) {
    card.classList.add("locked"); S.review = null;
    $("#review-body").textContent = "Choose a schema and drop all 5 files.";
    $("#warnings").innerHTML = ""; $("#btn-start").disabled = true;
    return;
  }
  const seq = ++S.reviewSeq;
  $("#review-body").textContent = "Reading the current row counts in the schema ...";
  try {
    const r = await api("POST", "/review", { schema: S.schema });
    if (seq !== S.reviewSeq) return;
    S.review = r;
    renderReview();
  } catch (e) { $("#review-body").textContent = e.message; }
}

function renderReview() {
  const r = S.review;
  $("#s-review").classList.toggle("locked", running());
  const t = h("table", { class: "rev" },
    h("tr", {}, h("th", { text: "Table" }), h("th", { text: "Rows now in schema" }), h("th", { text: "Rows in new file" }), h("th", { text: "Change" })));
  for (const row of r.rows) {
    const f = row.file;
    let delta = "-", cls = "";
    if (f && row.current != null) {
      const d = f.rows - row.current;
      delta = (d >= 0 ? "+" : "") + fmtInt(d); cls = d >= 0 ? "up-delta" : "down-delta";
    } else if (f) delta = "new table";
    t.append(h("tr", {}, h("td", { text: row.table }),
      h("td", { text: row.current == null ? "(no table)" : fmtInt(row.current) }),
      h("td", { text: f ? fmtInt(f.rows) : "(no file)" }), h("td", { class: cls, text: delta })));
  }
  const extra = S.cfg.count_tables.filter((x) => !S.cfg.allowed_tables.includes(x));
  const body = $("#review-body");
  body.className = ""; body.innerHTML = "";
  body.append(t, ...extra.map((x) => h("p", { class: "muted small", text: `${x} (${fmtInt(r.counts[x])} rows) is counted but has no file, so it is not changed.` })));
  const w = $("#warnings"); w.innerHTML = "";
  for (const x of r.warnings) w.append(h("div", { class: "w " + x.level, text: x.text }));
  $("#btn-start").disabled = !r.ready || running();
  renderSlots();
}

/* ---------- confirm dialog ---------- */
function openConfirm(resume) {
  const dlg = $("#confirm");
  const prod = isProd(S.schema);
  const counts = (S.review && S.review.counts) || {};
  const backup = h("input", { type: "checkbox", id: "opt-backup" });
  const sow = h("input", { type: "checkbox", id: "opt-sow" });
  const go = h("button", { class: "btn " + (prod ? "prod" : "primary"), text: resume ? "Resume load" : "Start load" });
  const cancel = h("button", { class: "btn", text: "Cancel" });
  cancel.onclick = () => dlg.close();
  go.onclick = async () => {
    go.disabled = true;
    try {
      await api("POST", "/run/start", { schema: S.schema, resume, backup: backup.checked, stop_on_warning: sow.checked });
      dlg.close(); startedRun();
    } catch (e) { toast(e.message); go.disabled = false; }
  };
  dlg.innerHTML = "";
  dlg.append(h("div", { class: "dlg" },
    h("h3", { text: resume ? "Resume the interrupted load in this schema?" : "This will DROP and recreate 5 tables in this schema:" }),
    h("div", { class: "bigschema" + (prod ? " prod" : ""), text: `'${S.schema}'` }),
    prod ? h("div", { class: "w error", text: "PRODUCTION schema. Double-check that this is what you want." }) : null,
    h("div", { class: "muted", text: `Server ${S.cfg.host}` }),
    resume
      ? h("div", {}, "Tables that are partly loaded continue from where they stopped (no DROP). Complete tables are skipped. Use the same 5 files as the interrupted run.")
      : h("div", {}, h("b", { text: "Current rows (will be replaced):" }),
          h("ul", {}, S.cfg.allowed_tables.map((t) => h("li", { class: "mono", text: `${t}: ${counts[t] == null ? "(no table)" : fmtInt(counts[t])} rows` })))),
    resume ? null : h("label", {}, backup, h("span", { text: "Keep the old tables by renaming them to <table>_bak_<date> before the DROP (you delete them yourself later)." })),
    h("label", {}, sow, h("span", { text: "Stop the load if any INSERT reports warnings." })),
    h("div", { class: "row" }, cancel, go)));
  dlg.showModal();
}

/* ---------- 5 run ---------- */
function newRun() {
  return { status: "running", next: 0, tracker: {}, counts: {}, summary: null };
}
function showRun() { $("#s-run").classList.remove("hidden"); }

function startedRun() {
  S.run = newRun();
  $("#grid-body").innerHTML = ""; $("#summary").innerHTML = ""; $("#counts").innerHTML = "";
  $("#progress").classList.add("hidden");
  showRun(); renderTracker(); setRunStatus("running", "Starting ...");
  $("#s-run").scrollIntoView({ behavior: "smooth" });
  poll();
}

function setRunStatus(status, msg) {
  S.run.status = status;
  const box = $("#run-status");
  const label = { running: "RUNNING", done: "DONE", failed: "STOPPED WITH AN ERROR", stopped: "STOPPED" }[status] || status;
  box.className = "runstatus " + status;
  box.textContent = `${label}: ${msg || ""}`;
  $("#btn-stop").classList.toggle("hidden", status !== "running");
  $("#btn-stop").disabled = false; $("#btn-stop").textContent = "Stop after current batch";
  $("#btn-resume").classList.toggle("hidden", !(status === "failed" || status === "stopped"));
  $("#btn-new").classList.toggle("hidden", status === "running");
  $("#dropzone").classList.toggle("disabled", status === "running");
  $("#btn-start").disabled = status === "running" || !(S.review && S.review.ready);
  renderSlots();
}

function renderTracker() {
  const t = $("#tracker");
  t.innerHTML = "";
  t.append(h("tr", {}, h("th", { text: "Table" }), S.cfg.steps.map((s, i) => h("th", { text: `${i + 1} ${s}` }))));
  const sym = { running: ["●", "c-run"], ok: ["✓", "c-ok"], skipped: ["–", "c-skip"], error: ["✕", "c-err"], stopped: ["⏸", "c-stop"] };
  for (const tbl of S.cfg.allowed_tables) {
    const row = S.run.tracker[tbl] || {};
    t.append(h("tr", {}, h("td", { text: tbl }), S.cfg.steps.map((_, i) => {
      const st = row[i + 1]; const [ch, cls] = st ? sym[st] : ["·", "c-skip"];
      return h("td", { class: cls, text: ch });
    })));
  }
}

function addAction(ev) {
  const tr = h("tr", { class: ev.status === "error" ? "err" : "" },
    h("td", { text: ev.n }),
    h("td", {}, h("span", { class: "dot " + ev.status })),
    h("td", { text: ev.time }),
    h("td", { class: "act", title: ev.action, text: ev.action }),
    h("td", { class: "msg", text: ev.message }),
    h("td", { class: "dur", text: ev.duration.toFixed(3) + " sec" }));
  $("#grid-body").append(tr);
}

function renderCounts() {
  const box = $("#counts"); box.innerHTML = "";
  for (const [label, title] of [["before", "COUNT before the first DROP"], ["after", "COUNT after all 5 tables"]]) {
    const c = S.run.counts[label]; if (!c) continue;
    box.append(h("div", { class: "cbox" }, h("h4", { text: title }),
      Object.entries(c).map(([k, v]) => h("div", {}, h("span", { text: k }), h("span", { text: v == null ? "(no table)" : fmtInt(v) })))));
  }
}

function renderSummary(rows) {
  const t = h("table", { class: "sum" }, h("tr", {},
    ["Table", "Before", "After", "In file", S.cfg.new_column, "Status"].map((x) => h("th", { text: x }))));
  for (const r of rows) {
    t.append(h("tr", {}, h("td", { text: r.table }), h("td", { text: fmtInt(r.before) }), h("td", { text: fmtInt(r.after) }),
      h("td", { text: fmtInt(r.file) }), h("td", { text: r.column == null ? "-" : (r.column ? "yes" : "NO") }),
      h("td", { class: r.ok ? "c-ok" : "c-err", text: r.status })));
  }
  $("#summary").innerHTML = ""; $("#summary").append(h("h3", { text: "Summary" }), t);
}

function handle(ev) {
  const R = S.run;
  switch (ev.type) {
    case "action": addAction(ev); break;
    case "phase":
      (R.tracker[ev.table] = R.tracker[ev.table] || {})[ev.step] = ev.state; renderTracker(); break;
    case "progress": {
      $("#progress").classList.remove("hidden");
      $("#progress-text").textContent = `${ev.table}: batch ${ev.batch}/${ev.batches}  |  INSERT line ${ev.line}/${ev.lines}  |  rows ${fmtInt(ev.rows)} / ${fmtInt(ev.rows_total)}  |  elapsed ${ev.elapsed}  |  about ${ev.eta} left`;
      $("#bar-fill").style.width = (100 * ev.rows / ev.rows_total).toFixed(1) + "%";
      break;
    }
    case "counts": R.counts[ev.label] = ev.counts; renderCounts(); break;
    case "summary": renderSummary(ev.rows); break;
    case "status": setRunStatus(ev.status, ev.message); break;
    default: break;
  }
}

async function poll() {
  clearTimeout(S.timer);
  try {
    const r = await api("GET", "/run/events?after=" + S.run.next);
    const wrap = $("#grid-wrap");
    const stick = wrap.scrollTop + wrap.clientHeight >= wrap.scrollHeight - 40;
    for (const ev of r.events) handle(ev);
    S.run.next = r.next;
    if (r.log) $("#log-path").textContent = "Log file: " + r.log;
    if (stick) wrap.scrollTop = wrap.scrollHeight;
    if (r.status !== "running" && S.run.status === "running") setRunStatus(r.status, r.message);
    if (r.status === "running") S.timer = setTimeout(poll, 800);
    else if (r.events.length) S.timer = setTimeout(poll, 800);     // one more round to be sure nothing is left
  } catch (e) {
    S.timer = setTimeout(poll, 2500);
    banner("Lost contact with the local server: " + e.message + "  (is the Start.bat window still open?)", true);
    setTimeout(() => banner(""), 4000);
  }
}

/* ---------- wiring ---------- */
$("#btn-connect").onclick = () => connect(false);
$("#schema-select").onchange = () => onSchemaChange(false);
$("#btn-start").onclick = () => openConfirm(false);
$("#btn-resume").onclick = () => openConfirm(true);
$("#btn-stop").onclick = async () => {
  try { await api("POST", "/run/stop"); $("#btn-stop").disabled = true; $("#btn-stop").textContent = "Stopping after this batch ..."; }
  catch (e) { toast(e.message); }
};
$("#btn-new").onclick = async () => {
  if (!confirm("Clear the uploaded files and the run screen to start a new month?")) return;
  try {
    await api("POST", "/reset");
    S.files = []; S.run = null; S.review = null;
    $("#s-run").classList.add("hidden"); $("#dropzone").classList.remove("disabled");
    renderSlots(); maybeReview();
  } catch (e) { toast(e.message); }
};

const dz = $("#dropzone"), fi = $("#file-input");
dz.onclick = () => fi.click();
dz.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") fi.click(); };
fi.onchange = () => { uploadFiles(fi.files); fi.value = ""; };
["dragenter", "dragover"].forEach((n) => dz.addEventListener(n, (e) => { e.preventDefault(); dz.classList.add("over"); }));
["dragleave", "drop"].forEach((n) => dz.addEventListener(n, (e) => { e.preventDefault(); dz.classList.remove("over"); }));
dz.addEventListener("drop", (e) => uploadFiles(e.dataTransfer.files));
// a file dropped outside the box must not make the browser open it
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => e.preventDefault());

init();
})();
