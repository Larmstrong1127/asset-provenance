# asset-provenance

A studio that generates thousands of images and videos with diffusion models
quickly loses the ability to answer two basic questions: **what produced this
asset**, and **what was produced from it**. This is a content-addressed
provenance registry that answers both, and exports the answer as an
[OpenUSD](https://openusd.org) stage so it lands inside a normal production
pipeline instead of beside it.

Assets are identified by the SHA-256 of their bytes, generation metadata is
recorded against that hash, derivations form a cycle-checked DAG, and the whole
graph exports to `.usda` where each asset is a prim and each derivation is a USD
relationship you can traverse. It also reads the C2PA Content Credentials that
generative tools embed in their own output, and ships a local browser so the
people who make the assets — not only the TDs who maintain the pipeline — can
navigate them.

---

## Two minutes, no pipeline required

```bash
pip install -e .
apr demo
```

`apr demo` builds a throwaway registry of generated placeholder art, wires it
into a `generate → upscale → encode → composite` lineage, and opens the browser
on it. Nothing in the demo comes from any real pipeline; the images are gradient
PNGs written on the fly with `zlib` and `struct`.

![Browsing the demo registry: filtering the grid, opening an asset, and walking its lineage graph](docs/browse-demo.gif)

![The asset browser: thumbnail grid, filters, and a detail panel that badges every unknown field](docs/browse-grid.png)

Every field the pipeline did not record is drawn as an explicit `UNKNOWN` badge
rather than left blank. For most real generated assets that badge is the honest
answer, and hiding it would be the lie.

Click any asset and its lineage is a graph, not a query:

![The lineage view: a four-rank DAG from source plates through upscale and encode to a composite, with the focused asset highlighted](docs/browse-lineage.png)

Each node is clickable, so "what produced this, and what did it go on to
produce" is navigation rather than a command.

---

## Status: this has been run, not just written

Every number below came from an actual run against
[`shorts-factory`](#the-ingest-run-real-numbers), a real generative pipeline
with 17 GB of real generated media on disk. Where something is unimplemented or
unverified, it is listed under [what this does not do
yet](#what-this-does-not-do-yet) rather than described as if it worked.

| Gate | Result |
| --- | --- |
| `pytest` | 144 passed |
| `ruff check` | clean |
| `mypy --strict` | clean, 14 source files |
| OpenUSD backend | real `pxr` API via `usd-core` 26.8 (cp313 wheel installed) |
| C2PA scan | 1,791 real files re-read, 50 manifests found, 0 parse errors |

---

## Install

```bash
git clone <this repo> asset-provenance
cd asset-provenance
py -3.13 -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"
```

Python 3.13. The only runtime dependency is `usd-core`, and it is needed only
for `export-usd` — the registry, the C2PA reader, the browser and the demo are
stdlib-only. `ffmpeg` on `PATH` is optional and buys video poster frames in the
browser.

---

## Worked example

Real commands, real output. Register a generated still, record what was made
from it, query the lineage, export a USD stage.

**1. Register the source image with its generation metadata.**

```bash
apr register plate.png \
  --backend flux-dev \
  --model black-forest-labs/FLUX.1-dev \
  --prompt "a rain-soaked neon alley" \
  --negative-prompt "text, watermark" \
  --seed 660913 --steps 28 --cfg 3.5 \
  --checkpoint flux1-dev-nf4 --duration 43.2 \
  --extra lora=character_face_v3
```

```
9f2a1c4e...  registered
```

Registering the same bytes again is a detected no-op — this is what makes
re-ingesting a directory safe:

```
9f2a1c4e...  already registered (identical bytes)
```

**2. Record derivations.** Each edge is named after the transform that produced
it:

```bash
apr derive 9f2a1c4e f11b0d92 --transform upscale:RealESRGAN-x2
apr derive f11b0d92 44023e8e --transform encode:nvenc-h264
```

**3. Ask what produced a finished asset.** This is real output from the ingested
`shorts-factory` registry:

```bash
apr lineage 44023e8e --direction up
```

```
lineage of 44023e8e6acb  (07_portrait_master.mp4)

ancestors (what produced it):
  <-- [encode:master] fa16b9684ae0  07_portrait_raw.mp4
    <-- [motion:image-to-video] e9fcae064a9a  07_portrait.png

2 ancestor(s), 0 descendant(s)
```

**4. Query the registry** by model, backend, seed, prompt substring, media type,
or date range:

```bash
apr query --prompt-contains "phone-camera" --limit 4
```

```
d2e69d670d2c  image  03_scene3.png  [seed=903314]
de535a6e54b8  image  02_scene2.png  [seed=903314]
134f559bee5e  image  01_scene1.png  [seed=903314]
a4a83a040150  image  00_canonical.png  [seed=903314]

4 asset(s)
```

**5. Export the whole graph to OpenUSD.**

```bash
apr export-usd shorts_factory.usda
```

```
wrote shorts_factory.usda -- 1791 prims, 934 relationships, 3.5 MB in 2.32s
```

A real prim from that stage:

```usda
def Scope "asset_e9fcae064a9a5a20" (
    assetInfo = {
        string identifier = "...\output\characters\lead_01\07_portrait.png"
        string version = "e9fcae064a9a5a2027da5e19580ff74df4761ad38bb5046f930183f64e0e74fa"
    }
    customData = {
        string createdAt = "2026-08-03T12:50:21+00:00"
        string hash = "e9fcae064a9a5a20..."
        string mediaType = "image"
        string metadataSource = "sidecar:character_render"
        string prompt = "portrait of the lead character, studio lighting ..."
        int seed = 660913
        dictionary extra = { string slug = "lead_01" ... }
    }
)
```

and the derived clip that points back at it:

```usda
custom rel provenance:derivedFrom = </Provenance/asset_e9fcae064a9a5a20>
custom string[] provenance:derivedFromTransforms = ["motion:image-to-video"]
```

**6. Traverse provenance inside USD itself** — no registry required, just the
stage:

```python
from pxr import Usd
stage = Usd.Stage.Open("shorts_factory.usda")
prim = stage.GetPrimAtPath("/Provenance/asset_44023e8e6acb8fa1")
while (targets := prim.GetRelationship("provenance:derivedFrom").GetTargets()):
    prim = stage.GetPrimAtPath(targets[0])
print(prim.GetAttribute("provenance:seed").Get())
```

Actually executed against the exported stage:

```
stage opened OK, prims under /Provenance: 1791
walked back 2 hops in USD to: ...\output\characters\lead_01\07_portrait.png
seed at origin: 660913
```

**7. Group takes as USD variantSets** — record that two assets are versions of
the same deliverable, and the export turns the group into a native USD
variantSet instead of a naming convention:

```bash
apr version set hero_shot v1 3f9a2c…
apr version set hero_shot v2 9551db…
apr export-usd stage.usda
```

The stage gains a `/Provenance/versions/hero_shot` prim whose `version`
variantSet has variants `v1` and `v2`; each variant carries a
`provenance:asset` relationship to the corresponding asset prim, so switching
takes in usdview (or with `SetVariantSelection`) is stock USD machinery. The
default selection is the last version name in sorted order. A registry with no
version sets produces a byte-identical stage to what pre-version exports wrote
(verified by re-exporting the same demo registry across the change:
`sha256 606267dd…` both times), and old registry files migrate additively on
open — the new table is created, nothing is rewritten.

---

## The ingest run (real numbers)

`shorts-factory` is a production generative-video pipeline on the same machine.
The adapter walks it **read-only** and registers what it finds. This is the
entire, unedited output of the run:

```
$ apr --db provenance.db ingest-shorts-factory D:/ClaudeProjects/shorts-factory

  phase: character stills (same-stem sidecars)
  phase: post carousels (manifest.json declared lineage)
  phase: motion clips (filename-convention lineage)
  phase: review videos (publish sidecars + cost log)
  phase: branding (no metadata on disk)

files scanned        1943
assets registered    1791
duplicate bytes      152
derivations recorded 934
derivations skipped  20
bytes hashed         13.9 GB
errors               0
wall clock           110.0s
```

| Measure | Value |
| --- | --- |
| Assets registered | 1,791 (904 video, 887 image) |
| Derivation edges | 934 |
| Bytes hashed | 13.9 GB |
| Wall clock | 110.0 s (~129 MB/s, single-threaded SHA-256) |
| Registry size | 2.0 MB SQLite |
| Exported stage | 3.5 MB `.usda`, 1,791 prims, written in 2.32 s |
| Errors | 0 |

Edge types recorded:

```
thumbnail:poster-frame   879
post:crop-resize-embed    36
motion:image-to-video     11
encode:master              6
motion:loop                2
```

### What the run actually revealed

Two findings that only a content-addressed registry surfaces, and both are the
argument for building one:

**1. The pipeline cannot say what made almost any of its own output.** Of 1,791
registered assets:

| Recoverable field | Assets |
| --- | --- |
| prompt | 48 |
| seed | 60 |
| model / checkpoint | **0** |
| measured generation seconds | 61 |

The model, step count, and guidance used for a given frame are never written to
disk anywhere in that pipeline — they exist only in the config object loaded at
render time. So for ~97% of its own generated assets, the honest answer to "what
produced this" is *unknown*. The registry records that as `NULL` and tags each
asset with a `metadata_source` saying where its metadata came from, rather than
inventing a plausible model name. **Refusing to guess is the feature.**

**2. 152 files were byte-identical to something already registered, and 56
assets have more than one parent.** One review poster frame turned out to be the
exact same bytes as the poster for six other videos:

```
$ apr show 00ed4b0fe4d4
derived from
  1e3e0bdc6cd9  [thumbnail:poster-frame]
  75c1d850eb9b  [thumbnail:poster-frame]
  ... (7 total)
```

Seven different videos produced one identical thumbnail. Path-based tracking
shows seven separate files and notices nothing; content addressing collapses
them into one asset with seven parents and makes the anomaly visible.

### Metadata provenance, by source

The adapter does not pretend the pipeline has one clean metadata format. It
reads four disjoint real sources and labels every asset with which one it came
from, in descending order of confidence:

| `metadata_source` | Assets | What it means |
| --- | --- | --- |
| `sidecar:review_publish` | 874 | publish sidecar (theme, voice, title); no generation params |
| `convention:review_poster` | 750 | inferred from filename pairing, not recorded |
| `sidecar:character_render` | 60 | **real recorded prompt + seed** |
| `manifest:character_still_post` | 36 | manifest declaring an explicit source file |
| `convention:character_motion` | 30 | inferred from `_raw`/`_loop`/`_master` naming |
| `path:branding` | 29 | media with no metadata on disk at all |
| `path:post_manifest_source` | 12 | discovered as another asset's declared source |

Anything labelled `convention:` is lineage this project *inferred from filenames*
and is marked as such in the record (`extra.lineage = "filename-convention"`), so
a downstream consumer can tell a recorded fact from an inference. Measured GPU
seconds and cost come from the pipeline's own `cost_log.jsonl`, joined on video
id.

### Read-only guarantee

The adapter opens files only as `"rb"` (hashing) and `"r"` (JSON), and contains
no write, rename, or delete path targeting the pipeline directory. A
`git status --porcelain` snapshot of `shorts-factory` before and after the run
differed by one file, `data/channel_charters.json`, which lives in a directory
the adapter never reads and was written by that pipeline's own scheduled
automation while the run was in progress.

---

## The asset browser (`apr browse`)

Everything else here is a CLI, which is a tool for whoever maintains the
pipeline. `apr browse` is for whoever uses it: a thumbnail grid, filters, and a
lineage graph you click.

```bash
apr --db provenance.db browse
```

- **Thumbnails.** Images are served directly; videos get a poster frame
  extracted with `ffmpeg` and cached by content hash. If `ffmpeg` is not on
  `PATH` the server says so at startup and the page draws a typed placeholder
  tile — detected, not assumed, and never a crash.
- **Filters** are exactly the ones `apr query` exposes — model, backend, seed,
  prompt substring, media type, date range — plus a free-text box and a
  Content-Credentials filter. The UI cannot drift from the CLI's semantics
  because both call the same `Registry.query`.
- **Unknowns are visible.** A null field renders as an `UNKNOWN` badge, and the
  `metadata_source` tag is shown next to the metadata it explains.
- **Lineage** is an inline SVG DAG of the whole connected component, laid out by
  longest-path depth so a node always sits to the right of everything it was
  derived from. Nodes are clickable.

Six endpoints, all typed, all GET:

| Endpoint | Returns |
| --- | --- |
| `/api/assets?…` | filtered page of assets, with `has_more` |
| `/api/facets` | counts per model/backend/media type, to fill the dropdowns |
| `/api/asset/{hash}` | one asset, its C2PA block, and its immediate edges |
| `/api/lineage/{hash}` | nodes with computed depth, plus edges |
| `/media/{hash}` | the file's bytes |
| `/thumb/{hash}` | image bytes, or a cached video poster frame |

**No dependency was added.** It is stdlib `ThreadingHTTPServer` serving one
self-contained HTML page with inline CSS and JS — no framework, no CDN, no build
step. A test asserts the page references no remote subresource.

**Security posture**, stated rather than assumed:

- The socket binds to `127.0.0.1` only.
- **There is no authentication.** Anyone with an account on the machine can
  reach it while it runs. That is an accepted trade for a single-user desktop
  tool and is listed under [what this does not do
  yet](#what-this-does-not-do-yet).
- `/media` and `/thumb` take a **hash, never a path**. The path comes from the
  registry row, so bytes are servable only if their SHA-256 is already
  registered; traversal payloads are not a category of input that exists here.
  Tests assert `../../etc/passwd`, `C:/Windows/win.ini` and an unregistered hash
  are all refused with 404.

---

## Reading C2PA Content Credentials

The previous version of this README admitted that the ingested pipeline embeds
C2PA manifests and that this project ignored them. It no longer does.

`apr register` and `apr c2pa` read the file's own bytes for an embedded
[C2PA](https://c2pa.org) manifest and record what it claims:

```
$ apr show 1a2b3c4d
c2pa            manifest present (READ, NOT VERIFIED)
  claim generator  shorts-factory 1.0.0
  producer         (redacted for this README)
  assertions       c2pa.actions.v2, c2pa.hash.bmff.v2, stds.schema-org.CreativeWork
  signature        present
  signature valid  unknown (no cryptographic validation is performed)
```

### What it does

Pure stdlib. A JUMBF box-tree walker plus a small CBOR decoder, reading three
containers:

| Container | Where the manifest lives |
| --- | --- |
| JPEG | `APP11` segments (ISO 19566-5), reassembled in packet-sequence order |
| PNG | the `caBX` ancillary chunk |
| MP4 / MOV | the top-level `uuid` box with C2PA's `d8fec3d6-…` UUID |

From that it extracts the claim generator, the assertion labels, the producer
when one is asserted, and whether a claim-signature box is present.

### What it explicitly does not do

**It does not verify anything.** No COSE signature check, no certificate chain,
no trust list, no hard-binding hash comparison. A manifest asserting
`c2pa.created` is a *claim*, and an unverified claim is evidence of intent, not
of truth. So `c2pa_signature_validated` is `NULL` for every row in the database
and always will be at this version — the registry will not store a value that
could be misread as "verified". The USD export writes
`signatureValidated = "not-attempted"` for the same reason, and the browser's
badge reads *not verified* next to the signature line.

### The scan, run against the real corpus

Not a synthetic test: this is `apr c2pa` re-reading all 1,791 previously
ingested files off disk.

```
$ apr --db provenance.db c2pa

files scanned    1791
with a manifest  50
unreadable       0
file missing     0
wall clock       92.2s

claim generators:
      50  shorts-factory 1.0.0

No signature was verified. Manifests are read, never validated.
```

| Measure | Value |
| --- | --- |
| Assets scanned | 1,791 |
| Carrying a C2PA manifest | **50 (2.8%)** |
| — of those, images / videos | 36 / 14 |
| Distinct claim generators | 1 (`shorts-factory 1.0.0`) |
| Manifests with a signature box | 50 of 50 |
| Manifests with a *verified* signature | **0 — verification is not implemented** |
| Unreadable / corrupt manifests | 0 |
| Files recorded but missing from disk | 0 |

Assertion labels found, and how often:

```
c2pa.actions.v2              50   (the c2pa.created action carrying digitalSourceType)
stds.schema-org.CreativeWork 50   (plain-language producer credit)
c2pa.hash.data               36   (stills)
c2pa.thumbnail.claim.jpeg    36   (stills)
c2pa.hash.bmff.v2            14   (clips)
```

### What the scan actually revealed

**Embedding is real but narrow: 2.8% of the corpus.** The pipeline's C2PA step
is not aspirational — it runs, it produces well-formed manifests, and every one
of them parsed without error. But it is wired into exactly two of its output
paths, the ones that produce **posting masters**. The other ~97% of the
corpus — intermediate frames, raw clips, poster thumbnails, branding — carries
no manifest at all, because nothing in the pipeline embeds one before the final
publish step.

That is the same shape as [the first
finding](#what-the-run-actually-revealed): provenance exists where somebody
deliberately put it, and nowhere else. The interesting consequence is that C2PA
and this registry cover *disjoint* ground. The 50 files that can vouch for
themselves are the ones already published; for the 1,741 that cannot, an
external registry keyed on content hash is the only record there is. Neither
mechanism makes the other redundant.

**Read the write-up:** [I measured C2PA coverage on 1,791 AI-generated assets. It was
2.8% — and that's not a C2PA
failure.](https://larmstrong1127.github.io/writing/c2pa-coverage.html)

**Every manifest is signed, and none of them are validated here.** All 50 carry
a claim-signature box. This project reports that the box exists and stops. It
does not check the signature, and it does not read the certificate — so it
cannot and does not tell you whether the signer is trust-listed. Do not read
`c2pa_present = 1` as "verified authentic"; read it as "the file makes a claim
about itself, and here is what the claim says".

**The producer field carries identity.** Five distinct producer names appear
across the 50 manifests, asserted via `stds.schema-org.CreativeWork`. They are
recorded in the registry and deliberately not reproduced in this README —
they identify a private project, and a provenance tool that spilled the
metadata it was asked to index would be self-refuting. Everything shown in the
screenshots above comes from `apr demo`'s generated placeholder dataset for the
same reason.

---

## Why OpenUSD

USD is the interchange format animation and VFX pipelines already run on, and it
is the reason this is a pipeline tool rather than a database with a CLI.

- **It is the format the rest of the pipeline already speaks.** Provenance
  exported as USD can be referenced, layered, and inspected with the tools a
  studio already has (usdview, Houdini, Maya, Katana). Provenance in a bespoke
  JSON file needs a bespoke viewer that nobody will build.
- **Composition means provenance can be a layer.** A provenance stage can be
  sublayered over a shot without touching the shot's own data, so an asset's
  history travels with it instead of living in a separate system that drifts.
- **Relationships are real graph edges.** `provenance:derivedFrom` is a first
  class USD relationship, so "walk back to what generated this" is ordinary
  stage traversal (demonstrated above), not a custom query language.
- **`customData` and `assetInfo` are the sanctioned places for this.**
  `customData` is exactly where USD expects pipeline metadata that is not part of
  the rendering model, and `assetInfo:version` is a natural home for a content
  hash — the strongest possible version identifier.

The stage is written with the real `pxr` USD API, not by formatting `.usda` text
by hand, so quoting, escaping, unicode and newlines inside prompts are handled by
USD itself. A test asserts a prompt containing quotes, a newline, an em dash and
CJK characters survives a write/read round trip byte-for-byte.

**On the usd-core install risk:** `usd-core` 26.8 ships a `cp313` wheel and
installed cleanly on Python 3.13.12, so the real USD API is used throughout. The
hand-written `.usda` fallback described as a contingency was **not needed and was
not built** — there is no untested fallback code in this repo pretending to be a
safety net.

---

## CLI

```
apr [--db PATH] <command>
```

| Command | Does |
| --- | --- |
| `init` | create an empty registry |
| `register PATH [...]` | hash a file and record its generation metadata; idempotent on identical bytes |
| `derive PARENT CHILD --transform T` | record that CHILD was produced from PARENT; refuses cycles |
| `show HASH [--json]` | one asset, its metadata, and its immediate parents/children |
| `lineage HASH [--direction up\|down\|both]` | walk the full ancestor/descendant tree |
| `query [--model --backend --seed --prompt-contains --media-type --since --until --limit -v]` | filter assets |
| `export-usd OUT [--root]` | write the registry to a `.usda` stage (version sets become variantSets) |
| `version set SET VERSION ASSET` | record an asset as a named version of a deliverable |
| `version list` | list all version sets |
| `stats` | counts by media type, metadata source, model, and C2PA claim generator |
| `browse [--port --no-open --thumb-cache]` | local asset browser on `127.0.0.1` (no auth) |
| `demo [--dir --port --no-serve]` | build a throwaway registry of generated placeholder art and browse it |
| `c2pa [--only-unscanned]` | re-read embedded Content Credentials for registered assets |
| `ingest-shorts-factory ROOT [--limit --no-review --no-branding]` | read-only ingest of a real pipeline |

Hashes may be given as any unambiguous prefix of 6+ characters.

---

## Design notes

- **Identity is the bytes.** The same image at a new path is recognised as the
  asset already known, which is what makes re-ingest safe and makes duplicate
  detection free.
- **Every generation field is nullable.** Real pipelines record wildly different
  subsets, and a registry that demands a complete record does not get adopted. A
  missing field is recorded as missing.
- **Cycles are refused at write time**, so ancestor/descendant walks always
  terminate. A test asserts traversal still terminates after a refused edge.
- **Storage is stdlib `sqlite3`**, schema in one file (`schema.py`), no ORM.
- **All SQL is parameterised.** The two places a column name is interpolated are
  restricted to a hardcoded allowlist, and there are tests asserting an
  injection payload is treated as a literal substring.

## Tests

144 tests, covering the logic that is actually load-bearing:

- hashing against `hashlib` ground truth, including a multi-chunk file
- idempotency, same-bytes-different-path, prefix resolution, ambiguity
- DAG traversal: transitive ancestors/descendants, diamonds, multi-parent nodes
- cycle refusal: self-edges, direct cycles, long cycles, and termination after
- query filters individually and ANDed, plus SQL-injection literals
- USD round trip: metadata survival, awkward unicode, relationship traversal
  from a final asset back to its generator, multi-parent edges, custom roots
- the ingest adapter against a synthetic tree mirroring the real on-disk
  schemas, including an assertion that ingest does not modify the source tree
- C2PA parsing against synthetic JPEG/PNG/MP4 files built byte-by-byte in the
  test itself, including a multi-segment APP11 reassembly, a corrupt manifest
  that must degrade to `present=false` with an error rather than crash ingest, a
  forged 4 GB box length, and an assertion that `signature_validated` is never
  anything but `None`
- the browser API: every filter individually and ANDed, paging, lineage payload
  shape, longest-path depth (a shortcut edge must not draw a child left of its
  parent), unknown fields surviving as `null` instead of being dropped, and the
  path-validation refusal — traversal payloads and unregistered hashes — both as
  function calls and over a real socket

```bash
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m ruff check .
.venv/Scripts/python -m mypy
```

---

## What this does not do yet

Stated plainly, because the point of this project is trustworthy provenance:

- **No authentication, authorization, or multi-tenancy.** Anyone who can reach
  the file can read and write the whole registry, and `apr browse` serves it to
  anyone with an account on the machine while it runs. It binds to `127.0.0.1`
  and is read-only over HTTP, but there is no login and no per-user view.
- **Single-node, single-writer.** SQLite with default locking. Not tested under
  concurrent writers. The HTTP surface is a localhost UI, not a service: no
  auth, no versioning, no pagination cursors, no write endpoints, no client
  library.
- **The browser is untested at corpus scale in the UI.** The API is paged, but
  the grid requests one page of up to 120 thumbnails and video posters are
  extracted on first request, so the first scroll through a large registry is as
  slow as `ffmpeg` is.
- **C2PA is read, never verified.** No signature check, no certificate chain, no
  trust list, no hard-binding hash comparison, and no reconciliation between what
  a manifest claims and what the registry recorded. Only JPEG, PNG and ISO-BMFF
  containers are parsed; a manifest in a WebP, TIFF, SVG or remote/sidecar
  manifest store is not found. `c2pa_signature_validated` is always `NULL`.
- **No rights, licensing, or consent model.** There is no field for training-data
  provenance, model license, talent consent, or usage restriction — the things a
  studio actually needs before shipping generated material.
- **No cryptographic integrity or signing.** Content hashes detect accidental
  change, not tampering. There is no signature over a provenance record, so the
  registry is not evidence against a motivated forger.
- **No verification that a registered file still matches its hash.** There is no
  `apr verify` re-hashing assets to detect drift or deletion.
- **Paths are recorded, not managed.** If a file moves, the stored path goes
  stale; the hash remains correct but nothing repairs the pointer.
- **Migrations are additive only.** Schema v2 adds nullable columns to an
  existing database and never rewrites or drops anything. A change that needed
  to alter or remove a column would still require a manual rebuild.
- **Ingest is one adapter for one pipeline.** `ingest-shorts-factory` is written
  against that pipeline's specific on-disk schemas. There is no generic adapter
  interface, no ComfyUI/A1111 PNG-metadata reader, and no watcher — ingest is a
  manual command.
- **USD export is one-way.** There is no importer that reads a `.usda` stage back
  into the registry, and the exported stage carries no geometry, no layer
  structure beyond a flat scope of prims, and no per-shot organisation.
- **Untested at scale beyond this run.** It has been run against 1,791 assets and
  13.9 GB. Behaviour at millions of assets is unknown; hashing is
  single-threaded and the lineage walk issues one query per node.

## License

MIT. See [LICENSE](LICENSE).
