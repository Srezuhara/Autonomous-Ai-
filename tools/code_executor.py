"""
tools/code_executor.py — Code execution tools for AI agents.
Agents use these to run code and capture output/errors.

Phase 19 bug fix:
  Bug 1 — run_python() timeout was 30s, too short for modules that import
  matplotlib, pandas, scipy, etc. at the module level.  These packages
  trigger slow __init__ execution during the import-check even though we
  never call their functions.

  Fix:
    - Default timeout raised to 90s (covers even slow first-import of pandas).
    - _detect_heavy_imports() scans the source file for known slow packages
      and extends the timeout further to 150s when found.
    - The extended timeout is logged so it is visible in build output.
"""
import logging
import subprocess
import sys
import re
from pathlib import Path
from dataclasses import dataclass

import config
from tools import sandbox

logger = logging.getLogger(__name__)


# ── Heavy packages whose first import can take 10-60s ────────────────────────
# When any of these appear in the source file we give the import-check extra
# time so it doesn't false-positive as a "bug" that triggers a debug loop.
_HEAVY_IMPORT_PACKAGES: frozenset[str] = frozenset({
    "matplotlib", "pandas", "numpy", "scipy", "sklearn", "sklearn",
    "seaborn", "plotly", "bokeh", "altair",
    "tensorflow", "keras", "torch", "torchvision",
    "cv2", "PIL", "skimage",
    "nltk", "spacy", "gensim", "transformers",
    "statsmodels", "pyarrow", "polars",
    "openpyxl", "xlrd", "xlwt",
    "reportlab", "fpdf", "pdfplumber",
    "sqlalchemy",   # first import on some envs can be slow
    "chromadb",
})

# Timeout (seconds) used when heavy packages are detected
_HEAVY_TIMEOUT = 150
# Default timeout for normal files
_DEFAULT_TIMEOUT = 90


# Directories that hold no importable project source.
_NON_SOURCE_DIRS = {
    "node_modules", "venv", ".venv", "dist", "build", "static", "assets",
    "public", "frontend", "docs", "database", "__pycache__", ".git",
    ".pytest_cache", "htmlcov",
}


def _detect_heavy_imports(file_path: Path) -> bool:
    """
    Return True if the source file imports any known slow/heavy package.
    Uses a simple regex scan rather than parsing the AST, so it is fast
    and does not require the file to be valid Python.
    """
    try:
        source = file_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return False

    pattern = re.compile(
        r'^\s*(?:import|from)\s+('
        + "|".join(re.escape(p) for p in _HEAVY_IMPORT_PACKAGES)
        + r')\b',
        re.MULTILINE,
    )
    return bool(pattern.search(source))


@dataclass
class ExecutionResult:
    success: bool
    stdout: str
    stderr: str
    returncode: int

    def __str__(self):
        status = "✅ Success" if self.success else "❌ Failed"
        out = f"\nSTDOUT:\n{self.stdout}" if self.stdout else ""
        err = f"\nSTDERR:\n{self.stderr}" if self.stderr else ""
        return f"{status} (exit {self.returncode}){out}{err}"


def run_command(
    command: str, cwd: str = None, timeout: int = 60, *,
    network: bool = False, project: str | None = None,
) -> ExecutionResult:
    """
    Run a shell command and return structured result.
    cwd: working directory (absolute or relative to OUTPUT_DIR)
    network: the command needs the network (package installs; docker backend)
    project: the build it belongs to, when no path in it says so
    """
    work_dir = None
    if cwd:
        candidate = Path(cwd)
        if candidate.is_absolute():
            work_dir = candidate
        else:
            work_dir = Path(config.OUTPUT_DIR) / cwd

    logger.info(f"⚡ Running: {command}")
    try:
        # Phase 25: through the sandbox seam. Every caller of this function runs
        # generated code (an import check executes the module's top level) or
        # installs a package the LLM named — neither may see the platform's keys.
        result = sandbox.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=work_dir,
            network=network,
            project=project,
        )
        execution = ExecutionResult(
            success=result.returncode == 0,
            stdout=result.stdout.strip(),
            stderr=result.stderr.strip(),
            returncode=result.returncode,
        )
        if execution.success:
            logger.info("✅ Command succeeded")
        else:
            logger.warning(f"❌ Command failed (exit {result.returncode})")
        return execution

    except subprocess.TimeoutExpired:
        logger.error(f"⏰ Command timed out after {timeout}s: {command}")
        return ExecutionResult(
            success=False, stdout="",
            stderr=f"Timed out after {timeout} seconds", returncode=-1,
        )
    except Exception as e:
        logger.error(f"💥 Command error: {e}")
        return ExecutionResult(
            success=False, stdout="", stderr=str(e), returncode=-1,
        )


def run_python(file_path: str, timeout: int = _DEFAULT_TIMEOUT) -> ExecutionResult:
    """
    Validate a Python file by checking its syntax and imports.

    Uses 'python -c "import <module>"' style check — this catches:
      - Syntax errors
      - Import errors (missing packages or wrong paths)

    Does NOT execute the file as a script, so FastAPI servers,
    uvicorn.run() etc. won't actually start and hang.

    Runs from the file's OWN directory so local imports resolve correctly.

    Phase 19 Bug 1 fix:
      - Default timeout raised from 30s to 90s.
      - Auto-detects heavy imports (matplotlib, pandas, scipy …) and extends
        the timeout to 150s for those files, preventing false "Timed out"
        errors that were silently misclassified as runtime-ignorable errors
        by the Debugger and never fixed.
    """
    full_path = (Path(config.OUTPUT_DIR) / file_path).resolve()
    if not full_path.exists():
        return ExecutionResult(
            success=False, stdout="",
            stderr=f"File not found: {full_path}", returncode=-1,
        )

    run_dir = full_path.parent
    module_name = full_path.stem  # filename without .py

    # ── Phase 19 Bug 1: extend timeout for heavy-import files ─────────────────
    effective_timeout = timeout
    if _detect_heavy_imports(full_path):
        effective_timeout = _HEAVY_TIMEOUT
        logger.info(
            f"⏱️  Heavy imports detected in {full_path.name} — "
            f"extending import-check timeout to {effective_timeout}s"
        )
    else:
        logger.info(f"🐍 Running Python: {full_path} (cwd: {run_dir.name})")

    # ── Phase 23: import the file the way Python actually would ───────────────
    # `spec_from_file_location(<stem>, …)` gives the module no package context,
    # so a perfectly valid `from .models import X` raises "attempted relative
    # import with no known parent package". The file is correct; the check was
    # wrong. The Debugger believed the check, and spent LLM calls rewriting
    # working package code until it produced something the broken check would
    # accept — burning quota to make the output worse.
    #
    # So: if the file sits inside a package (an unbroken chain of __init__.py
    # above it), import it by its real dotted name with the package root on
    # sys.path. Relative imports then resolve exactly as they do at runtime.
    package_parts: list[str] = []
    search_root = full_path.parent
    while (search_root / "__init__.py").exists():
        package_parts.insert(0, search_root.name)
        search_root = search_root.parent

    # The app's own modules import each other by bare name — main.py does
    # `from routes import router` — which only resolves with backend/ on
    # sys.path. That happens for backend files (run_dir IS backend/) but not
    # for a test, so `from main import app` in tests/test_stock.py raised
    # ModuleNotFoundError and the file was reported as failing verification
    # when the test was written exactly as a user would write it.
    #
    # Add the project's other source directories, at LOWER priority than the
    # file's own, and never one that would shadow an installed package — see
    # shadows_installed_package(); an `alembic/` on sys.path is how the real
    # alembic became unreachable.
    sibling_source_dirs: list[str] = []
    try:
        from tools.code_introspect import shadows_installed_package
        for sibling in sorted(run_dir.parent.iterdir()):
            if not sibling.is_dir() or sibling == run_dir:
                continue
            if sibling.name.startswith((".", "__")) or sibling.name in _NON_SOURCE_DIRS:
                continue
            if not any(sibling.glob("*.py")):
                continue
            if shadows_installed_package(sibling.name):
                continue
            sibling_source_dirs.append(str(sibling))
    except Exception:
        sibling_source_dirs = []

    extra_paths = "".join(
        f"sys.path.append(r'{d}'); " for d in sibling_source_dirs
    )

    if package_parts:
        dotted = ".".join(package_parts + [module_name])
        check_code = (
            f"import sys, os; "
            f"sys.path.insert(0, r'{run_dir}'); "
            f"sys.path.insert(0, r'{run_dir.parent}'); "
            f"sys.path.insert(0, r'{search_root}'); "
            f"{extra_paths}"
            f"import py_compile; "
            f"py_compile.compile(r'{full_path}', doraise=True); "
            f"import importlib; "
            f"importlib.import_module('{dotted}')"
        )
    else:
        # Not in a package — the original path, unchanged.
        check_code = (
            f"import sys, os; "
            f"sys.path.insert(0, r'{run_dir}'); "
            f"sys.path.insert(0, r'{run_dir.parent}'); "
            f"{extra_paths}"
            f"import py_compile; "
            f"py_compile.compile(r'{full_path}', doraise=True); "
            f"import importlib.util; "
            f"spec = importlib.util.spec_from_file_location('{module_name}', r'{full_path}'); "
            f"mod = importlib.util.module_from_spec(spec); "
            f"spec.loader.exec_module(mod)"
        )

    return run_command(
        f'"{sys.executable}" -c "{check_code}"',
        cwd=str(run_dir),
        timeout=effective_timeout,
    )


def run_python_script(file_path: str, timeout: int = 30) -> ExecutionResult:
    """
    Actually RUN a Python file as a script (not just import-check).
    Use this when you want to execute a script end-to-end (e.g. a migration).
    NOT used for FastAPI apps — use run_python() for those.
    """
    full_path = (Path(config.OUTPUT_DIR) / file_path).resolve()
    if not full_path.exists():
        return ExecutionResult(
            success=False, stdout="",
            stderr=f"File not found: {full_path}", returncode=-1,
        )
    run_dir = full_path.parent
    logger.info(f"🐍 Running Script: {full_path} (cwd: {run_dir.name})")
    return run_command(
        f'"{sys.executable}" "{full_path}"',
        cwd=str(run_dir),
        timeout=timeout,
    )


def run_python_code(code: str, timeout: int = 30) -> ExecutionResult:
    """Run a string of Python code directly."""
    logger.info("🐍 Running inline Python code")
    return run_command(f'"{sys.executable}" -c "{code}"', timeout=timeout)


# ── Smoke test ────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("Testing code_executor tools...\n")

    print("--- Test 1: echo command ---")
    result = run_command("echo Hello from code_executor!")
    print(result)

    print("\n--- Test 2: inline Python ---")
    result = run_python_code("print(2 + 2)")
    print(result)

    print("\n--- Test 3: expected failure ---")
    result = run_python_code("import non_existent_module")
    print(result)
    print(f"Captured error: {'ModuleNotFoundError' in result.stderr}")

    print("\n--- Test 4: heavy import detection (no file, just regex) ---")
    import tempfile, os
    with tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False) as f:
        f.write("import matplotlib.pyplot as plt\nimport pandas as pd\n")
        tmp = f.name
    heavy = _detect_heavy_imports(Path(tmp))
    os.unlink(tmp)
    print(f"Heavy import detected: {heavy}")
    assert heavy, "Should have detected matplotlib/pandas"

    print("\n✅ code_executor tests passed!")
