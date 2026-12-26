from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ota.builder import (
    ResolvedModule,
    get_github_token,
    load_config,
    resolve_all,
    write_dist,
)


def _format_summary(modules: list[ResolvedModule]) -> str:
    lines = [
        "| Module | Repo | Tag | Version | versionCode |",
        "| --- | --- | --- | --- | --- |",
    ]
    for m in modules:
        lines.append(
            f"| `{m.id}` | `{m.repo}` | `{m.tag}` | `{m.version}` | `{m.version_code}` |"
        )
    return "\n".join(lines) + "\n"


def _write_step_summary(modules: list[ResolvedModule]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with Path(summary_path).open("a", encoding="utf-8") as fh:
        fh.write("### OTA Modules\n\n")
        fh.write(_format_summary(modules))
        fh.write("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ota-build",
        description="Build Magisk/KernelSU/APatch OTA metadata for ota.hddq.org",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="Inspect latest module releases without writing files")
    check_p.add_argument("--config", type=Path, default=Path("modules.yml"))
    check_p.add_argument("--module", dest="module_filter", default=None)

    build_p = sub.add_parser("build", help="Generate dist/ directory for Cloudflare Pages")
    build_p.add_argument("--config", type=Path, default=Path("modules.yml"))
    build_p.add_argument("--output", type=Path, default=Path("dist"))

    args = parser.parse_args(argv)
    config = load_config(args.config)
    token = get_github_token()

    if args.command == "check":
        modules = resolve_all(config, module_filter=args.module_filter, token=token)
        print(_format_summary(modules), end="")
        _write_step_summary(modules)
        return 0

    modules = resolve_all(config, token=token)
    write_dist(modules, args.output)
    print(_format_summary(modules), end="")
    _write_step_summary(modules)
    return 0


if __name__ == "__main__":
    sys.exit(main())
