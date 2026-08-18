from __future__ import annotations

import argparse
from pathlib import Path

from .merge import SUPPORTED_DATA_TYPES, MergeOptions, merge_profiles


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merge-chrome-profiles",
        description="Merge selected Chrome profile data into a target profile.",
    )
    parser.add_argument(
        "--source",
        action="append",
        required=True,
        help="Path to a source Chrome profile directory. Repeat for multiple sources.",
    )
    parser.add_argument(
        "--target",
        required=True,
        help="Path to the target Chrome profile directory.",
    )
    parser.add_argument(
        "--include",
        nargs="+",
        default=list(SUPPORTED_DATA_TYPES),
        choices=SUPPORTED_DATA_TYPES,
        help="Data types to merge. Defaults to all supported types.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute merge results without writing any files.",
    )
    parser.add_argument(
        "--backup-dir",
        help="Directory for backups. Defaults to the target file's directory.",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Disable backup creation before writing target files.",
    )
    return parser


def resolve_directory(raw_path: str) -> Path:
    return Path(raw_path).expanduser().resolve()


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    sources = [resolve_directory(raw_path) for raw_path in args.source]
    target = resolve_directory(args.target)

    source_set = set(sources)
    if len(source_set) != len(sources):
        parser.error("Each --source path must be unique.")
    if target in source_set:
        parser.error("The target profile cannot also be a source profile.")

    options = MergeOptions(
        dry_run=args.dry_run,
        backup=not args.no_backup,
        backup_dir=resolve_directory(args.backup_dir) if args.backup_dir else None,
    )

    report = merge_profiles(
        sources=sources,
        target=target,
        include=args.include,
        options=options,
    )
    print(report.render())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
