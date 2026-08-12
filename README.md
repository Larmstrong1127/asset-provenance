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
relationship you can traverse.

---

## Status: this has been run, not just written

Every number below came from an actual run against
[`shorts-factory`](#the-ingest-run-real-numbers), a real generative pipeline
with 17 GB of real generated media on disk. Where something is unimplemented or
unverified, it is listed under [what this does not do
yet](#what-this-does-not-do-yet) rather than described as if it worked.

| Gate | Result |
| --- | --- |
| `pytest` | 69 passed |
| `ruff check` | clean |
| `mypy --strict` | clean, 10 source files |
| OpenUSD backend | real `pxr` API via `usd-core` 26.8 (cp313 wheel installed) |

---

## Install

```bash
git clone <this repo> asset-provenance
cd asset-provenance
py -3.13 -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"
```

Python 3.13. The only runtime dependency is `usd-core`.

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
| `export-usd OUT [--root]` | write the registry to a `.usda` stage |
| `stats` | counts by media type, metadata source, and model |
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

69 tests, covering the logic that is actually load-bearing:

- hashing against `hashlib` ground truth, including a multi-chunk file
- idempotency, same-bytes-different-path, prefix resolution, ambiguity
- DAG traversal: transitive ancestors/descendants, diamonds, multi-parent nodes
- cycle refusal: self-edges, direct cycles, long cycles, and termination after
- query filters individually and ANDed, plus SQL-injection literals
- USD round trip: metadata survival, awkward unicode, relationship traversal
  from a final asset back to its generator, multi-parent edges, custom roots
- the ingest adapter against a synthetic tree mirroring the real on-disk
  schemas, including an assertion that ingest does not modify the source tree

```bash
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m ruff check .
.venv/Scripts/python -m mypy
```

---

## What this does not do yet

Stated plainly, because the point of this project is trustworthy provenance:

- **No authentication, authorization, or multi-tenancy.** Anyone who can reach
  the file can read and write the whole registry.
- **Single-node, single-writer.** SQLite with default locking. Not tested under
  concurrent writers, and there is no server, no HTTP API, and no client library.
  The "API support for TDs" story here is a Python package and a CLI, nothing more.
- **No rights, licensing, or consent model.** There is no field for training-data
  provenance, model license, talent consent, or usage restriction — the things a
  studio actually needs before shipping generated material.
- **No cryptographic integrity or signing.** Content hashes detect accidental
  change, not tampering. There is no signature over a provenance record, so the
  registry is not evidence against a motivated forger. (The ingested pipeline
  does embed C2PA manifests in some of its outputs; this project does not read,
  verify, or reconcile them.)
- **No verification that a registered file still matches its hash.** There is no
  `apr verify` re-hashing assets to detect drift or deletion.
- **Paths are recorded, not managed.** If a file moves, the stored path goes
  stale; the hash remains correct but nothing repairs the pointer.
- **No migrations.** Schema v1 is created if absent and otherwise assumed
  current. A schema change would require a manual rebuild.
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
