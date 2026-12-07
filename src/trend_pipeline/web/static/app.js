"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const STAGES = ["DISCOVERED", "SCORED", "SCRIPTED", "RENDERED", "READY_FOR_REVIEW", "PUBLISHED"];
const STAGE_LABEL = {
  DISCOVERED: "Discover", SCORED: "Score", SCRIPTED: "Script & voice",
  RENDERED: "Render", READY_FOR_REVIEW: "Review", PUBLISHED: "Published",
};

const state = { currentRun: null, events: null, reviewRun: null };

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    let detail = data?.detail ?? res.statusText;
    if (Array.isArray(detail)) detail = detail.map((d) => `${(d.loc || []).join(".")}: ${d.msg}`).join("; ");
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

function toast(msg, isError = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (isError ? " error" : "");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add("hidden"), isError ? 8000 : 4000);
}

async function busy(btn, fn) {
  const label = btn.textContent;
  btn.disabled = true;
  btn.innerHTML = `<span class="spinner"></span>${esc(label)}`;
  try { return await fn(); }
  catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; btn.textContent = label; }
}

// ------------------------------------------------------------------ navigation

function show(view) {
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  location.hash = view;
  if (view === "history") loadHistory();
  if (view === "review") loadReviewList();
  if (view === "settings") loadSettings();
  if (view === "discover") loadTopics();
}
$$("#tabs button").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));

// ------------------------------------------------------------------ status

async function loadStatus() {
  try {
    const s = await api("/api/status");
    $("#niche-name").textContent = `· ${s.niche}`;
    const lang = $("#run-language");
    if (!lang.dataset.touched && s.language) lang.value = s.language;
    const c = s.configured;
    const pills = [
      ["LLM", c.llm], ["Stock video", c.pexels || c.pixabay], ["FFmpeg", c.ffmpeg],
      ["YouTube", c.youtube], ["Instagram", c.instagram], ["cloudflared", c.cloudflared || s.staging_provider !== "tunnel"],
    ];
    $("#status-pills").innerHTML = pills.map(([n, ok]) => `<span class="pill ${ok ? "on" : "off"}">${n}</span>`).join("");
    $("#env-status").innerHTML = Object.entries({ ...c, app_env: s.app_env, llm_provider: s.llm_provider, tts_provider: s.tts_provider, youtube_privacy: s.youtube_privacy_status })
      .map(([k, v]) => `<div><span>${esc(k)}</span><strong>${typeof v === "boolean" ? (v ? "✓" : "—") : esc(v)}</strong></div>`).join("");
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ discover

function renderTopics(topics) {
  const body = $("#topics-body");
  if (!topics.length) {
    body.innerHTML = `<tr><td colspan="7" class="muted">No scored topics yet. Click “Fetch &amp; score trends”.</td></tr>`;
    return;
  }
  body.innerHTML = topics.map((t, i) => {
    const s = t.score || {};
    const used = t.selected_at ? `<span class="badge">used</span>` : "";
    return `<tr>
      <td class="num">${i + 1}</td>
      <td class="score">${Math.round(t.total_score)}</td>
      <td class="num">${[s.freshness_score, s.virality_score, s.niche_fit_score, s.fact_check_score].map((x) => Math.round(x ?? 0)).join(" / ")}</td>
      <td><div class="topic-title"><a href="${esc(t.url)}" target="_blank" rel="noopener">${esc(t.title)}</a></div>
          <div class="muted">${esc(s.target_hook || "")}</div></td>
      <td>${esc(s.angle || "")}</td>
      <td class="num">${esc(t.source)} ${used}</td>
      <td><button class="small" data-run="${esc(t.id)}" ${t.selected_at ? "disabled" : ""}>Make video</button></td>
    </tr>`;
  }).join("");
  $$("button[data-run]", body).forEach((b) => b.addEventListener("click", () => startRun(b.dataset.run, b)));
}

async function loadTopics() {
  try { renderTopics(await api("/api/topics")); } catch (e) { toast(e.message, true); }
}

$("#btn-discover").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const r = await api("/api/discover", { method: "POST" });
  const src = Object.entries(r.sources).map(([k, v]) => `${k}: ${v}`).join(" · ");
  $("#discover-summary").textContent = `Fetched ${r.fetched}, ${r.fresh} new after dedup. ${src}`;
  renderTopics(r.topics);
}));

$("#run-language").addEventListener("change", (e) => { e.currentTarget.dataset.touched = "1"; });

$("#btn-run-best").addEventListener("click", (e) => startRun(null, e.currentTarget));

async function startRun(candidateId, btn) {
  await busy(btn, async () => {
    const r = await api("/api/runs", { method: "POST", body: { candidate_id: candidateId, language: $("#run-language").value } });
    toast(`Started ${r.run_id}`);
    followRun(r.run_id);
    show("progress");
  });
}

// ------------------------------------------------------------------ progress

function renderStages(status) {
  const failed = status === "FAILED";
  const idx = STAGES.indexOf(status);
  $("#stage-list").innerHTML = STAGES.map((s, i) => {
    let cls = "";
    if (!failed && i < idx) cls = "done";
    else if (!failed && i === idx) cls = status === "PUBLISHED" || status === "READY_FOR_REVIEW" ? "done" : "current";
    return `<li class="${cls}">${STAGE_LABEL[s]}</li>`;
  }).join("") + (failed ? `<li class="failed">Failed</li>` : "");
}

function followRun(runId) {
  state.currentRun = runId;
  if (state.events) state.events.close();
  const card = $("#progress-card");
  card.classList.remove("muted");
  card.innerHTML = `<div><strong>${esc(runId)}</strong></div><div class="progress-msg"><span class="spinner"></span>Starting…</div>`;
  const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
  state.events = es;
  es.onmessage = (ev) => {
    const d = JSON.parse(ev.data);
    const running = d.busy;
    card.innerHTML = `<div><strong>${esc(runId)}</strong> <span class="badge ${d.status}">${d.status}</span></div>
      <div class="progress-msg">${running ? '<span class="spinner"></span>' : ""}${esc(d.progress || "")}</div>
      ${d.error ? `<div class="badge FAILED">${esc(d.error)}</div>` : ""}
      ${d.status === "READY_FOR_REVIEW" && !d.busy ? `<p><button class="primary" id="go-review">Review video</button></p>` : ""}`;
    renderStages(d.status);
    const go = $("#go-review");
    if (go) go.addEventListener("click", () => { state.reviewRun = runId; show("review"); });
  };
  es.addEventListener("done", () => es.close());
  es.onerror = () => { es.close(); };
}

// ------------------------------------------------------------------ review

async function loadReviewList() {
  const runs = await api("/api/runs").catch((e) => { toast(e.message, true); return []; });
  const candidates = runs.filter((r) => ["READY_FOR_REVIEW", "FAILED", "PUBLISHED"].includes(r.status) && r.video_path);
  const sel = $("#review-select");
  sel.innerHTML = candidates.map((r) => `<option value="${esc(r.run_id)}">${esc(r.run_id)} — ${esc(r.status)} — ${esc(r.topic_title.slice(0, 50))}</option>`).join("");
  if (!candidates.length) {
    $("#review-empty").classList.remove("hidden");
    $("#review-body").classList.add("hidden");
    return;
  }
  const preferred = state.reviewRun && candidates.some((r) => r.run_id === state.reviewRun)
    ? state.reviewRun
    : (candidates.find((r) => r.status === "READY_FOR_REVIEW") || candidates[0]).run_id;
  sel.value = preferred;
  loadReview(preferred);
}
$("#review-select").addEventListener("change", (e) => loadReview(e.target.value));

async function loadReview(runId) {
  state.reviewRun = runId;
  const d = await api(`/api/runs/${encodeURIComponent(runId)}`).catch((e) => toast(e.message, true));
  if (!d) return;
  $("#review-empty").classList.add("hidden");
  $("#review-body").classList.remove("hidden");
  $("#review-title").textContent = d.run.topic_title;
  const st = $("#review-status");
  st.textContent = d.run.status;
  st.className = `badge ${d.run.status}`;
  const video = $("#review-video");
  video.src = `/api/runs/${encodeURIComponent(runId)}/video?t=${Date.now()}`;
  if (d.has_cover) video.poster = `/api/runs/${encodeURIComponent(runId)}/cover`;

  $("#validation").innerHTML = (d.validation?.checks || [])
    .map((c) => `<div class="${c.ok ? "ok" : "bad"}" title="${esc(c.detail)}">${esc(c.name)}: ${esc(c.detail)}</div>`).join("");

  const f = $("#meta-form");
  const m = d.metadata || {};
  f.youtube_title.value = m.youtube_title || "";
  f.youtube_description.value = m.youtube_description || "";
  f.youtube_tags.value = (m.youtube_tags || []).join(", ");
  f.instagram_caption.value = m.instagram_caption || "";
  updateCounts();
  $("#review-script").textContent = d.script ? d.script.scenes.map((s) => `[${s.index}] (${s.visual_type}) ${s.narration}`).join("\n\n") : "";

  const locked = !["READY_FOR_REVIEW", "FAILED"].includes(d.run.status) || d.busy;
  ["btn-save", "btn-approve"].forEach((id) => { $(`#${id}`).disabled = locked; });
  $("#btn-reject").disabled = d.run.status !== "READY_FOR_REVIEW" || d.busy;
  const links = [];
  if (d.run.youtube_video_id) links.push(`YouTube: <a href="https://youtube.com/shorts/${esc(d.run.youtube_video_id)}" target="_blank">${esc(d.run.youtube_video_id)}</a>`);
  if (d.run.instagram_media_id) links.push(`Instagram media: ${esc(d.run.instagram_media_id)}`);
  if (d.run.error_message) links.push(`<span class="badge FAILED">${esc(d.run.error_message)}</span>`);
  if (d.busy) links.push(`<span class="spinner"></span>${esc(d.progress)}`);
  $("#review-msg").innerHTML = links.join(" · ");
}

function updateCounts() {
  $$(".count").forEach((c) => {
    const field = $("#meta-form")[c.dataset.for];
    const n = field.value.length;
    c.textContent = `${n}/${c.dataset.max}`;
    c.classList.toggle("over", n > Number(c.dataset.max));
  });
}
$$("#meta-form input, #meta-form textarea").forEach((el) => el.addEventListener("input", updateCounts));

function formMetadata() {
  const f = $("#meta-form");
  return {
    youtube_title: f.youtube_title.value.trim(),
    youtube_description: f.youtube_description.value,
    youtube_tags: f.youtube_tags.value.split(",").map((t) => t.trim()).filter(Boolean),
    instagram_caption: f.instagram_caption.value,
  };
}

async function saveMetadata() {
  return api(`/api/runs/${encodeURIComponent(state.reviewRun)}/metadata`, { method: "PUT", body: formMetadata() });
}

$("#btn-save").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  await saveMetadata();
  toast("Metadata saved");
}));

$("#btn-approve").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const platforms = $$("input[name=pf]:checked").map((i) => i.value);
  if (!platforms.length) throw new Error("Pick at least one platform");
  if (!confirm(`Publish ${state.reviewRun} to ${platforms.join(" + ")}?`)) return;
  await saveMetadata();
  await api(`/api/runs/${encodeURIComponent(state.reviewRun)}/approve`, { method: "POST", body: { platforms } });
  toast("Publishing started");
  followRun(state.reviewRun);
  show("progress");
}));

$("#btn-reject").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const reason = prompt("Reason for rejecting?", "Rejected by reviewer");
  if (reason === null) return;
  await api(`/api/runs/${encodeURIComponent(state.reviewRun)}/reject`, { method: "POST", body: { reason } });
  toast("Run rejected");
  loadReview(state.reviewRun);
}));

// ------------------------------------------------------------------ history

async function loadHistory() {
  const runs = await api("/api/runs").catch((e) => { toast(e.message, true); return []; });
  $("#history-body").innerHTML = runs.length ? runs.map((r) => {
    const links = [];
    if (r.youtube_video_id) links.push(`<a href="https://youtube.com/shorts/${esc(r.youtube_video_id)}" target="_blank">YouTube</a>`);
    if (r.instagram_media_id) links.push(`IG ${esc(r.instagram_media_id)}`);
    return `<tr>
      <td class="num">${esc(r.run_id)}</td>
      <td class="num">${new Date(r.created_at).toLocaleString()}</td>
      <td>${esc(r.topic_title)}${r.error_message ? `<div class="muted">${esc(r.error_message)}</div>` : ""}</td>
      <td><span class="badge ${r.status}">${r.status}</span></td>
      <td>${links.join(" · ")}</td>
      <td>${r.video_path ? `<button class="small" data-review="${esc(r.run_id)}">Open</button>` : `<button class="small" data-follow="${esc(r.run_id)}">Progress</button>`}</td>
    </tr>`;
  }).join("") : `<tr><td colspan="6" class="muted">No runs yet.</td></tr>`;
  $$("button[data-review]").forEach((b) => b.addEventListener("click", () => { state.reviewRun = b.dataset.review; show("review"); }));
  $$("button[data-follow]").forEach((b) => b.addEventListener("click", () => { followRun(b.dataset.follow); show("progress"); }));
}
$("#btn-refresh-history").addEventListener("click", loadHistory);

// ------------------------------------------------------------------ settings

async function loadSettings() {
  loadStatus();
  try {
    const n = await api("/api/settings/niche");
    $("#niche-path").textContent = n.path;
    $("#niche-yaml").value = n.yaml;
    $("#niche-msg").textContent = "";
  } catch (e) { toast(e.message, true); }
}

$("#btn-save-niche").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  try {
    await api("/api/settings/niche", { method: "PUT", body: { yaml: $("#niche-yaml").value } });
    $("#niche-msg").textContent = "Saved.";
    toast("Niche settings saved");
    loadStatus();
  } catch (err) {
    $("#niche-msg").textContent = err.message;
    throw err;
  }
}));

// ------------------------------------------------------------------ boot

loadStatus();
const initial = location.hash.replace("#", "") || "discover";
show(["discover", "progress", "review", "history", "settings"].includes(initial) ? initial : "discover");
