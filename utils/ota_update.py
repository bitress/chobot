"""OTA update shared by Discord /update and the Flask /dashboard/api/update endpoint.

Pulls the latest code with git, installs requirements.txt into the project's .venv (as if
`.venv/Scripts/activate` had been run), and asks main() to restart the process. main() does
the os.execv() itself, into the .venv's Python, from the main thread once every service has
shut down.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

logger = logging.getLogger("OTAUpdate")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GIT_PULL_TIMEOUT_SECONDS = 30
PIP_INSTALL_TIMEOUT_SECONDS = 900
VENV_DIR = PROJECT_ROOT / ".venv"
REQUIREMENTS_FILE = PROJECT_ROOT / "requirements.txt"
# Written when pip couldn't finish while the bot was running (Windows locks loaded .pyd
# files); main.py runs the install again at startup, before those packages are imported.
PENDING_REQUIREMENTS_MARKER = PROJECT_ROOT / ".pending_requirements"


def venv_python() -> str | None:
    """The project's .venv Python (.venv/Scripts/python.exe on Windows, .venv/bin/python elsewhere)."""
    for candidate in (VENV_DIR / "Scripts" / "python.exe", VENV_DIR / "bin" / "python"):
        if candidate.is_file():
            return str(candidate)
    return None


def venv_env() -> dict[str, str]:
    """The environment `.venv/Scripts/activate` sets up: VIRTUAL_ENV, its scripts dir first on PATH,
    no PYTHONHOME. Falls back to the current environment when there is no .venv."""
    env = {**os.environ}
    py = venv_python()
    if not py:
        return env
    scripts = str(Path(py).parent)
    env["VIRTUAL_ENV"] = str(VENV_DIR)
    env["PATH"] = scripts + os.pathsep + env.get("PATH", "")
    env.pop("PYTHONHOME", None)
    return env


def restart_executable() -> str:
    """What main() re-execs into after an update: the .venv Python when there is one."""
    return venv_python() or sys.executable


def run_pip_install() -> dict:
    """`pip install -r requirements.txt` with the .venv's Python, if requirements.txt exists.

    Returns {ok, skipped, changed, installed, output, error}. `changed` is True when pip
    installed or upgraded something (a restart is needed to load it).
    """
    if not REQUIREMENTS_FILE.is_file():
        return {"ok": True, "skipped": True, "changed": False, "installed": [], "output": "",
                "error": None, "python": None}
    py = restart_executable()
    try:
        result = subprocess.run(
            [py, "-m", "pip", "install", "-r", str(REQUIREMENTS_FILE),
             "--disable-pip-version-check", "--no-input", "--progress-bar", "off"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PIP_INSTALL_TIMEOUT_SECONDS,
            cwd=str(PROJECT_ROOT),
            env=venv_env(),
        )
    except Exception as exc:
        logger.exception("[OTA] pip install failed: %s", exc)
        return {"ok": False, "skipped": False, "changed": False, "installed": [], "output": "",
                "error": str(exc), "python": py}

    lines = [ln for ln in (result.stdout + "\n" + result.stderr).splitlines()
             if ln.strip() and "Ignoring invalid distribution" not in ln]
    installed: list[str] = []
    for ln in lines:
        m = re.match(r"\s*Successfully installed (.+)", ln)
        if m:
            installed.extend(m.group(1).split())
    ok = result.returncode == 0
    # Keep what matters: what got installed, or the error lines; not every "Requirement already satisfied"
    useful = [ln for ln in lines if not ln.lstrip().startswith(("Requirement already satisfied", "Using cached"))]
    return {
        "ok": ok,
        "skipped": False,
        "changed": bool(installed),
        "installed": installed,
        "output": "\n".join(useful[-40:]) or ("All requirements already satisfied." if ok else "No output."),
        "error": None if ok else f"pip install exited with code {result.returncode}",
        "python": py,
    }


def mark_requirements_pending() -> None:
    """Ask the next startup to run the requirements install before importing packages."""
    try:
        PENDING_REQUIREMENTS_MARKER.write_text("pip install -r requirements.txt\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("[OTA] Could not write %s: %s", PENDING_REQUIREMENTS_MARKER, exc)


def _git(git_bin: str, *args: str) -> str:
    try:
        r = subprocess.run([git_bin, *args], capture_output=True, text=True, timeout=GIT_PULL_TIMEOUT_SECONDS,
                           cwd=str(PROJECT_ROOT), env={**os.environ, "LANG": "C", "LC_ALL": "C"})
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""

# Only these Discord users may run an update (Discord command or website), regardless of roles.
UPDATE_ALLOWED_USER_IDS = frozenset({712983261684432897, 660198924946243609})

_update_lock = threading.Lock()
_restart_requested = threading.Event()
_stop_hook: Callable[[], None] | None = None


def is_update_allowed_user(user_id) -> bool:
    try:
        return int(str(user_id or "").strip()) in UPDATE_ALLOWED_USER_IDS
    except ValueError:
        return False


def find_git_executable() -> str | None:
    """Find git executable from PATH or common installation paths."""
    git_cmd = shutil.which("git")
    if git_cmd:
        return git_cmd

    candidates = [
        # Linux / Unix
        "/usr/bin/git",
        "/usr/local/bin/git",
        "/bin/git",
        # Windows
        r"C:\Program Files\Git\cmd\git.exe",
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files (x86)\Git\cmd\git.exe",
        r"C:\Program Files (x86)\Git\bin\git.exe",
        os.path.expanduser(r"~\AppData\Local\Programs\Git\cmd\git.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c) and (os.name == "nt" or os.access(c, os.X_OK)):
            return c
    return None


def run_git_pull() -> dict:
    """Run `git pull` in the project root.

    Returns {ok, updated, returncode, output, error, commits, requirements_changed, migrations_changed}.
    `updated` is True only when new code was pulled (so a restart is worth doing);
    `commits` lists the pulled commits as "abc1234 subject". Concurrent calls are refused.
    """
    if not _update_lock.acquire(blocking=False):
        return {"ok": False, "updated": False, "returncode": None, "output": "",
                "error": "Another update is already running."}
    try:
        git_bin = find_git_executable()
        if not git_bin:
            return {"ok": False, "updated": False, "returncode": None, "output": "",
                    "error": "Git executable not found on the server."}
        before = _git(git_bin, "rev-parse", "HEAD")
        try:
            result = subprocess.run(
                [git_bin, "pull"],
                capture_output=True,
                text=True,
                timeout=GIT_PULL_TIMEOUT_SECONDS,
                cwd=str(PROJECT_ROOT),
                # Force English output so "Already up to date" can be detected.
                env={**os.environ, "LANG": "C", "LC_ALL": "C"},
            )
        except Exception as exc:
            logger.exception("[OTA] git pull failed: %s", exc)
            return {"ok": False, "updated": False, "returncode": None, "output": "", "error": str(exc)}

        output = result.stdout.strip() or result.stderr.strip() or "No output."
        ok = result.returncode == 0
        after = _git(git_bin, "rev-parse", "HEAD") if ok else before
        updated = ok and "already up to date" not in output.lower()
        commits: list[str] = []
        requirements_changed = migrations_changed = False
        if updated and before and after and before != after:
            commits = [ln for ln in _git(git_bin, "log", "--oneline", "--no-decorate", f"{before}..{after}").splitlines() if ln]
            changed_files = _git(git_bin, "diff", "--name-only", before, after).splitlines()
            requirements_changed = REQUIREMENTS_FILE.name in changed_files
            # New migrations run on the next start: the only updates that change the database
            migrations_changed = any(f.startswith("migrations/versions/") for f in changed_files)
        return {
            "ok": ok,
            "updated": updated,
            "returncode": result.returncode,
            "output": output,
            "error": None if ok else f"git pull exited with code {result.returncode}",
            "commits": commits,
            "requirements_changed": requirements_changed,
            "migrations_changed": migrations_changed,
        }
    finally:
        _update_lock.release()


def current_version() -> dict:
    """The commit this process's checkout is on: {ok, branch, sha, short, subject, committed_at}."""
    git_bin = find_git_executable()
    if not git_bin:
        return {"ok": False, "error": "Git executable not found on the server."}
    line = _git(git_bin, "log", "-1", "--format=%H%x1f%h%x1f%s%x1f%cI")
    parts = line.split("\x1f")
    if len(parts) != 4:
        return {"ok": False, "error": "Could not read the current commit."}
    sha, short, subject, committed_at = parts
    return {"ok": True, "branch": _git(git_bin, "rev-parse", "--abbrev-ref", "HEAD") or None,
            "sha": sha, "short": short, "subject": subject, "committed_at": committed_at}


def check_for_updates() -> dict:
    """`git fetch`, then list the upstream commits an update would pull. Changes no files.

    Returns {ok, behind, ahead, commits, upstream, error}. Refused while an update runs.
    """
    if not _update_lock.acquire(blocking=False):
        return {"ok": False, "error": "An update is running. Try again when it finishes."}
    try:
        git_bin = find_git_executable()
        if not git_bin:
            return {"ok": False, "error": "Git executable not found on the server."}
        try:
            r = subprocess.run([git_bin, "fetch", "--quiet"], capture_output=True, text=True,
                               timeout=GIT_PULL_TIMEOUT_SECONDS, cwd=str(PROJECT_ROOT),
                               env={**os.environ, "LANG": "C", "LC_ALL": "C"})
        except Exception as exc:
            return {"ok": False, "error": f"git fetch failed: {exc}"}
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr.strip() or f"git fetch exited with code {r.returncode}")[:500]}
        upstream = _git(git_bin, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if not upstream:
            return {"ok": False, "error": "This branch has no upstream to update from."}
        counts = _git(git_bin, "rev-list", "--left-right", "--count", "HEAD...@{u}").split()
        ahead, behind = (int(counts[0]), int(counts[1])) if len(counts) == 2 else (0, 0)
        commits = [ln for ln in _git(git_bin, "log", "--oneline", "--no-decorate", "-n", "50", "HEAD..@{u}").splitlines() if ln]
        return {"ok": True, "upstream": upstream, "behind": behind, "ahead": ahead, "commits": commits, "error": None}
    finally:
        _update_lock.release()


def restart_supported() -> bool:
    """Whether main() registered a stop hook, i.e. request_restart() can actually restart."""
    return _stop_hook is not None


_pip_lock = threading.Lock()


def run_update(progress: Callable[[str], None] | None = None) -> dict:
    """git pull, then install requirements.txt into the .venv. Blocking.

    Returns {pull, pip, restart_needed, pip_pending}. A restart is needed when code was
    pulled or pip installed something. When pip fails while the bot runs (on Windows a
    loaded package can't be replaced), the install is retried at the next startup.
    """
    say = progress or (lambda _msg: None)
    say("git pull")
    pull = run_git_pull()
    if not pull["ok"]:
        return {"pull": pull, "pip": None, "restart_needed": False, "pip_pending": False}
    say("pip install")
    if not _pip_lock.acquire(blocking=False):
        pip = {"ok": False, "skipped": False, "changed": False, "installed": [], "output": "",
               "error": "Another requirements install is already running.", "python": None}
    else:
        try:
            pip = run_pip_install()
        finally:
            _pip_lock.release()
    pip_pending = False
    if not pip["ok"] and not pip.get("skipped"):
        mark_requirements_pending()
        pip_pending = True
    restart_needed = bool(pull["updated"] or pip["changed"] or pip_pending)
    logger.info("[OTA] Update: pulled=%s commits=%d pip_ok=%s installed=%d pending=%s restart=%s",
                pull["updated"], len(pull.get("commits") or []), pip["ok"], len(pip["installed"]),
                pip_pending, restart_needed)
    return {"pull": pull, "pip": pip, "restart_needed": restart_needed, "pip_pending": pip_pending}


def set_stop_hook(hook: Callable[[], None]) -> None:
    """main() registers how to shut every service down (sets its STOP_EVENT)."""
    global _stop_hook
    _stop_hook = hook


def request_restart(delay_seconds: float = 0.0) -> bool:
    """Ask main() to shut down and re-exec the process. False if main() never registered."""
    if _stop_hook is None:
        logger.warning("[OTA] Restart requested but no stop hook is registered; not restarting.")
        return False
    _restart_requested.set()

    def _stop():
        logger.info("[OTA] Shutting services down for restart...")
        _stop_hook()

    if delay_seconds > 0:
        timer = threading.Timer(delay_seconds, _stop)
        timer.daemon = True
        timer.start()
    else:
        _stop()
    return True


def restart_was_requested() -> bool:
    return _restart_requested.is_set()


# ---- Restarting every ChoBot process -------------------------------------------------------
# A server may run ChoBot as several processes from this checkout (e.g. `main.py flask` and
# `main.py discord`). An update pulls code for all of them but restarts only the process it ran
# in, so the others kept serving old code. Whoever restarts for an update touches this file;
# every process watches it and restarts too.
RESTART_MARKER = PROJECT_ROOT / ".restart_all"
RESTART_WATCH_SECONDS = 15


def _marker_mtime() -> float:
    try:
        return RESTART_MARKER.stat().st_mtime
    except OSError:
        return 0.0


def announce_restart() -> None:
    """Tell every ChoBot process running from this checkout to restart (see start_restart_watcher)."""
    try:
        RESTART_MARKER.write_text(f"{time.time()}\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("[OTA] Could not tell the other ChoBot processes to restart: %s", exc)


def start_restart_watcher(stop_event: threading.Event) -> None:
    """Restart this process when another one announces a restart after an update."""
    seen = _marker_mtime()

    def _watch():
        while not stop_event.wait(RESTART_WATCH_SECONDS):
            if _marker_mtime() > seen and not _restart_requested.is_set():
                logger.info("[OTA] Another ChoBot process restarted for an update: restarting this one too.")
                request_restart()
                return

    threading.Thread(target=_watch, name="restart-watcher", daemon=True).start()
