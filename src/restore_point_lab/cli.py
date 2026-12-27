"""Command line interface for Restore Point Lab."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .core import PRESETS, SEVERITIES, analyze, load_manifest, parse_time
from .render import to_html, to_json, to_markdown, to_table

_FORMATS = {"table": to_table, "json": to_json, "markdown": to_markdown, "html": to_html}


def _add_common(p):
    p.add_argument("--format", choices=sorted(_FORMATS), default="table")
    p.add_argument("--output", help="write the report to this file instead of stdout")
    p.add_argument("--as-of", help="evaluate as of this ISO-8601 time (default: manifest as_of, else now)")
    p.add_argument("--fail-on", choices=SEVERITIES + ["never"], default="high",
                   help="exit 1 if any finding is at or above this severity (default: high)")
    p.add_argument("--min-score", type=int, default=None,
                   help="exit 1 if the score is below this value")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="restore-lab",
        description="Your backup jobs are green. Can you actually restore? "
                    "Offline restore-chain, RPO/RTO, and disaster-scenario analysis.")
    parser.add_argument("--version", action="version", version=f"restore-lab {__version__}")
    sub = parser.add_subparsers(dest="command")
    p_analyze = sub.add_parser("analyze", help="analyze a backup manifest JSON file")
    p_analyze.add_argument("manifest")
    _add_common(p_analyze)
    p_preset = sub.add_parser("preset", help="analyze a built-in good/bad example")
    p_preset.add_argument("name", choices=sorted(PRESETS))
    _add_common(p_preset)
    p_init = sub.add_parser("init", help="write a starter manifest you can edit")
    p_init.add_argument("path", nargs="?", default="backup-manifest.json")
    p_init.add_argument("--force", action="store_true", help="overwrite an existing file")
    return parser


def _emit(result, args):
    text = _FORMATS[args.format](result)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(f"wrote {args.output}")
    else:
        print(text)
    threshold = SEVERITIES.index(args.fail_on) if args.fail_on != "never" else 99
    if any(SEVERITIES.index(f["severity"]) <= threshold for f in result["findings"]):
        return 1
    if args.min_score is not None and result["score"] < args.min_score:
        return 1
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # Allow `restore-lab manifest.json` as shorthand for `analyze`.
    if argv and argv[0] not in ("analyze", "preset", "init", "-h", "--help", "--version"):
        argv = ["analyze"] + argv
    args = build_parser().parse_args(argv)
    if not args.command:
        build_parser().print_help()
        return 2
    try:
        if args.command == "init":
            path = Path(args.path)
            if path.exists() and not args.force:
                print(f"error: {path} already exists (use --force)", file=sys.stderr)
                return 2
            path.write_text(json.dumps(PRESETS["good"](), indent=2) + "\n", encoding="utf-8")
            print(f"wrote {path} — edit it to describe your backups, then: restore-lab {path}")
            return 0
        if args.command == "preset":
            data = PRESETS[args.name]()
        else:
            data = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        manifest = load_manifest(data)
        as_of = parse_time(args.as_of, "--as-of") if args.as_of else None
        return _emit(analyze(manifest, as_of=as_of), args)
    except FileNotFoundError as exc:
        print(f"error: no such file: {exc.filename}", file=sys.stderr)
        return 2
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
