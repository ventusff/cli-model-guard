#!/usr/bin/env python3
"""Keep the native package on upstream's latest stable Codex, unattended.

The build machine runs this once a day (`follow.timer`). When upstream has a
stable release newer than `release.json` pins, it runs `release.py` for it. A
patch that no longer merges, or a build, lint or test failure, goes to Claude
Code together with the release log; Claude commits the fix (to its patch in the
release work tree, or to this checkout) and the release resumes. A release that
still fails after the last attempt is left for the next day's run; installed
machines keep the release they have.

The checkout this runs from belongs to the job: every run starts from
origin/main, and the release commit is pushed from it.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import release as releasing

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
CACHE = Path.home() / ".cache/model-guard"
STATE = CACHE / "follow.json"
SOURCE_PATCHES = ("0001-routing-metadata.patch", "0002-native-status-line.patch",
                  "0003-native-status-line-tests.patch", "0006-update-hand-off.patch")

PROMPT = """You maintain the Model Guard native Codex package in {repo}. Read {repo}/AGENTS.md and
{repo}/codex/model-guard/native/README.md first and follow them.

The unattended release of official Codex {tag} stopped: {situation}
The release work tree is {source}: the official source at the upstream commit, then one commit
per patch, named after its patch file ({patches}, in that order; generated commits named
0004-protocol-schemas.patch and 0005-release-packaging.patch may follow them).

What to do:
- A patch that conflicts: resolve the conflict markers in the work tree so that upstream's change
  and the patch's intent both hold, commit the result under the patch's name, then apply each
  remaining source patch in order with `git apply --3way --whitespace=nowarn
  {repo}/codex/model-guard/native/<patch>`, resolve it the same way and commit it under its own
  name.
- A build, clippy or test failure: find the cause by reading the code that fails. A fix to the
  patched Codex code is a commit titled `fixup! <patch name>` in the work tree, folded in with
  `GIT_SEQUENCE_EDITOR=: git rebase -q -i --autosquash <upstream commit>`. A fix to the release
  tooling, the Python package or its tests is a commit in {repo}. A snapshot that changes only
  because upstream changed its own layout is updated to the new rendering.
- Compile and test inside `docker run --rm {limits} rust:<toolchain>-bookworm` (the toolchain is
  in codex-rs/rust-toolchain.toml), never on the host.
- Leave no uncommitted changes in either tree. Do not run release.py, do not push and do not
  publish: the job resumes the release after you finish.

The release log ends with:
{log}
"""


def run(args, **kwargs):
    return subprocess.run([str(arg) for arg in args], **kwargs)


def out(args, cwd=None):
    return run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def start_from_origin():
    """The job's checkout carries nothing of its own between runs."""
    run(["git", "fetch", "-q", "origin"], cwd=REPO, check=True)
    run(["git", "checkout", "-q", "main"], cwd=REPO, check=True)
    run(["git", "reset", "-q", "--hard", "origin/main"], cwd=REPO, check=True)


def forget_earlier_work(work):
    """Drop the work directory an earlier run left for another Codex release."""
    try:
        earlier = Path(json.loads(STATE.read_text())["work"])
    except (OSError, ValueError, KeyError):
        earlier = None
    if earlier and earlier != work and earlier.parent == CACHE and earlier.is_dir():
        shutil.rmtree(earlier)
    CACHE.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"work": str(work)}) + "\n")


def release(tag, work, args, resume, log):
    command = [sys.executable, HERE / "release.py", "--tag", tag, "--work-dir", work, "--jobs", args.jobs]
    if args.memory:
        command += ["--memory", args.memory]
    if resume:
        command.append("--resume")
    if args.dry_run:
        command.append("--dry-run")
    with log.open("a") as stream:
        stream.write(f"\n$ {' '.join(map(str, command))}\n")
        stream.flush()
        return run(command, cwd=REPO, stdout=stream, stderr=subprocess.STDOUT).returncode


def ask_claude(tag, work, args, code, log):
    lines = log.read_text(errors="replace").splitlines()
    situation = ("a source patch no longer merges (the log names the patch and its files)." if code == 2
                 else "a step after the merge failed (the log shows which).")
    limits = f"--cpus {args.jobs}" + (f" --memory {args.memory}" if args.memory else "")
    prompt = PROMPT.format(repo=REPO, tag=tag, situation=situation, source=work / "source",
                           patches=", ".join(SOURCE_PATCHES), limits=limits, log="\n".join(lines[-300:]))
    with log.open("a") as stream:
        stream.write(f"\n--- Claude Code, after exit {code}\n")
        stream.flush()
        run(["timeout", "-k", "30", str(args.agent_timeout), "claude", "-p", "--model", "opus", "--effort", "high",
             "--permission-mode", "bypassPermissions", "--add-dir", work],
            cwd=REPO, input=prompt, text=True, stdout=stream, stderr=subprocess.STDOUT)
    dirty = [tree for tree in (REPO, work / "source") if out(["git", "status", "--porcelain"], cwd=tree)]
    if dirty:
        raise RuntimeError("Claude Code left uncommitted changes in " + ", ".join(map(str, dirty)))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--jobs", default=str(max(2, (os.cpu_count() or 2) - 4)),
                        help="Cores for the build container (default: all but four, left to the desktop)")
    parser.add_argument("--memory", help="Memory ceiling for the build container, such as 96g (default: none)")
    parser.add_argument("--attempts", type=int, default=5, help="Release runs before giving up for the day")
    parser.add_argument("--agent-timeout", type=int, default=3 * 3600, help="Seconds Claude Code gets per failure")
    parser.add_argument("--tag", help="Official Codex tag to release (default: upstream's latest stable release)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Build and verify without publishing, and keep the work directory")
    args = parser.parse_args()

    start_from_origin()
    tag = args.tag or releasing.latest_stable_tag()
    pinned = releasing.release()
    if not args.tag and tag.removeprefix("rust-v") == pinned["codex_version"] and pinned["sha256"]:
        print(f"Codex {pinned['codex_version']} is upstream's latest and already released ({pinned['plugin_version']}).")
        return 0
    work = CACHE / f"release-{tag.removeprefix('rust-v')}"
    forget_earlier_work(work)
    work.mkdir(parents=True, exist_ok=True)
    log = work / "follow.log"
    log.write_text("")
    print(f"Releasing {tag}; log in {log}", flush=True)
    for attempt in range(1, args.attempts + 1):
        code = release(tag, work, args, resume=attempt > 1, log=log)
        if code == 0 and args.dry_run:
            print(f"{tag} builds and passes every check; nothing was published. Work directory: {work}")
            return 0
        if code == 0:
            shutil.rmtree(work)
            STATE.unlink(missing_ok=True)
            print(f"Released {tag}.")
            return 0
        if attempt == args.attempts:
            break
        ask_claude(tag, work, args, code, log)
    print(f"{tag} is not released after {args.attempts} attempts; see {log}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
