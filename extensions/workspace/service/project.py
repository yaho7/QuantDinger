"""All project filesystem operations run as the project's unprivileged UID."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

LIMIT = 512 * 1024


def run(*args):
    with tempfile.TemporaryFile() as log:
        result = subprocess.run(
            args,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        log.seek(0)
        output = log.read(LIMIT + 1)
        if result.returncode:
            raise ValueError(output[:4096].decode(errors="replace") or "command_failed")
        if len(output) > LIMIT:
            raise ValueError("too_large")
        return output.decode(errors="replace")


def git(*args):
    return run("git", "-c", "core.hooksPath=/dev/null", "-c", "color.ui=false", *args)


def status():
    if not Path(".git").is_dir():
        return {"branch": "", "changes": "", "head": ""}
    return {
        "branch": git("branch", "--show-current").strip(),
        "changes": git("status", "--short"),
        "head": git("rev-parse", "HEAD").strip() if git("branch", "--list") else "",
        "branches": git("branch", "--format=%(refname:short)").splitlines(),
    }


def edit(data):
    path = Path(data.get("path", ""))
    if (
        path.is_absolute()
        or any(p.startswith(".") for p in path.parts)
        or path.suffix != ".py"
        or not path.resolve().is_relative_to(Path.cwd())
    ):
        raise ValueError("invalid_path")
    if data["action"] == "revision":
        head = git("rev-parse", "HEAD").strip()
        return {"code": git("show", f"{head}:{path}"), "revision": head}
    with path.open("rb") if path.exists() else open(os.devnull, "rb") as f:
        content = f.read(LIMIT + 1)
    if len(content) > LIMIT:
        raise ValueError("too_large")
    version = hashlib.sha256(content).hexdigest() if path.exists() else ""
    if data["action"] == "read":
        if not version:
            raise ValueError("missing_file")
        return {"code": content.decode(), "version": version}
    if data.get("version", "") != version:
        raise ValueError("file_changed")
    code = data["code"].encode()
    if len(code) > LIMIT:
        raise ValueError("too_large")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(code)
    os.replace(f.name, path)
    return {"version": hashlib.sha256(code).hexdigest()}


def execute(data):
    action = data["action"]
    if action in ("read", "write", "revision"):
        return edit(data)
    if action == "init":
        git("init", "-b", "main")
    elif action in ("clone", "pull"):
        if action == "clone":
            if any(Path.cwd().iterdir()):
                raise ValueError("not_empty")
            git("init", "-b", data["default"])
            git("remote", "add", "origin", data["url"])
        elif git("remote", "get-url", "origin").strip() != data["url"]:
            raise ValueError("wrong_repository")
        if status()["changes"]:
            raise ValueError("dirty_worktree")
        git("fetch", "--no-tags", data["bundle"], "+refs/heads/*:refs/remotes/origin/*")
        branch = git("branch", "--show-current").strip()
        if not branch:
            raise ValueError("detached_head")
        remote = f"refs/remotes/origin/{branch}"
        git("merge", "--ff-only", remote)
        git("branch", "--set-upstream-to", remote)
    elif action == "diff":
        return {
            "output": git(
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "HEAD" if status()["head"] else "--cached",
            )
        }
    elif action == "commit":
        message = data["message"].strip()
        if not message or len(message) > 256:
            raise ValueError("invalid_message")
        git(
            "add",
            "-A",
            "--",
            ".",
            ":(exclude).venv",
            ":(exclude).env*",
            ":(exclude)**/__pycache__",
        )
        git(
            "-c",
            "user.name=QuantDinger",
            "-c",
            "user.email=workspace@localhost",
            "commit",
            "-m",
            message,
        )
    elif action in ("branch", "switch"):
        branch = data["branch"]
        git("check-ref-format", "--branch", branch)
        if status()["changes"]:
            raise ValueError("dirty_worktree")
        git("switch", "-c" if action == "branch" else "--", branch)
    elif action == "sync":
        if not Path("pyproject.toml").is_file():
            raise ValueError("missing_project")
        return {"output": run("uv", "sync", "--locked")}
    elif action != "status":
        raise ValueError("unknown_action")
    return status()


if __name__ == "__main__":
    try:
        print(json.dumps(execute(json.load(sys.stdin))))
    except (ValueError, KeyError, OSError, TypeError, AttributeError) as error:
        print(json.dumps({"error": str(error)[:4096]}))
