#!/usr/bin/env python3
"""Release the native package for an official Codex version, on this machine.

One command does the whole release: fetch the tag, merge the patches
(`rebase.py prepare`), regenerate the lockfile and schemas and bump the version
(`rebase.py finish`), build the package in the pinned Rust image, run clippy,
the Rust cases, the Python fixtures and the real PTY sessions, then commit,
tag, push and publish the GitHub release with the archive. Everything heavy
runs in Docker on this machine's cores; GitHub only receives the result.

Clippy judges the patches, not upstream: `clippy_gate.py` compares the patched
source with the official one (linted once per Codex release and Rust version,
kept in the work directory) and fails only on diagnostics the patches add.

`--dry-run` stops before the commit and restores the checkout; so does a
failed run, which leaves the checkout as it found it. A patch that no longer
merges stops the run with the conflicting files listed; resolve them in the
work tree, commit each patch under its own name there, and run again with
`--resume`, which skips the fetch and merge. A change to the guard on the
Codex version already released is the same: commit it to its patch in the
work tree and run with `--resume`, `--summary` and `--changes`.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import rebase

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
REPO = PLUGIN.parents[1]
OFFICIAL_ASSET = "codex-package-x86_64-unknown-linux-musl.tar.gz"
CARGO_CACHE = Path.home() / ".cache/model-guard/cargo"
APT = "apt-get update -qq >/dev/null && apt-get install -y -qq pkg-config libssl-dev libcap-dev python3 >/dev/null"


def run(args, cwd=None, env=None, check=True, capture=False, input=None):
    return subprocess.run([str(arg) for arg in args], cwd=cwd, env=env, check=check, text=True,
                          capture_output=capture, input=input)


def out(args, cwd=None):
    return run(args, cwd=cwd, capture=True).stdout.strip()


def release():
    return json.loads((HERE / "release.json").read_text())


def latest_stable_tag():
    tags = out(["gh", "release", "list", "-R", "openai/codex", "--exclude-pre-releases", "--limit", "30",
                "--json", "tagName", "-q", ".[].tagName"]).splitlines()
    stable = [tag for tag in tags if tag.startswith("rust-v") and tag.count(".") == 2 and "-" not in tag[6:]]
    return sorted(stable, key=lambda tag: [int(part) for part in tag[6:].split(".")])[-1]


def build_image(rust, components):
    """The pinned Rust image with the build's system packages and the toolchain
    file's components, made once per Rust version and component set; Docker
    reuses it for every later release on the same toolchain."""
    image = f"model-guard-build:{rust}"
    dockerfile = (f"FROM rust:{rust}-bookworm\nRUN {APT}\n"
                  + (f"RUN rustup component add {' '.join(components)}\n" if components else ""))
    run(["docker", "build", "-q", "-t", image, "-"], input=dockerfile, capture=True)
    return image


def docker(image, mounts, workdir, script, jobs, memory=None):
    """Run `script` as root in the pinned Rust image, then give the outputs back to this user."""
    command = ["docker", "run", "--rm", "--cpus", str(jobs), "-w", workdir]
    if memory:
        command += ["--memory", memory, "--memory-swap", memory]
    for host, guest in mounts.items():
        command += ["-v", f"{host}:{guest}"]
    owned = " ".join(guest.split(":")[0] for guest in mounts.values() if not guest.endswith(":ro"))
    command += [image, "bash", "-c",
                f"trap 'chown -R {os.getuid()}:{os.getgid()} {owned}' EXIT; git config --global --add safe.directory '*'; set -e\n{script.strip()}"]
    run(command)


def ensure_official(work, tag):
    official = work / "official"
    if not (official / "bin/codex").is_file():
        official.mkdir(parents=True, exist_ok=True)
        run(["gh", "release", "download", tag, "-R", "openai/codex", "-p", OFFICIAL_ASSET, "-D", official, "--clobber"])
        run(["tar", "-xzf", official / OFFICIAL_ASSET, "-C", official])
    return official


def ensure_venv(work):
    venv = work / "venv"
    python = venv / "bin/python"
    if not python.is_file():
        run([sys.executable, "-m", "venv", venv])
        run([venv / "bin/pip", "install", "-q", "--require-hashes", "-r", PLUGIN / "requirements.lock"])
        run([venv / "bin/pip", "install", "-q", "--no-deps", "-e", PLUGIN])
        run([venv / "bin/pip", "install", "-q", "--require-hashes", "-r", PLUGIN / "tests/requirements.lock"])
    return python


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tag", help="Official Codex tag (rust-vX.Y.Z); default is upstream's latest stable release")
    parser.add_argument("--version", help="Plugin version to release; default bumps the minor version")
    parser.add_argument("--work-dir", type=Path, help="Work directory; default ~/.cache/model-guard/release-<codex version>")
    parser.add_argument("--jobs", type=int, default=max(2, os.cpu_count() - 4),
                        help="Cores for the container (default: all but four, left to the desktop)")
    parser.add_argument("--memory", help="Memory ceiling for the container, such as 10g (default: none)")
    parser.add_argument("--dry-run", action="store_true", help="Build and verify, then restore the checkout instead of publishing")
    parser.add_argument("--resume", action="store_true", help="Skip fetch and merge: the work tree already carries the resolved patches")
    parser.add_argument("--summary", help="What the release changes, for the commit title; default names the Codex version")
    parser.add_argument("--changes", type=Path, help="Markdown bullets for the changelog entry; required when the Codex version stays")
    args = parser.parse_args()

    if out(["git", "status", "--porcelain"], cwd=REPO):
        sys.exit("release: the checkout has uncommitted changes; commit or stash them first")
    for tool in ("docker", "gh", "git"):
        if shutil.which(tool) is None:
            sys.exit(f"release: {tool} is required")
    pinned = release()
    tag = args.tag or latest_stable_tag()
    codex_version = tag.removeprefix("rust-v")
    same_codex = codex_version == pinned["codex_version"]
    if same_codex and pinned["sha256"] and not (args.resume or args.dry_run):
        print(f"Codex {codex_version} is already the released native package ({pinned['plugin_version']}); nothing to do.")
        return 0
    if same_codex and not (args.summary and args.changes):
        sys.exit(f"release: the release stays on Codex {codex_version}; say what it changes with --summary and --changes")
    try:
        return build_and_publish(args, tag, codex_version)
    except BaseException:
        restore_checkout()
        print("release: the checkout is restored; the work tree keeps the patches for --resume", file=sys.stderr)
        raise


def restore_checkout():
    """Undo what this run wrote to the checkout, which was clean when it started."""
    run(["git", "checkout", "--", "."], cwd=REPO)
    run(["git", "clean", "-fdq", "--", "codex/model-guard/native"], cwd=REPO)


def verify_build(image, mounts, upstream, rust, jobs, memory):
    """Build the package while clippy and the guard's Rust cases run beside it.

    Each is a separate build with a target directory of its own, all run at
    once so that each uses the cores the others leave idle (the release link,
    the large crates that compile alone). They check the work tree's patched
    source, which is the source the package build applies. Clippy judges the
    patches against a clippy run on the official source, made once per Codex
    release, Rust version and lockfile. The official and patched trees never
    share a target directory: Cargo keys workspace crates by their path within
    the workspace, and both trees carry commit-time mtimes, so the second run
    would replay the first one's results."""
    docker(image, mounts, "/work", f"""
mkdir -p /work/checks/source
git -C /work/source archive HEAD | tar -xf - -C /work/checks/source
lockfile=$(sha256sum /repo/codex/model-guard/native/0005-release-packaging.patch | cut -c1-16)
baseline=/work/clippy-baseline-{upstream}-rust{rust}-$lockfile.json
steps="package clippy tests"
python3 /repo/codex/model-guard/native/build.py --work-dir /work/build --official-package /official --source-repository /work/source --jobs {jobs} > /work/checks/package.log 2>&1 &
package=$!
if [ ! -s "$baseline" ]; then
  steps="official $steps"
  (
    set -e
    mkdir -p /work/checks/official
    git -C /work/source archive {upstream} | tar -xf - -C /work/checks/official
    cd /work/checks/official
    git apply --include=codex-rs/Cargo.lock /repo/codex/model-guard/native/0005-release-packaging.patch
    cd codex-rs
    CARGO_TARGET_DIR=/work/checks/official-target cargo clippy --locked -p codex-tui --tests -j {jobs} --message-format=json > /work/checks/official-clippy.json || true
    python3 /repo/codex/model-guard/native/clippy_gate.py --verify /work/checks/official-clippy.json
    mv /work/checks/official-clippy.json "$baseline"
  ) > /work/checks/official.log 2>&1 &
  official=$!
fi
(
  cd /work/checks/source/codex-rs
  CARGO_TARGET_DIR=/work/checks/clippy-target cargo clippy --locked -p codex-tui --tests -j {jobs} --message-format=json > /work/checks/clippy.json || true
) > /work/checks/clippy.log 2>&1 &
clippy=$!
(
  set -e
  cd /work/checks/source/codex-rs
  export CARGO_TARGET_DIR=/work/checks/test-target INSTA_WORKSPACE_ROOT=/work/checks/source/codex-rs RUST_MIN_STACK=16777216
  # One invocation compiles the three test targets side by side.
  cargo test --locked -p codex-core -p codex-tui -j {jobs} --lib --test all -- model_guard model_routing native_guard
) > /work/checks/tests.log 2>&1 &
tests=$!
failed=""
wait $package || failed="$failed package"
if [ -n "${{official:-}}" ]; then
  wait $official || failed="$failed official"
fi
wait $clippy || failed="$failed clippy"
wait $tests || failed="$failed tests"
if [ -s "$baseline" ]; then
  python3 /repo/codex/model-guard/native/clippy_gate.py "$baseline" /work/checks/clippy.json >> /work/checks/clippy.log 2>&1 || failed="$failed clippy"
fi
for step in $steps; do
  echo "=== $step"
  cat /work/checks/$step.log
done
if [ -n "$failed" ]; then
  echo "failed:$failed"
  exit 1
fi
""", jobs, memory)


def build_and_publish(args, tag, codex_version):
    work = (args.work_dir or Path.home() / ".cache/model-guard" / f"release-{codex_version}").expanduser().absolute()
    source = work / "source"
    official = ensure_official(work, tag)

    if not args.resume:
        if source.exists():
            shutil.rmtree(source)
        prepared = run([sys.executable, HERE / "rebase.py", "prepare", "--tag", tag, "--work-dir", work], check=False)
        if prepared.returncode == 2:
            print(f"release: resolve the conflicts in {source}, commit each patch under its own name, then run again with --resume")
            return 2
        if prepared.returncode != 0:
            return prepared.returncode
    toolchain = tomllib.loads((source / "codex-rs/rust-toolchain.toml").read_text())["toolchain"]
    rust = toolchain["channel"]
    image = build_image(rust, toolchain.get("components", []))
    upstream, _ = rebase.stage_commits(source)
    print(f"Codex {codex_version} at {upstream}, Rust {rust}, {args.jobs} cores")

    (work / "target").mkdir(exist_ok=True)
    # Downloaded crates outlive a release, so the next one fetches only what changed.
    cargo = {str(CARGO_CACHE / part): f"/usr/local/cargo/{part}" for part in ("registry", "git")}
    for host in cargo:
        Path(host).mkdir(parents=True, exist_ok=True)
    mounts = {str(REPO): "/repo", str(work): "/work", str(official): "/official:ro", **cargo}
    version = f" --version {args.version}" if args.version else ""
    changes = ""
    if args.changes:
        shutil.copyfile(args.changes, work / "changes.md")
        changes = " --changes /work/changes.md"
    docker(image, mounts, "/work/source", f"""
python3 /repo/codex/model-guard/native/rebase.py finish --source /work/source --official-package /official --tag {tag} --target-dir /work/target{version}{changes}
""", args.jobs, args.memory)
    # The package, clippy and the Rust cases depend only on these; a build
    # already verified for the same values is reused, so a rerun after a
    # failure in the host tests does not compile again.
    pinned = release()
    identity = {name: pinned[name] for name in ("plugin_version", "upstream_commit", "rust_version", "patches")}
    build = work / "build"
    verified = build / "verified.json"
    if verified.is_file() and json.loads(verified.read_text()) == identity:
        print(f"Reusing the verified build of model-guard {identity['plugin_version']} in {build}")
    else:
        for earlier in (build, work / "checks"):
            if earlier.exists():
                shutil.rmtree(earlier)
        verify_build(image, mounts, upstream, rust, args.jobs, args.memory)
        verified.write_text(json.dumps(identity, indent=2) + "\n")

    native = build / "package/bin/codex"
    python = ensure_venv(work)
    env = dict(os.environ, PYTHONPATH=str(PLUGIN), MODEL_GUARD_INTEGRATION="1", MODEL_GUARD_CODEX_BIN=str(native),
               MODEL_GUARD_NATIVE_BIN=str(native), MODEL_GUARD_STOCK_BIN=str(official / "bin/codex"))
    run([python, "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=PLUGIN, env=env, input="")
    run([REPO / "tests/run.sh"], cwd=REPO)
    run([sys.executable, HERE / "rebase.py", "record", "--record", build / "build-record.json"])
    current = release()
    archive = build / "model-guard-codex-linux-x86_64.tar.gz"
    print(f"Built model-guard {current['plugin_version']} on Codex {codex_version}: {archive} ({current['sha256']})")

    if args.dry_run:
        restore_checkout()
        print("Dry run: the checkout is restored; nothing was committed or published.")
        return 0
    tag_name = f"v{current['plugin_version']}"
    run(["git", "add", "-A"], cwd=REPO)
    run(["git", "commit", "-q", "-m", f"model-guard {current['plugin_version']} — {args.summary or f'Codex {codex_version}'}"],
        cwd=REPO)
    run(["git", "push", "-q", "origin", "HEAD:main"], cwd=REPO)
    run(["git", "tag", tag_name], cwd=REPO)
    run(["git", "push", "-q", "origin", tag_name], cwd=REPO)
    run(["gh", "release", "create", tag_name, archive, "--title", f"model-guard {current['plugin_version']}", "--notes",
         f"Native Codex package on official Codex {codex_version} (SHA-256 `{current['sha256']}`). "
         "Installed machines move with `model-guard-codex update`; a Model Guard build with auto-update on installs it at its next start."],
        cwd=REPO)
    print(f"Published {tag_name}; installed machines update at their next Codex start or with model-guard-codex update.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as exc:
        sys.exit(f"release: step failed with exit code {exc.returncode}: {' '.join(map(str, exc.cmd))[:200]}")
