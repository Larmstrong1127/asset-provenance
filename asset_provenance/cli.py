"""Command line interface: ``apr``."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from asset_provenance.adapters.shorts_factory import ingest_shorts_factory
from asset_provenance.browse import DEFAULT_PORT, serve
from asset_provenance.demo import build as build_demo
from asset_provenance.errors import ProvenanceError
from asset_provenance.models import Asset, GenerationMeta
from asset_provenance.registry import Registry
from asset_provenance.usd_export import export_stage

DEFAULT_DB = "provenance.db"


def _parse_extra(pairs: Sequence[str] | None) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        if not sep:
            raise SystemExit(f"--extra expects key=value, got {pair!r}")
        extra[key.strip()] = value
    return extra


def _fmt_asset(asset: Asset, verbose: bool = False) -> str:
    bits = [f"{asset.short}  {asset.media_type:5s}  {Path(asset.path).name}"]
    tags: list[str] = []
    if asset.model:
        tags.append(f"model={asset.model}")
    if asset.backend:
        tags.append(f"backend={asset.backend}")
    if asset.seed is not None:
        tags.append(f"seed={asset.seed}")
    if tags:
        bits.append("  [" + " ".join(tags) + "]")
    if verbose and asset.prompt:
        prompt = asset.prompt.replace("\n", " ")
        bits.append(f"\n      prompt: {prompt[:160]}{'...' if len(prompt) > 160 else ''}")
    return "".join(bits)


def _human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


# ---------------------------------------------------------------- commands


def cmd_init(args: argparse.Namespace) -> int:
    with Registry.open(args.db) as reg:
        counts = reg.counts()
    print(f"registry ready at {args.db} ({counts['assets']} assets)")
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    meta = GenerationMeta(
        backend=args.backend,
        model=args.model,
        prompt=args.prompt,
        negative_prompt=args.negative_prompt,
        seed=args.seed,
        sampler=args.sampler,
        steps=args.steps,
        cfg=args.cfg,
        checkpoint=args.checkpoint,
        duration_s=args.duration,
        created_at=args.created_at,
        extra=_parse_extra(args.extra),
    )
    with Registry.open(args.db) as reg:
        result = reg.register(Path(args.path), meta)
    state = "registered" if result.created else "already registered (identical bytes)"
    print(f"{result.hash}  {state}")
    return 0


def cmd_derive(args: argparse.Namespace) -> int:
    with Registry.open(args.db) as reg:
        edge = reg.derive(args.parent, args.child, args.transform)
    print(f"{edge.parent_hash[:12]} --[{edge.transform}]--> {edge.child_hash[:12]}")
    return 0


def cmd_version_set(args: argparse.Namespace) -> int:
    with Registry.open(args.db) as reg:
        reg.set_version(args.set, args.version, args.asset)
    print(f"{args.set} @ {args.version} -> {args.asset[:12]}")
    return 0


def cmd_version_list(args: argparse.Namespace) -> int:
    with Registry.open(args.db) as reg:
        sets = reg.version_sets()
    if not sets:
        print("no version sets recorded")
        return 0
    for set_name, members in sets.items():
        print(set_name)
        for version_name, asset_hash in members.items():
            print(f"  {version_name:<12} {asset_hash[:16]}")
    return 0


def _print_c2pa(asset: Asset) -> None:
    """Content Credentials block, phrased so it cannot be read as a verification."""
    if asset.c2pa_present is None:
        print("c2pa            not scanned")
        return
    if not asset.c2pa_present:
        detail = f" ({asset.c2pa_error})" if asset.c2pa_error else ""
        print(f"c2pa            no manifest found{detail}")
        return
    print("c2pa            manifest present (READ, NOT VERIFIED)")
    if asset.c2pa_claim_generator:
        print(f"  claim generator  {asset.c2pa_claim_generator}")
    if asset.c2pa_producer:
        print(f"  producer         {asset.c2pa_producer}")
    if asset.c2pa_assertions:
        print(f"  assertions       {', '.join(asset.c2pa_assertions)}")
    print(f"  signature        {'present' if asset.c2pa_signature_present else 'absent'}")
    print("  signature valid  unknown (no cryptographic validation is performed)")


def cmd_show(args: argparse.Namespace) -> int:
    with Registry.open(args.db) as reg:
        asset = reg.require(args.hash)
        parents = reg.parents(asset.hash)
        children = reg.children(asset.hash)

    if args.json:
        print(json.dumps({
            "hash": asset.hash,
            "path": asset.path,
            "size_bytes": asset.size_bytes,
            "media_type": asset.media_type,
            "backend": asset.backend,
            "model": asset.model,
            "prompt": asset.prompt,
            "negative_prompt": asset.negative_prompt,
            "seed": asset.seed,
            "sampler": asset.sampler,
            "steps": asset.steps,
            "cfg": asset.cfg,
            "checkpoint": asset.checkpoint,
            "duration_s": asset.duration_s,
            "created_at": asset.created_at,
            "registered_at": asset.registered_at,
            "metadata_source": asset.metadata_source,
            "extra": asset.extra,
            "c2pa": {
                "present": asset.c2pa_present,
                "claim_generator": asset.c2pa_claim_generator,
                "producer": asset.c2pa_producer,
                "assertions": asset.c2pa_assertions,
                "signature_present": asset.c2pa_signature_present,
                "signature_validated": asset.c2pa_signature_validated,
                "error": asset.c2pa_error,
            },
            "parents": [{"hash": p.parent_hash, "transform": p.transform} for p in parents],
            "children": [{"hash": c.child_hash, "transform": c.transform} for c in children],
        }, indent=2, ensure_ascii=False))
        return 0

    print(f"hash            {asset.hash}")
    print(f"path            {asset.path}")
    print(f"size            {_human_bytes(asset.size_bytes)}")
    print(f"media type      {asset.media_type}")
    print(f"metadata source {asset.metadata_source}")
    for label, value in (
        ("backend", asset.backend), ("model", asset.model), ("seed", asset.seed),
        ("sampler", asset.sampler), ("steps", asset.steps), ("cfg", asset.cfg),
        ("checkpoint", asset.checkpoint), ("duration (s)", asset.duration_s),
        ("created", asset.created_at),
    ):
        if value is not None:
            print(f"{label:15s} {value}")
    if asset.prompt:
        print(f"prompt          {asset.prompt}")
    if asset.negative_prompt:
        print(f"negative        {asset.negative_prompt}")
    if asset.extra:
        print("extra")
        for key in sorted(asset.extra):
            print(f"  {key} = {asset.extra[key]}")
    _print_c2pa(asset)
    if parents:
        print("derived from")
        for p in parents:
            print(f"  {p.parent_hash[:12]}  [{p.transform}]")
    if children:
        print("used to produce")
        for c in children:
            print(f"  {c.child_hash[:12]}  [{c.transform}]")
    return 0


def cmd_lineage(args: argparse.Namespace) -> int:
    with Registry.open(args.db) as reg:
        asset = reg.require(args.hash)
        print(f"lineage of {asset.short}  ({Path(asset.path).name})")

        if args.direction in {"up", "both"}:
            print("\nancestors (what produced it):")
            _print_tree(reg, asset.hash, upstream=True, seen=set(), depth=1)
        if args.direction in {"down", "both"}:
            print("\ndescendants (what came from it):")
            _print_tree(reg, asset.hash, upstream=False, seen=set(), depth=1)

        anc = reg.ancestors(asset.hash)
        desc = reg.descendants(asset.hash)
    print(f"\n{len(anc)} ancestor(s), {len(desc)} descendant(s)")
    return 0


def _print_tree(
    reg: Registry, node: str, *, upstream: bool, seen: set[str], depth: int
) -> None:
    edges = reg.parents(node) if upstream else reg.children(node)
    if not edges:
        if depth == 1:
            print("  (none)")
        return
    for edge in edges:
        nxt = edge.parent_hash if upstream else edge.child_hash
        target = reg.get(nxt)
        name = Path(target.path).name if target else "?"
        arrow = "<--" if upstream else "-->"
        print(f"{'  ' * depth}{arrow} [{edge.transform}] {nxt[:12]}  {name}")
        if nxt not in seen:
            seen.add(nxt)
            _print_tree(reg, nxt, upstream=upstream, seen=seen, depth=depth + 1)


def cmd_query(args: argparse.Namespace) -> int:
    with Registry.open(args.db) as reg:
        assets = reg.query(
            model=args.model,
            backend=args.backend,
            seed=args.seed,
            prompt_contains=args.prompt_contains,
            media_type=args.media_type,
            since=args.since,
            until=args.until,
            limit=args.limit,
        )
    for asset in assets:
        print(_fmt_asset(asset, verbose=args.verbose))
    print(f"\n{len(assets)} asset(s)")
    return 0


def cmd_export_usd(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    with Registry.open(args.db) as reg:
        counts = reg.counts()
        out = export_stage(reg, Path(args.out), root=args.root)
    elapsed = time.perf_counter() - started
    print(
        f"wrote {out} -- {counts['assets']} prims, {counts['derivations']} relationships, "
        f"{_human_bytes(out.stat().st_size)} in {elapsed:.2f}s"
    )
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    with Registry.open(args.db) as reg:
        counts = reg.counts()
        print(f"assets       {counts['assets']}")
        print(f"derivations  {counts['derivations']}")
        for column in ("media_type", "metadata_source", "model", "c2pa_claim_generator"):
            rows = reg.counts_by(column)
            print(f"\nby {column}:")
            for key, count in rows[:12]:
                print(f"  {count:6d}  {key}")
    db_file = Path(args.db)
    if db_file.is_file():
        print(f"\ndatabase     {_human_bytes(db_file.stat().st_size)}  ({db_file})")
    return 0


def cmd_browse(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.is_file():
        raise SystemExit(f"no registry at {db_path} -- run `apr init` or `apr demo` first")
    cache = Path(args.thumb_cache) if args.thumb_cache else db_path.with_suffix(".thumbs")
    serve(db_path, cache, port=args.port, open_browser=not args.no_open)
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    root = Path(args.dir) if args.dir else Path(tempfile.mkdtemp(prefix="apr-demo-"))
    root.mkdir(parents=True, exist_ok=True)
    result = build_demo(root)
    print(f"demo registry: {result.db_path}")
    print(f"demo media:    {result.media_dir}")
    print(f"{result.assets} assets, {result.derivations} derivations -- all generated just now")
    print("(neutral placeholder images; nothing here comes from any real pipeline)")
    if args.no_serve:
        print(f"\nbrowse it with:  apr --db {result.db_path} browse")
        return 0
    serve(
        result.db_path,
        root / "thumbs",
        port=args.port,
        open_browser=not args.no_open,
    )
    return 0


def cmd_c2pa(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    with Registry.open(args.db) as reg:
        tally = reg.rescan_c2pa(only_unscanned=args.only_unscanned)
        generators = reg.counts_by("c2pa_claim_generator")
    elapsed = time.perf_counter() - started
    print(f"files scanned    {tally['scanned']}")
    print(f"with a manifest  {tally['with_manifest']}")
    print(f"unreadable       {tally['errors']}")
    print(f"file missing     {tally['missing']}")
    print(f"wall clock       {elapsed:.1f}s")
    named = [(k, c) for k, c in generators if k != "(none)"]
    if named:
        print("\nclaim generators:")
        for key, count in named:
            print(f"  {count:6d}  {key}")
    print("\nNo signature was verified. Manifests are read, never validated.")
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    progress = (lambda msg: print(f"  {msg}", flush=True)) if not args.quiet else None
    with Registry.open(args.db) as reg:
        report = ingest_shorts_factory(
            reg,
            Path(args.root),
            limit=args.limit,
            include_review=not args.no_review,
            include_branding=not args.no_branding,
            progress=progress,
        )
    elapsed = time.perf_counter() - started
    print(f"\nfiles scanned        {report.files_scanned}")
    print(f"assets registered    {report.assets_registered}")
    print(f"duplicate bytes      {report.assets_duplicate}")
    print(f"derivations recorded {report.derivations_recorded}")
    print(f"derivations skipped  {report.derivations_skipped}")
    print(f"bytes hashed         {_human_bytes(report.bytes_hashed)}")
    print(f"errors               {len(report.errors)}")
    for err in report.errors[:10]:
        print(f"  ! {err}")
    print(f"wall clock           {elapsed:.1f}s")
    return 0


# ---------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apr",
        description="Provenance registry for AI-generated media assets, with OpenUSD export.",
    )
    parser.add_argument("--db", default=DEFAULT_DB, help=f"registry path (default: {DEFAULT_DB})")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create an empty registry")
    p_init.set_defaults(func=cmd_init)

    p_reg = sub.add_parser("register", help="register a media file by content hash")
    p_reg.add_argument("path")
    p_reg.add_argument("--backend")
    p_reg.add_argument("--model")
    p_reg.add_argument("--prompt")
    p_reg.add_argument("--negative-prompt")
    p_reg.add_argument("--seed", type=int)
    p_reg.add_argument("--sampler")
    p_reg.add_argument("--steps", type=int)
    p_reg.add_argument("--cfg", type=float)
    p_reg.add_argument("--checkpoint")
    p_reg.add_argument("--duration", type=float, help="wall-clock generation seconds")
    p_reg.add_argument("--created-at", help="ISO-8601 generation timestamp")
    p_reg.add_argument("--extra", action="append", metavar="KEY=VALUE")
    p_reg.set_defaults(func=cmd_register)

    p_der = sub.add_parser("derive", help="record that CHILD was produced from PARENT")
    p_der.add_argument("parent")
    p_der.add_argument("child")
    p_der.add_argument("--transform", required=True, help="e.g. upscale:RealESRGAN-x2")
    p_der.set_defaults(func=cmd_derive)

    p_vset = sub.add_parser("version", help="group assets as versions of one deliverable")
    vsub = p_vset.add_subparsers(dest="version_command", required=True)
    p_vs = vsub.add_parser("set", help="record ASSET as VERSION of SET")
    p_vs.add_argument("set")
    p_vs.add_argument("version")
    p_vs.add_argument("asset")
    p_vs.set_defaults(func=cmd_version_set)
    p_vl = vsub.add_parser("list", help="list all version sets")
    p_vl.set_defaults(func=cmd_version_list)

    p_show = sub.add_parser("show", help="show one asset and its immediate edges")
    p_show.add_argument("hash")
    p_show.add_argument("--json", action="store_true")
    p_show.set_defaults(func=cmd_show)

    p_lin = sub.add_parser("lineage", help="walk the full lineage of one asset")
    p_lin.add_argument("hash")
    p_lin.add_argument("--direction", choices=("up", "down", "both"), default="both")
    p_lin.set_defaults(func=cmd_lineage)

    p_q = sub.add_parser("query", help="filter assets")
    p_q.add_argument("--model")
    p_q.add_argument("--backend")
    p_q.add_argument("--seed", type=int)
    p_q.add_argument("--prompt-contains")
    p_q.add_argument("--media-type", choices=("image", "video", "audio", "other"))
    p_q.add_argument("--since", help="ISO date lower bound")
    p_q.add_argument("--until", help="ISO date upper bound")
    p_q.add_argument("--limit", type=int, default=50)
    p_q.add_argument("-v", "--verbose", action="store_true", help="include prompts")
    p_q.set_defaults(func=cmd_query)

    p_usd = sub.add_parser("export-usd", help="write the registry to a .usda stage")
    p_usd.add_argument("out")
    p_usd.add_argument("--root", default="/Provenance", help="root prim path")
    p_usd.set_defaults(func=cmd_export_usd)

    p_stats = sub.add_parser("stats", help="summarise the registry")
    p_stats.set_defaults(func=cmd_stats)

    p_browse = sub.add_parser("browse", help="open the local asset browser (127.0.0.1, no auth)")
    p_browse.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_browse.add_argument("--no-open", action="store_true", help="do not launch a browser")
    p_browse.add_argument("--thumb-cache", help="where video poster frames are cached")
    p_browse.set_defaults(func=cmd_browse)

    p_demo = sub.add_parser(
        "demo", help="build a throwaway registry of generated placeholder art and browse it"
    )
    p_demo.add_argument("--dir", help="where to build it (default: a temp directory)")
    p_demo.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_demo.add_argument("--no-open", action="store_true")
    p_demo.add_argument("--no-serve", action="store_true", help="build it and exit")
    p_demo.set_defaults(func=cmd_demo)

    p_c2pa = sub.add_parser(
        "c2pa", help="re-read embedded C2PA manifests for registered assets (no verification)"
    )
    p_c2pa.add_argument(
        "--only-unscanned", action="store_true", help="skip assets already scanned"
    )
    p_c2pa.set_defaults(func=cmd_c2pa)

    p_ing = sub.add_parser("ingest-shorts-factory", help="ingest a shorts-factory tree (read-only)")
    p_ing.add_argument("root")
    p_ing.add_argument("--limit", type=int, help="cap newly registered assets")
    p_ing.add_argument("--no-review", action="store_true", help="skip the review/ directory")
    p_ing.add_argument("--no-branding", action="store_true")
    p_ing.add_argument("--quiet", action="store_true")
    p_ing.set_defaults(func=cmd_ingest)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result: int = args.func(args)
    except (ProvenanceError, FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
