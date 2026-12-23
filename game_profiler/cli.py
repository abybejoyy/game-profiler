"""CLI: python3 -m game_profiler profile|audit|rebuild|classify|verify ..."""
from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
import sys
from typing import List, Optional

from . import __version__, adapters, aggregate, classifier, pipeline, report
from .config import Config, ConfigError
from .checkpoint import atomic_write
from .identity import IdentityError, IdentityMap
from .redact import install_logging_filter, redact_text

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_NO_ADAPTER, EXIT_REFUSED, EXIT_DISK = 0, 1, 2, 3, 4, 5
EXIT_NOT_COMPARABLE = 6

class NoAdapterError(LookupError):
    """No adapter for the source/vcs (the only error that maps to EXIT_NO_ADAPTER)."""


_VCS = ["auto", "git", "hg", "svn", "p4", "plastic"]
_EPILOG = """exit codes:
  0  ok
  1  error (unexpected failure, or verify found problems)
  2  usage / config error (also: rebuild without outputs, or without a matching
     complete run_meta.json unless --force)
  3  no adapter for the source
  4  delivery audit refused
  5  not enough disk space
  6  profile --strict and the result is not comparable (outputs still written);
     compare found a run not comparable for a column family (without --allow-partial)
  130  interrupted (rerun to resume)
"""


def _common() -> argparse.ArgumentParser:
    c = argparse.ArgumentParser(add_help=False)
    # SUPPRESS so a flag given after the subcommand does not reset one given before it.
    c.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS,
                   help="only log errors")
    c.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
                   help="log debug detail")
    return c


def _parser() -> argparse.ArgumentParser:
    com = _common()
    p = argparse.ArgumentParser(
        prog="game_profiler", parents=[com], epilog=_EPILOG,
        description="Profile a game repository: code, blueprints, assets, history.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version",
                   version="game_profiler %s" % __version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, help_):
        return sub.add_parser(name, help=help_, parents=[com], epilog=_EPILOG,
                              formatter_class=argparse.RawDescriptionHelpFormatter)

    pr = add("profile", "profile a repository")
    pr.add_argument("source")
    pr.add_argument("--out", required=True)
    pr.add_argument("--vcs", default="auto", choices=_VCS)
    pr.add_argument("--config")
    pr.add_argument("--identity")
    pr.add_argument("--max-blob-bytes", type=int)
    pr.add_argument("--no-resume", action="store_true")
    pr.add_argument("--strict", action="store_true",
                    help="exit 6 when the result is not comparable (outputs still written)")
    au = add("audit", "delivery audit only")
    au.add_argument("source")
    au.add_argument("--vcs", default="auto", choices=_VCS)
    au.add_argument("--config")
    au.add_argument("--out", help="also write the audit JSON to this file (atomic)")
    rb = add("rebuild", "rebuild aggregates from an existing output directory")
    rb.add_argument("outdir")
    rb.add_argument("--config")
    rb.add_argument("--max-blob-bytes", type=int,
                    help="same override as given to profile (part of the config digest)")
    rb.add_argument("--force", action="store_true",
                    help="rebuild even if run_meta.json is missing, incomplete or stale")
    cl = add("classify", "classify paths (one per line) without a repo; prints TSV")
    cl.add_argument("input", nargs="?", default="-", help="file of paths, or - for stdin")
    cl.add_argument("--engine", choices=["unity", "unreal", "godot"])
    cl.add_argument("--config")
    ve = add("verify", "check integrity of an existing output directory")
    ve.add_argument("outdir")
    rp = add("report", "one-page summary of an output directory")
    rp.add_argument("outdir")
    rp.add_argument("--format", choices=["text", "md"], default="text")
    cp = add("compare", "combine the summaries of several runs into one CSV")
    cp.add_argument("outdirs", nargs="+", metavar="OUTDIR")
    cp.add_argument("--out", help="write the CSV here (atomic); default: stdout")
    cp.add_argument("--allow-partial", action="store_true",
                    help="blank non-comparable metric families (see the notes column) "
                         "instead of exiting 6")
    return p


def _setup_logging(args) -> None:
    level = logging.INFO
    if getattr(args, "quiet", False):
        level = logging.ERROR
    elif getattr(args, "verbose", False):
        level = logging.DEBUG
    logging.basicConfig(level=level, format="%(levelname)s %(message)s", stream=sys.stderr)
    logging.getLogger().setLevel(level)


def _rebuild_untrusted(outdir: str, cfg: Config) -> Optional[str]:
    path = os.path.join(outdir, pipeline.RUN_META)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except FileNotFoundError:
        return "%s missing (run did not finish, or predates it)" % pipeline.RUN_META
    except (OSError, ValueError):
        return "%s unreadable" % pipeline.RUN_META
    if not isinstance(meta, dict) or meta.get("complete") is not True:
        return "%s says the run is incomplete" % pipeline.RUN_META
    if meta.get("digest") != cfg.record_digest():
        return "config differs from the run that produced the records (digest mismatch)"
    return None


def _rebuild(args, cfg: Config) -> int:
    for name in ("commits.jsonl", "files_inventory.jsonl"):
        if not os.path.exists(os.path.join(args.outdir, name)):
            print("usage: %s missing in %s; run profile first" % (name, args.outdir),
                  file=sys.stderr)
            return EXIT_USAGE
    if not args.force:
        why = _rebuild_untrusted(args.outdir, cfg)
        if why:
            print("usage: refusing to rebuild: %s (use --force to override)" % why,
                  file=sys.stderr)
            return EXIT_USAGE
    kw = {}
    if args.force and _rebuild_untrusted(args.outdir, cfg):
        try:
            if "forced" in inspect.signature(aggregate.build).parameters:
                kw["forced"] = True
        except (TypeError, ValueError):
            pass
    row = aggregate.build(args.outdir, cfg, **kw)
    print("ok: rebuilt, comparison_ok=%s, out=%s" % (row.get("comparison_ok"), args.outdir))
    return EXIT_OK


def _classify(args, cfg: Config) -> int:
    if args.input == "-":
        raw = sys.stdin.buffer.read()
    else:
        with open(args.input, "rb") as fh:
            raw = fh.read()
    lines = [ln for ln in raw.decode("utf-8", "surrogateescape").splitlines() if ln.strip()]
    roots = None
    stems = None
    hint = args.engine
    if hint is None:
        info = classifier.detect_project(lines, cfg)
        hint = info.engine
        roots = list(getattr(info, "root_engines", None) or info.roots)
        stems = getattr(info, "ue_project_names", None) or None
    stdout = sys.stdout.buffer if hasattr(sys.stdout, "buffer") else None
    for path in lines:
        cls, sub, prov = classifier.classify(path, engine_hint=hint, config=cfg, roots=roots,
                                             ue_stems=stems)
        text = "%s\t%s\t%s\t%s\n" % (path, cls, sub, prov)
        if stdout is not None:
            stdout.write(text.encode("utf-8", "surrogateescape"))
        else:
            sys.stdout.write(text.encode("utf-8", "replace").decode("utf-8"))
    if stdout is not None:
        stdout.flush()
    return EXIT_OK


def _verify(args) -> int:
    fn = getattr(aggregate, "verify_integrity", None)
    if fn is None:
        print("integrity check not available", file=sys.stderr)
        return EXIT_ERROR
    problems = list(fn(args.outdir) or [])
    for pr in problems:
        print(redact_text(pr))
    if problems:
        return EXIT_ERROR
    print("ok: no integrity problems")
    return EXIT_OK


def _report(args) -> int:
    try:
        run = report.load_run(args.outdir)
    except report.ReportError as e:
        print("error: %s" % redact_text(e), file=sys.stderr)
        return EXIT_ERROR
    problems = list(aggregate.verify_integrity(args.outdir) or [])
    sys.stdout.write(report.render(run, problems, args.format))
    return EXIT_ERROR if problems else EXIT_OK


def _compare(args) -> int:
    try:
        rows = report.compare(args.outdirs, args.allow_partial)
    except report.CompareRefused as e:
        print("refused: %s" % redact_text(e.msg), file=sys.stderr)
        return e.code
    data = report.rows_csv(rows)
    if args.out:
        atomic_write(args.out, data)
        print("ok: %d runs, out=%s" % (len(rows), args.out))
    else:
        sys.stdout.write(data.decode("utf-8"))
    return EXIT_OK


def _adapter(source: str, vcs: str, cfg: Config):
    cls = adapters.detect(source) if vcs == "auto" else adapters.get(vcs)
    if cls is None:
        why = adapters.load_errors.get(vcs, "") if vcs != "auto" else ""
        msg = "no adapter for %s %s (source: %s)" % (vcs, why, source)
        if not os.path.exists(source):
            msg += "; path does not exist"
        raise NoAdapterError(msg)
    return cls(source, dict(cfg.adapter_options.get(cls.vcs, {})))


def main(argv: Optional[List[str]] = None) -> int:
    install_logging_filter()
    args = _parser().parse_args(argv)
    _setup_logging(args)
    try:
        if args.cmd == "verify":
            return _verify(args)
        if args.cmd == "report":
            return _report(args)
        if args.cmd == "compare":
            return _compare(args)
        cfg = Config.from_json(args.config) if args.config else Config()
        if args.cmd == "rebuild":
            if args.max_blob_bytes:
                cfg.max_blob_bytes = args.max_blob_bytes
            return _rebuild(args, cfg)
        if args.cmd == "classify":
            return _classify(args, cfg)
        if args.cmd == "profile":
            if args.max_blob_bytes:
                cfg.max_blob_bytes = args.max_blob_bytes
            cfg.validate()
            ident = IdentityMap.from_json(args.identity) if args.identity else IdentityMap()
        ad = _adapter(args.source, args.vcs, cfg)
        if args.cmd == "audit":
            try:
                d = pipeline.build_audit_dict(ad, cfg)
            finally:
                try:
                    ad.close()
                except Exception:
                    pass
            text = json.dumps(d, sort_keys=True, indent=1)
            print(text)
            if args.out:
                atomic_write(args.out, (text + "\n").encode("utf-8"))
            return EXIT_OK if d.get("ok") else EXIT_REFUSED
        row = pipeline.run(ad, args.out, cfg, resume=not args.no_resume, identity=ident)
        print("ok: %s commits, comparison_ok=%s, out=%s" % (
            row.get("commits_total"), row.get("comparison_ok"), args.out))
        if args.strict and not row.get("comparison_ok"):
            print("not comparable: %s" % redact_text(row.get("comparison_blockers", "")),
                  file=sys.stderr)
            return EXIT_NOT_COMPARABLE
        return EXIT_OK
    except (ConfigError, IdentityError) as e:
        print("config error: %s" % redact_text(e), file=sys.stderr)
        return EXIT_USAGE
    except NoAdapterError as e:
        print("error: %s" % redact_text(e), file=sys.stderr)
        return EXIT_NO_ADAPTER
    except pipeline.AuditRefused as e:
        print("refused: %s" % redact_text(e), file=sys.stderr)
        return EXIT_REFUSED
    except pipeline.DiskSpaceError as e:
        print("disk: %s" % redact_text(e), file=sys.stderr)
        return EXIT_DISK
    except KeyboardInterrupt:
        print("interrupted; rerun to resume", file=sys.stderr)
        return 130
    except Exception as e:
        print("error: %s: %s" % (type(e).__name__, redact_text(e)), file=sys.stderr)
        return EXIT_ERROR
