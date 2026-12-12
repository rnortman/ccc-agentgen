#!/usr/bin/env python3
"""Replay every Bash command in Claude Code transcripts through a hook.

By default the hook is no-pgrep-pkill.py: prints how many distinct commands it
would block, then each blocked command in which pgrep/pkill is not itself a
command word: the places to look for false positives. --all prints every
blocked command instead; --allowed prints the commands that mention either
name and are allowed.

With --hook no-detach.py (or any hook with a `blocked(command)` function),
prints the count and every blocked command with what blocked it.
"""
import argparse
import importlib.util
import json
import time
import traceback
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "no-pgrep-pkill.py"
TARGETS = {"pgrep", "pkill"}


def load_hook(path: Path = HOOK):
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def bash_commands(root: Path) -> set[str]:
    cmds: set[str] = set()
    for f in root.glob("**/*.jsonl"):
        try:
            with f.open("rb") as fh:
                for raw in fh:
                    if b'"Bash"' not in raw:
                        continue
                    try:
                        content = (json.loads(raw).get("message") or {}).get("content")
                    except ValueError:
                        continue
                    if not isinstance(content, list):
                        continue
                    for item in content:
                        if item.get("type") == "tool_use" and item.get("name") == "Bash":
                            cmd = (item.get("input") or {}).get("command")
                            if cmd:
                                cmds.add(cmd)
        except OSError:
            pass
    return cmds


def heads(hook, cmd: str) -> set[str]:
    try:
        p = hook.Parser(cmd)
        p.parse(0, None)
    except (ValueError, IndexError):
        return {"<unparseable>"}
    return {h for h in (hook.head(c) for c in p.all) if h}


def show(cmd: str) -> str:
    return cmd.replace("\n", "\\n")[:300]


def replay_generic(hook, cmds: set[str]) -> None:
    blocked, errors = [], []
    t0 = time.time()
    for cmd in cmds:
        try:
            hit = hook.blocked(cmd)
        except Exception:
            errors.append((cmd, traceback.format_exc(limit=1)))
            continue
        if hit:
            blocked.append((hit, cmd))
    print(f"{len(cmds)} distinct commands in {time.time() - t0:.1f}s: "
          f"{len(blocked)} blocked, {len(errors)} errors")
    for cmd, tb in errors:
        print("ERROR", show(cmd), "\n", tb)
    for hit, cmd in sorted(blocked):
        print(f"- [{hit}] {show(cmd)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("projects", nargs="?", type=Path,
                    default=Path.home() / ".claude" / "projects",
                    help="transcript root (default: ~/.claude/projects)")
    ap.add_argument("--all", action="store_true", help="print every blocked command")
    ap.add_argument("--allowed", action="store_true",
                    help="print allowed commands that mention pgrep or pkill")
    ap.add_argument("--hook", type=Path, default=HOOK,
                    help="hook script to replay through (default: no-pgrep-pkill.py)")
    args = ap.parse_args()

    hook = load_hook(args.hook.resolve())
    cmds = bash_commands(args.projects)
    if not hasattr(hook, "TARGET"):
        replay_generic(hook, cmds)
        return
    blocked, allowed, errors = [], [], []
    t0 = time.time()
    for cmd in cmds:
        try:
            hit = hook.blocked(cmd)
        except Exception:
            errors.append((cmd, traceback.format_exc(limit=1)))
            continue
        if hit:
            blocked.append(cmd)
        elif hook.TARGET.search(cmd):
            allowed.append(cmd)
    direct = [c for c in blocked if heads(hook, c) & TARGETS]
    other = [c for c in blocked if not heads(hook, c) & TARGETS]

    print(f"{len(cmds)} distinct commands in {time.time() - t0:.1f}s: "
          f"{len(blocked)} blocked ({len(direct)} run pgrep/pkill directly, "
          f"{len(other)} otherwise), {len(allowed)} allowed mentions, "
          f"{len(errors)} errors")
    for cmd, tb in errors:
        print("ERROR", show(cmd), "\n", tb)
    if args.all:
        print("\n# blocked")
        for cmd in sorted(blocked):
            print("-", show(cmd))
    elif other:
        print("\n# blocked, but pgrep/pkill is not the command word (check these)")
        for cmd in sorted(other):
            print(f"- {sorted(heads(hook, cmd))[:8]} :: {show(cmd)}")
    if args.allowed:
        print("\n# allowed mentions")
        for cmd in sorted(allowed):
            print("-", show(cmd))


if __name__ == "__main__":
    main()
