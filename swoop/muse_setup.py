"""Automated LOCAL Muse-agent setup: install muse-mcp, check login.

`swoop setup-muse` (or the Providers tab button) does everything
that can be automated so anyone can delegate to *their own* Muse
agent immediately -- no remote endpoint, no bearer token:

1. Find Python (and uv / git / npm when present).
2. Install the public muse-mcp (github.com/kleprevost/muse-mcp)
   into Swoop's own data dir, ~/.local/share/swoop/muse-mcp
   (a venv; skipped when already installed, `--update` re-runs
   the install to upgrade).
3. Check authentication with `muse-mcp doctor`. muse-mcp owns its
   auth: cookies exported from a logged-in Chrome session live in
   ~/.config/muse-cli/cookies.txt (0600). Swoop never reads,
   copies, or prints cookies or tokens; it only runs muse-mcp's
   own doctor and, later, talks MCP to it over stdio.
4. If not authenticated, return `needs_auth` with the exact user
   steps (log in at muse.ai in Chrome, agent-browser for the
   cookie export -- installed via `npm i -g agent-browser` here
   when npm is present -- then `muse-mcp auth export`), and stop.
   Nothing is written to Swoop's config in that case.
5. On success, write Swoop config: provider
   `muse-agent:<thread>` (an existing thread is preserved) and
   endpoint `stdio:<venv>/bin/muse-mcp`, then prove it with a
   real `muse_status` call over stdio.

Every subprocess has a timeout; everything reported is scrubbed.
Honest limit: muse-mcp talks to Muse's internal, unversioned
gateway API, which can change or break without notice; when auth
expires, re-run the export step and this setup again.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings, data_dir
from .providers import muse_agent_status
from .safety import scrub

MUSE_MCP_GIT_URL = "git+https://github.com/kleprevost/muse-mcp.git"

# Timeouts (seconds): first install downloads from GitHub + PyPI.
VENV_TIMEOUT_S = 180.0
INSTALL_TIMEOUT_S = 600.0
DOCTOR_TIMEOUT_S = 90.0
NPM_TIMEOUT_S = 300.0
PROBE_TIMEOUT_S = 30.0

_SECRET_RE = re.compile(
    r"(?i)\b(hatch_sess|cookie|set-cookie|token|authorization|"
    r"api[_-]?key|password)\b\s*[:=]\s*\S+")

# Doctor output fragments that mean "not authenticated" even when
# the exit code is 0 (defensive: doctor's exact wording is
# muse-mcp's, not ours).
_NOT_AUTHED_MARKERS = (
    "not authenticated", "not logged in", "auth error",
    "authentication failed", "authentication expired",
    "authentication required", "no cookies", "cookies not found",
    "cookies missing", "cookies expired", "cookie file not found",
    "unauthorized",
)


def _clean(text: str, limit: int = 500) -> str:
    """Scrubbed, capped subprocess output safe to show the user."""
    out = _SECRET_RE.sub(r"\1=***", scrub(text or "", []))
    out = out.strip()
    return out[-limit:] if len(out) > limit else out


@dataclass
class SetupResult:
    ok: bool
    needs_auth: bool = False
    message: str = ""
    endpoint: str = ""          # stdio:<venv>/bin/muse-mcp on success
    provider: str = ""          # muse-agent:<thread> on success
    install_dir: str = ""
    muse_mcp: str = ""          # path to the muse-mcp executable
    steps: list = field(default_factory=list)       # progress lines
    next_steps: list = field(default_factory=list)  # exact user steps


class _SetupError(RuntimeError):
    pass


def default_install_dir() -> Path:
    """~/.local/share/swoop/muse-mcp (XDG_DATA_HOME respected)."""
    return data_dir() / "muse-mcp"


def _venv_python(install_dir: Path) -> Path:
    return install_dir / "bin" / "python"


def _muse_mcp_exe(install_dir: Path) -> Path:
    return install_dir / "bin" / "muse-mcp"


def preserved_thread(settings: Settings,
                     thread: str | None = None) -> str:
    """Thread to keep: explicit arg, else the configured
    muse-agent thread, else "default" (the main chat)."""
    if thread and thread.strip():
        return thread.strip()
    provider = (settings.provider or "").strip()
    if provider.startswith("muse-agent:"):
        existing = provider.split(":", 1)[1].strip()
        if existing:
            return existing
    return "default"


def auth_next_steps(muse_mcp: str, agent_browser: str) -> list[str]:
    """Exact steps only the user can do. `agent_browser` is one of
    "present" | "installed" | "missing-npm" | "missing-no-npm" |
    "install-failed"."""
    steps = [
        "Open https://muse.ai in Chrome, log in, and keep a "
        "Muse tab open and focused in that Chrome session.",
    ]
    if agent_browser == "installed":
        steps.append(
            "agent-browser (needed once, to export the Chrome "
            "session) was just installed for you via npm.")
    elif agent_browser == "present":
        steps.append("agent-browser is already installed.")
    elif agent_browser == "missing-no-npm":
        steps.append(
            "Install Node.js/npm, then run: npm i -g agent-browser "
            "(needed once, to export the Chrome session).")
    else:  # missing-npm (not attempted) / install-failed
        steps.append(
            "Run: npm i -g agent-browser (needed once, to export "
            "the Chrome session).")
    steps += [
        f"Run: {muse_mcp} auth export",
        "Then run `swoop setup-muse` again (or click \"Set up Muse "
        "agent locally\" again) -- it will finish the setup and "
        "test the link.",
        "Your cookies stay in ~/.config/muse-cli/cookies.txt "
        "(mode 0600, managed by muse-mcp); Swoop never reads them. "
        "When the login expires, repeat the export step.",
    ]
    return steps


def setup_muse_agent(progress_cb=None, *, thread: str | None = None,
                     install_dir: Path | str | None = None,
                     settings: Settings | None = None,
                     update: bool = False,
                     runner=subprocess.run, which=shutil.which,
                     status_fn=None,
                     python_executable: str | None = None
                     ) -> SetupResult:
    """Install + authenticate-check + configure local muse-mcp.

    progress_cb(text) is called for each step (also collected in
    result.steps). Never raises for expected failures: they come
    back as ok=False with a plain message, or needs_auth=True with
    next_steps. `runner`/`which`/`status_fn` are injectable for
    tests; cookies are never read here."""
    steps: list[str] = []

    def progress(text: str) -> None:
        text = _clean(text)
        steps.append(text)
        if progress_cb is not None:
            try:
                progress_cb(text)
            except Exception:
                pass

    install_path = Path(install_dir) if install_dir \
        else default_install_dir()
    exe = _muse_mcp_exe(install_path)
    result = SetupResult(ok=False, install_dir=str(install_path),
                         muse_mcp=str(exe), steps=steps)

    def run(argv: list[str], timeout: float, what: str):
        try:
            return runner(argv, capture_output=True, text=True,
                          timeout=timeout)
        except subprocess.TimeoutExpired:
            raise _SetupError(
                f"{what} timed out after {int(timeout)}s; check "
                "your network connection and try again") from None
        except OSError as exc:
            raise _SetupError(
                f"could not run {what}: {_clean(str(exc), 200)}"
            ) from None

    def output_of(proc) -> str:
        return _clean(((proc.stdout or "") + "\n"
                       + (proc.stderr or "")).strip())

    try:
        # ---- 1. find python / uv --------------------------------
        python = python_executable or sys.executable or \
            which("python3") or which("python") or ""
        if not python:
            raise _SetupError(
                "no Python found; install Python 3.11+ and re-run "
                "`swoop setup-muse`")
        if python == sys.executable and sys.version_info < (3, 10):
            raise _SetupError(
                "muse-mcp needs Python 3.10+; this Swoop is running "
                f"on {sys.version.split()[0]}")
        uv = which("uv") or ""
        progress(f"Python: {python}"
                 + (f" · uv: {uv}" if uv else " · uv: not found "
                    "(using venv + pip)"))

        # ---- 2. install muse-mcp (skip when present) -----------
        already = os.access(exe, os.X_OK)
        if already and not update:
            progress(f"muse-mcp already installed at {exe} "
                     "(skipping install; `swoop setup-muse "
                     "--update` upgrades it)")
        else:
            if not which("git"):
                raise _SetupError(
                    "git is needed to install muse-mcp from GitHub; "
                    "install git (e.g. `sudo apt install git`) and "
                    "re-run `swoop setup-muse`")
            install_path.parent.mkdir(parents=True, exist_ok=True)
            venv_python = _venv_python(install_path)
            if not os.access(venv_python, os.X_OK):
                progress(f"Creating venv in {install_path} …")
                created = False
                if uv:
                    proc = run([uv, "venv", str(install_path)],
                               VENV_TIMEOUT_S, "uv venv")
                    created = proc.returncode == 0 and os.access(
                        venv_python, os.X_OK)
                    if not created:
                        progress("uv venv failed; falling back to "
                                 "python -m venv")
                if not created:
                    proc = run([python, "-m", "venv",
                                str(install_path)],
                               VENV_TIMEOUT_S, "python -m venv")
                    if proc.returncode != 0 or not os.access(
                            venv_python, os.X_OK):
                        detail = output_of(proc)
                        raise _SetupError(
                            "could not create a Python venv in "
                            f"{install_path}"
                            + (f": {detail}" if detail else "")
                            + " (on Debian/Ubuntu you may need the "
                            "python3-venv package, or install uv)")
            progress(("Upgrading" if already else "Installing")
                     + " muse-mcp from github.com/kleprevost/"
                       "muse-mcp (first install downloads; this "
                       "can take a minute) …")
            installed = False
            errors: list[str] = []
            if uv:
                argv = [uv, "pip", "install", "--python",
                        str(venv_python)]
                if update:
                    argv.append("--upgrade")
                argv.append(MUSE_MCP_GIT_URL)
                proc = run(argv, INSTALL_TIMEOUT_S, "uv pip install")
                installed = proc.returncode == 0
                if not installed:
                    errors.append(output_of(proc))
                    progress("uv pip install failed; falling back "
                             "to pip")
            if not installed:
                argv = [str(venv_python), "-m", "pip", "install"]
                if update:
                    argv.append("--upgrade")
                argv.append(MUSE_MCP_GIT_URL)
                proc = run(argv, INSTALL_TIMEOUT_S, "pip install")
                installed = proc.returncode == 0
                if not installed:
                    errors.append(output_of(proc))
            if not installed or not os.access(exe, os.X_OK):
                detail = next((e for e in reversed(errors) if e), "")
                raise _SetupError(
                    "installing muse-mcp failed"
                    + (f": {detail}" if detail else "")
                    + " (check your network connection and that "
                    "git is installed, then re-run "
                    "`swoop setup-muse`)")
            progress(f"muse-mcp installed: {exe}")

        # ---- 3. authentication check (muse-mcp owns the cookies) -
        progress("Checking Muse login with `muse-mcp doctor` …")
        proc = run([str(exe), "doctor"], DOCTOR_TIMEOUT_S,
                   "muse-mcp doctor")
        doctor_out = output_of(proc)
        low = doctor_out.lower()
        authed = proc.returncode == 0 and not any(
            marker in low for marker in _NOT_AUTHED_MARKERS)

        if not authed:
            # ---- 4. needs_auth: exact user steps, no config -----
            progress("Not authenticated yet -- one manual step is "
                     "needed (below). Nothing was changed in "
                     "Swoop's config.")
            if which("agent-browser"):
                browser_state = "present"
            elif which("npm"):
                progress("Installing agent-browser via npm (needed "
                         "once, to export your Chrome session) …")
                npm_proc = run([which("npm"), "i", "-g",
                                "agent-browser"],
                               NPM_TIMEOUT_S, "npm i -g agent-browser")
                if npm_proc.returncode == 0:
                    browser_state = "installed"
                    progress("agent-browser installed.")
                else:
                    browser_state = "install-failed"
                    progress("agent-browser install failed; the "
                             "steps below include the command to "
                             "run yourself.")
            else:
                browser_state = "missing-no-npm"
            result.needs_auth = True
            result.message = (
                "muse-mcp is installed locally, but your Muse "
                "login has not been exported yet.")
            result.next_steps = auth_next_steps(str(exe),
                                                browser_state)
            return result

        progress("Muse login OK (muse-mcp doctor passed).")

        # ---- 5. write config (thread preserved) + link test -----
        settings = settings if settings is not None \
            else Settings.load()
        chosen_thread = preserved_thread(settings, thread)
        endpoint = f"stdio:{exe}"
        settings.provider = f"muse-agent:{chosen_thread}"
        if not isinstance(settings.provider_base_urls, dict):
            settings.provider_base_urls = {}
        settings.provider_base_urls["muse-agent"] = endpoint
        settings.save()
        # Current process too (GUI link checks / CLI runs).
        os.environ["SWOOP_MUSE_AGENT_BASE_URL"] = endpoint
        result.endpoint = endpoint
        result.provider = settings.provider
        progress(f"Saved provider {settings.provider} with local "
                 f"endpoint {endpoint} (no token needed).")

        progress("Testing the link (muse_status over stdio) …")
        try:
            detail = (status_fn or muse_agent_status)(endpoint, "")
        except Exception as exc:
            detail_text = _clean(str(exc), 300)
            authish = any(marker in detail_text.lower()
                          for marker in _NOT_AUTHED_MARKERS)
            result.needs_auth = authish
            result.message = (
                "Local muse-mcp is installed and configured "
                f"({settings.provider}, {endpoint}), but the "
                f"muse_status link test failed: {detail_text}")
            if authish:
                result.next_steps = auth_next_steps(
                    str(exe),
                    "present" if which("agent-browser")
                    else "missing-no-npm" if not which("npm")
                    else "missing-npm")
            return result
        progress(f"Link test passed: {_clean(detail, 200)}")
        result.ok = True
        result.message = (
            f"Muse agent is ready locally: {settings.provider} "
            f"via {endpoint}. No endpoint or token of anyone "
            "else's is involved.")
        return result
    except _SetupError as exc:
        result.message = _clean(str(exc))
        progress(result.message)
        return result
