"""Prepare a pinned QuantDinger-Vue checkout and run the workspace Compose overlay."""
import argparse
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXT = ROOT / "extensions/workspace"
VUE = "https://github.com/OpenByteInc/QuantDinger-Vue.git"
UPSTREAM = "https://github.com/OpenByteInc/QuantDinger.git"
COMPOSE = ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.workspace.yml"]


def run(*args, cwd=ROOT, env=None):
    subprocess.run(args, cwd=cwd, env=env, check=True)


def prepare(dest, source, revision):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Expected a full Vue commit SHA")
    run("git", "init", "-q", dest)
    run("git", "fetch", "--no-tags", "--depth=1", source, revision, cwd=dest)
    run("git", "-c", "core.autocrlf=false", "checkout", "-q", "--detach", revision, cwd=dest)
    run("git", "apply", "--check", EXT / "vue.patch", cwd=dest)
    run("git", "apply", EXT / "vue.patch", cwd=dest)
    shutil.copytree(EXT / "public", dest / "public", dirs_exist_ok=True)
    shutil.copytree(EXT / "web", dest / "src/workspace")
    print(f"Vue {revision} + workspace patch OK", flush=True)


def deploy(extra=()):
    """Pull the exact three images published for this checkout before replacing containers."""
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    registry = os.environ.get("QD_WORKSPACE_REGISTRY", "ghcr.io/yaho7").rstrip("/")
    tag = f"sha-{revision}"
    env = dict(os.environ, QD_WORKSPACE_REGISTRY=registry, QD_WORKSPACE_TAG=tag,
               BACKEND_IMAGE=f"{registry}/quantdinger-backend", BACKEND_TAG=tag)
    compose = ["docker", "compose", "-f", "docker-compose.ghcr.yml",
               "-f", "docker-compose.workspace.yml", "-f", "docker-compose.workspace.ghcr.yml"]
    run(sys.executable, "scripts/bootstrap_env.py")
    compose.extend(extra)
    run(*compose, "config", "--quiet", env=env)
    run(*compose, "pull", env=env)
    run(*compose, "up", "-d", "--no-build", "--pull", "never", env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="up", choices=["up", "check", "build", "deploy", "stop"])
    parser.add_argument("--vue-source", default=VUE, help="Local Git mirror or upstream clone URL")
    parser.add_argument("--check-vue", help="Trial revision for check only")
    parser.add_argument("--check-upstream", action="store_true", help="Trial backend merge in a temporary repository")
    parser.add_argument("--overlay", type=Path, help="Append a trusted local Compose file to this invocation")
    args = parser.parse_args()
    if args.overlay and not args.overlay.is_file():
        parser.error("--overlay requires a local Compose file")
    extra = ["-f", str(args.overlay.resolve())] if args.overlay else []
    compose = COMPOSE + extra
    if args.action != "check" and (args.check_vue or args.check_upstream):
        parser.error("Trial revisions are only supported with check")
    if args.action == "deploy":
        deploy(extra)
        return
    if args.action == "stop":
        run(*compose, "stop")
        return
    with tempfile.TemporaryDirectory(prefix="qd-workspace-") as tmp:
        dest = Path(tmp) / "vue"
        prepare(dest, args.vue_source, args.check_vue or (EXT / "vue.rev").read_text().strip())
        env = dict(os.environ, QD_WORKSPACE_WEB=str(dest))
        if args.action == "up":
            run(sys.executable, "scripts/bootstrap_env.py")
        else:
            env.setdefault("POSTGRES_PASSWORD", secrets.token_hex(18))
        run(*compose, "config", "--quiet", env=env)
        if args.action == "check":
            if args.check_upstream:
                preview = Path(tmp) / "preview.git"
                run("git", "clone", "-q", "--shared", "--bare", ROOT, preview)
                run("git", "fetch", "--no-tags", UPSTREAM, "refs/heads/main", cwd=preview)
                run("git", "merge-tree", "--write-tree", "HEAD", "FETCH_HEAD", cwd=preview)
                print("No textual conflicts with upstream main (committed files only).")
            return
        if args.action == "build":
            run(*compose, "build", "workspace", "frontend", env=env)
            return
        run(*compose, "up", "-d", "--build", env=env)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
