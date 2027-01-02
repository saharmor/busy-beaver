#!/usr/bin/env python3
"""Add or remove the Busy Beaver hooks in Antigravity CLI's global hooks file (~/.gemini/config/hooks.json).

    python3 scripts/install_antigravity_hooks.py             add the hooks (keeps a backup of the file)
    python3 scripts/install_antigravity_hooks.py --approvals   also gate shell & file edits through Busy Beaver approvals
    python3 scripts/install_antigravity_hooks.py --no-answers  notify only; questions are not answered from the beaver
    python3 scripts/install_antigravity_hooks.py --remove    remove only the "busy-beaver" hook entry
    python3 scripts/install_antigravity_hooks.py --dry-run   print only the hook changes, write nothing

Only the top-level "busy-beaver" entry in hooks.json is touched; all other named hooks are preserved.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
from pathlib import Path

KEY = "busy-beaver"
HOOK = shlex.quote(str(Path(__file__).resolve().parent / "antigravity_hook.sh"))
ASK = shlex.quote(str(Path(__file__).resolve().parent / "antigravity_permission_hook.sh"))
STOP = shlex.quote(str(Path(__file__).resolve().parent / "antigravity_stop_hook.sh"))


def build_spec(*, answers: bool, approvals: bool = False) -> dict:
    spec = {
        "SessionStart": [{"type": "command", "command": HOOK, "timeout": 5}],
        "PreInvocation": [{"type": "command", "command": HOOK, "timeout": 5}],
        "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": HOOK, "timeout": 5}]}],
        "Stop": [{"type": "command", "command": STOP if answers else HOOK, "timeout": 90 if answers else 5}],
    }
    if approvals:
        spec["PreToolUse"] = [{
            "matcher": "run_command|edit_file|write_file|write_to_file|replace_file_content|multi_replace_file_content",
            "hooks": [{"type": "command", "command": ASK, "timeout": 120}],
        }]
    return spec


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-answers", action="store_true",
                        help="a turn that ends on a question does not wait for your answer on the beaver")
    parser.add_argument("--approvals", action="store_true",
                        help="gate shell commands and file edits through Busy Beaver Yes/No approvals")
    config_dir = Path(os.getenv("ANTIGRAVITY_CONFIG_DIR") or Path.home() / ".gemini" / "config").expanduser()
    parser.add_argument("--hooks", type=Path, default=config_dir / "hooks.json")
    args = parser.parse_args()
    answers = not args.no_answers

    if args.remove and not args.dry_run and not args.hooks.exists():
        print("Nothing to remove.")
        return
    data = json.loads(args.hooks.read_text(encoding="utf-8")) if args.hooks.exists() else {}
    if not isinstance(data, dict):
        raise SystemExit(f"Expected a JSON object in {args.hooks}; left it untouched.")

    before = data.get(KEY)
    after = None if args.remove else build_spec(answers=answers, approvals=args.approvals)

    if args.dry_run:
        diff = {} if before == after else {KEY: {"remove": before, "add": after}}
        print(json.dumps(diff, indent=2))
        return

    if args.remove:
        data.pop(KEY, None)
    else:
        data[KEY] = after

    text = json.dumps(data, indent=2) + "\n"
    if args.hooks.exists():
        shutil.copy2(args.hooks, args.hooks.with_name(args.hooks.name + ".bak-beaver"))
    args.hooks.parent.mkdir(parents=True, exist_ok=True)
    args.hooks.write_text(text, encoding="utf-8")
    mode = " (the beaver can answer questions on Stop)" if answers and not args.remove else ""
    print(("Removed" if args.remove else "Installed") + f" Busy Beaver hooks in {args.hooks}{mode}")


if __name__ == "__main__":
    main()
