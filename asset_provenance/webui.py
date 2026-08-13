"""The single HTML page served by ``apr browse``.

Kept as one string in one module on purpose: no package data to install, no
static directory to lose, and ``pip install -e .`` is enough to serve it.

The page is written for an artist. That drove three choices worth naming:

* the thumbnail is the primary key, not the hash -- you find an asset by
  recognising it;
* an unknown field is drawn as an explicit ``UNKNOWN`` badge rather than an
  empty cell, because "we do not know what made this" is the single most
  important thing this registry has to say about most real assets; and
* lineage is a graph you click, so "what did this come from" is one click and
  not a query.
"""

from __future__ import annotations

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>asset provenance browser</title>
<style>
  :root {
    --bg: #12141a; --panel: #1a1d26; --line: #2a2f3d; --ink: #e8eaf0;
    --muted: #868ea3; --accent: #6ea8fe; --warn: #f0b429; --ok: #63c98a;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--ink);
         font: 14px/1.5 ui-sans-serif, system-ui, "Segoe UI", Roboto, sans-serif; }
  header { padding: 14px 20px; border-bottom: 1px solid var(--line);
           display: flex; gap: 16px; align-items: baseline; flex-wrap: wrap; }
  h1 { font-size: 15px; margin: 0; letter-spacing: .04em; text-transform: uppercase; }
  .count { color: var(--muted); font-variant-numeric: tabular-nums; }
  .layout { display: grid; grid-template-columns: 220px 1fr 420px; height: calc(100vh - 53px); }
  .filters, .detail { overflow-y: auto; padding: 16px; }
  .filters { border-right: 1px solid var(--line); }
  .detail { border-left: 1px solid var(--line); background: var(--panel); }
  .grid { overflow-y: auto; padding: 16px; display: grid; gap: 12px;
          grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
          align-content: start; }
  label { display: block; font-size: 11px; text-transform: uppercase;
          letter-spacing: .05em; color: var(--muted); margin: 14px 0 4px; }
  input, select, button { width: 100%; padding: 7px 9px; background: #0e1015;
          color: var(--ink); border: 1px solid var(--line); border-radius: 6px;
          font: inherit; }
  button { cursor: pointer; background: var(--panel); }
  button:hover { border-color: var(--accent); }
  .tile { background: var(--panel); border: 1px solid var(--line); border-radius: 8px;
          overflow: hidden; cursor: pointer; }
  .tile:hover, .tile.sel { border-color: var(--accent); }
  .tile .shot { aspect-ratio: 1; background: #0b0d12; display: grid; place-items: center;
                overflow: hidden; }
  .tile img { width: 100%; height: 100%; object-fit: cover; }
  .placeholder { color: var(--muted); font-size: 11px; text-align: center;
                 text-transform: uppercase; letter-spacing: .08em; }
  .tile .meta { padding: 7px 9px; font-size: 11px; }
  .tile .name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .tile .sub { color: var(--muted); font-size: 10px; }
  .badge { display: inline-block; padding: 1px 6px; border-radius: 999px;
           font-size: 10px; letter-spacing: .05em; text-transform: uppercase; }
  .badge.unknown { background: #3a2f16; color: var(--warn); border: 1px solid #5a4a20; }
  .badge.c2pa { background: #16311f; color: var(--ok); border: 1px solid #24512f; }
  .badge.src { background: #1d2433; color: var(--accent); border: 1px solid #2c3550; }
  dl { margin: 0; display: grid; grid-template-columns: 118px 1fr; gap: 4px 10px; }
  dt { color: var(--muted); font-size: 11px; text-transform: uppercase;
       letter-spacing: .04em; padding-top: 2px; }
  dd { margin: 0; word-break: break-word; }
  .mono { font-family: ui-monospace, "Cascadia Mono", Consolas, monospace; font-size: 12px; }
  h2 { font-size: 11px; text-transform: uppercase; letter-spacing: .06em;
       color: var(--muted); margin: 22px 0 8px; }
  .node { cursor: pointer; }
  .node rect { fill: #222736; stroke: var(--line); }
  .node.focus rect { stroke: var(--accent); stroke-width: 2; fill: #1d2740; }
  .node text { fill: var(--ink); font-size: 10px; }
  .node:hover rect { stroke: var(--accent); }
  .edge { stroke: #47506a; fill: none; }
  .edge-label { fill: var(--muted); font-size: 9px; }
  .empty { color: var(--muted); padding: 30px; }
  .prompt { background: #0e1015; border: 1px solid var(--line); border-radius: 6px;
            padding: 8px; white-space: pre-wrap; max-height: 180px; overflow: auto; }
</style>
</head>
<body>
<header>
  <h1>Asset Provenance</h1>
  <span class="count" id="count">loading…</span>
  <span class="count" id="note"></span>
</header>
<div class="layout">
  <aside class="filters">
    <label for="q">Search</label>
    <input id="q" placeholder="prompt, model, filename…">
    <label for="media_type">Media type</label><select id="media_type"></select>
    <label for="model">Model</label><select id="model"></select>
    <label for="backend">Backend</label><select id="backend"></select>
    <label for="seed">Seed</label><input id="seed" inputmode="numeric" placeholder="any">
    <label for="prompt_contains">Prompt contains</label><input id="prompt_contains">
    <label for="has_c2pa">Content Credentials</label>
    <select id="has_c2pa">
      <option value="">any</option>
      <option value="1">manifest present</option>
      <option value="0">no manifest</option>
    </select>
    <label for="since">Created from</label><input id="since" type="date">
    <label for="until">Created until</label><input id="until" type="date">
    <label>&nbsp;</label><button id="reset">Reset filters</button>
  </aside>
  <main class="grid" id="grid"></main>
  <aside class="detail" id="detail"><p class="empty">Select an asset.</p></aside>
</div>
<script>
const $ = (id) => document.getElementById(id);
const FIELDS = ["q","media_type","model","backend","seed","prompt_contains","has_c2pa",
                "since","until"];
let selected = null;

const esc = (v) => String(v).replace(/[&<>"]/g, (c) =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const unknown = '<span class="badge unknown">unknown</span>';
const val = (v) => (v === null || v === undefined || v === "") ? unknown : esc(v);
const bytes = (n) => n > 1048576 ? (n/1048576).toFixed(1)+" MB"
                   : n > 1024 ? (n/1024).toFixed(1)+" KB" : n+" B";

function params() {
  const p = new URLSearchParams();
  for (const f of FIELDS) { const v = $(f).value.trim(); if (v) p.set(f, v); }
  return p;
}

async function loadFacets() {
  const f = await (await fetch("/api/facets")).json();
  const fill = (id, rows) => {
    $(id).innerHTML = '<option value="">any</option>' + rows
      .filter(([k]) => k !== "(none)")
      .map(([k, c]) => `<option value="${esc(k)}">${esc(k)} (${c})</option>`).join("");
  };
  fill("media_type", f.media_type); fill("model", f.model); fill("backend", f.backend);
  $("note").textContent = `${f.counts.assets} assets, ${f.counts.derivations} derivations`;
}

async function loadGrid() {
  const data = await (await fetch("/api/assets?" + params())).json();
  $("count").textContent = `${data.assets.length}${data.has_more ? "+" : ""} shown`;
  $("grid").innerHTML = data.assets.map(tile).join("") ||
    '<p class="empty">Nothing matches those filters.</p>';
  for (const el of document.querySelectorAll(".tile"))
    el.onclick = () => select(el.dataset.hash);
  if (selected) markSelected();
}

function tile(a) {
  const shot = (a.media_type === "image" || a.media_type === "video")
    ? `<img loading="lazy" src="/thumb/${a.hash}" alt=""
         onerror="this.replaceWith(Object.assign(document.createElement('div'),
           {className:'placeholder',textContent:'${esc(a.media_type)}\\nno preview'}))">`
    : `<div class="placeholder">${esc(a.media_type)}</div>`;
  const tag = a.model ? esc(a.model) : "model unknown";
  return `<article class="tile" data-hash="${a.hash}">
    <div class="shot">${shot}</div>
    <div class="meta"><div class="name">${esc(a.name)}</div>
    <div class="sub">${tag}${a.c2pa && a.c2pa.present ? " · C2PA" : ""}</div></div>
  </article>`;
}

function markSelected() {
  for (const el of document.querySelectorAll(".tile"))
    el.classList.toggle("sel", el.dataset.hash === selected);
}

async function select(hash) {
  selected = hash; markSelected();
  const [asset, lineage] = await Promise.all([
    (await fetch("/api/asset/" + hash)).json(),
    (await fetch("/api/lineage/" + hash)).json(),
  ]);
  $("detail").innerHTML = detail(asset) + graph(lineage);
  for (const el of document.querySelectorAll(".node"))
    el.onclick = () => select(el.dataset.hash);
}

function c2paBlock(c) {
  if (c.present === null || c.present === undefined)
    return `<dt>C2PA</dt><dd>not scanned</dd>`;
  if (!c.present)
    return `<dt>C2PA</dt><dd>no manifest${c.error ? " · " + esc(c.error) : ""}</dd>`;
  return `<dt>C2PA</dt><dd><span class="badge c2pa">C2PA manifest present</span>
    <div>generator ${val(c.claim_generator)}</div>
    <div>producer ${val(c.producer)}</div>
    <div>assertions ${c.assertions.length ? esc(c.assertions.join(", ")) : unknown}</div>
    <div>signature ${c.signature_present ? "present" : "absent"},
      validity <span class="badge unknown">not verified</span></div></dd>`;
}

function detail(a) {
  const media = a.media_type === "video"
    ? `<video controls preload="metadata" style="width:100%;border-radius:8px"
         src="/media/${a.hash}"></video>`
    : a.media_type === "image"
    ? `<img style="width:100%;border-radius:8px" src="/media/${a.hash}" alt="">`
    : "";
  const rows = [
    ["File", esc(a.name)], ["Hash", `<span class="mono">${esc(a.short)}…</span>`],
    ["Media", esc(a.media_type)], ["Size", bytes(a.size_bytes)],
    ["Model", val(a.model)], ["Backend", val(a.backend)],
    ["Checkpoint", val(a.checkpoint)], ["Seed", val(a.seed)],
    ["Sampler", val(a.sampler)], ["Steps", val(a.steps)], ["CFG", val(a.cfg)],
    ["Duration", a.duration_s === null ? unknown : esc(a.duration_s) + " s"],
    ["Created", val(a.created_at)], ["Registered", esc(a.registered_at)],
    ["Metadata from", `<span class="badge src">${esc(a.metadata_source)}</span>`],
  ].map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("");
  const extra = Object.keys(a.extra || {}).length
    ? Object.entries(a.extra).map(([k, v]) =>
        `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")
    : "";
  return `${media}<h2>Provenance</h2><dl>${rows}${c2paBlock(a.c2pa)}${extra}</dl>
    <h2>Prompt</h2>${a.prompt ? `<div class="prompt">${esc(a.prompt)}</div>`
      : `<p>${unknown} — this pipeline did not record one.</p>`}`;
}

function graph(g) {
  if (g.nodes.length < 2)
    return `<h2>Lineage</h2><p class="empty">No recorded derivations.</p>`;
  const COL = 235, ROW = 50, W = 150, H = 32;
  const rows = {};
  const pos = {};
  for (const n of g.nodes) {
    const r = (rows[n.depth] = (rows[n.depth] ?? -1) + 1);
    pos[n.hash] = { x: n.depth * COL + 10, y: r * ROW + 14 };
  }
  const height = Math.max(...Object.values(rows)) * ROW + 60;
  const width = Math.max(...g.nodes.map(n => n.depth)) * COL + W + 20;
  const edges = g.edges.map(e => {
    const a = pos[e.parent], b = pos[e.child];
    if (!a || !b) return "";
    const x1 = a.x + W, y1 = a.y + H / 2, x2 = b.x, y2 = b.y + H / 2, mx = (x1 + x2) / 2;
    return `<path class="edge" marker-end="url(#arrow)"
      d="M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}"></path>
      <text class="edge-label" x="${mx}" y="${(y1 + y2) / 2 - 4}"
        text-anchor="middle">${esc(e.transform.slice(0, 20))}</text>`;
  }).join("");
  const nodes = g.nodes.map(n => `<g class="node ${n.is_focus ? "focus" : ""}"
      data-hash="${n.hash}" transform="translate(${pos[n.hash].x},${pos[n.hash].y})">
      <rect width="${W}" height="${H}" rx="6"></rect>
      <text x="8" y="13">${esc(n.name.slice(0, 22))}</text>
      <text x="8" y="24" class="edge-label">${esc(n.media_type)} ·
        ${esc(n.short.slice(0, 8))}</text>
    </g>`).join("");
  return `<section id="lineage"><h2>Lineage (click to navigate)</h2>
    <div style="overflow:auto"><svg width="${width}" height="${height}"
      viewBox="0 0 ${width} ${height}">
      <defs><marker id="arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6"
        markerHeight="6" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#47506a"/></marker></defs>
      ${edges}${nodes}</svg></div></section>`;
}

let timer;
for (const f of FIELDS)
  $(f).addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(loadGrid, 200); });
$("reset").onclick = () => { for (const f of FIELDS) $(f).value = ""; loadGrid(); };
loadFacets().then(loadGrid);
</script>
</body>
</html>
"""
