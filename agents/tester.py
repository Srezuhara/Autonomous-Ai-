"""
agents/tester.py — Phase 20 (Issue 8 fix)
==========================================
FIX — Issue 8: No import pre-check before test generation.

Root cause in previous versions:
  _test_file() immediately called _generate_tests() regardless of whether
  the source file was actually importable.  A file that survived the debugger
  loop (e.g. because its error was in IGNORE_ERRORS) but still fails a real
  import-check would cause pytest collection to crash with ImportError on
  every generated test, inflating the "0/N tests passing" counter and wasting
  one LLM call per file on dead-end test generation.

Fix applied at the top of _test_file():
  1. Run run_python(file_path) before generating tests.
  2. If it fails AND the error is not in the known-ignorable set, mark the
     TestResult as skipped with skip_reason="import-check failed: <error>".
  3. This means test scores are now authentic: only files that are genuinely
     importable get tested.

Known-ignorable import errors (do not cause skipping):
  - "uvicorn" / "Address already in use" — FastAPI server startup, not an import error
  - "OperationalError" + "sqlalchemy" — DB not running, file still importable

All Phase 16.3 (Vitest) and Phase 15 features retained unchanged.
"""
import logging
from tools.build_files import write_text_nofollow
import os
import sys
import re
import json
import subprocess
from pathlib import Path
from dataclasses import dataclass, field
from agents.base_agent import BaseAgent
from tools.file_writer import read_file, create_file
from tools.repair_guard import accept_test_reply
from tools.test_blame import classify_pytest_output
from tools.code_executor import run_command, run_python
from tools.code_introspect import analyze_file
from tools import sandbox
import config

logger = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).parent.parent / "prompts" / "tester.txt"

TESTABLE_FILES = {
    "main.py", "routes.py", "services.py", "models.py",
    "app.py", "api.py", "views.py", "handlers.py",
    "utils.py", "helpers.py", "logic.py", "core.py",
    "weather_api.py", "weather_service.py", "forecast_api.py",
    "data_analysis.py", "report.py", "processor.py", "pipeline.py",
    "tasks.py", "scheduler.py", "worker.py",
}

JS_TESTABLE_TYPES = {".js", ".jsx", ".ts", ".tsx"}

MAX_TEST_FIXES = 3
GROQ_FREE_TIER_CONSERVE = os.getenv("GROQ_FREE_TIER_CONSERVE", "true").lower() in {
    "1", "true", "yes", "on"
}
GROQ_MAX_TEST_FILES = int(os.getenv("GROQ_MAX_TEST_FILES", "5"))
GROQ_TEST_CODE_CHARS = int(os.getenv("GROQ_TEST_CODE_CHARS", "1400"))

TEST_PRIORITY = {
    "main.py": 0,
    "routes.py": 1,
    "services.py": 2,
    "models.py": 3,
}


def _test_priority(path: str) -> int:
    return TEST_PRIORITY.get(Path(path).name.lower(), 10)


def _is_already_a_test(file_path: str) -> bool:
    """True for a file that IS a test, and so is not a subject for one.

    Row 3 (2026-09-01) shipped `tests/test_test_suppliers.py` — a test the
    tester generated for `tests/test_suppliers.py`. Remediation repairs a
    failing test module, `_retest_files` hands the repaired paths straight
    back to `run()`, and nothing here said no: the file has a `def` in it,
    so it looked testable. It cost LLM calls to write and then errored on
    collection (`TypeError: 'mappingproxy' object ...`), which counted
    against `generated_tests` and drove further repair.

    Matching pytest's own convention (`python_files = test_*.py`) plus the
    directory, because a helper sitting beside the tests is not a subject
    either — and `TESTABLE_FILES` would otherwise claim `tests/models.py`
    by name alone."""
    parts = [q.lower() for q in Path(str(file_path).replace("\\", "/")).parts]
    if not parts:
        return False
    if any(q in {"tests", "test"} for q in parts[:-1]):
        return True
    name = parts[-1]
    return name.startswith("test_") or name.endswith("_test.py")

# Errors that are acceptable at import-check time — file is still testable
_IMPORT_CHECK_IGNORABLE = [
    "uvicorn",
    "Address already in use",
]

PYTEST_INI_TEMPLATE = """\
[pytest]
testpaths = tests
python_files = test_*.py
python_classes = Test*
python_functions = test_*
filterwarnings =
    ignore::DeprecationWarning
    ignore::PendingDeprecationWarning
    ignore::UserWarning
"""

CONFTEST_TEMPLATE = '''\
import sys, os

_tests_dir = os.path.dirname(os.path.abspath(__file__))
_project_root = os.path.normpath(os.path.join(_tests_dir, ".."))

_SKIP = {"tests", "__pycache__", "node_modules", "frontend", "dist", ".git",
         "venv", ".venv", "env", "static", "assets"}


def _add_if_has_py(path):
    if not os.path.isdir(path):
        return
    if path in sys.path:
        return
    try:
        if any(f.endswith(".py") for f in os.listdir(path)):
            sys.path.insert(0, path)
    except (PermissionError, OSError):
        pass


_add_if_has_py(_project_root)

for _name in os.listdir(_project_root):
    if _name.startswith(".") or _name in _SKIP:
        continue
    _sub = os.path.join(_project_root, _name)
    if not os.path.isdir(_sub):
        continue
    _add_if_has_py(_sub)
    try:
        for _name2 in os.listdir(_sub):
            if _name2.startswith(".") or _name2 in _SKIP:
                continue
            _sub2 = os.path.join(_sub, _name2)
            if os.path.isdir(_sub2):
                _add_if_has_py(_sub2)
    except (PermissionError, OSError):
        pass
'''

VITEST_CONFIG = """\
import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: {
    environment: 'jsdom',
    globals: true,
    include: ['src/**/__tests__/**/*.{js,jsx,ts,tsx}', 'src/**/*.{test,spec}.{js,jsx,ts,tsx}'],
  },
})
"""


@dataclass
class TestResult:
    file_path:       str
    test_file:       str  = ""
    tests_generated: int  = 0
    passed:          int  = 0
    failed:          int  = 0
    errors:          list = field(default_factory=list)
    skipped:         bool = False
    skip_reason:     str  = ""
    # Which side of the failing tests was actually broken, from the deepest
    # frame of the traceback. `source_defect` gates the test rewrite here;
    # `all_test_defects` gates source repair in Pipeline._diagnose. Both default
    # to the old behaviour when nothing could be attributed.
    source_defect:    bool = False
    all_test_defects: bool = False
    blame_summary:    str  = ""

    def __str__(self):
        if self.skipped:
            return f"⏭️  {self.file_path} ({self.skip_reason})"
        status = "✅" if self.failed == 0 and self.tests_generated > 0 else "❌"
        return f"{status} {self.file_path} — {self.passed}/{self.tests_generated} tests passed"


class Tester(BaseAgent):
    def __init__(self):
        system_prompt = PROMPT_FILE.read_text(encoding="utf-8")
        super().__init__("Tester", system_prompt)

    def run(
        self,
        file_paths:    list[str],
        architecture:  dict,
        debug_results: list = None,
    ) -> list[TestResult]:
        root = architecture.get("root_folder", "project")
        passed_files = (
            {r.file_path for r in debug_results if r.success}
            if debug_results else set()
        )

        py_files = self._discover_testable_files(file_paths)
        logger.info(f"🧪 Generating tests for {len(py_files)} Python files...")

        create_file(f"{root}/pytest.ini", PYTEST_INI_TEMPLATE)
        create_file(f"{root}/tests/conftest.py", CONFTEST_TEMPLATE)
        self._pre_install_deps(root)

        results = []

        # ── Python tests ───────────────────────────────────────────────────────
        for fp in py_files:
            if debug_results and fp not in passed_files:
                r = TestResult(file_path=fp, skipped=True, skip_reason="debug failed")
                results.append(r)
                logger.info(str(r))
                continue
            result = self._test_file(fp, root)
            results.append(result)
            logger.info(str(result))

        # ── Phase 16.3: Vitest frontend tests ─────────────────────────────────
        js_result = self._run_vitest_if_applicable(file_paths, root)
        if js_result:
            results.append(js_result)
            logger.info(str(js_result))

        total_passed = sum(r.passed for r in results)
        total_tests  = sum(r.tests_generated for r in results)
        logger.info(f"🧪 Testing complete — {total_passed}/{total_tests} tests passing")
        return results

    # ── File discovery ─────────────────────────────────────────────────────────

    def _discover_testable_files(self, file_paths: list[str]) -> list[str]:
        candidates = []
        for fp in file_paths:
            if not fp.endswith(".py"):
                continue
            name = Path(fp).name
            if name.startswith("__") or name in {"config.py", "conftest.py"}:
                continue
            # Must precede the TESTABLE_FILES match below, which claims a file
            # by bare name and would take `tests/models.py`.
            if _is_already_a_test(fp):
                continue
            if name in TESTABLE_FILES:
                candidates.append(fp)
                continue
            try:
                src = read_file(fp)
                if re.search(r'^(?:async )?def \w+|^class \w+', src, re.MULTILINE):
                    candidates.append(fp)
            except Exception:
                pass
        seen   = set()
        result = []
        for fp in candidates:
            if fp not in seen:
                seen.add(fp)
                result.append(fp)
        result = sorted(result, key=_test_priority)
        if GROQ_FREE_TIER_CONSERVE:
            result = result[:GROQ_MAX_TEST_FILES]
        return result

    # ── Dependency pre-installation ────────────────────────────────────────────

    def _pre_install_deps(self, root: str) -> None:
        from tools.dependency_installer import pip_install_requirements
        req_file = Path(config.OUTPUT_DIR) / root / "requirements.txt"
        if not req_file.exists():
            req_file = Path(config.OUTPUT_DIR) / root / "backend" / "requirements.txt"
        if req_file.exists():
            logger.info(f"📦 Installing project dependencies from {req_file.name}...")
            result = pip_install_requirements(str(req_file))
            if result.success:
                logger.info("✅ Dependencies installed")
            else:
                logger.warning(f"⚠️  Some deps failed: {result.stderr[:200]}")

    # ── pytest runners ─────────────────────────────────────────────────────────

    def _run_subprocess(
        self, cmd: str, cwd: str, timeout: int = 90
    ) -> tuple[str, int]:
        # Phase 25: the sandbox's allowlisted environment. It carries no
        # PYTHONPATH at all, which is what the old `env["PYTHONPATH"] = ""` over
        # a full copy of the platform's environment (Groq keys included) meant.
        try:
            result = sandbox.run(
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
            )
            output = (result.stdout or "") + (result.stderr or "")
            return output, result.returncode
        except subprocess.TimeoutExpired:
            return f"Timed out after {timeout}s", -1
        except Exception as e:
            return str(e), -1

    def _run_pytest_single(
        self, test_file_abs: str, project_root_abs: str
    ) -> tuple[str, int]:
        rel_test_str = str(
            Path(test_file_abs).relative_to(project_root_abs)
        ).replace("\\", "/")
        cmd = (
            f'"{sys.executable}" -m pytest "{rel_test_str}" -v --tb=long --no-header '
            f'-p no:warnings -W ignore::DeprecationWarning -W ignore::UserWarning'
        )
        return self._run_subprocess(cmd, project_root_abs, timeout=90)

    def _run_collect_only(
        self, test_file_abs: str, project_root_abs: str
    ) -> str:
        rel_test_str = str(
            Path(test_file_abs).relative_to(project_root_abs)
        ).replace("\\", "/")
        cmd = (
            f'"{sys.executable}" -m pytest "{rel_test_str}" --collect-only --tb=long '
            f'-W ignore::DeprecationWarning -W ignore::UserWarning'
        )
        output, _ = self._run_subprocess(cmd, project_root_abs, timeout=30)
        return output

    # ── Output helpers ─────────────────────────────────────────────────────────

    def _extract_failures(self, output: str) -> str:
        failures_match = re.search(
            r'={3,}\s+FAILURES\s+={3,}(.*?)(?=\n={3,}|\Z)',
            output,
            re.DOTALL,
        )
        if failures_match:
            block = failures_match.group(1).strip()
            if len(block) > 2500:
                block = block[:2500] + "\n... (truncated)"
            return block
        error_lines = []
        lines = output.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("E ") or line.startswith("FAILED ") or ">       " in line:
                start = max(0, i - 3)
                end   = min(len(lines), i + 5)
                error_lines.extend(lines[start:end])
                error_lines.append("---")
            if len(error_lines) > 80:
                break
        return "\n".join(error_lines) if error_lines else output[-1500:]

    def _extract_passing_test_names(self, output: str) -> list[str]:
        return re.findall(r'PASSED\s+(tests/\S+::\S+)', output)

    # ── Source code helpers ────────────────────────────────────────────────────

    def _extract_function_names(self, code: str) -> list[str]:
        return re.findall(r'^(?:async )?def (\w+)', code, re.MULTILINE)

    def _is_fastapi_file(self, code: str) -> bool:
        return bool(re.search(r'\b(FastAPI|APIRouter|TestClient)\b', code))

    def _is_pydantic_only_file(self, code: str) -> bool:
        has_basemodel = bool(re.search(r'class\s+\w+\s*\(.*BaseModel', code))
        has_fastapi   = self._is_fastapi_file(code)
        has_functions = bool(re.search(r'^(?:async )?def \w+', code, re.MULTILINE))
        return has_basemodel and not has_fastapi and not has_functions

    def _build_mock_examples(self, file_path: str, func_names: list[str]) -> str:
        """
        Phase 22 — route-aware mock guidance.

        The previous version emitted `patch('<stem>.<fn>')` for EVERY function in
        the file and told the model to copy it verbatim. For routes.py those
        names are the route handlers, and patching a route handler is a no-op:
        FastAPI captured the function object at decoration time, so rebinding the
        module global is never observed. Tests written that way exercised the
        real (unimplemented) handler and failed — this was the single largest
        contributor to the todo_app build's 1/9 test score.

        We now distinguish the three cases explicitly.
        """
        stem  = Path(file_path).stem
        facts = analyze_file(file_path)

        if facts.parse_error:
            return ""

        blocks: list[str] = []

        # 1. Route handlers — the code under test. Never patch these.
        if facts.route_handlers:
            handlers = ", ".join(facts.route_handlers[:6])
            blocks.append(
                "ROUTE HANDLERS IN THIS FILE — these are the code UNDER TEST:\n"
                f"  {handlers}\n"
                f"  NEVER write patch('{stem}.{facts.route_handlers[0]}') or patch any\n"
                "  other handler name. FastAPI stored the function object when the\n"
                "  decorator ran, so patching the module attribute afterwards has NO\n"
                "  effect — the real handler still runs and your assertion fails.\n"
                "  Call these through the TestClient and assert on the real response."
            )

        # 2. Depends(...) dependencies — override, don't patch.
        if facts.depends_names:
            dep = facts.depends_names[0]
            overrides = "\n".join(
                f"  app.dependency_overrides[{d}] = lambda: fake_{d.lower()}"
                for d in facts.depends_names[:4]
            )
            blocks.append(
                "DEPENDENCIES — injected with Depends(). Override them, never patch:\n"
                f"{overrides}\n"
                "  Import the dependency from its module, override BEFORE the request,\n"
                "  and clear it afterwards:\n"
                f"    from {stem} import {dep}\n"
                "    app.dependency_overrides.clear()   # in teardown"
            )

        # 3. Imported callables the handlers actually call — the valid targets.
        if facts.mockable:
            examples = "\n".join(
                f"  with patch('{stem}.{name}') as mock_{name.lower()}:\n"
                f"      mock_{name.lower()}.return_value = ...   # shape it to the real return type"
                for name in facts.mockable[:4]
            )
            blocks.append(
                "VALID PATCH TARGETS — imported into this module and called by the\n"
                "handlers, so the global IS resolved at call time:\n" + examples
            )
        elif facts.route_handlers:
            blocks.append(
                "NOTE: this file imports no helper functions that the handlers call,\n"
                "so there is NOTHING here that can be meaningfully patched. Do not\n"
                "invent a patch target. Write tests that call the endpoint and assert\n"
                "on the real status code and response shape."
            )

        # 4. Plain (non-route) functions are patchable/callable normally.
        if not facts.route_handlers and facts.plain_functions:
            names = [f for f in facts.plain_functions if not f.startswith("_")][:4]
            if names:
                blocks.append(
                    "FUNCTIONS IN THIS FILE — call them directly, using these EXACT names:\n"
                    + "\n".join(f"  {stem}.{n}(...)" for n in names)
                )

        if not blocks:
            return ""
        return "\n\n" + "\n\n".join(blocks)

    def _get_sibling_import_context(self, file_path: str, root: str) -> str:
        stem  = Path(file_path).stem
        lines = []
        for sibling in ["main.py", "routes.py", "models.py"]:
            try:
                src     = read_file(f"{root}/backend/{sibling}")
                imports = [l.strip() for l in src.splitlines()
                           if "import" in l and stem in l]
                if imports:
                    lines.append(f"\n{sibling} imports from this file:")
                    lines.extend(f"  {l}" for l in imports[:5])
            except Exception:
                pass
        return "\n".join(lines)

    # ── Phase 16.3 — Vitest ────────────────────────────────────────────────────

    def _has_js_files(self, file_paths: list[str], root: str = "") -> bool:
        if any(Path(f).suffix in JS_TESTABLE_TYPES for f in file_paths):
            return True
        if root:
            frontend_src = Path(config.OUTPUT_DIR) / root / "frontend" / "src"
            if frontend_src.exists():
                for ext in JS_TESTABLE_TYPES:
                    if any(frontend_src.rglob(f"*{ext}")):
                        return True
        return False

    def _get_js_files_from_disk(self, root: str) -> list[str]:
        frontend_src = Path(config.OUTPUT_DIR) / root / "frontend" / "src"
        if not frontend_src.exists():
            return []
        found = []
        for ext in JS_TESTABLE_TYPES:
            for p in frontend_src.rglob(f"*{ext}"):
                parts = p.parts
                if any(s in parts for s in ("__tests__", "node_modules", "dist")):
                    continue
                if p.name.endswith((".test.js", ".test.ts", ".spec.js", ".spec.ts")):
                    continue
                found.append(str(p))
        return found

    def _setup_vitest(self, root: str) -> bool:
        frontend_dir = Path(config.OUTPUT_DIR) / root / "frontend"
        if not (frontend_dir / "package.json").exists():
            return False
        logger.info("📦 Installing Vitest for frontend tests...")
        packages = (
            "vitest jsdom @vitest/coverage-v8 "
            "@testing-library/react @testing-library/jest-dom "
            "@testing-library/user-event"
        )
        result = run_command(
            f"npm install --save-dev {packages} --silent --legacy-peer-deps "
            "--ignore-scripts",
            cwd=str(frontend_dir),
            timeout=180, network=True,
        )
        if result.success:
            return True
        result2 = run_command(
            f"npm install --save-dev {packages} --silent --force --ignore-scripts",
            cwd=str(frontend_dir),
            timeout=180, network=True,
        )
        return result2.success

    def _write_vitest_config(self, root: str) -> None:
        frontend_dir  = Path(config.OUTPUT_DIR) / root / "frontend"
        config_path   = frontend_dir / "vitest.config.mjs"
        try:
            write_text_nofollow(config_path, VITEST_CONFIG)
        except Exception as e:
            logger.warning(f"⚠️  Could not write vitest.config.mjs: {e}")
        pkg_json_path = frontend_dir / "package.json"
        try:
            pkg     = json.loads(pkg_json_path.read_text(encoding="utf-8"))
            scripts = pkg.setdefault("scripts", {})
            if "test" not in scripts:
                scripts["test"] = "vitest run"
            if "test:watch" not in scripts:
                scripts["test:watch"] = "vitest"
            write_text_nofollow(pkg_json_path, json.dumps(pkg, indent=2, ensure_ascii=False))
        except Exception as e:
            logger.warning(f"⚠️  Could not update package.json: {e}")

    def _pick_target_js_file(self, js_files: list[str]) -> str | None:
        priority = [
            "App.tsx", "App.jsx", "App.ts", "App.js",
            "index.tsx", "index.jsx", "index.ts", "index.js",
            "main.tsx", "main.jsx",
        ]
        for name in priority:
            for fp in js_files:
                if Path(fp).name == name:
                    return fp
        return js_files[0] if js_files else None

    def _is_react_file(self, code: str) -> bool:
        return bool(re.search(r'import\s+React|from\s+["\']react["\']|<[A-Z][A-Za-z]+', code))

    def _generate_js_test(self, target: str, root: str) -> str | None:
        try:
            code = read_file(target)
        except Exception:
            try:
                code = Path(target).read_text(encoding="utf-8", errors="ignore")
            except Exception:
                code = "// Could not read file"
        stem               = Path(target).stem
        is_react           = self._is_react_file(code)
        ext                = Path(target).suffix
        has_default_export = "export default" in code
        named_exports      = re.findall(r'export\s+(?:const|function|class)\s+(\w+)', code)
        if is_react and has_default_export:
            pattern_hint = f"""
Pattern (React component with default export):
  import {{ render, screen }} from '@testing-library/react'
  import {stem} from '../{stem}{ext}'
  describe('{stem}', () => {{
    it('renders without crashing', () => {{ render(<{stem} />) }})
    it('displays something in the DOM', () => {{ render(<{stem} />); expect(document.body).toBeDefined() }})
  }})
"""
        elif named_exports:
            first_export = named_exports[0]
            pattern_hint = f"""
Pattern (named export):
  import {{ {first_export} }} from '../{stem}{ext}'
  describe('{stem}', () => {{
    it('exports {first_export}', () => {{ expect({first_export}).toBeDefined() }})
    it('{first_export} returns a value', () => {{ const result = {first_export}(); expect(result).toBeDefined() }})
  }})
"""
        else:
            pattern_hint = f"""
Pattern (module import):
  import * as {stem}Module from '../{stem}{ext}'
  describe('{stem}', () => {{
    it('module loads without error', () => {{ expect({stem}Module).toBeDefined() }})
    it('module has expected shape', () => {{ expect(typeof {stem}Module).toBe('object') }})
  }})
"""
        prompt = f"""Write a Vitest test file for this JavaScript/TypeScript file.

FILE: {target}
CODE:
{code[:1800]}

{pattern_hint}

Rules:
- Use: import {{ describe, it, expect, vi }} from 'vitest'
- For React: import {{ render }} from '@testing-library/react'
- Write exactly 2 test functions inside a describe() block
- Use relative import paths (e.g., '../App' not absolute paths)
- NO real network/API calls — mock them with vi.mock() if needed
- Return ONLY the test code. No markdown."""
        return self.think(prompt)

    def _run_vitest(self, root: str) -> tuple[str, int]:
        frontend_dir = str((Path(config.OUTPUT_DIR) / root / "frontend").resolve())
        try:
            result = sandbox.run(
                ["npx", "vitest", "run", "--config", "vitest.config.mjs", "--reporter=verbose"],
                capture_output=True, text=True, timeout=90, cwd=frontend_dir,
            )
            output = (result.stdout or "") + (result.stderr or "")
            return output, result.returncode
        except subprocess.TimeoutExpired:
            return "Vitest timed out after 90s", -1
        except Exception as e:
            return f"Vitest error: {e}", -1

    def _parse_vitest_results(self, output: str) -> tuple[int, int]:
        passed = 0
        failed = 0
        m_pass = re.search(r'(\d+)\s+passed', output, re.IGNORECASE)
        m_fail = re.search(r'(\d+)\s+failed', output, re.IGNORECASE)
        if m_pass:
            passed = int(m_pass.group(1))
        if m_fail:
            failed = int(m_fail.group(1))
        if passed == 0 and failed == 0:
            passed = len(re.findall(r'✓|✔|√', output))
            failed = len(re.findall(r'✗|✘|×|FAIL', output))
        return passed, failed

    def _run_vitest_if_applicable(
        self, file_paths: list[str], root: str
    ) -> "TestResult | None":
        if not self._has_js_files(file_paths, root):
            return None
        js_files = self._get_js_files_from_disk(root)
        if not js_files:
            js_files = [f for f in file_paths if Path(f).suffix in JS_TESTABLE_TYPES]
        logger.info(f"🧪 Found {len(js_files)} JS/TS files — running Vitest...")
        result = TestResult(
            file_path="frontend/",
            test_file="frontend/src/__tests__/App.test.jsx",
        )
        if not self._setup_vitest(root):
            result.skipped     = True
            result.skip_reason = "Vitest install failed or no package.json"
            return result
        self._write_vitest_config(root)
        target = self._pick_target_js_file(js_files)
        if not target:
            result.skipped     = True
            result.skip_reason = "No JS/TS target file found"
            return result
        test_code = self._generate_js_test(target, root)
        if not test_code or not test_code.strip():
            result.skipped     = True
            result.skip_reason = "LLM returned empty JS test"
            return result
        frontend_dir = Path(config.OUTPUT_DIR) / root / "frontend"
        tests_dir    = frontend_dir / "src" / "__tests__"
        tests_dir.mkdir(parents=True, exist_ok=True)
        try:
            pkg_text  = (frontend_dir / "package.json").read_text(encoding="utf-8")
            uses_react = '"react"' in pkg_text
        except Exception:
            uses_react = False
        test_ext      = ".jsx" if uses_react else ".js"
        test_filename = f"App.test{test_ext}"
        test_path_abs = tests_dir / test_filename
        try:
            write_text_nofollow(test_path_abs, test_code)
        except Exception as e:
            result.skipped     = True
            result.skip_reason = f"Could not write test file: {e}"
            return result
        output, returncode = self._run_vitest(root)
        passed, failed     = self._parse_vitest_results(output)
        total              = passed + failed
        logger.info(f"  🧪 Vitest: {passed}/{total} passing (exit {returncode})")
        if total == 0:
            logger.warning(f"  ⚠️  Vitest collected 0 tests. Output:\n{output[-600:]}")
            result.skipped     = True
            result.skip_reason = "Vitest ran but collected 0 tests"
            return result
        result.tests_generated = total
        result.passed          = passed
        result.failed          = failed
        return result

    # ── Main per-file flow ─────────────────────────────────────────────────────

    def _test_file(self, file_path: str, root: str) -> TestResult:
        result        = TestResult(file_path=file_path)
        filename      = Path(file_path).stem
        test_filename = f"test_{filename}.py"
        test_path     = f"{root}/tests/{test_filename}"

        project_root_abs = str((Path(config.OUTPUT_DIR) / root).resolve())
        test_file_abs    = str((Path(config.OUTPUT_DIR) / test_path).resolve())

        # ── Issue 8 FIX: import pre-check before spending tokens on test gen ──
        # This catches files that have subtle runtime import issues not caught
        # by the debugger (e.g. IGNORE_ERRORS entries that pass debug but
        # would make pytest collection crash with ImportError).
        # We use the same ignorable-error list as the debugger.
        sanity = run_python(file_path)
        if not sanity.success:
            stderr = sanity.stderr or ""
            # Check if the error is one we can safely ignore at import-check time
            is_ignorable = (
                any(p in stderr for p in _IMPORT_CHECK_IGNORABLE)
                or ("sqlalchemy" in stderr.lower() and "OperationalError" in stderr)
            )
            if not is_ignorable:
                # Genuine import failure — skip test generation, save the LLM call
                short_err = stderr[:120].replace("\n", " ")
                result.skipped     = True
                result.skip_reason = f"import-check failed: {short_err}"
                logger.info(
                    f"  ⏭️  [{file_path}] Skipping test generation — "
                    f"import-check failed: {short_err}"
                )
                return result
        # ── End Issue 8 fix ───────────────────────────────────────────────────

        try:
            code = read_file(file_path)
        except Exception as e:
            result.errors.append(f"Could not read source: {e}")
            return result

        is_fastapi    = self._is_fastapi_file(code)
        pydantic_only = self._is_pydantic_only_file(code)
        func_names    = self._extract_function_names(code)

        routes_context = ""
        try:
            routes_code    = read_file(f"{root}/backend/routes.py")
            routes_context = (
                f"\nROUTES (exact endpoint paths + function names):\n"
                f"{routes_code[:1200]}"
            )
        except Exception:
            pass

        main_context = ""
        try:
            main_code    = read_file(f"{root}/backend/main.py")
            main_context = f"\nMAIN.PY:\n{main_code[:600]}"
        except Exception:
            pass

        test_code = self._generate_tests(
            file_path, code, routes_context, main_context,
            is_fastapi=is_fastapi, pydantic_only=pydantic_only,
            func_names=func_names, root=root,
        )
        if not test_code or not test_code.strip():
            result.skipped     = True
            result.skip_reason = "LLM returned empty"
            return result

        create_file(test_path, test_code)

        passed = 0
        failed = 0
        for attempt in range(1, MAX_TEST_FIXES + 2):
            output, returncode = self._run_pytest_single(test_file_abs, project_root_abs)

            if returncode == 2:
                collect_output = self._run_collect_only(test_file_abs, project_root_abs)
                full_error     = collect_output if len(collect_output) > len(output) else output
                logger.warning(f"  ⚠️  collection error attempt {attempt}:\n  {full_error[-800:]}")
                if attempt <= MAX_TEST_FIXES:
                    fixed = self._fix_collection_error(
                        test_path, test_code, full_error, routes_context, main_context
                    )
                    if fixed:
                        ok, why = accept_test_reply(test_code, fixed)
                        if ok:
                            create_file(test_path, fixed)
                            test_code = fixed
                        else:
                            logger.warning(
                                f"  ⚠️  rejecting collection-error fix: {why}"
                            )
                    continue
                else:
                    result.errors.append("collection error — " + full_error[-300:])
                    result.skipped     = True
                    result.skip_reason = "collection error"
                    return result

            passed = self._count_keyword(output, "passed")
            failed = self._count_keyword(output, "failed")
            total  = passed + failed
            logger.info(f"  ✅ Tests: {passed}/{total} passing (attempt {attempt})")

            if returncode == 0 or failed == 0:
                result.tests_generated = total
                result.passed          = passed
                result.failed          = 0
                return result

            if attempt <= MAX_TEST_FIXES and failed > 0:
                # Which side is actually broken? Rewriting a test so it agrees
                # with buggy code turns a red suite green and destroys the only
                # signal the bug exists. `accept_test_reply` catches a repair
                # that DELETES a failing test, but not one that edits an
                # assertion to expect the wrong value.
                blame = classify_pytest_output(output, project_root_abs)
                result.source_defect    = blame.has_source_defect
                result.all_test_defects = blame.all_test_defects
                result.blame_summary    = blame.summary()

                if blame.has_source_defect:
                    logger.info(
                        f"  🧭 {blame.summary()} — not rewriting the "
                        f"test: the defect is in the code under test, and the "
                        f"debugger repairs that. A rewrite here could only "
                        f"teach the test to accept it."
                    )
                    break

                logger.info(f"  🔧 {failed} failing — fixing (attempt {attempt})")
                try:
                    current = read_file(test_path)
                except Exception:
                    break
                failure_detail = self._extract_failures(output)
                passing_names  = self._extract_passing_test_names(output)
                fixed = self._fix_tests(
                    test_path, current, failure_detail,
                    routes_context, main_context, passing_names,
                )
                if fixed:
                    # A repair asked to turn a red suite green can always do it
                    # by deleting the failing test. That is the §0.7 failure mode
                    # in a new place, so the count may never go down.
                    ok, why = accept_test_reply(current, fixed)
                    if ok:
                        create_file(test_path, fixed)
                    else:
                        logger.warning(f"  ⚠️  rejecting test fix: {why}")
                        break
            else:
                break

        result.tests_generated = passed + failed
        result.passed          = passed
        result.failed          = failed
        return result

    # ── LLM helpers ───────────────────────────────────────────────────────────

    def _generate_tests(
        self,
        file_path:      str,
        code:           str,
        routes_context: str,
        main_context:   str,
        is_fastapi:     bool = True,
        pydantic_only:  bool = False,
        func_names:     list = None,
        root:           str  = "",
    ) -> str:
        func_names    = func_names or []
        mock_examples = self._build_mock_examples(file_path, func_names)
        sibling_ctx   = self._get_sibling_import_context(file_path, root) if root else ""
        stem          = Path(file_path).stem

        if pydantic_only:
            pattern_instruction = f"""
PATTERN C — Pure Pydantic models:
  import {stem}
  def test_model_creation():
      obj = {stem}.SomeModel(field1="value", field2=123)
      assert obj.field1 == "value"
  def test_model_defaults():
      obj = {stem}.SomeModel(field1="test")
      assert obj is not None
  def test_model_validation():
      import pytest
      with pytest.raises(Exception):
          {stem}.SomeModel()
  Do NOT assert that empty strings raise ValueError unless the model code
  defines @field_validator, @validator, constr(...), or another explicit validator.
"""
        elif is_fastapi:
            pattern_instruction = """
PATTERN A — FastAPI:
  from fastapi.testclient import TestClient
  from unittest.mock import patch
  from main import app
  client = TestClient(app)

  # A. Endpoint returns its real response — no mocking at all.
  def test_endpoint_returns_ok():
      response = client.get('/items')
      assert response.status_code == 200
      assert isinstance(response.json(), list)

  # B. Replace an injected dependency (anything declared with Depends()).
  #    This is the ONLY correct way to substitute a dependency.
  def test_endpoint_with_fake_dependency():
      from routes import Database          # the Depends() target
      class FakeDB:
          def get_items(self):
              return [{"id": 1, "name": "test"}]
      app.dependency_overrides[Database] = lambda: FakeDB()
      try:
          response = client.get('/items')
          assert response.status_code == 200
      finally:
          app.dependency_overrides.clear()

  # C. Patch a HELPER the handler calls — never the handler itself.
  def test_endpoint_helper_patched():
      with patch('routes.fetch_items') as mock:   # fetch_items is IMPORTED into routes
          mock.return_value = [{"id": 1}]
          response = client.get('/items')
          assert response.status_code == 200

FORBIDDEN — this silently does nothing and the test will fail:
      with patch('routes.list_items'):   # list_items is a @router.get handler
  FastAPI captured the handler object at decoration time. Patching the module
  attribute afterwards is never observed; the real handler still runs.
  Patch only names the handler LOOKS UP when it runs (imported helpers), or
  override Depends() dependencies via app.dependency_overrides.
"""
        else:
            pattern_instruction = f"""
PATTERN B — Plain Python:
  from unittest.mock import patch, MagicMock
  import {stem}
  def test_function_returns_expected():
      result = {stem}.some_function("valid_input")
      assert result is not None
  def test_function_handles_empty():
      result = {stem}.some_function("")
      assert result is not None or True
  def test_function_with_mock():
      with patch('{stem}.requests.get') as mock:
          mock.return_value.json.return_value = {{"key": "val"}}
          result = {stem}.some_function("input")
          assert result is not None
"""
        prompt = f"""Write pytest tests for this Python file.

FILE: {file_path}
CODE:
{code[:GROQ_TEST_CODE_CHARS]}{routes_context}{main_context}{sibling_ctx}{mock_examples}

{pattern_instruction}

CRITICAL IMPORT RULE — use ONLY simple module names, never dotted paths:
  CORRECT:   from main import app   |   import services
  WRONG:     from backend.main import app

Write exactly 3 test functions.
Return ONLY Python test code. No markdown."""
        return self.think(prompt)

    def _fix_collection_error(
        self,
        test_path:      str,
        current_code:   str,
        error_output:   str,
        routes_context: str,
        main_context:   str,
    ) -> str:
        prompt = f"""Fix this pytest test file that fails at COLLECTION time.

TEST FILE: {test_path}
CURRENT CODE:
{current_code}

FULL ERROR:
{error_output[-1500:]}
{routes_context}{main_context}

CRITICAL: Never use dotted module paths. Fix ONLY the imports.
Return ONLY the corrected Python test code. No markdown."""
        return self.think(prompt)

    def _fix_tests(
        self,
        test_path:      str,
        current_code:   str,
        failure_output: str,
        routes_context: str,
        main_context:   str,
        passing_names:  list = None,
    ) -> str:
        preserve_note = ""
        if passing_names:
            preserve_note = (
                f"\nDO NOT MODIFY these already-PASSING tests: "
                f"{', '.join(passing_names)}\n"
            )
        prompt = f"""Fix these failing pytest tests.

TEST FILE: {test_path}
CURRENT TEST CODE:
{current_code}
{preserve_note}
ACTUAL FAILURE DETAILS:
{failure_output}
{routes_context}{main_context}

Only fix failing tests. Do not modify passing ones.
Return ONLY the complete fixed Python test code. No markdown."""
        return self.think(prompt)

    def _count_keyword(self, output: str, keyword: str) -> int:
        if not output:
            return 0
        m = re.search(rf"(\d+)\s+{keyword}", output)
        return int(m.group(1)) if m else 0

    def summary(self, results: list[TestResult]) -> str:
        lines        = [f"\n{'='*50}", "  TEST SUMMARY", f"{'='*50}"]
        total_passed = sum(r.passed for r in results)
        total_tests  = sum(r.tests_generated for r in results)
        for r in results:
            lines.append(f"  {r}")
            for err in r.errors:
                lines.append(f"     💥 {err[:200]}")
        lines.append(f"\n  Total: {total_passed}/{total_tests} tests passing")
        lines.append(f"{'='*50}\n")
        return "\n".join(lines)
