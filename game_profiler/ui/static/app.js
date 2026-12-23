"use strict";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const api = async (path, opt) => {
  const r = await fetch(path, opt);
  const t = await r.text();
  let d; try { d = JSON.parse(t); } catch { d = t; }
  if (!r.ok) throw new Error((d && d.error) || r.statusText);
  return d;
};
const post = (p, b) => api(p, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(b || {})});
const fmt = (v) => v == null ? null : (/^-?\d+$/.test(v) ? Number(v).toLocaleString() : v);
const bytes = (v) => { if (v == null) return null; let n = Number(v), u = ["B","KB","MB","GB","TB"], i = 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return n.toFixed(i ? 2 : 0) + " " + u[i]; };
const when = (t) => t ? new Date(t * 1000).toLocaleString() : "";

// ---- tabs
function tab() {
  const t = (location.hash || "#profile").slice(1);
  document.querySelectorAll(".tab").forEach((e) => e.classList.toggle("on", e.id === "tab-" + t));
  document.querySelectorAll("#tabs a").forEach((e) => e.classList.toggle("on", e.dataset.tab === t));
  if (t === "jobs") loadJobs(); if (t === "runs") loadRuns();
}
window.addEventListener("hashchange", tab);

// ---- profile tab
let cwd = "", selected = "";
async function browse(p) {
  const d = await api("/api/browse?path=" + encodeURIComponent(p));
  cwd = d.path;
  const parts = cwd ? cwd.split("/") : [];
  let acc = "";
  $("#crumbs").innerHTML = '<a href="#profile" data-p="">sources</a>' + parts.map((x) => { acc += (acc ? "/" : "") + x; return ' / <a href="#profile" data-p="' + esc(acc) + '">' + esc(x) + "</a>"; }).join("");
  $("#crumbs").querySelectorAll("a").forEach((a) => a.onclick = (e) => { e.preventDefault(); browse(a.dataset.p); });
  const ul = $("#browse");
  ul.innerHTML = "";
  if (d.vcs) pick(cwd, d.vcs, true);
  if (!d.entries.length) ul.innerHTML = '<li class="empty">no subfolders</li>';
  d.entries.forEach((e) => {
    const rel = (cwd ? cwd + "/" : "") + e.name;
    const li = document.createElement("li");
    li.className = rel === selected ? "sel" : "";
    li.innerHTML = "<span>" + esc(e.name) + "</span>" + (e.vcs ? '<span class="tag repo">' + esc(e.vcs) + "</span>" : "");
    li.onclick = () => e.vcs ? (pick(rel, e.vcs), browse(cwd)) : browse(rel);
    ul.appendChild(li);
  });
}
function pick(rel, vcs, keep) {
  selected = rel;
  $("#f-source").value = rel || ".";
  if (!keep || !$("#f-name").value) $("#f-name").value = (rel.split("/").pop() || "run");
  $("#f-vcs").value = "auto";
}
async function launch(kind) {
  const m = $("#f-msg"); m.className = "msg";
  if (!selected && !$("#f-source").value) { m.textContent = "Pick a folder first."; m.classList.add("err"); return; }
  try {
    const j = await post("/api/jobs", {kind, source: selected, name: $("#f-name").value.trim(), vcs: $("#f-vcs").value,
      strict: $("#f-strict").checked, no_resume: $("#f-noresume").checked});
    location.hash = "#jobs"; openJob(j.id);
  } catch (e) { m.textContent = e.message; m.classList.add("err"); }
}

// ---- jobs tab
let curJob = null, timer = null;
async function loadJobs() {
  const js = await api("/api/jobs");
  $("#jobs tbody").innerHTML = js.map((j) => '<tr class="click ' + (j.id === curJob ? "sel" : "") + '" data-id="' + j.id + '"><td class="mono">' + esc(j.name) + "</td><td>" + esc(j.kind) + '</td><td><span class="st ' + esc(j.status) + '">' + esc(j.status) + "</span></td><td>" + when(j.created) + "</td></tr>").join("") || '<tr><td colspan="4" style="color:var(--dim)">No jobs yet.</td></tr>';
  document.querySelectorAll("#jobs tbody tr.click").forEach((r) => r.onclick = () => openJob(r.dataset.id));
}
async function openJob(id) {
  curJob = id; clearTimeout(timer);
  const j = await api("/api/jobs/" + id);
  $("#j-title").textContent = j.name + " · " + j.kind + " · " + j.status + (j.exit != null ? " (exit " + j.exit + ")" : "");
  const log = $("#j-log"), stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = j.log || "(no output yet)";
  if (stick) log.scrollTop = log.scrollHeight;
  $("#b-cancel").hidden = j.status !== "running";
  loadJobs();
  if (j.status === "running" && location.hash === "#jobs" && curJob === id) timer = setTimeout(() => openJob(id), 1500);
}
$("#b-cancel").onclick = async () => { try { await post("/api/jobs/" + curJob + "/cancel"); openJob(curJob); } catch (e) { alert(e.message); } };

// ---- runs tab
let picked = new Set();
async function loadRuns() {
  const rs = await api("/api/runs");
  $("#runs tbody").innerHTML = rs.map((r) => {
    const s = r.summary || {};
    const u = '<span style="color:var(--dim);font-family:var(--serif);font-style:italic">unknown</span>';
    return '<tr class="click ' + (picked.has(r.name) ? "sel" : "") + '" data-n="' + esc(r.name) + '"><td><input type="checkbox" ' + (picked.has(r.name) ? "checked" : "") + ' data-n="' + esc(r.name) + '"></td><td class="mono">' + esc(r.name) + "</td><td>" + esc(s.vcs || "") + "</td><td>" + esc(s.engine || "") + '</td><td class="n">' + (fmt(s.commits_total) || u) + '</td><td class="n">' + (fmt(s.loc_authored) || u) + '</td><td class="n">' + (fmt(s.loc_vendored) || u) + "</td><td>" + (s.comparison_ok == null ? "" : esc(s.comparison_ok)) + "</td></tr>";
  }).join("") || '<tr><td colspan="8" style="color:var(--dim)">No runs yet.</td></tr>';
  document.querySelectorAll("#runs tbody tr.click").forEach((r) => r.onclick = (e) => { if (e.target.tagName !== "INPUT") openRun(r.dataset.n, rs); });
  document.querySelectorAll("#runs input[type=checkbox]").forEach((c) => c.onchange = () => { c.checked ? picked.add(c.dataset.n) : picked.delete(c.dataset.n); cmp(); });
  cmp();
}
function cmp() {
  const b = $("#b-compare"), n = picked.size;
  b.classList.toggle("disabled", n < 1);
  b.href = n ? "/api/compare?runs=" + encodeURIComponent([...picked].join(",")) : "#";
  b.textContent = "Compare selected (" + n + ")";
}
const STATS = [["commits_total","Commits",fmt],["authors_distinct","Authors",fmt],["loc_authored","LOC authored",fmt],["loc_vendored","LOC vendored",fmt],["files_head","Files at HEAD",fmt],["bytes_head","Size at HEAD",bytes],["lfs_bytes","LFS size",bytes],["engine","Engine",(v)=>v],["loc_blueprint","LOC blueprint",fmt],["blueprint_unknown_share","Blueprint unknown share",(v)=>v]];
async function openRun(name, rs) {
  const r = rs.find((x) => x.name === name), s = (r && r.summary) || {};
  $("#detail").hidden = false; $("#d-title").textContent = name;
  $("#d-stats").innerHTML = STATS.map(([k, l, f]) => { const v = s[k] == null ? null : f(s[k]); return '<div class="stat"><b class="' + (v == null ? "unk" : "") + '">' + (v == null ? "unknown" : esc(v)) + "</b><span>" + l + "</span></div>"; }).join("");
  $("#d-report").textContent = "loading…"; $("#d-verify").textContent = "";
  const files = await api("/api/runs/" + encodeURIComponent(name) + "/files");
  $("#d-dl").innerHTML = files.map((f) => '<a href="/api/runs/' + encodeURIComponent(name) + "/download/" + encodeURIComponent(f) + '">' + esc(f) + "</a>").join("");
  const rep = await api("/api/runs/" + encodeURIComponent(name) + "/report");
  $("#d-report").textContent = rep.text;
  $("#b-verify").onclick = async () => { const v = await post("/api/runs/" + encodeURIComponent(name) + "/verify"); const m = $("#d-verify"); m.textContent = v.text.trim() || (v.exit ? "verify failed" : "verify ok"); m.className = "msg " + (v.exit ? "err" : "ok"); };
  $("#detail").scrollIntoView({behavior: "smooth"});
}

// ---- init
$("#b-profile").onclick = () => launch("profile");
$("#b-audit").onclick = () => launch("audit");
(async () => {
  const i = await api("/api/info");
  $("#ver").textContent = "v" + i.version;
  $("#f-vcs").innerHTML = i.vcs.map((v) => "<option>" + v + "</option>").join("");
  $("#tools").innerHTML = Object.entries(i.tools).map(([k, v]) => '<span class="tag ' + (v ? "ok" : "") + '">' + k + (v ? "" : " · missing") + "</span>").join("");
  tab(); browse("");
})();
