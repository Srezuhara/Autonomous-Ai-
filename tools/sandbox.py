"""
tools/sandbox.py — the one door through which generated code is executed
========================================================================

Phase 25 (ROADMAP_TO_LAUNCH.md). Every place the platform runs something the
LLM wrote — the runtime/CLI/package probes, the generated test suite, the
Debugger's import check, the Tester's pytest and vitest runs, the frontend
debugger's `npm install` (lifecycle scripts are code too) — goes through
`run()` here, and nowhere else calls `subprocess` on a generated project.

Why a seam at all
-----------------
Before this module, nine call sites in six files each built the child's
environment their own way, and every one of them handed generated code the
platform's ENTIRE environment: `.env` is loaded into `os.environ` at import
time, so each probe of a generated app could read all eight operator Groq keys
with `os.environ`. `runtime_smoke` did not even pass `env=` — the child simply
inherited everything. And `generated_tests` used `env.setdefault(
"DATABASE_URL", ":memory:")`, which means a platform pointed at Postgres would
have handed a generated test suite the production database URL.

Two backends, one interface — `SANDBOX_BACKEND=local|docker`
------------------------------------------------------------
Both apply the environment rules:

  * The child gets an ALLOWLISTED environment: what an interpreter, npm and
    pip need to find programs, temp space, caches and the network — and
    nothing else. Anything the platform itself added (keys, URLs, config) is
    absent unless a caller passes it in `env_extra` deliberately.
  * A secret already present in the platform's environment can never be
    forwarded, even deliberately: `env_extra` values are checked against every
    secret-shaped variable the platform holds, and `run()` refuses.
  * Callers cannot pass `env=` at all, so a later edit cannot quietly go back
    to `dict(os.environ)`.

`local` (an explicit opt-out, `SANDBOX_BACKEND=local`) stops there. It does
NOT isolate the filesystem, network or resources: generated code still runs
as the platform's user, can read any file the platform can (`.env`
included), and can open sockets. A public deployment must refuse to start on
it (Phase 34).

`docker` — THE DEFAULT since 2026-09-12 — runs every call in a throwaway
container of `aiautonomous-sandbox`
(docker/sandbox/Dockerfile):

  * no network unless the caller asks for it (`network=True`, which only
    package installs do); no capabilities; no privilege escalation; a
    read-only root filesystem with a small /tmp; memory, CPU and process
    limits; killed, not just abandoned, when the timeout expires;
  * only what the call references is mounted — that build's own folder, and
    the specific temp directory or file the harness made for it. Never the
    repository, never `.env`, never another build, never a whole temp root;
  * each build gets its OWN Python environment (a Docker volume), installed
    from its own requirements.txt, and a package the Debugger installs
    mid-build lands there — not in the platform's venv, where one build's
    installs used to decide whether the next build's imports passed.

Host paths are rewritten on the way in. On Windows the container cannot use
`C:\\...`, so each mount gets a container path under /work and every
occurrence in the arguments, the working directory and PYTHONPATH is
translated — including inside `python -c` source, which is where the Debugger's
import check carries its paths. On a POSIX host mounts keep their own path and
nothing needs rewriting.

Deterministic, no LLM, no tokens.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping, Sequence

# Inherited from the platform's environment ONLY if named here. Everything
# else — above all anything `.env` put there — is absent in the child.
_INHERITED = frozenset({
    # Finding programs, and the OS itself. Windows needs SYSTEMROOT for the
    # socket and random modules; without it a generated FastAPI app cannot
    # even bind its test client.
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "OS",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    # Temp space, the home directory, and where pip and npm keep their caches.
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "ALLUSERSPROFILE", "PUBLIC",
    "PROCESSOR_LEVEL", "PROCESSOR_REVISION",
    # Who is running. `getpass.getuser()` reads these and, on Windows, falls
    # back to `import pwd` — which does not exist there. Without USERNAME,
    # `from transformers import ...` died inside the sandbox, so a build whose
    # real defect was a missing function was reported as a transformers
    # import failure: right verdict, wrong finding, wrong repair target.
    # Found by the corpus diff on 2026-09-12.
    "USERNAME", "USER", "LOGNAME", "USERDOMAIN", "COMPUTERNAME",
    # Locale and time.
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ",
    # Egress for package installs, and the CA bundle it trusts.
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
})

# Variable NAMES whose values are treated as secrets for the leak check.
_SECRET_NAME = re.compile(
    r"KEY|SECRET|TOKEN|PASSW|CREDENTIAL|DSN|DATABASE_URL|COOKIE|SESSION|AUTH",
    re.IGNORECASE,
)

# Shorter values are too likely to occur by accident ("1", "true", "groq").
_MIN_SECRET_LEN = 8


class SandboxLeakError(RuntimeError):
    """A caller tried to hand a platform secret to generated code."""


def _secret_values(source: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value for name, value in source.items()
        if _SECRET_NAME.search(name) and len(value or "") >= _MIN_SECRET_LEN
    }


def child_env(
    env_extra: Mapping[str, str] | None = None,
    *,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """
    The complete environment a child process receives.

    `source` is the platform's environment (defaults to `os.environ`); only the
    allowlisted names are copied from it. `env_extra` is what the caller adds on
    purpose — PYTHONPATH, PYTHONIOENCODING, a throwaway DATABASE_URL.

    Raises SandboxLeakError if any `env_extra` value contains a secret the
    platform holds, whatever name it is passed under.
    """
    source = os.environ if source is None else source
    env = {k: v for k, v in source.items() if k in _INHERITED}

    secrets = _secret_values(source)
    # Phase 29: the build owner's own Groq key is a secret too, and it is in
    # memory, not in the environment this check reads.
    try:
        import llm_client
        ctx = llm_client.current_key_context()
        if ctx is not None and ctx.key:
            secrets["the build owner's Groq key"] = ctx.key
    except Exception:
        pass
    for name, value in (env_extra or {}).items():
        value = str(value)
        for secret_name, secret in secrets.items():
            if secret in value:
                raise SandboxLeakError(
                    f"refusing to pass {name} to generated code: its value "
                    f"contains the platform's {secret_name}"
                )
        env[name] = value
    return env


class SandboxError(RuntimeError):
    """The sandbox itself could not run the command — not the program failing."""


#: The default since 2026-09-12. `local` is an explicit opt-out for development
#: on a machine without Docker — and it isolates nothing, so it is logged.
DEFAULT_BACKEND = "docker"


# ── Host processes for the operator's hand-checks ────────────────────────────
#
# `tools/handchecks/*` start a generated app ON THE HOST and use it the way a
# person would, which a network-less container cannot offer. They used to call
# `subprocess.Popen` with `dict(os.environ)`, so the generated app ran with the
# operator's Groq keys and passwords in its environment, on fixed ports, with a
# stdout PIPE nobody drained (a chatty app blocks on a full pipe), and with no
# cleanup when the script raised (an orphaned uvicorn holding the port, which
# is how a later check once interviewed the WRONG build).

def free_port() -> int:
    """A port nothing is listening on, from the OS, never a fixed number."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HostProcess:
    """A long-running generated app on the host, with a scrubbed environment."""

    def __init__(self, args: Sequence[str], *, cwd: str | os.PathLike,
                 env_extra: Mapping[str, str] | None = None) -> None:
        # The environment is refused BEFORE the log exists: a SandboxLeakError
        # raised after it left an empty handcheck_*.log in the temp dir
        # (leak_census, 2026-09-28).
        env = child_env(env_extra)
        self._log = tempfile.NamedTemporaryFile(
            prefix="handcheck_", suffix=".log", delete=False)
        kwargs: dict = {}
        if _IS_WINDOWS:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(
                list(args), cwd=str(cwd), stdout=self._log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, env=env, **kwargs)
        except BaseException:
            self._log.close()
            Path(self._log.name).unlink(missing_ok=True)
            raise
        import atexit
        atexit.register(self.stop)

    def poll(self):
        return self.proc.poll()

    def output(self, tail: int = 4000) -> str:
        try:
            self._log.flush()
            return Path(self._log.name).read_text(encoding="utf-8", errors="replace")[-tail:]
        except Exception:
            return ""

    def stop(self) -> None:
        """Kill the process AND its children (uvicorn's reloader, streamlit)."""
        if self.proc.poll() is None:
            try:
                if _IS_WINDOWS:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                                   capture_output=True, timeout=30)
                else:
                    import signal
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except Exception:
                pass
            try:
                self.proc.kill()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=10)
            except Exception:
                pass

    def close(self) -> None:
        self.stop()
        try:
            self._log.close()
            os.unlink(self._log.name)
        except Exception:
            pass

    def __enter__(self) -> "HostProcess":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def host_process(args: Sequence[str], *, cwd: str | os.PathLike,
                 env_extra: Mapping[str, str] | None = None) -> HostProcess:
    """Start a generated app on the host for a hand-check. See `HostProcess`."""
    return HostProcess(args, cwd=cwd, env_extra=env_extra)


def backend() -> str:
    """Which backend runs generated code. Read per call, so tests can switch."""
    name = os.getenv("SANDBOX_BACKEND", DEFAULT_BACKEND).strip().lower() or DEFAULT_BACKEND
    if name not in ("local", "docker"):
        raise SandboxError(f"unknown SANDBOX_BACKEND={name!r} (local | docker)")
    return name


def preflight() -> str:
    """
    Check the sandbox can run BEFORE anything depends on it, and say what it is.

    The server and the CLI call this at startup. On the docker backend an
    unreachable engine or unbuildable image raises SandboxError there — the
    alternative is a server that starts, accepts a build, and fails it at the
    first import check, which reads as the build being broken.
    """
    name = backend()
    if name == "docker":
        ensure_image()
        rt = _runtime_args()                # raises if a configured runtime is missing
        under = f", runtime {rt[1]}" if rt else ", runtime runc (Docker's default)"
        return f"docker ({IMAGE}{under}) — generated code runs isolated in containers"
    return ("local — generated code runs on this machine with NO filesystem, "
            "network or resource isolation (development only; unset "
            "SANDBOX_BACKEND to use docker)")


def run(
    args: str | Sequence[str],
    *,
    timeout: float,
    cwd: str | os.PathLike | None = None,
    env_extra: Mapping[str, str] | None = None,
    shell: bool = False,
    network: bool = False,
    project: str | os.PathLike | None = None,
    image: str | None = None,
    **kwargs,
) -> subprocess.CompletedProcess:
    """
    `subprocess.run` for generated code, with the environment decided here.

    Accepts the usual `capture_output`, `text`, `encoding`, `errors` and
    `stdin` keywords and passes them through. `env` is refused: the whole point
    is that no call site builds its own. `timeout` is required, because a
    generated program that never exits must not hold a build forever.
    Raises `subprocess.TimeoutExpired` exactly as `subprocess.run` does, so
    existing handlers keep working.

    `network` and `project` matter to the docker backend only:
      * network — give this call network access. Package installs need it;
        nothing that RUNS generated code does.
      * project — the build this call belongs to, when no path in the call
        says so (a temp copy of the project, a `pip install <name>`). It picks
        which per-build Python environment the call uses.
      * image — a different sandbox image for this call. Phase 27.7: a React
        build is verified in `aiautonomous-sandbox-web:1`, which carries a
        browser and is 1.51 GB, and every other build keeps the 425 MB
        default. The image is built on first use, like the default one.
    """
    if "env" in kwargs:
        raise TypeError(
            "sandbox.run() builds the child environment itself; pass the "
            "variables you mean to add as env_extra"
        )
    env = child_env(env_extra)          # the leak check applies to BOTH backends
    if backend() == "docker":
        return _docker_run(
            args, timeout=timeout, cwd=cwd, env_extra=dict(env_extra or {}),
            shell=shell, network=network, project=project, image=image,
            **kwargs,
        )
    return subprocess.run(
        args,
        shell=shell,
        cwd=None if cwd is None else str(cwd),
        timeout=timeout,
        env=env,
        **kwargs,
    )


# ══ Docker backend ═══════════════════════════════════════════════════════════

import hashlib    # noqa: E402
import json       # noqa: E402
import logging    # noqa: E402
import sys        # noqa: E402
import tempfile   # noqa: E402
import threading  # noqa: E402
import uuid       # noqa: E402
from pathlib import Path  # noqa: E402

logger = logging.getLogger(__name__)

IMAGE = os.getenv("SANDBOX_IMAGE", "aiautonomous-sandbox:1")
#: Phase 27.7: the image with a browser, for React builds only.
WEB_IMAGE = os.getenv("SANDBOX_WEB_IMAGE", "aiautonomous-sandbox-web:1")
_REPO_ROOT = Path(__file__).resolve().parent.parent
_DOCKERFILE_DIR = _REPO_ROOT / "docker" / "sandbox"
_LABEL = "aiautonomous.sandbox=1"
_IS_WINDOWS = os.name == "nt"
_ENV_PYTHON = "/env/venv/bin/python"
_BASE_PYTHON = "/usr/bin/python3"
_ENV_PATH = "/env/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# An absolute Windows path, up to the first character that cannot be in one
# here: whitespace, a quote, or the ; that separates PYTHONPATH entries.
_WIN_PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|*?;,]*")

_image_ready = False
_image_lock = threading.Lock()
_env_ready: dict[str, str] = {}
_env_locks: dict[str, threading.Lock] = {}
_env_locks_guard = threading.Lock()

# ── The OCI runtime (security review 2026-12-15, F5 phase 1) ──────────────────
# Every sandbox container already drops all capabilities, cannot gain
# privileges, has a read-only root and no network unless it installs packages.
# What is left is the kernel itself: generated code talks to the HOST's kernel,
# so one kernel or runc bug is root on the server. `SANDBOX_RUNTIME=runsc`
# (gVisor) puts a user-space kernel between them. Unset, every `docker run` is
# exactly what it was. Set, it is FAIL-CLOSED: if the engine does not have the
# runtime, nothing runs (SandboxError, which every verifier reports as
# not_run), never a silent fall-back to runc.
_RUNTIME_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_runtime_ready = ""
_runtime_lock = threading.Lock()


def runtime() -> str:
    """The configured runtime name, '' for Docker's default. Read per call."""
    name = os.getenv("SANDBOX_RUNTIME", "").strip()
    if name and not _RUNTIME_NAME.fullmatch(name):
        raise SandboxError(f"SANDBOX_RUNTIME={name!r} is not a runtime name")
    return name


def _runtime_args() -> list[str]:
    """`["--runtime", name]` for EVERY sandbox `docker run`, or `[]` when unset."""
    global _runtime_ready
    name = runtime()
    if not name:
        return []
    with _runtime_lock:
        if _runtime_ready != name:
            try:
                probe = _docker(["info", "--format", "{{json .Runtimes}}"], timeout=30)
                known = json.loads(probe.stdout or "{}") if probe.returncode == 0 else {}
            except (OSError, ValueError, subprocess.SubprocessError):
                known = {}
            if not isinstance(known, dict) or name not in known:
                raise SandboxError(
                    f"SANDBOX_RUNTIME={name}, but the Docker engine has no such "
                    f"runtime (it has: {', '.join(sorted(known)) or 'unknown'}); "
                    "refusing to run generated code without it")
            _runtime_ready = name           # only a SUCCESS is remembered
            logger.info(f"🛡️  Sandbox containers run under the {name!r} runtime")
    return ["--runtime", name]


def _limits() -> list[str]:
    memory = os.getenv("SANDBOX_MEMORY", "2g")
    return [
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--tmpfs", "/tmp:rw,exec,size=512m",
        "--pids-limit", os.getenv("SANDBOX_PIDS", "256"),
        "--memory", memory, "--memory-swap", memory,
        "--cpus", os.getenv("SANDBOX_CPUS", "2"),
    ]


def _docker(args: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    """The docker CLI itself — platform code, so it keeps the platform's env."""
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


#: Where each image's Dockerfile lives, for the ones this project builds.
_IMAGE_DIRS = {}


def image_dir(image: str) -> Path:
    """The Dockerfile directory for an image this project builds."""
    if image == WEB_IMAGE:
        return Path(__file__).resolve().parent.parent / "docker" / "sandbox-web"
    return _DOCKERFILE_DIR


def ensure_image(image: str | None = None) -> None:
    """The engine is reachable and the sandbox image exists (built if not)."""
    global _image_ready
    image = image or IMAGE
    with _image_lock:
        if _image_ready and image == IMAGE:
            return
        try:
            probe = _docker(["version", "--format", "{{.Server.Version}}"], timeout=30)
        except FileNotFoundError:
            raise SandboxError(
                "SANDBOX_BACKEND=docker, but the docker CLI is not installed") from None
        if probe.returncode != 0:
            # Never fall back to `local` silently: that would run generated code
            # unisolated on a deployment that believes it is isolated.
            raise SandboxError(
                "SANDBOX_BACKEND=docker, but the Docker engine is not reachable: "
                + (probe.stderr or probe.stdout).strip()[:300]
            )
        if _docker(["image", "inspect", IMAGE], timeout=30).returncode != 0:
            logger.info(f"🐳 Building sandbox image {IMAGE} from {_DOCKERFILE_DIR} …")
            built = _docker(["build", "-t", IMAGE, str(_DOCKERFILE_DIR)], timeout=1800)
            if built.returncode != 0:
                raise SandboxError(f"could not build {IMAGE}: {built.stderr[-600:]}")
        _image_ready = True

        # A second image (27.7: the browser one, 1.51 GB). AFTER the default,
        # which it is built FROM, and only when a call asks for it: a build
        # that never verifies React must not pay for a browser.
        if image != IMAGE:
            if _docker(["image", "inspect", image], timeout=30).returncode != 0:
                logger.info(f"🐳 Building sandbox image {image} from "
                            f"{image_dir(image)} … (this one carries a browser)")
                built = _docker(["build", "-t", image, str(image_dir(image))],
                                timeout=3600)
                if built.returncode != 0:
                    raise SandboxError(
                        f"could not build {image}: {built.stderr[-600:]}")


# ── Paths ─────────────────────────────────────────────────────────────────────

def _output_dir() -> Path:
    try:
        import config
        return Path(config.OUTPUT_DIR).resolve()
    except Exception:
        return (_REPO_ROOT / "generated_projects").resolve()


def _key(path: str) -> str:
    """A path as a comparison key: forward slashes, no trailing slash."""
    k = str(path).replace("\\", "/").rstrip("/")
    return k.lower() if _IS_WINDOWS else k


def _inside(child: Path, parent: Path) -> bool:
    c, p = _key(str(child)), _key(str(parent))
    return c == p or c.startswith(p + "/")


class _Plan:
    """What to mount for one call, and how host paths read inside it."""

    def __init__(self) -> None:
        self.mounts: list[tuple[Path, str, bool]] = []   # host, container, readonly
        self.table: list[tuple[str, str]] = []           # host key -> container
        self.projects: list[Path] = []

    def map(self, host: Path, container: str) -> None:
        self.table.append((_key(str(host)), container))
        self.table.sort(key=lambda kv: -len(kv[0]))

    def container_for(self, host: str) -> str | None:
        fwd = str(host).replace("\\", "/").rstrip("/")
        k = _key(host)
        for hk, cont in self.table:
            if k == hk or k.startswith(hk + "/"):
                return cont + fwd[len(hk):]
        return None

    def translate(self, text: str) -> str:
        if not _IS_WINDOWS:
            return text                      # POSIX: mounts keep their own paths
        return _WIN_PATH.sub(lambda m: self.container_for(m.group(0)) or m.group(0), text)


def _container_path(host: Path, windows_target: str) -> str:
    return windows_target if _IS_WINDOWS else str(host)


def _candidates(strings: list[str]) -> list[Path]:
    found: list[Path] = []
    pattern = _WIN_PATH if _IS_WINDOWS else re.compile(r"(?<![\w.:/])/[^\s\"'<>|*?;:,]+")
    for s in strings:
        for token in pattern.findall(s):
            try:
                found.append(Path(token).resolve())
            except Exception:
                pass
    return found


def _plan(strings: list[str], cwd, project) -> _Plan:
    """
    Mount only what the call references, from only two regions:

      * a build's folder under OUTPUT_DIR (the whole build, read-write — the
        probes write their scratch files and databases into it);
      * a specific directory or file under the system temp dir, which is where
        the harness puts its throwaway copies — never the temp root itself.

    Anything else a call mentions — the repository, `.env`, the platform's
    venv, a home directory — is never mounted, and stays an untranslated host
    path that does not exist in the container, so the program fails visibly
    instead of being handed more of the host.
    """
    out = _output_dir()
    tmp = Path(tempfile.gettempdir()).resolve()
    plan = _Plan()
    plan.map(out, _container_path(out, "/work/out"))

    paths = list(_candidates(strings))
    if cwd is not None:
        paths.insert(0, Path(cwd).resolve())
    if project is not None:
        paths.append(Path(project).resolve())

    temp_mounts: list[Path] = []
    for p in paths:
        if _inside(p, out):
            rel = Path(os.path.relpath(p, out))
            if rel.parts and rel.parts[0] not in (".", ".."):
                root = out / rel.parts[0]
                if root.is_dir() and all(_key(str(root)) != _key(str(r)) for r in plan.projects):
                    plan.projects.append(root)
        elif _inside(p, tmp) and _key(str(p)) != _key(str(tmp)):
            # Mount the harness's WHOLE temp entry (the `cli_smoke_xxx` dir
            # mkdtemp made, or the probe file mkstemp made), not the deepest
            # path the call named. The first version mounted `…/sample_data`
            # itself, which made it a mount root sitting on the read-only
            # /work — and a generated renamer that renamed its target
            # directory onto itself (a no-op anywhere else) got EROFS, a
            # verified build read as failed. Still never the temp root.
            top = tmp / Path(os.path.relpath(p, tmp)).parts[0]
            if top.exists() and not any(_inside(top, m) for m in temp_mounts):
                temp_mounts = [m for m in temp_mounts if not _inside(m, top)] + [top]

    for root in plan.projects:
        cont = _container_path(root, f"/work/out/{root.name}")
        plan.mounts.append((root, cont, False))
        plan.map(root, cont)
    for i, m in enumerate(temp_mounts):
        cont = _container_path(m, f"/work/t{i}" if m.is_dir() else f"/work/f{i}/{m.name}")
        plan.mounts.append((m, cont, False))
        plan.map(m, cont)
    return plan


def _replace_python(text: str, python: str) -> str:
    """The platform's interpreter path -> the container's interpreter."""
    flags = re.IGNORECASE if _IS_WINDOWS else 0
    for variant in {sys.executable, sys.executable.replace("\\", "/")}:
        text = re.sub(re.escape(variant), lambda _m: python, text, flags=flags)
    return text


# ── Per-build environments ───────────────────────────────────────────────────

def _build_root(path: str | os.PathLike) -> Path:
    """
    The top-level build folder a path belongs to (itself if outside OUTPUT_DIR).

    One build, one environment: a caller naming a subfolder of a build must get
    the same environment as every other call for that build — the first version
    keyed on whatever it was handed, so `generated_tests` naming a nested folder
    got a second environment, and cleanup missed it.
    """
    p = Path(path).resolve()
    out = _output_dir()
    if _inside(p, out) and _key(str(p)) != _key(str(out)):
        return out / Path(os.path.relpath(p, out)).parts[0]
    return p


def env_volume_name(project_root: str | os.PathLike) -> str:
    root = _build_root(project_root)
    slug = re.sub(r"[^a-z0-9_.-]", "-", root.name.lower())[:40].strip("-.") or "build"
    digest = hashlib.sha1(_key(str(root)).encode("utf-8")).hexdigest()[:8]
    return f"aia-env-{slug}-{digest}"


def _requirements(root: Path) -> list[Path]:
    return [p for p in (root / "requirements.txt", root / "backend" / "requirements.txt")
            if p.is_file()]


# Runs inside the setup container. A requirements file with one unresolvable
# line (a hallucinated package, an impossible pin) makes `pip install -r` fail
# as a whole; the pipeline has always installed what it can and let the
# Debugger see the rest as a missing import, so this installs line by line
# when the whole-file install fails, and records what could not be installed.
#
# Security review 2026-12-15 (F4): the container gets REQUIREMENTS, not files.
# `tools/requirements_filter` has already dropped every URL, path and option
# line on the host, and pip runs with `PIP_SAFE_FLAGS` (wheels only, PyPI
# only), so nothing the model wrote can point pip at another server or run a
# `setup.py` while the network is on. argv: digest, n_flags, flags..., reqs...
_SETUP_SCRIPT = r"""
import json, os, subprocess, sys
digest, n = sys.argv[1], int(sys.argv[2])
flags, reqs = sys.argv[3:3 + n], sys.argv[3 + n:]
venv = "/env/venv"
if not os.path.exists(venv + "/bin/python"):
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", venv], check=True)
pip = [venv + "/bin/python", "-m", "pip", "install", "--disable-pip-version-check", "-q", *flags]
failed = []
if reqs and subprocess.run(pip + reqs).returncode != 0:
    for line in reqs:
        if subprocess.run(pip + [line]).returncode != 0:
            failed.append(line)
json.dump({"failed": failed}, open("/env/.install_report.json", "w"))
open("/env/.ready", "w").write(digest)
print("SANDBOX-ENV-READY", json.dumps(failed))
"""


def ensure_env(project_root: str | os.PathLike) -> str:
    """
    The build's own Python environment, created and installed if needed.

    A Docker volume holding a venv made with --system-site-packages (so it sees
    the image's harness packages) plus the project's requirements. Rebuilt when
    its requirements change; reused otherwise, including across processes.
    """
    ensure_image()
    # The runtime is checked FIRST: a refusal after `volume create` but before
    # the chown left a root-owned volume that broke every later run of the
    # build, even once the runtime was fixed (found by test_phase39 §7).
    _runtime_args()
    root = _build_root(project_root)
    vol = env_volume_name(root)
    reqs = _requirements(root)
    digest = hashlib.sha256(
        (IMAGE + "\0" + "\0".join(p.read_text(encoding="utf-8", errors="ignore")
                                  for p in reqs)).encode("utf-8")
    ).hexdigest()

    with _env_locks_guard:
        lock = _env_locks.setdefault(vol, threading.Lock())
    with lock:
        if _env_ready.get(vol) == digest:
            return vol
        if _docker(["volume", "inspect", vol], timeout=30).returncode != 0:
            _docker(["volume", "create", "--label", "aiautonomous.env=1",
                     "--label", f"aiautonomous.project={root.name}", vol], timeout=30)
            _drop_at_exit_if_temporary(root, vol)
            # A new volume is root-owned; the sandbox runs as uid 1000.
            _docker(["run", "--rm", *_runtime_args(), "-u", "0",
                     "--mount", f"type=volume,source={vol},target=/env",
                     IMAGE, "chown", "1000:1000", "/env"], timeout=120)
        marker = _docker(["run", "--rm", *_runtime_args(), "--network", "none",
                          "--mount", f"type=volume,source={vol},target=/env",
                          IMAGE, "cat", "/env/.ready"], timeout=60)
        if marker.returncode == 0 and marker.stdout.strip() == digest:
            _env_ready[vol] = digest
            return vol

        from tools.requirements_filter import PIP_SAFE_FLAGS, filter_files
        wanted, refused = filter_files(reqs)
        if refused:
            logger.warning(f"🐳 {root.name}: refused {len(refused)} requirement "
                           f"line(s) before installing: {'; '.join(refused[:3])}")
        logger.info(f"🐳 Preparing the environment for {root.name} "
                    f"({len(reqs)} requirements file(s), {len(wanted)} package(s)) …")
        setup_name = f"aia-env-setup-{uuid.uuid4().hex[:8]}"
        try:
            setup = _docker(
                ["run", "--rm", *_runtime_args(), "--name", setup_name,
                 "--label", _LABEL, "--init", *_limits(), "--network", "bridge",
                 "--mount", f"type=volume,source={vol},target=/env",
                 "-e", "HOME=/tmp", "-e", "PIP_DISABLE_PIP_VERSION_CHECK=1",
                 IMAGE, _BASE_PYTHON, "-c", _SETUP_SCRIPT, digest,
                 str(len(PIP_SAFE_FLAGS)), *PIP_SAFE_FLAGS, *wanted],
                timeout=float(os.getenv("SANDBOX_ENV_TIMEOUT", "1200")),
            )
        except BaseException as e:
            # Killing the CLI leaves the container installing packages, with
            # the network on, for as long as pip likes. Stop it, and turn a
            # timeout into SandboxError so the verifier reports `not_run`
            # rather than a raw TimeoutExpired escaping the harness.
            try:
                _docker(["kill", setup_name], timeout=30)
            except Exception:
                pass
            if isinstance(e, subprocess.TimeoutExpired):
                raise SandboxError(
                    f"preparing the environment for {root.name} timed out") from e
            raise
        if "SANDBOX-ENV-READY" not in setup.stdout:
            raise SandboxError(f"could not prepare the environment for {root.name}: "
                               f"{(setup.stderr or setup.stdout)[-600:]}")
        failed = setup.stdout.split("SANDBOX-ENV-READY", 1)[1].strip()
        if failed not in ("", "[]"):
            logger.warning(f"🐳 {root.name}: could not install {failed}")
        _env_ready[vol] = digest
        return vol


#: Environments this process created for projects in the system temp dir.
_temporary_envs: set[str] = set()
_temporary_envs_lock = threading.Lock()
_atexit_registered = False


def _is_temporary(root: Path) -> bool:
    try:
        root.resolve().relative_to(Path(tempfile.gettempdir()).resolve())
        return True
    except (ValueError, OSError):
        return False


def _drop_at_exit_if_temporary(root: Path, vol: str) -> None:
    """
    Remove, when this process exits, an environment made for a throwaway project.

    Phase 27.5, found by counting: a volume's name hashes the project's full
    path, and every test run puts its fixtures in a fresh temp dir, so each run
    made new volumes that nothing ever removed. On 2026-09-19 the count went
    from 213 to 413 in one day: 226 from one test_phase31 fixture (`js_proj`),
    and the rest from test_phase27's. Real builds live in OUTPUT_DIR, never in
    the temp dir, so a temp project's environment can only belong to a test,
    a mutation child or a probe, and it cannot outlive the process that made it.
    """
    global _atexit_registered
    if not _is_temporary(root):
        return
    with _temporary_envs_lock:
        _temporary_envs.add(vol)
        if not _atexit_registered:
            import atexit
            atexit.register(drop_temporary_envs)
            _atexit_registered = True


def drop_temporary_envs() -> int:
    """Remove every temp-project environment this process created. Never raises."""
    with _temporary_envs_lock:
        vols = sorted(_temporary_envs)
        _temporary_envs.clear()
    for vol in vols:
        _env_ready.pop(vol, None)
        try:
            _docker(["volume", "rm", "-f", vol], timeout=60)
        except Exception:
            pass
    return len(vols)


def drop_env(project_root: str | os.PathLike) -> None:
    """Delete a build's environment volume. A no-op on the local backend."""
    if backend() != "docker":
        return
    vol = env_volume_name(project_root)
    _env_ready.pop(vol, None)
    try:
        _docker(["volume", "rm", "-f", vol], timeout=60)
    except Exception:
        pass


# ── One call ──────────────────────────────────────────────────────────────────

def _docker_run(args, *, timeout, cwd, env_extra, shell, network, project,
                image=None, **kwargs):
    _runtime_args()        # refuse before ANY container or volume is made
    ensure_image(image)
    strings = [args] if isinstance(args, str) else [str(a) for a in args]
    plan = _plan(strings + [str(v) for v in env_extra.values()], cwd, project)

    primary = _build_root(project) if project is not None else (
        plan.projects[0] if plan.projects else None)
    vol = ensure_env(primary) if primary is not None and primary.is_dir() else None
    python = _ENV_PYTHON if vol else _BASE_PYTHON

    def tr(text: str) -> str:
        return plan.translate(_replace_python(text, python))

    new_args = tr(args) if isinstance(args, str) else [tr(str(a)) for a in args]

    env = {"HOME": "/tmp", "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8"}
    if vol:
        env.update(PATH=_ENV_PATH, npm_config_cache="/env/.npm",
                   PIP_DISABLE_PIP_VERSION_CHECK="1")
    for name, value in env_extra.items():
        value = str(value)
        if name in ("PYTHONPATH", "NODE_PATH"):
            value = ":".join(tr(part) for part in value.split(os.pathsep) if part)
        else:
            value = tr(value)
        env[name] = value

    workdir = "/tmp"
    if cwd is not None:
        resolved = Path(cwd).resolve()
        # An unmounted cwd would have to be created on a read-only root.
        if any(_inside(resolved, host) for host, _c, _r in plan.mounts):
            workdir = plan.container_for(str(resolved)) or "/tmp"

    name = f"aia-sbx-{uuid.uuid4().hex[:12]}"
    cmd = ["docker", "run", "--rm", *_runtime_args(), "--name", name, "--label", _LABEL, "--init",
           *_limits(), "--network", "bridge" if network else "none", "-w", workdir]
    if (image or IMAGE) == WEB_IMAGE:
        # Chromium writes its shared memory here; Docker's default 64m makes
        # it crash on a real page. Only the browser image pays for it.
        cmd += ["--shm-size=512m"]
    for host, cont, readonly in plan.mounts:
        cmd += ["--mount", f"type=bind,source={host},target={cont}"
                + (",readonly" if readonly else "")]
    if vol:
        cmd += ["--mount", f"type=volume,source={vol},target=/env"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    cmd.append(image or IMAGE)
    cmd += ["sh", "-c", new_args] if shell else new_args

    # The container speaks UTF-8; decoding it with the Windows locale would
    # turn a legitimate character into a UnicodeDecodeError in the harness.
    if kwargs.get("text") and "encoding" not in kwargs:
        kwargs["encoding"] = "utf-8"
        kwargs.setdefault("errors", "replace")

    try:
        proc = subprocess.run(cmd, timeout=timeout, **kwargs)
    except BaseException:
        # Killing the docker CLI does not stop the container. Stop it here, or
        # a generated program that never exits keeps running after the harness
        # has given up on it. ANY exception, not only a timeout: a Ctrl-C, a
        # worker thread torn down mid-call or an OSError left `aia-sbx-*`
        # running with nothing left to kill it.
        try:
            _docker(["kill", name], timeout=30)
        except Exception:
            pass
        raise
    finally:
        # The program may have planted symlinks in what it could write. On a
        # POSIX host its paths are the host's, so a link out of the build is a
        # link to the host's files; see tools/build_files.py. FIFOs, sockets
        # and device nodes go too: a FIFO hangs the first host-side reader.
        from tools.build_files import purge_unsafe
        for host, _cont, readonly in plan.mounts:
            if not readonly and Path(host).is_dir():
                try:
                    purge_unsafe(host)
                except Exception as e:                  # never fails the call
                    logger.warning(f"link purge failed for {host}: {e}")
    err = proc.stderr
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    if proc.returncode == 125 and "docker:" in (err or ""):
        # 125 is docker's own failure, before anything generated ran. Reporting
        # it as the program's exit code would be the harness failing the build.
        raise SandboxError(f"docker could not start the sandbox: {err.strip()[-400:]}")
    proc.args = args
    return proc
