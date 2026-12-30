#!/usr/bin/env python3
"""Make omp load the Busy Beaver extension (scripts/omp_extension.ts), in every project or only in some.

    python3 scripts/install_omp_extension.py                       every project (~/.omp/agent/extensions)
    python3 scripts/install_omp_extension.py --project ~/code/app  only that project (repeat for more)
    python3 scripts/install_omp_extension.py --remove              take it out again (also with --project)
    python3 scripts/install_omp_extension.py --dry-run             print the file and what would happen, write nothing

It writes one small file, busy-beaver.ts, that loads the extension from this folder. No other file is touched.
"""
import argparse
import json
import os
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "omp_extension.ts"
MARK = "// Busy Beaver, written by scripts/install_omp_extension.py\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", type=Path, action="append", help="install only in this project")
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    agent = Path(os.getenv("PI_CODING_AGENT_DIR") or "~/.omp/agent").expanduser()
    roots = [p.expanduser().resolve() for p in args.project or []]
    for root in roots:
        if not root.is_dir():
            raise SystemExit(f"No such folder: {root}. Nothing was changed.")
    files = [root / ".omp" / "extensions" / "busy-beaver.ts" for root in roots] or [agent / "extensions" / "busy-beaver.ts"]
    for file in files:
        if file.is_symlink() or file.exists() and not (file.is_file() and file.read_bytes().startswith(MARK.encode())):
            raise SystemExit(f"{file} is not ours. Nothing was changed.")
        for folder in (file.parent, file.parent.parent):
            if folder.exists() and not folder.is_dir():
                raise SystemExit(f"{folder} is not a folder. Nothing was changed.")
    text = f"{MARK}export {{ default }} from {json.dumps(str(SOURCE))};\n"
    for file in files:
        if args.dry_run:
            print(f"Would {'remove' if args.remove else 'write'} {file}" + ("" if args.remove else f":\n{text}"))
        elif args.remove:
            file.unlink(missing_ok=True)
            print(f"Removed {file}")
        else:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
            print(f"Installed {file}. New omp chats load it.")


if __name__ == "__main__":
    main()
