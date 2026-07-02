from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import platform
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from qa_pipeline.core.commands import resolve_command, run_command
from qa_pipeline.core.paths import QA_CACHE_DIR, GENERATED_PLAYWRIGHT_DIR, REPORTS_DIR, REPO_ROOT
from qa_pipeline.core.runtime_logger import log_event
from qa_pipeline.core.url_guard import normalize_base_url
from qa_pipeline.llm.codex_cli import CodexCliProvider
from qa_pipeline.llm.ollama import OllamaProvider
from qa_pipeline.llm.openai_compatible import OpenAICompatibleProvider
from qa_pipeline.agents.phase5_failure_healing.healing_policy import load_healing_policy, policy_summary_for_prompt, validate_patch_diff
from qa_pipeline.agents.existing_framework_control.robust_rca import (
    append_feedback,
    build_robust_rca,
    diff_against_backup,
    generate_selector_health_report as generate_robust_selector_health_report,
    record_execution_history,
    restore_backup,
    review_patch_confidence,
)
from qa_pipeline.agents.existing_framework_control.framework_intelligence import (
    build_framework_intelligence_v2,
    query_framework_context,
    plain_english_failure_report,
)
from qa_pipeline.agents.existing_framework_control.mcp_locator_rca import build_mcp_assisted_locator_rca
from qa_pipeline.agents.existing_framework_control.deep_framework_agents import build_deep_framework_understanding, load_deep_framework_memory
from qa_pipeline.mcp.playwright_mcp import mcp_status, write_playwright_mcp_configs
from qa_pipeline.core.human_intervention import create_human_intervention_request, read_human_intervention_memory, save_human_intervention_update
from qa_pipeline.mcp.external_fix_research import collect_external_fix_research, ensure_external_research_config

EXISTING_CACHE_DIR = QA_CACHE_DIR / "existing-framework"
EXISTING_REPORTS_DIR = REPORTS_DIR / "existing-framework"
EXISTING_HTML_DIR = EXISTING_REPORTS_DIR / "html"
EXISTING_RESULTS_JSON = EXISTING_REPORTS_DIR / "results.json"
EXISTING_INVENTORY_JSON = EXISTING_REPORTS_DIR / "failed-tests.json"
EXISTING_INTELLIGENCE_JSON = EXISTING_REPORTS_DIR / "framework-intelligence.json"
EXISTING_INTELLIGENCE_MD = EXISTING_REPORTS_DIR / "framework-intelligence.md"
EXISTING_ALIGNMENT_HTML = EXISTING_REPORTS_DIR / "playwright-framework-alignment.html"
EXISTING_ALIGNMENT_JSON = EXISTING_REPORTS_DIR / "playwright-framework-alignment.json"
EXISTING_RCA_JSON = EXISTING_REPORTS_DIR / "root-cause-report.json"
EXISTING_SELF_HEAL_JSON = EXISTING_REPORTS_DIR / "self-healing-report.json"
EXISTING_PLAIN_FAILURE_JSON = EXISTING_REPORTS_DIR / "plain-english-failure-report.json"
EXISTING_PENDING_JSON = EXISTING_CACHE_DIR / "failed-only-pending.json"
EXISTING_COMMON_CAUSE_MEMORY_JSON = EXISTING_CACHE_DIR / "common-cause-memory.json"
EXISTING_COMMON_CAUSE_MEMORY_HTML = EXISTING_REPORTS_DIR / "common-cause-memory.html"
EXISTING_BACKUP_DIR = EXISTING_CACHE_DIR / "backups"

IGNORED_DIRS = {"node_modules", ".git", "reports", "playwright-report", "test-results", "dist", "build", ".next", "coverage", ".codex-backups", ".aiqa-history"}


def _astraheal_max_wait_ms() -> int:
    """Central guardrail for browser idle/default waits during AstraHeal runs.

    The enterprise default is capped at 30 seconds so a hidden/blocked locator
    does not keep the browser idle for minutes.  Teams may lower it with
    ASTRAHEAL_MAX_EXPLICIT_WAIT_MS or ASTRAHEAL_MAX_TEST_TIMEOUT_MS, but values
    above 30000 are intentionally capped.
    """
    raw = os.environ.get("ASTRAHEAL_MAX_EXPLICIT_WAIT_MS") or os.environ.get("ASTRAHEAL_MAX_TEST_TIMEOUT_MS") or "30000"
    try:
        value = int(float(str(raw).strip()))
    except Exception:
        value = 30000
    return max(5000, min(value, 30000))

def _append_playwright_timeout_arg(cmd: list[str]) -> list[str]:
    """Append AstraHeal Playwright runtime guards when safe.

    This keeps execution fast and predictable: max test timeout is capped at
    30 seconds and retries are clamped to one unless the user's custom command
    explicitly supplies a different value.
    """
    lowered = [str(c).lower() for c in cmd]
    if not ("playwright" in lowered and "test" in lowered):
        return cmd
    out = [*cmd]
    if not any(c == "--timeout" or c.startswith("--timeout=") for c in lowered):
        out.append(f"--timeout={_astraheal_max_wait_ms()}")
    if not any(c == "--retries" or c.startswith("--retries=") for c in lowered):
        out.append("--retries=1")
    return out
EXECUTABLE_SPEC_SUFFIXES = (".spec.ts", ".specs.ts", ".test.ts", ".spec.js", ".specs.js", ".test.js", ".spec.mjs", ".specs.mjs", ".test.mjs", ".spec.cjs", ".specs.cjs", ".test.cjs")
FEATURE_SUFFIXES = (".feature",)
# Broad suffix list is retained for manual/legacy Cucumber workflows, failed-output
# parsing and framework scoring.  GUI discovery and normal Playwright execution
# now use EXECUTABLE_SPEC_SUFFIXES under tests/** only so feature files are not
# shown as runnable TypeScript/JavaScript scripts.
SPEC_SUFFIXES = (*EXECUTABLE_SPEC_SUFFIXES, *FEATURE_SUFFIXES)
TS_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}


def _ensure_dirs() -> None:
    EXISTING_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    EXISTING_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    EXISTING_HTML_DIR.mkdir(parents=True, exist_ok=True)


def _safe_str(value: Any, limit: int = 12000) -> str:
    text = str(value if value is not None else "")
    return text[-limit:]


def _rel_to(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve())).replace("\\", "/")
    except Exception:
        return str(path).replace("\\", "/")


def _has_playwright_config(path: Path) -> bool:
    return any((path / name).exists() for name in [
        "playwright.config.ts", "playwright.config.js", "playwright.config.mjs", "playwright.config.cjs",
        "playwright.config.mts", "playwright.config.cts",
    ])


def _quick_spec_count(path: Path, limit: int = 80) -> int:
    count = 0
    for spec in path.rglob("*"):
        if count >= limit:
            break
        if not spec.is_file():
            continue
        parts = {p.lower() for p in spec.parts}
        if parts.intersection({"node_modules", ".git", "playwright-report", "test-results", "dist", "build"}):
            continue
        if spec.name.lower().endswith(SPEC_SUFFIXES):
            count += 1
    return count


def _score_framework_root(path: Path) -> int:
    score = 0
    if (path / "package.json").exists():
        score += 40
    if _has_playwright_config(path):
        score += 70
    if (path / "tests").exists():
        score += 25
    if (path / "features").exists():
        score += 25
    if (path / "cucumber.js").exists() or (path / "cucumber.mjs").exists() or (path / "cucumber.cjs").exists():
        score += 70
    if (path / "src" / "step-definitions").exists() or (path / "step-definitions").exists():
        score += 18
    if (path / "pages").exists():
        score += 12
    if (path / "pageObjects").exists() or (path / "pageobjects").exists() or (path / "page-objects").exists():
        score += 12
    score += min(60, _quick_spec_count(path, limit=60) * 3)
    return score


def _auto_select_framework_root(path: Path) -> Path:
    """Return the best Playwright framework root under the user-provided folder.

    Users often paste a parent repo folder instead of the exact Playwright framework
    root.  This helper keeps the GUI simple: the AI scans the provided folder and
    picks the nearest folder that has package.json/playwright.config/tests specs.
    """
    candidates = [path]
    max_depth = 8
    base_parts = len(path.parts)
    for child in path.rglob("*"):
        if not child.is_dir():
            continue
        rel_parts = len(child.parts) - base_parts
        if rel_parts > max_depth:
            continue
        if any(part.lower() in {"node_modules", ".git", "dist", "build", "playwright-report", "test-results", "coverage", "log", "logs", "tmp"} for part in child.parts):
            continue
        # Enterprise repos often keep the Playwright framework several folders
        # below the selected parent.  Treat package/config/tests/spec evidence as
        # candidate roots, but final scoring still prefers package+config roots
        # over a raw tests folder.
        if (child / "package.json").exists() or _has_playwright_config(child) or (child / "tests").exists() or _quick_spec_count(child, limit=10) > 0:
            candidates.append(child)
    ranked = sorted((( _score_framework_root(c), c) for c in candidates), key=lambda x: (x[0], -len(x[1].parts)), reverse=True)
    best_score, best = ranked[0]
    # Keep original folder if no meaningful Playwright evidence was found.
    return best if best_score >= 45 else path


def _resolve_framework_path(framework_path: str) -> Path:
    raw = (framework_path or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("Framework path is required. Paste the root folder of the existing Playwright TypeScript framework.")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (REPO_ROOT / path).resolve()
    else:
        path = path.resolve()
    if not path.exists() or not path.is_dir():
        raise ValueError(f"Framework path does not exist or is not a directory: {path}")
    selected = _auto_select_framework_root(path)
    if selected != path:
        log_event("existing_framework", "AI auto-detected the actual Playwright framework root under the provided folder.", status="warning", progress=10, details={"provided_path": str(path), "selected_framework_root": str(selected)})
    return selected


def _is_ignored(path: Path, root: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except Exception:
        parts = path.parts
    return any(str(p).lower() in IGNORED_DIRS for p in parts)


def _find_files(root: Path, suffixes: tuple[str, ...] | set[str], limit: int = 5000) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if len(files) >= limit:
            break
        if not path.is_file() or _is_ignored(path, root):
            continue
        name = path.name.lower()
        if isinstance(suffixes, tuple):
            if name.endswith(suffixes):
                files.append(path)
        elif path.suffix.lower() in suffixes:
            files.append(path)
    return sorted(files, key=lambda p: _rel_to(p, root))


def _strip_playwright_line_selector(target: Any) -> str:
    """Return only the spec-file part from a Playwright CLI target.

    The GUI can now pass either a spec file, for example
    ``tests/ui/login.spec.ts``, or an individual test selector, for example
    ``tests/ui/login.spec.ts:42``.  Discovery and safety checks must validate
    the underlying spec path without losing the exact selector used by the CLI.
    """
    text = str(target or "").replace("\\", "/").strip().strip('"\'`').lstrip("/")
    return re.sub(r"(\.(?:specs|spec|test)\.(?:ts|tsx|js|jsx|mjs|cjs))(?::\d+){1,2}$", r"\1", text, flags=re.I)


def _is_playwright_line_selector(target: Any) -> bool:
    return bool(re.search(r"\.(?:specs|spec|test)\.(?:ts|tsx|js|jsx|mjs|cjs):\d+(?::\d+)?$", str(target or "").replace("\\", "/"), flags=re.I))


def _is_tests_folder_executable_spec(rel_path: str) -> bool:
    """True only for executable Playwright spec/test targets under tests/**.

    Accepts both spec-file targets and Playwright line selectors generated by
    the hierarchical GUI, while still rejecting backups/non-root test folders.
    """
    rel = _strip_playwright_line_selector(rel_path).lower()
    if not rel.endswith(EXECUTABLE_SPEC_SUFFIXES):
        return False
    # Strict enterprise rule for the Run & Fix selector: only the real project
    # tests folder is runnable.  Do not include backups such as
    # .codex-backups/.../tests/... or generated history folders that merely
    # contain a nested tests directory.
    return rel.startswith("tests/")


def _find_executable_tests_under_tests(root: Path, limit: int = 5000) -> list[Path]:
    return [
        p for p in _find_files(root, EXECUTABLE_SPEC_SUFFIXES, limit=limit)
        if _is_tests_folder_executable_spec(_rel_to(p, root))
    ]


def _load_package_json(root: Path) -> dict[str, Any]:
    path = root / "package.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return {"_error": f"{type(exc).__name__}: {exc}"}


def _detect_package_manager(root: Path) -> str:
    if (root / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (root / "yarn.lock").exists():
        return "yarn"
    return "npm"


def _playwright_config_files(root: Path) -> list[str]:
    names = [
        "playwright.config.ts",
        "playwright.config.js",
        "playwright.config.mjs",
        "playwright.config.cjs",
        "playwright.config.mts",
        "playwright.config.cts",
    ]
    return [_rel_to(root / name, root) for name in names if (root / name).exists()]


def _likely_dirs(root: Path) -> dict[str, list[str]]:
    buckets = {
        "spec_dirs": [],
        "page_dirs": [],
        "page_object_dirs": [],
        "fixture_dirs": [],
        "test_data_dirs": [],
        "utility_dirs": [],
    }
    for path in root.rglob("*"):
        if not path.is_dir() or _is_ignored(path, root):
            continue
        rel = _rel_to(path, root)
        low = rel.lower()
        name = path.name.lower()
        if name in {"tests", "specs", "e2e", "integration"} or "/tests/" in f"/{low}/":
            buckets["spec_dirs"].append(rel)
        if name in {"pages", "page"} or low.endswith("/pages"):
            buckets["page_dirs"].append(rel)
        if name in {"pageobjects", "page-objects", "page_objects", "objects"} or "pageobject" in low or "page-object" in low:
            buckets["page_object_dirs"].append(rel)
        if name in {"fixtures", "fixture"}:
            buckets["fixture_dirs"].append(rel)
        if name in {"testdata", "test-data", "data", "fixtures-data"}:
            buckets["test_data_dirs"].append(rel)
        if name in {"utils", "helpers", "support", "lib", "common"}:
            buckets["utility_dirs"].append(rel)
    return {k: sorted(dict.fromkeys(v))[:80] for k, v in buckets.items()}


def _read(path: Path, limit: int = 200000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except Exception:
        return ""


def _strip_js_ts_comments_for_scan(text: str) -> str:
    """Mask comments while preserving line numbers for test-title discovery."""
    if not text:
        return ""
    def block_repl(match: re.Match[str]) -> str:
        return "".join("\n" if ch == "\n" else " " for ch in match.group(0))
    text = re.sub(r"/\*.*?\*/", block_repl, text, flags=re.S)
    text = re.sub(r"//[^\n\r]*", lambda m: " " * len(m.group(0)), text)
    return text


def _line_number_for_offset(text: str, offset: int) -> int:
    return max(1, text.count("\n", 0, max(0, offset)) + 1)


def _discover_test_cases_in_spec(root: Path, rel_spec: str) -> dict[str, Any]:
    """Statically discover Playwright test cases inside one spec file.

    This intentionally does not launch the AUT or call npm.  It supports the
    most common Playwright styles: test('title'), test.only(...), test.skip(...),
    test.fixme(...), and it(...) aliases.  Hooks, test.describe and test.step
    are excluded so the count shown in the GUI is close to Playwright's real
    executable test-case count without slowing discovery.
    """
    spec = str(rel_spec or "").replace("\\", "/").strip()
    path = root / _strip_playwright_line_selector(spec)
    raw = _read(path, limit=1_000_000)
    masked = _strip_js_ts_comments_for_scan(raw)
    tests: list[dict[str, Any]] = []
    # Prefix prevents matching ``mytest(...)``.  Modifier validation below
    # rejects describe/hooks/step while allowing only/skip/fixme/fail/slow.
    pattern = re.compile(r'''(?<![\w$])(?P<api>test|it)(?P<mods>(?:\.[A-Za-z_$][\w$]*)*)\s*\(\s*(?P<q>['"`])(?P<title>(?:\\.|(?!(?P=q)).)*?)(?P=q)''', re.S)
    allowed_mods = {"", "only", "skip", "fixme", "fail", "slow"}
    blocked_mods = {"describe", "step", "beforeeach", "aftereach", "beforeall", "afterall", "use", "extend", "info"}
    for match in pattern.finditer(masked):
        mods = [m for m in str(match.group("mods") or "").strip(".").split(".") if m]
        low_mods = [m.lower() for m in mods]
        if any(m in blocked_mods for m in low_mods):
            continue
        if any(m not in allowed_mods for m in low_mods):
            continue
        title = re.sub(r"\s+", " ", (match.group("title") or "").replace("\\`", "`").replace("\\'", "'").replace('\\"', '"')).strip()
        line = _line_number_for_offset(masked, match.start())
        target = f"{spec}:{line}"
        tests.append({
            "id": f"{spec}::{line}::{title}",
            "spec": spec,
            "target": target,
            "line": line,
            "title": title or f"Test at line {line}",
            "ordinal": len(tests) + 1,
            "kind": "test_case",
        })
    return {
        "spec": spec,
        "test_case_count": len(tests),
        "tests": tests,
        "discovery_method": "static_playwright_test_call_scan",
    }


def _build_test_case_inventory(root: Path, rel_specs: list[str]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    total = 0
    for spec in rel_specs:
        if not _is_tests_folder_executable_spec(spec):
            continue
        item = _discover_test_cases_in_spec(root, spec)
        items.append(item)
        total += int(item.get("test_case_count") or 0)
    return {
        "specs": items,
        "total_spec_count": len(items),
        "total_test_case_count": total,
        "counting_method": "static_playwright_test_call_scan",
        "message": "Static Playwright test-call discovery used for fast GUI hierarchy. Playwright execution remains the source of truth for final pass/fail results.",
    }


def _extract_import_paths(text: str) -> list[str]:
    imports: list[str] = []
    patterns = [
        r"import\s+(?:type\s+)?(?:[^;]*?)\s+from\s+['\"]([^'\"]+)['\"]",
        r"import\s*\(\s*['\"]([^'\"]+)['\"]\s*\)",
        r"require\s*\(\s*['\"]([^'\"]+)['\"]\s*\)",
    ]
    for pat in patterns:
        imports.extend(re.findall(pat, text, flags=re.M))
    return imports


def _candidate_files_for_import_or_path(root: Path, raw_value: str, base_file: Path | None = None) -> list[Path]:
    """Return safe candidate files inside root for relative, absolute, alias, or Windows-style paths.

    This is intentionally conservative but broader than the earlier resolver.
    Real enterprise frameworks often use aliases such as @pages/LoginPage,
    src/pages/LoginPage, tests/specs/Login.specs.ts, or absolute Windows paths
    in reports.  If we cannot resolve these, self-healing has no allowed files
    and correctly blocks.  This helper keeps the guardrail but resolves the
    common valid cases.
    """
    value = (raw_value or "").strip().strip('"\'`').replace("\\", "/")
    if not value:
        return []

    candidates: list[Path] = []

    def add_base(path_like: str | Path) -> None:
        s = str(path_like).replace("\\", "/")
        if not s:
            return
        bases = [Path(s)]
        # Pathlib on Linux does not treat C:/... as absolute, but on Windows it does.
        # Keep both direct and root-relative variants; below we only accept files under root.
        if base_file is not None and (s.startswith("./") or s.startswith("../") or raw_value.startswith(".")):
            bases.append((base_file.parent / s))
        bases.append(root / s)
        for base in bases:
            candidates.append(base)
            if base.suffix:
                continue
            for suffix in [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"]:
                candidates.append(Path(str(base) + suffix))
            for index in ["index.ts", "index.tsx", "index.js", "index.jsx"]:
                candidates.append(base / index)

    # Direct value, relative imports, and normalized dotless forms.
    add_base(value)
    add_base(value.lstrip("./"))

    # If an absolute path or terminal output contains the project path, convert it to relative.
    root_norm = str(root.resolve()).replace("\\", "/").lower()
    low = value.lower()
    if root_norm and root_norm in low:
        idx = low.index(root_norm) + len(root_norm)
        rel = value[idx:].lstrip("/")
        add_base(rel)

    # Trim noisy prefixes back to common framework roots.
    for marker in ["/tests/", "tests/", "/specs/", "specs/", "/e2e/", "e2e/", "/src/", "src/", "/pages/", "pages/", "/pageobjects/", "pageobjects/", "/pageObjects/", "pageObjects/", "/utils/", "utils/"]:
        low_value = value.lower()
        marker_low = marker.lower()
        if marker_low in low_value:
            idx = low_value.index(marker_low)
            rel = value[idx:].lstrip("/")
            if rel.startswith("specs/") and (root / "tests" / rel).exists():
                add_base("tests/" + rel)
            add_base(rel)

    # Common TS path aliases and enterprise folder conventions.
    alias_variants: list[str] = []
    if value.startswith("@/"):
        alias_variants.append(value[2:])
    if value.startswith("~/"):
        alias_variants.append(value[2:])
    m = re.match(r"^@([^/]+)/(.+)$", value)
    if m:
        alias = m.group(1).lower()
        rest = m.group(2)
        alias_map = {
            "pages": ["pages", "src/pages", "app/pages", "lib/pages"],
            "pageobjects": ["pageObjects", "pageobjects", "page-objects", "src/pageObjects", "src/pageobjects", "src/page-objects"],
            "objects": ["pageObjects", "pageobjects", "objects", "src/pageObjects", "src/objects"],
            "utils": ["utils", "src/utils", "test-utils", "tests/utils"],
            "helpers": ["helpers", "src/helpers", "utils", "src/utils"],
            "fixtures": ["fixtures", "tests/fixtures", "src/fixtures"],
            "components": ["components", "src/components"],
            "pom": ["pages", "pageObjects", "src/pages", "src/pageObjects"],
        }
        for prefix in alias_map.get(alias, [alias, f"src/{alias}"]):
            alias_variants.append(f"{prefix}/{rest}")
    for prefix in ["pages/", "pageObjects/", "pageobjects/", "page-objects/", "utils/", "helpers/", "fixtures/"]:
        if value.startswith(prefix):
            alias_variants.extend([value, "src/" + value, "tests/" + value])
    for variant in alias_variants:
        add_base(variant)

    # tsconfig path aliases such as @app/* => src/*.
    tsconfig = root / "tsconfig.json"
    if tsconfig.exists():
        try:
            data = json.loads(tsconfig.read_text(encoding="utf-8", errors="replace"))
            paths = ((data.get("compilerOptions") or {}).get("paths") or {})
            for key, mapped_values in paths.items():
                key_regex = "^" + re.escape(key).replace("\\*", "(.+)") + "$"
                match = re.match(key_regex, value)
                if not match:
                    continue
                wildcard = match.group(1) if match.groups() else ""
                for mapped in mapped_values if isinstance(mapped_values, list) else [mapped_values]:
                    mapped_str = str(mapped).replace("*", wildcard)
                    add_base(mapped_str)
        except Exception:
            pass

    resolved: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            cand = candidate.expanduser().resolve()
            cand.relative_to(root.resolve())
        except Exception:
            continue
        if cand.exists() and cand.is_file() and not _is_ignored(cand, root):
            key = str(cand).lower()
            if key not in seen:
                resolved.append(cand)
                seen.add(key)

    # Last resort: same basename anywhere under the framework root.
    # This is useful when the report stores only the filename or a partial path.
    base_name = Path(value).name
    if base_name and (base_name.lower().endswith(SPEC_SUFFIXES) or Path(base_name).suffix.lower() in TS_SUFFIXES):
        for p in root.rglob(base_name):
            if p.is_file() and not _is_ignored(p, root):
                key = str(p.resolve()).lower()
                if key not in seen:
                    resolved.append(p.resolve())
                    seen.add(key)
                    if len(resolved) >= 20:
                        break
    return resolved


def _resolve_existing_file(root: Path, raw_value: str, base_file: Path | None = None) -> Path | None:
    candidates = _candidate_files_for_import_or_path(root, raw_value, base_file=base_file)
    return candidates[0] if candidates else None


def _resolve_import(base_file: Path, imp: str, root: Path) -> Path | None:
    return _resolve_existing_file(root, imp, base_file=base_file)


def _import_graph_for_specs(root: Path, spec_files: list[Path]) -> dict[str, Any]:
    graph: dict[str, Any] = {}
    for spec in spec_files[:300]:
        text = _read(spec, limit=50000)
        imports = _extract_import_paths(text)
        resolved = []
        for imp in imports:
            found = _resolve_import(spec, imp, root)
            if found:
                resolved.append(_rel_to(found, root))
        graph[_rel_to(spec, root)] = sorted(dict.fromkeys(resolved))
    return graph


def _inline_locator_findings(root: Path, spec_files: list[Path]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    locator_re = re.compile(r"\bpage\s*\.\s*(locator|getByRole|getByText|getByTestId|getByLabel|getByPlaceholder|getByAltText|getByTitle)\s*\(")
    for spec in spec_files[:500]:
        text = _read(spec, limit=100000)
        count = len(locator_re.findall(text))
        if count:
            findings.append({"spec": _rel_to(spec, root), "inline_locator_calls": count})
    return findings[:80]


def _pom_score(dirs: dict[str, list[str]], inline_findings: list[dict[str, Any]], spec_count: int) -> dict[str, Any]:
    score = 100
    if not dirs.get("page_dirs"):
        score -= 25
    if not dirs.get("page_object_dirs"):
        score -= 25
    if spec_count and inline_findings:
        affected = len(inline_findings)
        score -= min(35, int((affected / max(spec_count, 1)) * 35) + 5)
    score = max(0, score)
    return {
        "score": score,
        "grade": "strong" if score >= 80 else ("moderate" if score >= 55 else "needs_refactor"),
        "rule": "Specs should call reusable page methods; page methods should use pageObjects/locator modules. RCA patches should prefer pageObjects/pages/helpers over specs.",
    }


def _playwright_alignment_plan(root: Path, inventory: dict[str, Any], package_json: dict[str, Any], dirs: dict[str, list[str]], inline: list[dict[str, Any]], spec_files: list[Path]) -> dict[str, Any]:
    """Create a human-readable Playwright alignment strategy without risky rewrites.

    Understanding mode should not silently rewrite an enterprise framework.  This
    function detects alignment gaps and turns them into safe, actionable guardrails
    for RCA/self-healing.  Actual code changes still go through the existing
    approved-with-backup / rollback flow.
    """
    issues: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    spec_rel = [_rel_to(p, root) for p in spec_files]
    specs_suffix_count = len([s for s in spec_rel if s.lower().endswith(".specs.ts") or s.lower().endswith(".specs.js")])
    config_text = "\n".join(_read(p, limit=60000) for p in _playwright_config_files(root))
    has_pw_config = bool(_playwright_config_files(root))
    has_test_match_for_specs = bool(re.search(r"\.specs\.", config_text, flags=re.I)) if config_text else False
    deps = {}
    if isinstance(package_json, dict):
        deps.update(package_json.get("dependencies") or {})
        deps.update(package_json.get("devDependencies") or {})
    scripts = (package_json.get("scripts") or {}) if isinstance(package_json, dict) else {}

    def issue(severity: str, title: str, detail: str, safe_fix: str) -> None:
        issues.append({"severity": severity, "title": title, "detail": detail, "safe_fix": safe_fix})

    if not (root / "package.json").exists():
        issue("blocker", "package.json missing at resolved framework root", "Playwright execution needs package.json and npm scripts/dependencies from the actual framework root.", "Use the auto-detected root or create package.json via approved framework setup before execution.")
    if "@playwright/test" not in deps and "playwright" not in deps:
        issue("high", "Playwright dependency not detected", "@playwright/test or playwright was not found in dependencies/devDependencies.", "Run npm install for the existing framework or add @playwright/test with approval.")
    if not has_pw_config:
        issue("high", "Playwright config not detected", "No playwright.config.ts/js/mjs/cjs file was found at the framework root.", "Create a minimal Playwright config with reports/traces/screenshots through approved self-healing.")
    if specs_suffix_count and has_pw_config and not has_test_match_for_specs:
        issue("medium", ".specs.* files may not be matched by default config", f"Detected {specs_suffix_count} .specs.* files. Default Playwright testMatch often does not include .specs.* unless configured.", "Add testMatch for **/*.specs.ts/js or rename files through a reviewed change.")
    if not (root / "tests").exists():
        issue("medium", "tests/** folder not found", "The GUI executable discovery intentionally uses tests/**. Specs outside tests/** are not selected for this workflow.", "Move executable specs under tests/** or update the approved discovery policy.")
    if not spec_files:
        issue("blocker", "No executable Playwright spec/test files found", "Expected tests/**/*.spec.ts, tests/**/*.specs.ts or tests/**/*.test.ts style files.", "Generate/add executable Playwright tests under tests/** before execution.")
    if not dirs.get("page_dirs"):
        issue("medium", "Page class folder not detected", "Specs may be interacting directly with the page instead of calling reusable page methods.", "Create/use pages/<PageName>.ts and move business actions there during approved fixes.")
    if not dirs.get("page_object_dirs"):
        issue("medium", "PageObject/locator folder not detected", "Locator definitions may be mixed with page methods or specs.", "Create/use pageObjects/<PageName>.objects.ts and keep locators separate from test specs.")
    if inline:
        issue("medium", "Inline locators inside specs", f"Detected inline page.locator/getBy* calls in {len(inline)} spec file(s).", "RCA/self-healing should prefer pageObjects/pages/helper files; edit specs only when unavoidable.")
    if has_pw_config and not re.search(r"trace\s*:", config_text, flags=re.I):
        issue("low", "Trace collection not visible in Playwright config", "RCA is stronger with trace/video/screenshot evidence.", "Enable trace: 'on-first-retry', screenshot/video on failure through approved config update.")

    if not issues:
        actions.append({"priority": 1, "area": "framework", "action": "No structural alignment change required.", "why": "The framework has Playwright project evidence and reusable structure is acceptable.", "how_to_apply": "Continue normal execution and failed-only RCA/self-healing."})
    else:
        for idx, item in enumerate(issues, start=1):
            actions.append({"priority": idx, "area": "playwright_alignment", "action": item["safe_fix"], "why": item["detail"], "severity": item["severity"], "how_to_apply": "Use Fix failed tests safely / AI full-control framework fix so backup, approval, validation and rollback remain active."})

    strategy = {
        "for_humans": [
            "Understand mode detects Playwright alignment gaps and writes this report; it does not silently rewrite your enterprise framework.",
            "Fix mode uses this alignment memory plus failed-test evidence to patch only approved files with backup and rollback.",
            "RCA remains failed-only: passed scripts and unrelated files are not patched.",
        ],
        "rca_self_healing_order": [
            "1. Confirm exact failed test and retry history.",
            "2. Read Playwright console, JSON/html report, trace/video/screenshot paths and worker evidence.",
            "3. Map failed spec -> imported page -> pageObject/locator/helper/test data using the framework memory.",
            "4. Classify root cause: locator/DOM, not-interactable, timing, popup/permission, network/cert, data/fixture, assertion/product drift, or framework config.",
            "5. Patch smallest approved file first: pageObjects -> page methods/BasePage/helpers -> fixture/test data -> spec only if unavoidable.",
            "6. Rerun failed-only; rollback automatically if validation fails under strict policy.",
        ],
        "central_vm_rule": "In VM/VDI mode, RCA, source patching, AI memory and consolidated reports stay on the Central VM. Workers execute browsers and return evidence only.",
    }
    plan = {
        "ok": True,
        "stage": "playwright_framework_alignment_checked",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "framework_path": str(root),
        "aligned": not any(i.get("severity") in {"blocker", "high"} for i in issues),
        "issue_count": len(issues),
        "issues": issues,
        "recommended_actions": actions,
        "human_understandable_strategy": strategy,
        "report_url": "/artifacts/reports/existing-framework/playwright-framework-alignment.html",
    }
    _write_alignment_report(plan)
    return plan


def _write_alignment_report(plan: dict[str, Any]) -> None:
    def esc(v: Any) -> str:
        return str(v if v is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    rows = []
    for i in plan.get("issues") or []:
        rows.append(f"<tr><td>{esc(i.get('severity'))}</td><td>{esc(i.get('title'))}</td><td>{esc(i.get('detail'))}</td><td>{esc(i.get('safe_fix'))}</td></tr>")
    actions = ''.join(f"<li><b>{esc(a.get('severity') or 'info')}</b> — {esc(a.get('action'))}<br/><span>{esc(a.get('why'))}</span></li>" for a in (plan.get("recommended_actions") or []))
    strategy = plan.get("human_understandable_strategy") or {}
    order = ''.join(f"<li>{esc(x)}</li>" for x in (strategy.get("rca_self_healing_order") or []))
    html = f"""<!doctype html><html><head><meta charset='utf-8'/><title>Playwright Framework Alignment & RCA Strategy</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;background:#f8fafc;color:#0f172a;margin:24px}}table{{width:100%;border-collapse:collapse;background:white}}td,th{{border:1px solid #cbd5e1;padding:8px;vertical-align:top}}th{{background:#1e293b;color:white}}.card{{background:white;border:1px solid #cbd5e1;border-radius:12px;padding:16px;margin:14px 0}}.good{{background:#ecfdf5}}.warn{{background:#fff7ed}}</style></head><body>
<h1>Playwright Framework Alignment & RCA Strategy</h1>
<div class='card {'good' if plan.get('aligned') else 'warn'}'><b>Framework:</b> {esc(plan.get('framework_path'))}<br/><b>Aligned:</b> {esc(plan.get('aligned'))}<br/><b>Issue count:</b> {esc(plan.get('issue_count'))}</div>
<div class='card'><h2>Human-readable rule</h2><p>Understanding mode is safe and report-first. Actual source alignment changes are made only through approved self-healing/full-control fix with backup, validation and rollback.</p><p><b>Central VM rule:</b> {esc(strategy.get('central_vm_rule'))}</p></div>
<div class='card'><h2>Detected alignment gaps</h2><table><thead><tr><th>Severity</th><th>Gap</th><th>Why it matters</th><th>Safe alignment action</th></tr></thead><tbody>{''.join(rows) or '<tr><td colspan="4">No critical alignment gaps found.</td></tr>'}</tbody></table></div>
<div class='card'><h2>Recommended actions</h2><ol>{actions}</ol></div>
<div class='card'><h2>Robust RCA + Self-healing sequence</h2><ol>{order}</ol></div>
</body></html>"""
    EXISTING_ALIGNMENT_HTML.write_text(html, encoding="utf-8")
    EXISTING_ALIGNMENT_JSON.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _ai_framework_understanding(root: Path, provider: str, model: str, inventory: dict[str, Any]) -> dict[str, Any]:
    provider = (provider or "deterministic").strip().lower()
    if provider not in {"codex", "ollama"}:
        return {"used": False, "provider": provider, "message": "Deterministic static framework understanding used. Select Codex/Ollama for extra narrative guidance."}
    prompt = f"""
You are an enterprise Playwright framework understanding agent.
Return JSON only with keys: architecture_summary, pom_contract, execution_command_recommendation, rca_scope_rules, self_healing_patch_order, risks.

Analyze the following static inventory of an existing Playwright framework. Do not modify files.
Focus on preserving the user's existing framework and bypassing testcase generation.

Strict rules:
- Use existing tests/specs only; do not generate new functional testcases.
- Preserve Page Object Model: spec -> page class/method -> pageObjects/locator definitions.
- RCA/self-healing must only target failed specs and files imported by those failed specs.
- Never patch already-passed specs during failed-only RCA validation.
- Prefer stable Playwright locators: getByRole/getByTestId/getByLabel, then CSS/XPath only when justified.

Inventory:
{json.dumps(inventory, indent=2, ensure_ascii=False)[:26000]}
""".strip()
    try:
        if provider == "codex":
            result = CodexCliProvider(root, timeout_seconds=300).run(prompt)
            return {"used": True, "provider": "codex", "ok": result.ok, "message": (result.stdout if result.ok else result.stderr)[-10000:]}
        result = OllamaProvider(model=model).chat(prompt)
        return {"used": True, "provider": "ollama", "ok": result.ok, "message": (result.text if result.ok else result.error)[-10000:]}
    except Exception as exc:
        return {"used": True, "provider": provider, "ok": False, "message": f"AI framework understanding failed safely: {type(exc).__name__}: {exc}"}


def analyze_existing_framework(framework_path: str, provider: str = "deterministic", model: str = "llama3", base_url: str = "") -> dict[str, Any]:
    _ensure_dirs()
    root = _resolve_framework_path(framework_path)
    log_event("existing_framework", f"Analyzing existing Playwright framework: {root}", progress=8, details={"framework_path": str(root)})
    package_json = _load_package_json(root)
    spec_files = _find_files(root, SPEC_SUFFIXES, limit=1500)
    ts_files = _find_files(root, TS_SUFFIXES, limit=3000)
    dirs = _likely_dirs(root)
    inline = _inline_locator_findings(root, spec_files)
    scripts = package_json.get("scripts", {}) if isinstance(package_json, dict) else {}
    playwright_scripts = {k: v for k, v in scripts.items() if "playwright" in str(v).lower() or "e2e" in k.lower() or "test" == k.lower()}
    import_graph = _import_graph_for_specs(root, spec_files)
    inventory: dict[str, Any] = {
        "ok": True,
        "stage": "existing_framework_understood",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "framework_path": str(root),
        "base_url": normalize_base_url(base_url),
        "package_manager": _detect_package_manager(root),
        "has_package_json": (root / "package.json").exists(),
        "playwright_config_files": _playwright_config_files(root),
        "playwright_scripts": playwright_scripts,
        "total_code_files_seen": len(ts_files),
        "spec_count": len(spec_files),
        "sample_specs": [_rel_to(p, root) for p in spec_files[:60]],
        "directory_model": dirs,
        "spec_import_graph_sample": import_graph,
        "inline_locator_findings_in_specs": inline,
        "pom_compliance": _pom_score(dirs, inline, len(spec_files)),
        "execution_recommendation": {
            "default_command": "npx --no-install playwright test <targets> --project=<browser> --workers=1 --reporter=line,json,html",
            "bypass_testcase_generation": True,
            "target_scope": "existing framework specs discovered from the provided folder",
        },
        "strict_rules": [
            "Bypass Requirement/Input/Testcase/Generated Playwright phases for this mode.",
            "Do not copy or overwrite the user's framework into generated-playwright.",
            "Execute the framework in-place from the provided folder.",
            "RCA and self-healing must use failed-tests inventory only.",
            "Patch failed specs and their imported page/pageObject/helper files only.",
            "Prefer PageObjects first, then page methods/BasePage/helpers; avoid raw locator fixes inside specs.",
            "Robust RCA uses five signals before patching: DOM diff, trace timing, HAR diff, fixture/seed diff, and cross-run flakiness frequency.",
            "Assertion updates are blocked unless the assertion drift classifier marks the change as cosmetic and above semantic threshold.",
        ],
    }
    try:
        inventory["playwright_alignment"] = _playwright_alignment_plan(root, inventory, package_json if isinstance(package_json, dict) else {}, dirs, inline, spec_files)
    except Exception as exc:
        inventory["playwright_alignment"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "message": "Playwright alignment check failed safely; base understanding is still available."}
    # Agentic deep understanding is deterministic and always runs before AI/Codex/Ollama.
    # It maps folder roles, spec->page->pageObject dependencies, locator strategy, AUT hints,
    # and saves reusable project memory for RCA/self-healing.
    try:
        inventory["agentic_framework_understanding"] = build_deep_framework_understanding(root, inventory, base_url=normalize_base_url(base_url))
        inventory["agentic_framework_understanding_url"] = "/artifacts/reports/existing-framework/agentic-framework-understanding.html"
    except Exception as exc:
        inventory["agentic_framework_understanding"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "message": "Agentic framework understanding failed safely; base analysis is still available."}
    inventory["ai_understanding"] = _ai_framework_understanding(root, provider, model, inventory)
    try:
        inventory["framework_intelligence_v2"] = build_framework_intelligence_v2(root, inventory, base_url=normalize_base_url(base_url))
    except Exception as exc:
        inventory["framework_intelligence_v2"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "message": "Framework intelligence v2 failed safely; base analysis is still available."}
    EXISTING_INTELLIGENCE_JSON.write_text(json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    EXISTING_INTELLIGENCE_MD.write_text(_render_framework_markdown(inventory), encoding="utf-8")
    log_event("existing_framework", "Existing framework understanding completed. GUI can now execute existing specs without generating new testcases.", status="done", progress=100, details={"spec_count": len(spec_files), "pom_score": inventory["pom_compliance"]["score"]})
    return inventory


def _render_framework_markdown(inventory: dict[str, Any]) -> str:
    lines = [
        "# Existing Playwright Framework Intelligence",
        "",
        f"- Framework path: `{inventory.get('framework_path')}`",
        f"- Generated at: `{inventory.get('generated_at')}`",
        f"- Spec count: **{inventory.get('spec_count')}**",
        f"- POM grade: **{inventory.get('pom_compliance', {}).get('grade')}** ({inventory.get('pom_compliance', {}).get('score')}/100)",
        "",
        "## Important mode decision",
        "This mode bypasses requirement parsing, functional testcase generation, and generated Playwright script generation. It executes the provided framework in-place and uses failed-only RCA/self-healing when failures occur.",
        "",
        "## Discovered scripts",
        "```json",
        json.dumps(inventory.get("playwright_scripts", {}), indent=2, ensure_ascii=False),
        "```",
        "",
        "## Directory model",
        "```json",
        json.dumps(inventory.get("directory_model", {}), indent=2, ensure_ascii=False),
        "```",
        "",
        "## Strict rules",
    ]
    for rule in inventory.get("strict_rules", []):
        lines.append(f"- {rule}")
    v2 = inventory.get("framework_intelligence_v2") or {}
    if v2.get("ok"):
        lines.extend(["", "## Framework Intelligence V2", "- HTML: `generated-playwright/reports/existing-framework/framework-intelligence-v2.html`", f"- RAG chunks indexed: **{v2.get('rag_index', {}).get('chunk_count', 0)}**", "- Coverage: architecture, technology stack, trigger flows, normal flows, backend/API/DB hints, test data validation, VDI/VM/VPN hints."])
    alignment = inventory.get("playwright_alignment") or {}
    if alignment:
        lines.extend(["", "## Playwright Framework Alignment", f"- Aligned for execution: **{alignment.get('aligned')}**", f"- Issue count: **{alignment.get('issue_count', 0)}**", "- HTML: `generated-playwright/reports/existing-framework/playwright-framework-alignment.html`"])
        for item in (alignment.get("issues") or [])[:12]:
            lines.append(f"  - **{item.get('severity')}**: {item.get('title')} — {item.get('safe_fix')}")
    if inventory.get("inline_locator_findings_in_specs"):
        lines.extend(["", "## Inline locator warnings", "Some specs appear to call locators directly. Self-healing will still prefer moving fixes into page/pageObject/helper layers."])
    return "\n".join(lines) + "\n"


def _playwright_bin_exists(root: Path) -> bool:
    for rel in ["node_modules/@playwright/test", "node_modules/.bin/playwright", "node_modules/.bin/playwright.cmd"]:
        if (root / rel).exists():
            return True
    return False


def _ensure_runtime(root: Path, auto_install: bool = True) -> dict[str, Any]:
    status: dict[str, Any] = {
        "ok": False,
        "framework_path": str(root),
        "npm_available": bool(resolve_command("npm")),
        "npx_available": bool(resolve_command("npx")),
        "installed_before": _playwright_bin_exists(root),
        "steps": [],
    }
    if not (root / "package.json").exists():
        status["error"] = "package.json not found at the framework root. Please pass the Playwright project root folder."
        return status
    if not status["npm_available"] or not status["npx_available"]:
        status["error"] = "npm/npx not available. Install Node.js LTS and reopen the terminal/GUI."
        return status
    if not _playwright_bin_exists(root):
        if not auto_install:
            status["error"] = "Playwright dependencies missing. Run npm install in the existing framework folder."
            return status
        log_event("existing_framework", "Existing framework dependencies missing. Running npm install in the provided framework folder.", progress=18, details={"framework_path": str(root)})
        install = run_command(["npm", "install", "--registry=https://registry.npmjs.org/"], cwd=root, timeout=1200)
        status["steps"].append({"name": "npm_install", "ok": install.ok, "returncode": install.returncode, "stdout": install.stdout[-3000:], "stderr": install.stderr[-3000:], "error": install.error})
        if not install.ok:
            status["error"] = "npm install failed in the existing framework folder."
            return status
    version = run_command(["npx", "--no-install", "playwright", "--version"], cwd=root, timeout=60)
    status["steps"].append({"name": "playwright_version", "ok": version.ok, "stdout": version.stdout[-1000:], "stderr": version.stderr[-1000:], "error": version.error})
    if not version.ok:
        status["error"] = "Playwright CLI unavailable in the existing framework. Run npm install and retry."
        return status
    status["ok"] = True
    status["installed_after"] = _playwright_bin_exists(root)
    return status


def _parse_target_patterns(targets: str) -> list[str]:
    raw = (targets or "").strip()
    if not raw:
        return []
    return [x.strip().strip('"').strip("'") for x in re.split(r"[,\n]+", raw) if x.strip()]


def _ensure_headed_args(cmd: list[str]) -> list[str]:
    """Append Playwright headed flags to common custom test commands.

    Module 2 is intentionally optimized for visual debugging of existing
    frameworks. Some teams use custom commands such as `npx playwright test`,
    `npm test`, `npm run test:e2e`, `pnpm test`, or `yarn test`. The default
    command path already adds `--headed`; this helper protects custom-command
    paths so they do not silently fall back to headless execution.
    """
    lowered = [c.lower() for c in cmd]
    joined = " ".join(lowered)
    if "--headed" in lowered or "--ui" in lowered or "--debug" in lowered:
        return cmd
    # Direct Playwright command: npx playwright test ...
    if "playwright" in lowered and "test" in lowered:
        return [*cmd, "--headed"]
    # Package-manager test script. Forward headed to the underlying script.
    # npm/yarn/pnpm use `--` to forward arguments safely to scripts.
    if cmd and lowered[0] in {"npm", "pnpm", "yarn"} and ("test" in joined or "e2e" in joined or "playwright" in joined):
        if "--" in cmd:
            return [*cmd, "--headed"]
        return [*cmd, "--", "--headed"]
    return cmd


def _discover_playwright_test_targets(root: Path) -> dict[str, Any]:
    """Discover executable Playwright test scripts for default GUI execution.

    The normal Run & Fix workflow intentionally discovers only TypeScript/
    JavaScript Playwright spec/test files under tests/**.  Feature files under
    features/** are requirements/BDD assets, not executable Playwright Test
    scripts for this workflow, so they are skipped and reported separately.
    """
    spec_files = _find_executable_tests_under_tests(root, limit=5000)
    rel_specs = [_rel_to(p, root) for p in spec_files]
    skipped_feature_files = [_rel_to(p, root) for p in _find_files(root, FEATURE_SUFFIXES, limit=5000)]
    skipped_outside_tests = [
        _rel_to(p, root) for p in _find_files(root, EXECUTABLE_SPEC_SUFFIXES, limit=5000)
        if not _is_tests_folder_executable_spec(_rel_to(p, root))
    ]
    all_named_specs = [s for s in rel_specs if re.search(r"(^|/)ALL.*\.(spec|specs|test)\.(ts|js|mjs|cjs)$", s, flags=re.I)]
    plural_specs = [s for s in rel_specs if re.search(r"\.specs\.(ts|js|mjs|cjs)$", s, flags=re.I)]

    if not rel_specs:
        return {
            "ok": False,
            "strategy": "no_executable_tests_found_under_tests_folder",
            "test_root": "tests",
            "targets": [],
            "spec_count": 0,
            "total_discovered_spec_count": 0,
            "selected_specs": [],
            "sample_specs": [],
            "all_named_specs": [],
            "plural_specs": [],
            "skipped_feature_files": skipped_feature_files[:500],
            "skipped_outside_tests_folder": skipped_outside_tests[:500],
            "message": "No executable Playwright spec/test files were found under tests/**. Expected patterns include tests/**/*.spec.ts, tests/**/*.specs.ts and tests/**/*.test.ts. Feature files under features/** are intentionally not selected in this workflow.",
        }

    # Prefer explicit paths whenever practical. This avoids missing non-standard
    # .specs.ts files in frameworks whose Playwright config still uses defaults.
    if len(rel_specs) <= 250:
        return {
            "ok": True,
            "strategy": "explicit_tests_folder_executable_specs_only",
            "test_root": "tests",
            "targets": rel_specs,
            "spec_count": len(rel_specs),
            "total_discovered_spec_count": len(rel_specs),
            "selected_specs": rel_specs[:1000],
            "sample_specs": rel_specs[:120],
            "all_named_specs": all_named_specs[:200],
            "plural_specs": plural_specs[:200],
            "skipped_feature_files": skipped_feature_files[:500],
            "skipped_outside_tests_folder": skipped_outside_tests[:500],
            "message": "Executing every executable Playwright spec/test file found under tests/** explicitly. Feature files are skipped by design.",
        }

    def dir_has_specs(rel_dir: str) -> tuple[bool, list[str]]:
        p = root / rel_dir
        prefix = rel_dir.lower().rstrip("/") + "/"
        matches = [s for s in rel_specs if s.lower().startswith(prefix)]
        return p.exists() and p.is_dir() and bool(matches), matches

    for rel_dir in ["tests/specs", "tests/e2e", "tests/integration", "tests"]:
        ok, matches = dir_has_specs(rel_dir)
        if ok:
            msg = f"Large suite detected. Executing folder '{rel_dir}' to avoid Windows command length limits. Selected executable specs are shown in preview."
            if any(s in plural_specs for s in matches):
                msg += " This folder contains .specs.ts files; ensure your playwright.config testMatch supports them, or run selected files explicitly in smaller batches."
            return {
                "ok": True,
                "strategy": "large_suite_tests_folder_scope",
                "test_root": rel_dir,
                "targets": [rel_dir],
                "spec_count": len(matches),
                "total_discovered_spec_count": len(rel_specs),
                "selected_specs": matches[:1000],
                "sample_specs": matches[:120],
                "all_named_specs": [s for s in all_named_specs if s in matches][:200],
                "plural_specs": [s for s in plural_specs if s in matches][:200],
                "skipped_feature_files": skipped_feature_files[:500],
                "skipped_outside_tests_folder": skipped_outside_tests[:500],
                "message": msg,
            }

    return {
        "ok": True,
        "strategy": "large_suite_explicit_tests_folder_specs",
        "test_root": "tests",
        "targets": rel_specs[:250],
        "spec_count": len(rel_specs),
        "total_discovered_spec_count": len(rel_specs),
        "selected_specs": rel_specs[:1000],
        "sample_specs": rel_specs[:120],
        "all_named_specs": all_named_specs[:200],
        "plural_specs": plural_specs[:200],
        "skipped_feature_files": skipped_feature_files[:500],
        "skipped_outside_tests_folder": skipped_outside_tests[:500],
        "message": "Large tests/** suite detected. Preview shows all executable tests; default run scope is capped to explicit files to avoid command-length problems. Use module/include filters for exact batches.",
    }


def preview_existing_framework_tests(framework_path: str) -> dict[str, Any]:
    """Return exactly what the GUI will execute before running Playwright."""
    _ensure_dirs()
    root = _resolve_framework_path(framework_path)
    intelligence = analyze_existing_framework(str(root), provider="deterministic", base_url="")
    discovered_scope = _discover_playwright_test_targets(root)
    log_event(
        "module2_existing_framework",
        f"Test discovery completed. Selected {discovered_scope.get('spec_count', 0)} spec file(s) from {discovered_scope.get('test_root') or 'discovered scope'} before execution.",
        status="ok" if discovered_scope.get("ok") else "warning",
        progress=100,
        details={"framework_path": str(root), "discovered_scope": discovered_scope},
    )
    return {
        "ok": bool(discovered_scope.get("ok")),
        "stage": "existing_framework_test_discovery_completed",
        "framework_path": str(root),
        "framework_intelligence": intelligence,
        "selected_execution_scope": discovered_scope,
        "message": "These are the existing Playwright tests selected for execution. Review this list, then click Run all selected existing tests.",
    }



def _split_filter_terms(value: str) -> list[str]:
    """Split GUI include/exclude filters into simple lowercase tokens."""
    return [x.strip().lower().replace("\\", "/") for x in re.split(r"[,\n;]+", value or "") if x.strip()]


def _apply_test_selection_filters(rel_specs: list[str], module_folder: str = "", include_text: str = "", exclude_text: str = "") -> dict[str, Any]:
    """Filter discovered specs for the GUI selectable-test workflow.

    This is deliberately path-based and deterministic.  AI/RAG finds and
    explains the framework, but the user remains in control of which scripts are
    executed or skipped.
    """
    folder = (module_folder or "").strip().strip('"').strip("'").replace("\\", "/").strip("/").lower()
    include_terms = _split_filter_terms(include_text)
    exclude_terms = _split_filter_terms(exclude_text)
    selected: list[str] = []
    skipped: list[dict[str, str]] = []

    for spec in rel_specs:
        low = spec.lower().replace("\\", "/")
        reason = ""
        if folder and not (low == folder or low.startswith(folder + "/") or ("/" + folder + "/") in ("/" + low)):
            reason = f"outside selected folder/filter '{module_folder}'"
        elif include_terms and not any(term in low for term in include_terms):
            reason = "does not match include filter"
        elif exclude_terms and any(term in low for term in exclude_terms):
            reason = "matched exclude filter"
        if reason:
            skipped.append({"spec": spec, "reason": reason})
        else:
            selected.append(spec)

    return {
        "selected_specs": selected,
        "skipped_specs": skipped,
        "selected_count": len(selected),
        "skipped_count": len(skipped),
        "module_folder_filter": module_folder,
        "include_filters": include_terms,
        "exclude_filters": exclude_terms,
    }


def preview_existing_framework_tests_for_selection(
    framework_path: str,
    module_folder: str = "",
    include_text: str = "",
    exclude_text: str = "",
) -> dict[str, Any]:
    """Return a user-selectable list of specs with include/exclude filters.

    The previous preview only summarized the discovered scope.  This version is
    designed for non-technical users: it shows every discovered spec, lets the
    GUI render checkboxes, and preserves the selection into project memory so the
    exact execution choice is auditable.
    """
    _ensure_dirs()
    root = _resolve_framework_path(framework_path)
    intelligence = analyze_existing_framework(str(root), provider="deterministic", base_url="")
    discovered_scope = _discover_playwright_test_targets(root)
    all_specs = list(discovered_scope.get("selected_specs") or discovered_scope.get("targets") or [])
    # If the selected scope is folder based, use a fresh full file scan so the GUI
    # can still show individual checkboxes.
    if not all_specs or all(s and not str(s).lower().endswith(EXECUTABLE_SPEC_SUFFIXES) for s in all_specs):
        all_specs = [_rel_to(p, root) for p in _find_executable_tests_under_tests(root, limit=5000)]
    all_specs = sorted(dict.fromkeys(
        str(s).replace("\\", "/") for s in all_specs
        if str(s).strip() and _is_tests_folder_executable_spec(str(s))
    ))
    filtered = _apply_test_selection_filters(all_specs, module_folder=module_folder, include_text=include_text, exclude_text=exclude_text)
    test_case_inventory = _build_test_case_inventory(root, filtered["selected_specs"])
    selection = {
        "ok": bool(all_specs),
        "stage": "existing_framework_selectable_test_discovery_completed",
        "framework_path": str(root),
        "total_discovered_spec_count": len(all_specs),
        "all_specs": all_specs,
        "selected_specs": filtered["selected_specs"],
        "skipped_specs": filtered["skipped_specs"],
        "selected_count": filtered["selected_count"],
        "skipped_count": filtered["skipped_count"],
        "total_test_case_count": test_case_inventory.get("total_test_case_count", 0),
        "selected_test_case_count": test_case_inventory.get("total_test_case_count", 0),
        "test_case_inventory": test_case_inventory,
        "filters": {
            "module_folder": module_folder,
            "include_text": include_text,
            "exclude_text": exclude_text,
            "include_terms": filtered["include_filters"],
            "exclude_terms": filtered["exclude_filters"],
        },
        "selected_execution_scope": {
            **discovered_scope,
            "strategy": "user_selectable_existing_specs",
            "targets": filtered["selected_specs"],
            "selected_specs": filtered["selected_specs"],
            "spec_count": filtered["selected_count"],
            "test_case_count": test_case_inventory.get("total_test_case_count", 0),
            "total_test_case_count": test_case_inventory.get("total_test_case_count", 0),
            "test_case_inventory": test_case_inventory,
            "sample_specs": filtered["selected_specs"][:120],
            "message": "User can expand each spec, see contained Playwright test cases, and select either whole specs or individual test cases before execution.",
        },
        "framework_intelligence": intelligence,
        "message": "Test selection is ready. Only executable Playwright spec/test files under tests/** are shown. Select the scripts you want to run, then click Run chosen tests.",
    }
    sel_path = EXISTING_CACHE_DIR / "latest-user-test-selection.json"
    sel_path.write_text(json.dumps(selection, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log_event(
        "module2_existing_framework",
        f"Selectable test discovery completed: {filtered['selected_count']} spec file(s), {test_case_inventory.get('total_test_case_count', 0)} test case(s) selected, {filtered['skipped_count']} skipped.",
        status="ok" if filtered["selected_count"] else "warning",
        progress=100,
        details={"framework_path": str(root), "filters": selection["filters"], "selected_count": filtered["selected_count"]},
    )
    return selection


def execute_selected_existing_framework_tests(
    framework_path: str,
    selected_tests: str,
    project: str = "auto",
    headed: bool = True,
    base_url: str = "",
    execution_mode: str = "sequential",
    test_command: str = "",
    use_mcp_assist: bool = True,
) -> dict[str, Any]:
    """Run only user-selected existing specs from the external framework."""
    root = _resolve_framework_path(framework_path)
    chosen = _parse_target_patterns(selected_tests)
    chosen = sorted(dict.fromkeys(str(s).replace("\\", "/") for s in chosen if str(s).strip()))
    if not chosen:
        payload = {
            "ok": False,
            "stage": "existing_framework_selected_run_blocked_no_tests",
            "framework_path": str(root),
            "message": "No test scripts were selected. Click 'Find scripts in framework', tick one or more scripts, then click 'Run chosen tests'.",
        }
        log_event("existing_framework_selected_run", payload["message"], status="error", progress=100, details=payload)
        return payload
    invalid = [s for s in chosen if not (root / _strip_playwright_line_selector(s)).exists()]
    non_executable_or_outside_tests = [s for s in chosen if not _is_tests_folder_executable_spec(s)]
    if invalid or non_executable_or_outside_tests:
        payload = {
            "ok": False,
            "stage": "existing_framework_selected_run_blocked_invalid_tests",
            "framework_path": str(root),
            "invalid_tests": invalid,
            "non_executable_or_outside_tests_folder": non_executable_or_outside_tests,
            "selected_tests": chosen,
            "message": "Some selected items are not executable Playwright spec/test files under tests/** or do not exist. Refresh the test list; feature files are intentionally skipped.",
        }
        log_event("existing_framework_selected_run", payload["message"], status="error", progress=100, details=payload)
        return payload
    selection_record = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "framework_path": str(root),
        "selected_tests": chosen,
        "selected_count": len(chosen),
        "selected_spec_count": len(sorted(dict.fromkeys(_strip_playwright_line_selector(x) for x in chosen))),
        "selected_test_case_selector_count": len([x for x in chosen if _is_playwright_line_selector(x)]),
        "mode": "headed" if headed else "headless",
        "project": _normalize_project(project) or "auto/all",
        "message": "User-selected existing Playwright scripts were executed. Unselected scripts were intentionally skipped.",
    }
    (EXISTING_CACHE_DIR / "last-executed-user-selection.json").write_text(json.dumps(selection_record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log_event("existing_framework_selected_run", f"Running {len(chosen)} user-selected existing Playwright target(s).", status="running", progress=12, details=selection_record)
    result = execute_existing_framework(
        framework_path=str(root),
        project=project,
        headed=headed,
        base_url=base_url,
        execution_mode=execution_mode,
        shards=1,
        targets="\n".join(chosen),
        test_command=test_command,
        auto_install=True,
        use_mcp_assist=use_mcp_assist,
    )
    try:
        from qa_pipeline.core.distributed_history import append_execution_history
        append_execution_history(str(root), {
            "type": "selected_test_execution",
            "stage": "existing_framework_user_selected_tests_completed",
            "ok": bool(result.get("ok")),
            "selected_tests": chosen,
            "selected_count": len(chosen),
            "execution": {k: result.get(k) for k in ["ok", "returncode", "failed_count", "stage", "message"]},
        }, mirror_to_framework=True)
    except Exception as exc:
        log_event("framework_history", f"Could not write selected execution history: {type(exc).__name__}: {exc}", status="warning", progress=100)
    return {
        "ok": bool(result.get("ok")),
        "stage": "existing_framework_user_selected_tests_completed",
        "selection": selection_record,
        "existing_framework_execution": result,
        "playwright_html_report_url": result.get("playwright_html_report_url") or "/artifacts/reports/existing-framework/html/index.html",
        "message": f"Executed {len(chosen)} chosen existing Playwright target(s). Unselected scripts/test cases were not executed.",
    }

def _normalize_project(project: str) -> str:
    value = (project or "").strip()
    if value.lower() in {"", "auto", "all", "detect", "default", "none"}:
        return ""
    return value



def _is_cucumber_framework(root: Path) -> bool:
    return any((root / name).exists() for name in ["cucumber.js", "cucumber.mjs", "cucumber.cjs"]) or (root / "features").exists() and ((root / "src" / "step-definitions").exists() or (root / "step-definitions").exists())

def _is_feature_target(targets: list[str]) -> bool:
    return bool(targets) and all(str(t).lower().endswith(".feature") for t in targets)

def _build_command(root: Path, project: str, headed: bool, targets: list[str], test_command: str = "") -> list[str]:
    project = _normalize_project(project)
    if test_command.strip():
        import shlex
        cmd = shlex.split(test_command.strip())
        if "{targets}" in cmd:
            idx = cmd.index("{targets}")
            cmd = cmd[:idx] + targets + cmd[idx + 1:]
        if headed:
            cmd = _ensure_headed_args(cmd)
        return _append_playwright_timeout_arg(cmd)
    if _is_feature_target(targets) or (_is_cucumber_framework(root) and any(str(t).lower().endswith(".feature") for t in targets)):
        args = ["npx", "--no-install", "cucumber-js", *targets, "--format", "progress-bar", "--format", "json:reports/cucumber-json/cucumber-aiqa.json", "--format", "html:reports/html-report/cucumber-report.html"]
        return args
    args = ["npx", "--no-install", "playwright", "test", *targets]
    if project:
        args.append(f"--project={project}")
    args.extend(["--workers=1", "--reporter=line,json,html", f"--timeout={_astraheal_max_wait_ms()}", "--retries=1"])
    if headed:
        args.append("--headed")
    return args



def _resolve_first_arg(args: list[str]) -> tuple[list[str], str | None]:
    """Resolve npm/npx/playwright wrappers safely, especially on Windows."""
    if not args:
        return args, "empty command"
    resolved = resolve_command(args[0])
    if not resolved:
        return args, f"command not found: {args[0]}"
    return [resolved, *args[1:]], None


def _write_execution_launcher(root: Path, args: list[str], env: dict[str, str], title: str) -> Path:
    """Write a debuggable launcher script beside the external framework reports."""
    run_dir = root / "reports" / "existing-framework"
    run_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = run_dir / "RUN_EXISTING_PLAYWRIGHT_HEADED.cmd"
        cmdline = subprocess.list2cmdline(args)
        script.write_text(
            "@echo off\r\n"
            "setlocal enableextensions\r\n"
            f"echo [{title}] Starting at %DATE% %TIME%\r\n"
            f"echo Framework folder: {root}\r\n"
            "echo.\r\n"
            "echo Node/NPM/NPX locations:\r\n"
            "where node\r\n"
            "where npm\r\n"
            "where npx\r\n"
            "echo.\r\n"
            f"cd /d {subprocess.list2cmdline([str(root)])}\r\n"
            f"echo Command: {cmdline}\r\n"
            f"{cmdline}\r\n"
            "set EXITCODE=%ERRORLEVEL%\r\n"
            "echo.\r\n"
            "echo Playwright command exited with code %EXITCODE%\r\n"
            "exit /b %EXITCODE%\r\n",
            encoding="utf-8",
        )
    else:
        import shlex
        script = run_dir / "run_existing_playwright_headed.sh"
        cmdline = " ".join(shlex.quote(x) for x in args)
        script.write_text(
            "#!/usr/bin/env bash\nset -o pipefail\n"
            f"echo '[{title}] Starting'\n"
            f"echo 'Framework folder: {root}'\n"
            "command -v node || true\ncommand -v npm || true\ncommand -v npx || true\n"
            f"cd {shlex.quote(str(root))}\n"
            f"echo 'Command: {cmdline}'\n"
            f"{cmdline}\n"
            "code=$?\necho \"Playwright command exited with code $code\"\nexit $code\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
    return script


def _write_execution_log(root: Path, execution: dict[str, Any]) -> Path:
    log_path = root / "reports" / "existing-framework" / "execution-console.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    text = [
        f"Command: {execution.get('command')}",
        f"CWD: {execution.get('cwd')}",
        f"Return code: {execution.get('returncode')}",
        f"Duration seconds: {execution.get('duration_seconds')}",
        "",
        "===== STDOUT/STDERR =====",
        str(execution.get("stdout", "")),
        "",
        "===== STDERR/ERROR =====",
        str(execution.get("stderr", "")),
        str(execution.get("error", "")),
    ]
    log_path.write_text("\n".join(text), encoding="utf-8", errors="replace")
    return log_path


def _run_streaming(args: list[str], root: Path, env: dict[str, str], title: str, start_pct: int = 30, end_pct: int = 92) -> dict[str, Any]:
    """Run Playwright for an external framework and stream combined output.

    This fixes the previous silent-failure pattern where stdout was read but
    stderr was only read after process completion. If Playwright failed early on
    stderr, the GUI could show generic progress without a useful failure report.
    """
    started = time.time()
    output_lines: list[str] = []
    final_args, resolution_error = _resolve_first_arg(args)
    command_display = " ".join(args)
    resolved_command_display = " ".join(final_args)
    launcher = _write_execution_launcher(root, final_args if not resolution_error else args, env, title)
    if resolution_error:
        execution = {
            "ok": False,
            "returncode": None,
            "command": command_display,
            "resolved_command": resolved_command_display,
            "launcher_script": str(launcher),
            "cwd": str(root),
            "stdout": "",
            "stderr": resolution_error,
            "error": resolution_error,
            "duration_seconds": round(time.time() - started, 2),
        }
        _write_execution_log(root, execution)
        log_event("existing_framework", f"{title} could not start: {resolution_error}", status="error", progress=end_pct, details=execution)
        return execution
    try:
        log_event("existing_framework", f"{title}: starting real Playwright process.", progress=start_pct, details={"command": command_display, "resolved_command": resolved_command_display, "cwd": str(root), "launcher_script": str(launcher)})
        # On Windows run the generated .cmd through cmd.exe so npx.cmd/npm.cmd
        # wrappers execute exactly like they do from the user's terminal.
        if os.name == "nt":
            popen_args = ["cmd.exe", "/d", "/s", "/c", str(launcher)]
        else:
            popen_args = [str(launcher)]
        proc = subprocess.Popen(
            popen_args,
            cwd=str(root),
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
        )
        assert proc.stdout is not None
        last_log = 0.0
        for line in proc.stdout:
            line = line.rstrip("\n")
            output_lines.append(line)
            now = time.time()
            if now - last_log > 0.6:
                pct = min(end_pct, start_pct + int((now - started) % max(end_pct - start_pct, 1)))
                log_event("existing_framework", f"{title}: {line[-260:]}", progress=pct, details={"command": command_display, "launcher_script": str(launcher)})
                last_log = now
        returncode = proc.wait()
        duration = round(time.time() - started, 2)
        combined = "\n".join(output_lines)
        ok = returncode == 0
        execution = {
            "ok": ok,
            "returncode": returncode,
            "command": command_display,
            "resolved_command": resolved_command_display,
            "launcher_script": str(launcher),
            "cwd": str(root),
            "stdout": combined[-30000:],
            "stderr": "",
            "duration_seconds": duration,
        }
        _write_execution_log(root, execution)
        log_event("existing_framework", f"{title} {'passed' if ok else 'completed with issue'} in {duration}s.", status="done" if ok else "warning", progress=end_pct, details={"returncode": returncode, "launcher_script": str(launcher)})
        return execution
    except Exception as exc:
        execution = {
            "ok": False,
            "returncode": None,
            "command": command_display,
            "resolved_command": resolved_command_display,
            "launcher_script": str(launcher),
            "cwd": str(root),
            "stdout": "\n".join(output_lines)[-30000:],
            "stderr": f"{type(exc).__name__}: {exc}",
            "error": f"{type(exc).__name__}: {exc}",
            "duration_seconds": round(time.time() - started, 2),
        }
        _write_execution_log(root, execution)
        log_event("existing_framework", f"{title} failed to start or stream: {type(exc).__name__}: {exc}", status="error", progress=end_pct, details=execution)
        return execution


def _playwright_execution_evidence(root: Path, execution: dict[str, Any]) -> dict[str, Any]:
    """Check whether Playwright actually ran tests and produced artifacts."""
    text = (str(execution.get("stdout", "")) + "\n" + str(execution.get("stderr", "")) + "\n" + str(execution.get("error", ""))).lower()
    html_exists = (root / "reports" / "existing-framework" / "html" / "index.html").exists() or (root / "playwright-report" / "index.html").exists()
    json_exists = (root / "reports" / "existing-framework" / "results.json").exists() or (root / "reports" / "results.json").exists()
    test_results_exists = (root / "reports" / "existing-framework" / "test-results").exists() or (root / "test-results").exists()
    no_tests = "no tests found" in text or "did not expect test()" in text
    started_markers = [
        "running ",
        "passed",
        "failed",
        "timed out",
        "test-results",
        "playwright report",
        "browser",
        "chromium",
        "firefox",
        "webkit",
        "cucumber",
        "scenario",
        "features/",
    ]
    has_text_evidence = any(m in text for m in started_markers)
    return {
        "html_report_found": html_exists,
        "json_report_found": json_exists,
        "test_results_folder_found": test_results_exists,
        "stdout_or_stderr_has_playwright_markers": has_text_evidence,
        "no_tests_found_message": no_tests,
        "likely_process_started": bool(has_text_evidence or html_exists or json_exists or test_results_exists),
    }


def _persist_execution_report(report: dict[str, Any]) -> None:
    _ensure_dirs()
    (EXISTING_REPORTS_DIR / "execution-report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _copy_external_artifacts(root: Path) -> dict[str, Any]:
    copied: dict[str, Any] = {"html_copied": False, "json_copied": False, "sources": []}
    # Copy our forced output paths first. The source can equal the destination when
    # the built-in generated-playwright folder is used as a smoke-test existing framework.
    html_candidates = [root / "reports" / "existing-framework" / "html", root / "playwright-report", root / "reports" / "html-report"]
    json_candidates = [root / "reports" / "existing-framework" / "results.json", root / "reports" / "results.json", root / "reports" / "cucumber-json" / "cucumber-aiqa.json", root / "reports" / "cucumber-json" / "cucumber.json"]
    html_source = next((src for src in html_candidates if (src / "index.html").exists()), None)
    if html_source:
        if html_source.resolve() == EXISTING_HTML_DIR.resolve():
            copied["html_copied"] = True
            copied["sources"].append(str(html_source))
        else:
            if EXISTING_HTML_DIR.exists():
                shutil.rmtree(EXISTING_HTML_DIR, ignore_errors=True)
            shutil.copytree(html_source, EXISTING_HTML_DIR, dirs_exist_ok=True)
            copied["html_copied"] = True
            copied["sources"].append(str(html_source))
    for src in json_candidates:
        if src.exists():
            EXISTING_RESULTS_JSON.parent.mkdir(parents=True, exist_ok=True)
            if src.resolve() != EXISTING_RESULTS_JSON.resolve():
                shutil.copy2(src, EXISTING_RESULTS_JSON)
            copied["json_copied"] = True
            copied["sources"].append(str(src))
            break
    if not copied["html_copied"]:
        _write_fallback_html("Existing framework Playwright report", {"message": "Native HTML report was not found after execution.", "sources_checked": [str(s) for s in html_candidates]})
    return copied


def _write_fallback_html(title: str, details: dict[str, Any]) -> None:
    EXISTING_HTML_DIR.mkdir(parents=True, exist_ok=True)
    body = json.dumps(details, indent=2, ensure_ascii=False)
    (EXISTING_HTML_DIR / "index.html").write_text(f"""<!doctype html><html><head><meta charset='utf-8'/><title>{title}</title>
<style>body{{font-family:Arial,sans-serif;margin:24px;background:#f8fafc;color:#111827}}.card{{background:white;border:1px solid #dbe3ef;border-radius:14px;padding:16px;margin:14px 0}}pre{{white-space:pre-wrap;background:#111827;color:#d1fae5;padding:14px;border-radius:10px}}</style></head><body>
<h1>{title}</h1><div class='card'><p>The AI QA Pipeline generated this fallback page because the existing framework did not produce a native HTML report in the expected location.</p></div><div class='card'><h2>Details</h2><pre>{body}</pre></div></body></html>""", encoding="utf-8")


def _normalize_existing_spec_path(value: Any, root: Path | None = None) -> str:
    """Return a stable project-relative spec path for reporting/comparison.

    Playwright JSON sometimes reports files relative to ``testDir`` (for example
    ``ui/login.spec.ts``) while user selections and failed inventory usually use
    ``tests/ui/login.spec.ts``.  Without this normalization the combined
    first-run/rerun matrix shows duplicate rows and wrong totals.
    """
    v = str(value or "").replace("\\", "/").strip().strip('"\'`')
    if not v:
        return ""
    # Remove line/column suffixes only when they appear after a spec filename.
    v = re.sub(r"(\.(?:specs|spec|test)\.(?:ts|tsx|js|jsx|mjs|cjs))(?::\d+){1,2}$", r"\1", v, flags=re.I)
    try:
        if root and Path(v).is_absolute():
            v = str(Path(v).resolve().relative_to(root.resolve())).replace("\\", "/")
    except Exception:
        pass
    # Trim any absolute prefix before the project tests folder.
    low = v.lower()
    idx = low.find("/tests/")
    if idx >= 0:
        v = v[idx + 1:]
    v = re.sub(r"^\./+", "", v).replace("//", "/")
    # If Playwright reported a file relative to testDir, map it back to tests/...
    # when that file exists.  This keeps display paths and matching consistent.
    if root and v and not v.lower().startswith("tests/"):
        try:
            if (root / "tests" / v).exists():
                v = "tests/" + v
        except Exception:
            pass
    return v


def _spec_compare_key(value: Any) -> str:
    v = _normalize_existing_spec_path(value).lower().strip("/")
    if v.startswith("tests/"):
        v = v[len("tests/"):]
    return v


def _test_title_text(parts: list[Any] | tuple[Any, ...] | None, title: Any = "") -> str:
    values = [str(x).strip() for x in (parts or []) if str(x).strip()]
    t = str(title or "").strip()
    if t and (not values or values[-1] != t):
        values.append(t)
    return " › ".join(values).strip(" ›")


def _test_case_id(spec: Any, title: Any = "", project: Any = "") -> str:
    title_key = re.sub(r"\s+", " ", str(title or "").strip()).lower()
    project_key = str(project or "").strip().lower()
    # Do not include line/column because self-healing patches can move code.
    return "::".join([_spec_compare_key(spec), project_key, title_key]).strip(":")


def _case_record(spec: Any, title: Any = "", status: str = "unknown", project: Any = "", errors: Any = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    display_spec = _normalize_existing_spec_path(spec)
    rec = {
        "id": _test_case_id(display_spec, title, project),
        "spec": display_spec,
        "title": str(title or "").strip(),
        "projectName": project,
        "status": str(status or "unknown").lower(),
        "errors": errors or [],
    }
    if extra:
        rec.update(extra)
    return rec


def _inventory_test_cases(inventory: dict[str, Any], root: Path | None = None) -> list[dict[str, Any]]:
    """Return all test-case records, falling back to spec records for legacy inventories."""
    records: list[dict[str, Any]] = []
    for item in inventory.get("all_test_cases") or inventory.get("test_cases") or []:
        if isinstance(item, dict):
            spec = _normalize_existing_spec_path(item.get("spec") or item.get("file"), root=root)
            title = item.get("title") or item.get("name") or ""
            project = item.get("projectName") or item.get("project") or ""
            status = item.get("status") or "unknown"
            if spec:
                records.append(_case_record(spec, title, status, project, item.get("errors") or [], {k: v for k, v in item.items() if k not in {"id", "spec", "file", "title", "name", "status", "project", "projectName", "errors"}}))
    if records:
        return records
    failed = {_spec_compare_key(s) for s in inventory.get("failed_specs") or []}
    passed = {_spec_compare_key(s) for s in inventory.get("passed_specs") or []}
    all_specs = list(inventory.get("all_specs") or inventory.get("target_args") or [])
    if not all_specs:
        all_specs = list(inventory.get("failed_specs") or []) + list(inventory.get("passed_specs") or [])
    seen: set[str] = set()
    for spec in all_specs:
        display = _normalize_existing_spec_path(spec, root=root)
        key = _spec_compare_key(display)
        if not key or key in seen:
            continue
        seen.add(key)
        status = "failed" if key in failed else ("passed" if key in passed or failed else "unknown")
        records.append(_case_record(display, "", status, "", [], {"granularity": "spec_file_fallback"}))
    return records


def _dedupe_case_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for rec in records or []:
        spec = _normalize_existing_spec_path(rec.get("spec") or rec.get("file"))
        if not spec:
            continue
        title = rec.get("title") or rec.get("name") or ""
        project = rec.get("projectName") or rec.get("project") or ""
        key = rec.get("id") or _test_case_id(spec, title, project)
        normalized = {**rec, "id": key, "spec": spec, "title": str(title or "").strip(), "projectName": project, "status": str(rec.get("status") or "unknown").lower()}
        if key not in merged:
            merged[key] = normalized
            order.append(key)
            continue
        old = merged[key]
        # Failed status has priority; otherwise keep the richer title/errors.
        if normalized.get("status") in {"failed", "timedout", "interrupted"}:
            old.update(normalized)
        elif old.get("status") not in {"failed", "timedout", "interrupted"}:
            if len(json.dumps(normalized, ensure_ascii=False)) > len(json.dumps(old, ensure_ascii=False)):
                old.update(normalized)
    return [merged[k] for k in order]


def _walk_playwright_json(data: Any, root: Path | None = None) -> dict[str, Any]:
    all_specs: set[str] = set()
    failed_specs: set[str] = set()
    passed_specs: set[str] = set()
    failed_tests: list[dict[str, Any]] = []
    all_test_cases: list[dict[str, Any]] = []
    spec_statuses: dict[str, str] = {}
    test_statuses: dict[str, str] = {}

    def norm_file(value: str) -> str:
        return _normalize_existing_spec_path(value, root=root)

    def final_status_for_test(test: dict[str, Any]) -> tuple[str, list[Any]]:
        results = [r for r in (test.get("results") or []) if isinstance(r, dict)]
        if results:
            status = str(results[-1].get("status") or "unknown").lower()
            errors: list[Any] = []
            for result in results:
                if str(result.get("status") or "").lower() in {"failed", "timedout", "interrupted"}:
                    errors.extend(result.get("errors") or ([result.get("error")] if result.get("error") else []))
            return status, errors
        status = str(test.get("status") or test.get("outcome") or "unknown").lower()
        return status, []

    def visit_suite(suite: dict[str, Any], inherited_file: str = "", inherited_titles: list[str] | None = None) -> None:
        inherited_titles = list(inherited_titles or [])
        file = norm_file(suite.get("file") or inherited_file or "")
        suite_title = str(suite.get("title") or "").strip()
        # Prefer Playwright's titlePath when available; it usually gives clean hierarchy.
        title_path = [str(x).strip() for x in (suite.get("titlePath") or inherited_titles) if str(x).strip()]
        if suite_title and (not title_path or title_path[-1] != suite_title):
            title_path.append(suite_title)
        for spec in suite.get("specs") or []:
            if not isinstance(spec, dict):
                continue
            spec_file = norm_file(spec.get("file") or file)
            if spec_file:
                all_specs.add(spec_file)
            title = _test_title_text(title_path, spec.get("title", ""))
            spec_failed = False
            spec_has_pass = False
            for test in spec.get("tests") or []:
                if not isinstance(test, dict):
                    continue
                project = test.get("projectName") or test.get("projectId") or ""
                status, errors = final_status_for_test(test)
                extra = {
                    "line": spec.get("line"),
                    "column": spec.get("column"),
                    "expectedStatus": test.get("expectedStatus"),
                    "outcome": test.get("outcome"),
                    "attempt_count": len(test.get("results") or []),
                }
                rec = _case_record(spec_file, title, status, project, errors, extra)
                all_test_cases.append(rec)
                test_statuses[rec["id"]] = status
                if status in {"failed", "timedout", "interrupted"}:
                    spec_failed = True
                    failed_tests.append(rec)
                elif status in {"passed", "skipped", "expected", "flaky"}:
                    spec_has_pass = True
            if spec_file:
                if spec_failed:
                    failed_specs.add(spec_file)
                    spec_statuses[spec_file] = "failed"
                elif spec_has_pass or spec.get("tests"):
                    passed_specs.add(spec_file)
                    spec_statuses.setdefault(spec_file, "passed")
        for child in suite.get("suites") or []:
            if isinstance(child, dict):
                visit_suite(child, file, title_path)

    if isinstance(data, dict):
        for suite in data.get("suites") or []:
            if isinstance(suite, dict):
                visit_suite(suite)
    all_test_cases = _dedupe_case_records(all_test_cases)
    failed_test_cases = [r for r in all_test_cases if str(r.get("status") or "").lower() in {"failed", "timedout", "interrupted"}]
    passed_test_cases = [r for r in all_test_cases if r.get("id") not in {x.get("id") for x in failed_test_cases} and str(r.get("status") or "").lower() in {"passed", "skipped", "expected", "flaky"}]
    return {
        "all_specs": sorted(all_specs),
        "failed_specs": sorted(failed_specs),
        "passed_specs": sorted(passed_specs - failed_specs),
        "failed_tests": failed_test_cases,
        "all_test_cases": all_test_cases,
        "failed_test_cases": failed_test_cases,
        "passed_test_cases": passed_test_cases,
        "test_case_count": len(all_test_cases),
        "failed_test_case_count": len(failed_test_cases),
        "passed_test_case_count": len(passed_test_cases),
        "spec_statuses": spec_statuses,
        "test_statuses": test_statuses,
    }

def _extract_failed_specs_from_stdout(text: str, root: Path) -> list[str]:
    """Extract failed spec files from Playwright console output.

    Important enterprise fix: migrated suites sometimes use `.specs.ts`
    instead of `.spec.ts`.  The previous regex missed `.specs.ts`, so
    the browser could execute and fail correctly while RCA/self-healing saw
    an empty failed inventory.
    """
    found: set[str] = set()
    normalized = (text or "").replace("\\", "/")
    patterns = [
        r"((?:[A-Za-z]:)?/?[\w ._@()\-/]+?\.(?:specs|spec|test)\.(?:ts|tsx|js|jsx|mjs|cjs))(?::\d+)?",
        r"›\s*((?:tests|specs|e2e|src)/[^\n:]+?\.(?:specs|spec|test)\.(?:ts|tsx|js|jsx|mjs|cjs))(?::\d+)?",
    ]
    ignored_prefixes = {"node_modules", "playwright-report", "test-results", "reports"}
    for pattern in patterns:
        for m in re.finditer(pattern, normalized, flags=re.I):
            value = m.group(1).strip().strip('"\'`')
            # Trim terminal line prefixes and absolute paths back to project-relative paths.
            value = re.sub(r"^.*?(?=(?:tests|specs|e2e|src)/)", "", value)
            value = value.replace("//", "/")
            if not value or any(part.lower() in ignored_prefixes for part in Path(value).parts):
                continue
            if value.lower().endswith(SPEC_SUFFIXES):
                if not (root / value).exists() and not value.lower().startswith("tests/") and (root / "tests" / value).exists():
                    value = "tests/" + value
                found.add(value)
    # As another fallback, scan generated test-results folders; Playwright often
    # creates folders whose names include the spec filename when a test fails.
    for base in [root / "test-results", root / "reports" / "existing-framework" / "test-results"]:
        if not base.exists():
            continue
        for path in base.rglob("*"):
            name = str(path).replace("\\", "/")
            for m in re.finditer(r"((?:tests|specs|e2e|src)/[^\s]+?\.(?:specs|spec|test)\.(?:ts|tsx|js|jsx|mjs|cjs))", name, flags=re.I):
                value = m.group(1)
                if not (root / value).exists() and not value.lower().startswith("tests/") and (root / "tests" / value).exists():
                    value = "tests/" + value
                found.add(value)
    return sorted(found)


def _write_failed_inventory(root: Path, execution: dict[str, Any], targets: list[str], source: str) -> dict[str, Any]:
    parsed = {"all_specs": [], "failed_specs": [], "passed_specs": [], "failed_tests": [], "spec_statuses": {}}
    if EXISTING_RESULTS_JSON.exists():
        try:
            data = json.loads(EXISTING_RESULTS_JSON.read_text(encoding="utf-8", errors="replace"))
            parsed = _walk_playwright_json(data, root=root)
        except Exception as exc:
            parsed["json_parse_error"] = f"{type(exc).__name__}: {exc}"

    failed_specs = parsed.get("failed_specs") or []
    extraction_note = ""
    stdout_text = str(execution.get("stdout", "")) + "\n" + str(execution.get("stderr", "")) + "\n" + str(execution.get("error", ""))

    if not failed_specs and not execution.get("ok"):
        failed_specs = _extract_failed_specs_from_stdout(stdout_text, root)
        if failed_specs:
            extraction_note = "Failed specs were extracted from Playwright console output because JSON reporter output was unavailable or incomplete."

    # Safe fallback: if Playwright returned non-zero and exactly one/few explicit
    # targets were executed, keep the RCA pipeline unblocked by treating those
    # targets as failed. This is safer than silently blocking Explain/Fix/Rerun.
    # For large full-suite runs we avoid marking every spec failed unless there
    # is no other evidence and the target set is small enough to be reviewable.
    if not failed_specs and not execution.get("ok"):
        explicit_targets = [_strip_playwright_line_selector(t) for t in (targets or []) if _is_tests_folder_executable_spec(str(t))]
        if 1 <= len(explicit_targets) <= 50:
            failed_specs = explicit_targets
            extraction_note = (
                "Playwright failed but JSON/console parsing did not identify exact failed specs. "
                "Because this run used explicit spec targets, those selected specs were carried into RCA/self-healing inventory. Review before auto-fix."
            )
        else:
            extraction_note = (
                "Execution failed but no exact failed spec could be extracted. "
                "RCA report will explain the execution/startup failure; auto-fix remains blocked until a failed spec is identified."
            )

    failed_specs = sorted(dict.fromkeys(_normalize_existing_spec_path(s, root=root) for s in failed_specs if str(s).strip()))
    failed_specs = [s for s in failed_specs if s]
    all_specs = sorted(dict.fromkeys([*(_normalize_existing_spec_path(s, root=root) for s in (parsed.get("all_specs") or [])), *(_normalize_existing_spec_path(s, root=root) for s in (targets or [])), *failed_specs]))
    passed_specs = [_normalize_existing_spec_path(s, root=root) for s in (parsed.get("passed_specs") or []) if _normalize_existing_spec_path(s, root=root)]
    if not passed_specs:
        passed_specs = [s for s in all_specs if _spec_compare_key(s) not in {_spec_compare_key(x) for x in failed_specs}]
    failed_tests = parsed.get("failed_tests") or []
    all_test_cases = _dedupe_case_records(parsed.get("all_test_cases") or [])
    failed_test_cases = _dedupe_case_records(parsed.get("failed_test_cases") or failed_tests or [])
    passed_test_cases = _dedupe_case_records(parsed.get("passed_test_cases") or [])
    if failed_specs and not failed_tests:
        failed_tests = [_case_record(s, "Failure detected from Playwright console/output inventory", "failed", "", [{"message": stdout_text[-6000:]}], {"granularity": "spec_file_fallback"}) for s in failed_specs[:50]]
        failed_test_cases = _dedupe_case_records(failed_tests)
    if not all_test_cases:
        # Legacy/no-JSON fallback: combined report will clearly state spec-file granularity.
        fallback_cases = []
        failed_keys = {_spec_compare_key(s) for s in failed_specs}
        for s in all_specs:
            status = "failed" if _spec_compare_key(s) in failed_keys else "passed"
            fallback_cases.append(_case_record(s, "", status, "", [], {"granularity": "spec_file_fallback"}))
        all_test_cases = _dedupe_case_records(fallback_cases)
    if not failed_test_cases:
        failed_keys = {_spec_compare_key(s) for s in failed_specs}
        failed_test_cases = [r for r in all_test_cases if _spec_compare_key(r.get("spec")) in failed_keys or str(r.get("status") or "").lower() in {"failed", "timedout", "interrupted"}]
    if not passed_test_cases:
        failed_ids = {r.get("id") for r in failed_test_cases}
        passed_test_cases = [r for r in all_test_cases if r.get("id") not in failed_ids and str(r.get("status") or "").lower() not in {"failed", "timedout", "interrupted"}]

    inventory = {
        "ok": True,
        "source": source,
        "framework_path": str(root),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "target_args": [_normalize_existing_spec_path(t, root=root) for t in targets],
        "all_specs": all_specs,
        "passed_specs": sorted(dict.fromkeys(passed_specs), key=_spec_compare_key),
        "failed_specs": failed_specs,
        "failed_count": len(set(_spec_compare_key(s) for s in failed_specs)),
        "failed_tests": failed_test_cases,
        "all_test_cases": all_test_cases,
        "passed_test_cases": passed_test_cases,
        "failed_test_cases": failed_test_cases,
        "test_case_count": len(all_test_cases),
        "passed_test_case_count": len(passed_test_cases),
        "failed_test_case_count": len(failed_test_cases),
        "inventory_granularity": "test_case" if any(r.get("granularity") != "spec_file_fallback" for r in all_test_cases) else "spec_file_fallback",
        "spec_statuses": parsed.get("spec_statuses") or {s: ("failed" if _spec_compare_key(s) in {_spec_compare_key(x) for x in failed_specs} else "passed") for s in all_specs},
        "test_statuses": parsed.get("test_statuses") or {r.get("id"): r.get("status") for r in all_test_cases if r.get("id")},
        "results_json": "generated-playwright/reports/existing-framework/results.json" if EXISTING_RESULTS_JSON.exists() else "not_available",
        "native_html_report": "generated-playwright/reports/existing-framework/html/index.html",
        "execution_console_log": str(root / "reports" / "existing-framework" / "execution-console.log"),
        "extraction_note": extraction_note,
        "note": "Existing-framework RCA/self-healing uses failed_specs only. Reports use test-case level counts when Playwright JSON is available; otherwise they clearly fall back to spec-file granularity.",
    }
    EXISTING_INVENTORY_JSON.write_text(json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return inventory


def execute_existing_framework(
    framework_path: str,
    project: str = "chromium",
    headed: bool = True,
    base_url: str = "",
    execution_mode: str = "sequential",
    shards: int = 1,
    targets: str = "",
    test_command: str = "",
    auto_install: bool = True,
    use_mcp_assist: bool = True,
) -> dict[str, Any]:
    _ensure_dirs()
    root = _resolve_framework_path(framework_path)
    # Understanding is cheap/static and ensures the latest folder location is persisted.
    intelligence = analyze_existing_framework(str(root), provider="deterministic", base_url=base_url)
    mcp_readiness = {"enabled": False}
    if use_mcp_assist:
        try:
            log_event("existing_framework_mcp", "Preparing Microsoft Playwright MCP assist in visible-browser mode.", progress=12, details={"framework_path": str(root)})
            write_playwright_mcp_configs(headless=False)
            mcp_readiness = mcp_status(headless=False)
        except Exception as exc:
            mcp_readiness = {"enabled": True, "ok": False, "error": f"{type(exc).__name__}: {exc}", "message": "MCP assist failed safely; deterministic Playwright execution will continue."}
    runtime = _ensure_runtime(root, auto_install=auto_install)
    if not runtime.get("ok"):
        _write_fallback_html("Existing framework runtime preflight failed", runtime)
        report = {"ok": False, "stage": "existing_framework_runtime_preflight_failed", "runtime_preflight": runtime, "framework_intelligence": intelligence, "framework_path": str(root), "error": runtime.get("error"), "message": runtime.get("error") or "Runtime preflight failed before Playwright could start."}
        _persist_execution_report(report)
        log_event("existing_framework", report["message"], status="error", progress=100, details=report)
        return report
    # Clean previous forced report paths inside the external repo and inside pipeline artifacts.
    for p in [root / "reports" / "existing-framework", EXISTING_HTML_DIR]:
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    (root / "reports" / "existing-framework" / "html").mkdir(parents=True, exist_ok=True)
    target_args = _parse_target_patterns(targets)
    discovered_scope = _discover_playwright_test_targets(root)
    if not target_args and not test_command.strip():
        target_args = list(discovered_scope.get("targets") or [])
    effective_base_url = normalize_base_url(base_url)
    env = {
        **os.environ.copy(),
        "PLAYWRIGHT_HTML_OPEN": "never",
        "PLAYWRIGHT_HTML_OUTPUT_DIR": "reports/existing-framework/html",
        "PLAYWRIGHT_JSON_OUTPUT_NAME": "reports/existing-framework/results.json",
        "PW_WORKERS": "1",
        "CI": "false" if headed else os.environ.get("CI", ""),
        "HEADED": "true" if headed else "false",
        "HEADLESS": "false" if headed else "true",
        "PW_HEADLESS": "false" if headed else "true",
        "PLAYWRIGHT_HEADLESS": "false" if headed else "true",
        "PLAYWRIGHT_MCP_ENABLED": "true" if use_mcp_assist else "false",
        "PLAYWRIGHT_MCP_HEADLESS": "false" if headed else "true",
        "HEADLESS": "false" if headed else "true",
        "BROWSER": _normalize_project(project) or os.environ.get("BROWSER", "chromium"),
        "ASTRAHEAL_MAX_EXPLICIT_WAIT_MS": str(_astraheal_max_wait_ms()),
        "ASTRAHEAL_MAX_TEST_TIMEOUT_MS": str(_astraheal_max_wait_ms()),
    }
    if effective_base_url:
        env["BASE_URL"] = effective_base_url
        env["TEST_BASE_URL"] = effective_base_url
    args = _build_command(root, project, headed, target_args, test_command=test_command)
    mode = (execution_mode or "sequential").strip().lower()
    if mode == "distributed" and not test_command.strip():
        # Existing-framework mode intentionally avoids silently running only one shard.
        # True distributed orchestration can be added later, but the safe default is
        # to execute the complete selected scope in one Playwright process.
        log_event("existing_framework", "Distributed was requested for existing-framework mode; running the complete selected scope sequentially to avoid partial shard execution.", status="warning", progress=27, details={"requested_shards": shards})
        mode = "sequential_safe_fallback"
    if not target_args and not test_command.strip():
        msg = "No executable Playwright spec/test files were discovered under tests/**. Please verify the framework path contains tests/**/*.spec.ts, tests/**/*.specs.ts or tests/**/*.test.ts. Feature files under features/** are intentionally skipped in the Run & Fix workflow."
        details = {"message": msg, "framework_path": str(root), "discovered_scope": discovered_scope}
        _write_fallback_html("Existing framework spec discovery failed", details)
        report = {"ok": False, "stage": "existing_framework_no_specs_found", "framework_path": str(root), "discovered_test_scope": discovered_scope, "error": msg, "message": msg}
        _persist_execution_report(report)
        log_event("existing_framework", msg, status="error", progress=100, details=details)
        return report
    log_event("existing_framework", "Executing existing Playwright framework in-place with discovered spec scope. Requirement/testcase/codegen phases are bypassed.", progress=28, details={"framework_path": str(root), "targets": target_args, "headed": headed, "project": _normalize_project(project) or "auto/all", "discovery_strategy": discovered_scope.get("strategy"), "max_wait_ms": _astraheal_max_wait_ms(), "timeout_policy": "Default Playwright test/action/navigation waits are capped at 30000ms by AstraHeal where the runner/config is under AstraHeal control."})
    result = _run_streaming(args, root, env, "Existing framework execution", 32, 92)
    evidence = _playwright_execution_evidence(root, result)
    # If Playwright exits without any sign of test execution/report creation, mark
    # it as a real failure instead of presenting a misleading completed progress bar.
    if evidence.get("no_tests_found_message") or not evidence.get("likely_process_started"):
        result["ok"] = False
        result["execution_start_validation_error"] = (
            "Playwright process did not produce clear test-start/report evidence. "
            "Open the generated launcher script and execution-console.log under the external framework's reports/existing-framework folder for exact command output."
        )
    artifacts = _copy_external_artifacts(root)
    inventory = _write_failed_inventory(root, result, target_args, source="existing_framework_execution")
    robust_history = record_execution_history(root, inventory, result)
    report = {
        "ok": bool(result.get("ok")),
        "stage": "existing_framework_execution_completed",
        "mode": "headed" if headed else "headless",
        "execution_mode": mode,
        "framework_path": str(root),
        "project": _normalize_project(project) or "auto/all",
        "base_url": effective_base_url,
        "targets": target_args,
        "discovered_test_scope": discovered_scope,
        "runtime_preflight": runtime,
        "mcp_assist": mcp_readiness,
        "framework_intelligence": intelligence,
        "execution": result,
        "timeout_policy": {"max_wait_ms": _astraheal_max_wait_ms(), "cli_timeout_applied": True, "note": "AstraHeal default runner passes --timeout=max_wait_ms. Generated scripts/config also cap action/navigation waits to 30000ms or less."},
        "execution_start_evidence": evidence,
        "artifact_normalization": artifacts,
        "failed_test_inventory": inventory,
        "robust_rca_history": robust_history,
        "playwright_html_report_url": "/artifacts/reports/existing-framework/html/index.html",
        "message": "Existing framework execution completed in-place. If failures exist, run Existing Framework RCA/Self-Healing; failed-only scope is already recorded.",
    }
    (EXISTING_REPORTS_DIR / "execution-report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log_event("existing_framework", "Existing framework execution finished and failed-only inventory was recorded.", status="done" if result.get("ok") else "warning", progress=100, details={"ok": result.get("ok"), "failed_count": inventory.get("failed_count")})
    return report


def read_existing_failed_inventory() -> dict[str, Any]:
    if not EXISTING_INVENTORY_JSON.exists():
        return {"ok": False, "error": "No existing-framework failed inventory found. Execute the existing framework first.", "path": str(EXISTING_INVENTORY_JSON)}
    try:
        data = json.loads(EXISTING_INVENTORY_JSON.read_text(encoding="utf-8", errors="replace"))
        data["ok"] = True
        return data
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "path": str(EXISTING_INVENTORY_JSON)}


def _read_last_execution_inventory() -> dict[str, Any]:
    """Recover failed-test inventory from the latest execution report.

    This protects the agentic handoff when failed-tests.json is accidentally
    overwritten, missing, or stale.  The GUI must not silently skip failed-only
    rerun after a first run clearly produced failures.
    """
    report_path = EXISTING_REPORTS_DIR / "execution-report.json"
    if not report_path.exists():
        return {"ok": False, "error": "execution-report.json not found"}
    try:
        report = json.loads(report_path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    inv = report.get("failed_test_inventory") or {}
    if inv.get("failed_specs"):
        inv["ok"] = True
        inv["source"] = str(inv.get("source") or "execution-report.json fallback")
        inv["recovered_from_execution_report"] = True
        return inv
    return {"ok": False, "error": "No failed_specs in latest execution report", "execution_report_stage": report.get("stage")}


def _read_last_self_heal_failed_specs() -> dict[str, Any]:
    report_path = EXISTING_SELF_HEAL_JSON
    if not report_path.exists():
        return {"ok": False, "error": "self-healing-report.json not found"}
    try:
        report = json.loads(report_path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    rca = report.get("root_cause") or {}
    specs = [str(s).replace("\\", "/") for s in (rca.get("failed_specs") or []) if str(s).strip()]
    if not specs:
        return {"ok": False, "error": "No failed_specs in self-healing report"}
    return {
        "ok": True,
        "source": "self-healing-report.json fallback",
        "framework_path": report.get("framework_path") or rca.get("framework_path"),
        "failed_specs": specs,
        "failed_count": len(set(specs)),
        "all_specs": rca.get("failed_inventory", {}).get("all_specs") or specs,
        "passed_specs": rca.get("failed_inventory", {}).get("passed_specs") or [],
        "failed_tests": rca.get("failed_inventory", {}).get("failed_tests") or [],
        "recovered_from_self_healing_report": True,
    }


def _best_failed_inventory_for_followup() -> dict[str, Any]:
    primary = read_existing_failed_inventory()
    if primary.get("ok") and primary.get("failed_specs"):
        return primary
    recovered = _read_last_execution_inventory()
    if recovered.get("ok") and recovered.get("failed_specs"):
        EXISTING_INVENTORY_JSON.write_text(json.dumps(recovered, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return recovered
    recovered2 = _read_last_self_heal_failed_specs()
    if recovered2.get("ok") and recovered2.get("failed_specs"):
        EXISTING_INVENTORY_JSON.write_text(json.dumps(recovered2, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return recovered2
    # preserve the original error but attach fallbacks for transparent debugging
    primary.setdefault("fallback_execution_inventory", recovered)
    primary.setdefault("fallback_self_heal_inventory", recovered2)
    return primary


def _tokenize_for_scope(value: str) -> list[str]:
    tokens = re.split(r"[^a-zA-Z0-9]+", (value or "").lower())
    stop = {"test", "tests", "spec", "specs", "e2e", "all", "page", "object", "objects", "ts", "tsx", "js", "jsx", "src"}
    return [t for t in tokens if len(t) >= 3 and t not in stop]


def _heuristic_related_files(root: Path, resolved_specs: list[Path], failed_specs: list[str], limit: int = 80) -> list[Path]:
    """Find likely page/pageObject/helper files when imports are missing or alias-heavy.

    This is a controlled fallback.  It does not open the entire repo to Codex; it
    only adds files from conventional framework layers and only if they match
    feature tokens from the failed spec names/paths.
    """
    tokens: set[str] = set()
    for spec in failed_specs:
        tokens.update(_tokenize_for_scope(spec))
    for spec in resolved_specs:
        tokens.update(_tokenize_for_scope(spec.stem))
        tokens.update(_tokenize_for_scope(str(spec.parent.relative_to(root)) if spec.exists() else ""))
    if not tokens:
        return []
    conventional_dirs = [
        "pages", "pageObjects", "pageobjects", "page-objects",
        "src/pages", "src/pageObjects", "src/pageobjects", "src/page-objects",
        "utils", "src/utils", "helpers", "src/helpers",
        "fixtures", "tests/fixtures", "components", "src/components",
    ]
    hits: list[Path] = []
    seen: set[str] = set()
    for folder in conventional_dirs:
        base = root / folder
        if not base.exists() or not base.is_dir():
            continue
        for path in base.rglob("*"):
            if len(hits) >= limit:
                break
            if not path.is_file() or _is_ignored(path, root) or path.suffix.lower() not in TS_SUFFIXES:
                continue
            rel = _rel_to(path, root).lower()
            name_tokens = set(_tokenize_for_scope(path.stem))
            # Prefer filename/path token matches.  Content scanning is used only
            # for smaller files to avoid broad, slow scans in enterprise repos.
            match = bool(tokens.intersection(name_tokens)) or any(t in rel for t in tokens)
            if not match and path.stat().st_size < 120000:
                content = _read(path, limit=120000).lower()
                match = any(t in content for t in tokens)
            if match:
                key = str(path.resolve()).lower()
                if key not in seen:
                    hits.append(path.resolve())
                    seen.add(key)
        if len(hits) >= limit:
            break
    return hits


def _scope_from_failed_specs(root: Path, failed_specs: list[str]) -> dict[str, Any]:
    scoped: set[Path] = set()
    queue: list[Path] = []
    resolution_details: list[dict[str, Any]] = []

    for spec in failed_specs:
        resolved_candidates = _candidate_files_for_import_or_path(root, spec)
        spec_candidates = [p for p in resolved_candidates if p.name.lower().endswith(SPEC_SUFFIXES)] or resolved_candidates
        if spec_candidates:
            chosen = spec_candidates[0].resolve()
            scoped.add(chosen)
            queue.append(chosen)
            resolution_details.append({"input": spec, "resolved": _rel_to(chosen, root), "candidate_count": len(spec_candidates)})
        else:
            resolution_details.append({"input": spec, "resolved": None, "candidate_count": 0, "warning": "Spec path could not be resolved under framework root."})

    # Walk local/alias imports up to 5 levels.  This usually catches
    # spec -> pages -> pageObjects -> utils/BasePage, even with tsconfig aliases.
    seen: set[Path] = set()
    depth = 0
    while queue and depth < 5:
        next_queue: list[Path] = []
        for file in queue:
            if file in seen:
                continue
            seen.add(file)
            text = _read(file, limit=120000)
            for imp in _extract_import_paths(text):
                found = _resolve_import(file, imp, root)
                if found and found.suffix.lower() in TS_SUFFIXES:
                    found = found.resolve()
                    if found not in scoped:
                        scoped.add(found)
                        next_queue.append(found)
        queue = next_queue
        depth += 1

    # Add common base/helper files only when present; Codex still receives
    # guardrail to patch only when necessary.
    for pattern in [
        "**/BasePage.ts", "**/base.page.ts", "**/basePage.ts", "**/BasePage.js",
        "**/locatorFactory.ts", "**/locators.ts", "**/SmartLocator.ts",
        "**/safeActions.ts", "**/actions.ts", "**/fixtures/*.ts",
    ]:
        for p in root.glob(pattern):
            if p.is_file() and not _is_ignored(p, root):
                scoped.add(p.resolve())

    # If imports are alias-heavy or dynamically wired, add a limited set of
    # conventional POM/helper files related to failed-spec tokens.
    heuristic_hits = _heuristic_related_files(root, [p for p in scoped if p.name.lower().endswith(SPEC_SUFFIXES)], failed_specs)
    for p in heuristic_hits:
        scoped.add(p.resolve())

    rel = sorted(_rel_to(p, root) for p in scoped if p.exists())
    scope_mode = "import_graph"
    if heuristic_hits:
        scope_mode = "import_graph_plus_conventional_pom_heuristics"
    if not rel and failed_specs:
        scope_mode = "blocked_unresolved_failed_specs"

    return {
        "ok": bool(rel),
        "framework_path": str(root),
        "failed_specs": failed_specs,
        "allowed_files": rel,
        "resolution_details": resolution_details,
        "scope_mode": scope_mode,
        "heuristic_related_files": sorted(_rel_to(p, root) for p in heuristic_hits),
        "message": (
            "Patch scope is restricted to resolved failed specs, their imported page/pageObject/helper files, common BasePage/locator helpers, and a limited set of token-matched conventional POM files."
            if rel else
            "No scoped files could be resolved from failed specs. Confirm failed spec paths are under the selected framework root."
        ),
    }


def _failure_text(inventory: dict[str, Any]) -> str:
    parts = [json.dumps(inventory.get("failed_tests", []), indent=2, ensure_ascii=False)[:12000]]
    execution_report = EXISTING_REPORTS_DIR / "execution-report.json"
    if execution_report.exists():
        try:
            data = json.loads(execution_report.read_text(encoding="utf-8", errors="replace"))
            parts.append(str(data.get("execution", {}).get("stdout", ""))[-6000:])
            parts.append(str(data.get("execution", {}).get("stderr", ""))[-6000:])
        except Exception:
            pass
    return "\n".join(parts)[-22000:]


def _build_auditable_rca_reasoning_checklist(root: Path, failed_specs: list[str], failure_text: str, scope: dict[str, Any] | None = None, mcp_locator_rca: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create a visible RCA checklist without exposing hidden model chain-of-thought."""
    low = (failure_text or "").lower()
    mcp_locator_rca = mcp_locator_rca or {}
    scope = scope or {}

    def state(keys: list[str], positive: str, neutral: str = "Needs evidence") -> str:
        return positive if any(k in low for k in keys) else neutral

    checklist = [
        {"order": 1, "check": "Confirm failure belongs to selected failed specs only", "status": "done" if failed_specs else "blocked", "observable_evidence": failed_specs[:20], "fix_decision": "RCA/self-healing scope is restricted to failed specs and imported files only."},
        {"order": 2, "check": "Check whether failed locator or expected element exists in DOM/accessibility snapshot", "status": state(["locator", "getby", "tobevisible", "element(s) not found", "not found", "waiting for"], "locator_or_dom_evidence_found"), "observable_evidence": (mcp_locator_rca.get("failed_locator_or_action_candidates") or [])[:10], "fix_decision": "If absent, update pageObject locator or treat as product/data/environment issue before patching assertions."},
        {"order": 3, "check": "Validate locator strategy/address correctness", "status": state(["strict mode violation", "resolved to", "nth(", "aria-label", "xpath", "filter({ hastext"], "locator_strategy_needs_review"), "observable_evidence": "Look for strict-mode ambiguity, brittle nth selectors, stale text, role/name mismatch, data-testid changes, iframe/shadow DOM.", "fix_decision": "Prefer stable getByRole/getByTestId/getByLabel in pageObjects; keep framework style."},
        {"order": 4, "check": "Check interactability: visible, enabled, stable, not detached", "status": state(["not visible", "not enabled", "detached", "stable", "timeout", "locator.click"], "actionability_needs_review"), "observable_evidence": "Playwright actionability logs, trace, screenshot, video, error-context.md.", "fix_decision": "Patch reusable BasePage/page method to wait for visible/enabled/stable before action."},
        {"order": 5, "check": "Check viewport/page-size/scroll issue", "status": state(["outside of the viewport", "scrolling into view", "done scrolling", "footer", "mobile", "hamburger"], "viewport_or_scroll_signal_found"), "observable_evidence": "Element may exist lower on page, behind footer/header, or in mobile drawer based on screen size.", "fix_decision": "Use scrollIntoViewIfNeeded, viewport-aware helper, responsive locator, or mobile-specific page method."},
        {"order": 6, "check": "Check overlay, popup, permission dialog, modal interception", "status": state(["intercepts pointer events", "chakra-modal", "popup", "permission", "cookie", "geolocation", "modal", "dialog"], "overlay_or_popup_signal_found"), "observable_evidence": "Pointer-event interception logs, modal/header/body identifiers, screenshots/videos.", "fix_decision": "Dismiss/handle overlay in shared helper before click; avoid force:true by default."},
        {"order": 7, "check": "Check navigation/state synchronization", "status": state(["tohaveurl", "waitforurl", "navigation", "networkidle", "domcontentloaded", "received string"], "navigation_or_state_signal_found"), "observable_evidence": "URL mismatch, repeated same URL, skipped navigation, timeout waiting for state.", "fix_decision": "Patch page navigation helper with deterministic state/URL waits; avoid blind sleeps."},
        {"order": 8, "check": "Check test data, auth/session, API/backend, VPN/proxy/environment", "status": state(["login", "auth", "401", "403", "500", "econn", "net::", "ssl", "certificate", "vpn", "timed_out"], "environment_or_data_signal_found"), "observable_evidence": "Network/API errors, login not visible, account feature not available, blocked endpoints, timeout.", "fix_decision": "Do not fake pass. Validate environment/data first; patch only if framework wait/login helper is unstable."},
        {"order": 9, "check": "Check assertion/product behavior drift", "status": state(["expect(", "expected", "received", "assert", "should be visible"], "assertion_or_behavior_signal_found"), "observable_evidence": "Expected vs received mismatch and screenshots.", "fix_decision": "Only update assertions after confirming product behavior changed and human/business review allows it."},
        {"order": 10, "check": "Select safest self-healing patch location", "status": "done", "observable_evidence": scope.get("allowed_files", [])[:30], "fix_decision": "Patch locator/pageObjects first, then page methods/BasePage helpers; avoid spec edits unless no reusable layer exists."},
    ]
    return {"ok": True, "generated_at": datetime.now().isoformat(timespec="seconds"), "name": "Auditable RCA reasoning checklist", "privacy_note": "This is a human-readable checklist of observable evidence and decisions, not hidden chain-of-thought.", "failed_specs": failed_specs, "checks": checklist, "summary": "RCA checks locator existence, locator strategy, interactability, viewport/scroll, overlays/popups, navigation, environment/data, and assertion drift before recommending a patch."}


def _write_existing_rca_html(payload: dict[str, Any]) -> Path:
    EXISTING_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    checklist = ((payload.get("auditable_rca_reasoning_checklist") or {}).get("checks") or [])
    check_rows = []
    for c in checklist:
        check_rows.append(f"<tr><td>{_html(c.get('order'))}</td><td>{_html(c.get('check'))}</td><td>{_html(c.get('status'))}</td><td><pre>{_html(json.dumps(c.get('observable_evidence'), indent=2, ensure_ascii=False)[:3000])}</pre></td><td>{_html(c.get('fix_decision'))}</td></tr>")
    signal_rows = ''.join(f"<li><b>{_html(sig.get('kind'))}</b> ({_html(sig.get('confidence'))}) — {_html(sig.get('recommendation'))}</li>" for sig in (payload.get("signals") or []))
    ext = payload.get("external_research_context") or {}
    ext_queries = ''.join(f"<li><code>{_html(q)}</code></li>" for q in (ext.get('queries') or [])[:12])
    common = payload.get("common_cause_analysis") or {}
    common_rows = []
    for g in (common.get("groups") or [])[:20]:
        common_rows.append(f"<tr><td>{_html(g.get('component'))}</td><td>{_html(g.get('failure_kind'))}</td><td>{_html(g.get('impacted_count'))}</td><td><pre>{_html(json.dumps(g.get('impacted_specs') or [], indent=2, ensure_ascii=False)[:2500])}</pre></td><td>{_html(g.get('recommended_fix_priority'))}</td><td>{_html(g.get('why'))}</td></tr>")
    fix_plan = ''.join('<li>'+_html(x)+'</li>' for x in (payload.get('recommended_fix_plan') or []))
    html = f"""<!doctype html><html><head><meta charset='utf-8'/><title>Existing Framework RCA Report</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;background:#f8fafc;color:#0f172a;margin:24px}}.card{{background:white;border:1px solid #dbe3ef;border-radius:14px;padding:16px;margin:14px 0}}table{{width:100%;border-collapse:collapse;background:#fff}}td,th{{border:1px solid #cbd5e1;padding:8px;vertical-align:top}}th{{background:#1e293b;color:white}}pre{{white-space:pre-wrap;background:#0f172a;color:#dbeafe;padding:10px;border-radius:8px;max-height:260px;overflow:auto}}code{{background:#0f172a;color:#dbeafe;padding:3px 6px;border-radius:6px}}</style></head><body>
<h1>Existing Framework RCA Report</h1>
<div class='card'><p><b>Status:</b> {_html(payload.get('stage'))}</p><p><b>Framework:</b> {_html(payload.get('framework_path'))}</p><p><b>Failed specs:</b> {_html(payload.get('failed_script_count'))}</p><p>{_html((payload.get('auditable_rca_reasoning_checklist') or {}).get('privacy_note'))}</p></div>
<div class='card'><h2>Auditable RCA reasoning checklist</h2><table><thead><tr><th>#</th><th>Check</th><th>Status</th><th>Observable evidence</th><th>Fix decision</th></tr></thead><tbody>{''.join(check_rows) or '<tr><td colspan="5">No checklist generated.</td></tr>'}</tbody></table></div>
<div class='card'><h2>Common-cause analysis across failed workflows</h2><p>{_html(common.get('message'))}</p><p><b>Multi-workflow common cause found:</b> {_html(common.get('has_multi_workflow_common_cause'))}</p><table><thead><tr><th>Shared component/action</th><th>Failure kind</th><th>Impacted count</th><th>Impacted specs</th><th>Fix priority</th><th>Why</th></tr></thead><tbody>{''.join(common_rows) or '<tr><td colspan="6">No common-cause groups found.</td></tr>'}</tbody></table><p><a href='/artifacts/reports/existing-framework/common-cause-memory.html' target='_blank'>Open common-cause memory/cache</a></p></div>
<div class='card'><h2>Deterministic signals</h2><ul>{signal_rows or '<li>No deterministic signals found.</li>'}</ul></div>
<div class='card'><h2>External MCP research context</h2><p>{_html(ext.get('message'))}</p><p><b>Mode:</b> {_html(ext.get('mode'))} | <b>Enabled:</b> {_html(ext.get('enabled'))}</p><ul>{ext_queries or '<li>No external queries generated.</li>'}</ul></div>
<div class='card'><h2>Recommended fix plan</h2><ol>{fix_plan}</ol></div>
<div class='card'><h2>Raw RCA JSON</h2><pre>{_html(json.dumps(payload, indent=2, ensure_ascii=False)[:70000])}</pre></div>
</body></html>"""
    out = EXISTING_REPORTS_DIR / "root-cause-report.html"
    out.write_text(html, encoding="utf-8")
    return out


def analyze_existing_failure(framework_path: str = "", provider: str = "deterministic", model: str = "llama3", base_url: str = "") -> dict[str, Any]:
    _ensure_dirs()
    inventory = _best_failed_inventory_for_followup()
    root = _resolve_framework_path(framework_path or inventory.get("framework_path", "")) if (framework_path or inventory.get("framework_path")) else None
    if not inventory.get("ok") or not root:
        payload = {"ok": False, "stage": "existing_framework_rca_blocked", "message": inventory.get("error") or "Run existing framework execution first.", "failed_inventory": inventory}
        EXISTING_RCA_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return payload
    raw_failed_specs = [str(s).replace("\\", "/") for s in (inventory.get("failed_specs") or []) if str(s).strip()]
    failed_specs = [s for s in raw_failed_specs if _is_tests_folder_executable_spec(s)]
    if not failed_specs:
        payload = {"ok": True, "stage": "existing_framework_rca_no_failures", "message": "No failed specs were found. RCA/self-healing is not required.", "failed_inventory": inventory}
        EXISTING_RCA_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return payload
    scope = _scope_from_failed_specs(root, failed_specs)
    failure_text = _failure_text(inventory)
    deterministic_signals = _deterministic_signals(failure_text)
    robust_multi_signal_rca = build_robust_rca(root, failed_specs, failure_text)
    try:
        mcp_locator_rca = build_mcp_assisted_locator_rca(root, inventory, failure_text, base_url=normalize_base_url(base_url))
    except Exception as exc:
        mcp_locator_rca = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "message": "MCP-assisted locator RCA failed safely; continuing with standard RCA."}
    rag_query = " ".join([*failed_specs, failure_text[-4000:], "locator page object api db fixture test data vpn vdi"])[-12000:]
    try:
        rag_context = query_framework_context(rag_query, top_k=12)
    except Exception as exc:
        rag_context = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "message": "RAG context retrieval failed safely."}
    auditable_checklist = _build_auditable_rca_reasoning_checklist(root, failed_specs, failure_text, scope=scope, mcp_locator_rca=mcp_locator_rca)
    common_cause_analysis = _build_common_cause_analysis(root, inventory, failure_text, failed_specs)
    external_research_context = collect_external_fix_research(root, failed_specs, failure_text=failure_text, classification=(deterministic_signals[0].get("kind") if deterministic_signals else ""))
    ai = _ai_rca_existing(root, provider, model, inventory, scope, failure_text, base_url, rag_context=rag_context, external_research_context=external_research_context, auditable_checklist=auditable_checklist, common_cause_analysis=common_cause_analysis)
    payload = {
        "ok": True,
        "stage": "existing_framework_root_cause_completed",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "framework_path": str(root),
        "base_url": normalize_base_url(base_url),
        "failed_inventory": inventory,
        "failed_script_count": len(failed_specs),
        "failed_specs": failed_specs,
        "scope": scope,
        "signals": deterministic_signals,
        "robust_multi_signal_rca": robust_multi_signal_rca,
        "mcp_assisted_locator_rca": mcp_locator_rca,
        "mcp_assisted_locator_rca_url": "/artifacts/reports/existing-framework/mcp-assisted-rca/mcp-assisted-locator-rca.html",
        "auditable_rca_reasoning_checklist": auditable_checklist,
        "common_cause_analysis": common_cause_analysis,
        "common_cause_memory_report_url": "/artifacts/reports/existing-framework/common-cause-memory.html",
        "root_cause_report_url": "/artifacts/reports/existing-framework/root-cause-report.html",
        "external_research_context": external_research_context,
        "external_research_report_url": "/artifacts/reports/existing-framework/external-research/external-mcp-fix-research.html",
        "rag_context_for_failed_scope": rag_context,
        "agentic_framework_memory": load_deep_framework_memory(),
        "ai": ai,
        "recommended_fix_plan": [
            "Review allowed_files and failure evidence.",
            "Patch pageObjects/locator modules first when locator is missing or unstable.",
            "Patch reusable page methods/BasePage/helpers when interaction, overlay, scroll, wait, or navigation is unstable.",
            "Avoid raw locator fixes inside specs unless the framework has no reusable layer for that screen.",
            "After patch, rerun failed specs only from this inventory.",
            "Use multi-signal RCA before patching: DOM snapshot diff, trace replay/timing, HAR diff, fixture/seed diff, and cross-run flakiness frequency.",
            "Run assertion drift classifier before updating any assertion; semantic similarity below 0.30 or behavioral/numeric changes must require human review.",
            "Run second-stage patch confidence review; below 0.80 must require human approval and must not leave an auto-applied patch active.",
        ],
        "strict_rules": [
            "Existing framework mode never generates new functional testcases.",
            "RCA analyzes failed_specs only.",
            "Self-healing may patch only scope.allowed_files.",
            "Already-passed specs are preserved and not rerun during failed-only validation.",
            "Second-stage confidence gate blocks auto-apply below 0.80.",
        ],
    }
    try:
        payload["plain_english_failure_report"] = plain_english_failure_report(payload, failure_text=failure_text)
        payload["plain_english_failure_report_url"] = "/artifacts/reports/existing-framework/plain-english-failure-report.html"
    except Exception as exc:
        payload["plain_english_failure_report"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    EXISTING_RCA_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        _write_existing_rca_html(payload)
    except Exception as exc:
        payload["root_cause_html_warning"] = f"{type(exc).__name__}: {exc}"
        EXISTING_RCA_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log_event("existing_framework", f"Existing framework RCA completed for {len(failed_specs)} failed spec(s).", status="done", progress=100, details={"failed_specs": failed_specs, "root_cause_report_url": payload.get("root_cause_report_url")})
    return payload


def _deterministic_signals(text: str) -> list[dict[str, Any]]:
    low = (text or "").lower()
    signals: list[dict[str, Any]] = []
    def add(kind: str, confidence: float, recommendation: str) -> None:
        signals.append({"kind": kind, "confidence": confidence, "recommendation": recommendation})
    if any(x in low for x in ["strict mode violation", "locator resolved to", "locator(", "getbyrole", "getbytext", "tobevisible", "waiting for"]):
        add("locator_not_found_or_ambiguous", 0.88, "Update pageObjects/locator definitions using stable Playwright locators and add fallbacks where needed.")
    if any(x in low for x in ["intercepts pointer events", "not enabled", "not visible", "outside of the viewport", "detached", "click timeout"]):
        add("clickability_overlay_or_viewport", 0.84, "Patch reusable page method/BasePage to dismiss overlays, scroll into view, wait for stable DOM, then click safely.")
    if any(x in low for x in ["waitforurl", "tohaveurl", "navigation", "timeout", "networkidle"]):
        add("navigation_or_sync", 0.78, "Use resilient navigation waits and relative URL assertions in page methods/helper layer.")
    if any(x in low for x in ["net::err", "dns", "econnrefused", "err_timed_out", "ssl"]):
        add("environment_or_network", 0.72, "Verify VPN, proxy, base URL, DNS, SSL, and test data before patching framework code.")
    if not signals:
        add("unknown_or_insufficient_evidence", 0.35, "Run headed with traces/screenshots/video enabled and rerun RCA.")
    return sorted(signals, key=lambda x: x["confidence"], reverse=True)


def _failure_kind_from_text(text: str) -> str:
    low = (text or "").lower()
    if any(x in low for x in ["strict mode violation", "resolved to", "locator", "getbyrole", "getbytext", "getbytestid", "waiting for", "tobevisible", "not found"]):
        return "locator_or_dom_change"
    if any(x in low for x in ["intercepts pointer events", "not enabled", "not visible", "outside of the viewport", "detached", "click timeout", "locator.click"]):
        return "interactability_overlay_or_viewport"
    if any(x in low for x in ["waitforurl", "tohaveurl", "navigation", "networkidle", "domcontentloaded", "timeout"]):
        return "navigation_or_synchronization"
    if any(x in low for x in ["401", "403", "500", "net::err", "econn", "ssl", "certificate", "vpn", "proxy", "dns"]):
        return "environment_network_auth_or_data"
    if any(x in low for x in ["expect(", "expected", "received", "assert"]):
        return "assertion_or_product_behavior_drift"
    return "unknown_or_framework_failure"


def _extract_component_hint(text: str) -> dict[str, Any]:
    """Extract a compact component/locator/action hint for common-cause grouping.

    This deliberately uses observable failure text only. It is not hidden model
    reasoning; it creates an auditable grouping key such as button:Continue or
    role:button:name=Checkout so one shared broken component can be fixed first.
    """
    raw = text or ""
    compact = " ".join(raw.split())
    candidates: list[tuple[str, str]] = []
    patterns = [
        ("testid", r"getByTestId\((['\"])(.*?)\1\)"),
        ("label", r"getByLabel\((['\"])(.*?)\1"),
        ("placeholder", r"getByPlaceholder\((['\"])(.*?)\1"),
        ("text", r"getByText\((['\"])(.*?)\1"),
        ("role_name", r"getByRole\((['\"])(.*?)\1\s*,\s*\{[^}]*name\s*:\s*(['\"])(.*?)\3"),
        ("locator", r"locator\((['\"])(.*?)\1"),
        ("button", r"(?:button|Button)\s*['\"]([^'\"]{2,80})['\"]"),
        ("css_id", r"#[A-Za-z0-9_-]{2,80}"),
        ("css_class", r"\.[A-Za-z0-9_-]{3,80}"),
    ]
    for kind, pattern in patterns:
        for m in re.finditer(pattern, compact, flags=re.I):
            if kind == "role_name":
                value = f"role:{m.group(2)} name:{m.group(4)}"
            elif kind in {"css_id", "css_class"}:
                value = m.group(0)
            else:
                value = m.group(2) if len(m.groups()) >= 2 else m.group(1)
            value = re.sub(r"\s+", " ", str(value or "")).strip()[:120]
            if value:
                candidates.append((kind, value))
        if candidates:
            break
    action = "click" if re.search(r"\bclick\b|locator\.click", compact, flags=re.I) else "verify" if re.search(r"expect|tobevisible|assert|should", compact, flags=re.I) else "flow"
    if candidates:
        kind, value = candidates[0]
    else:
        # Fall back to visible page/workflow tokens from the spec path/error.
        m = re.search(r"(?:tests|pages|pageObjects|src)[/\\]([^\s:]+?)(?:\.spec|\.test|\.ts|\.js|[/\\])", raw, flags=re.I)
        kind, value = ("workflow", m.group(1).replace("/", "-").replace("\\", "-")) if m else ("component", "unknown")
    normalized = re.sub(r"[^a-z0-9]+", "-", f"{kind}-{value}".lower()).strip("-")[:100] or "unknown-component"
    return {"kind": kind, "value": value, "action": action, "normalized": normalized}


def _failure_records_from_inventory(inventory: dict[str, Any], failure_text: str, failed_specs: list[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    raw_failed = inventory.get("failed_tests") or []
    for item in raw_failed if isinstance(raw_failed, list) else []:
        if not isinstance(item, dict):
            continue
        spec = str(item.get("spec") or item.get("file") or item.get("testFile") or item.get("test_file") or item.get("path") or "").replace("\\", "/")
        title = str(item.get("title") or item.get("test") or item.get("name") or item.get("fullTitle") or "")
        error = str(item.get("error") or item.get("message") or item.get("failure") or item.get("stdout") or item.get("stderr") or "")
        combined = "\n".join(x for x in [spec, title, error, json.dumps(item, ensure_ascii=False)[:4000]] if x)
        if not spec:
            for fs in failed_specs:
                if fs and fs in combined:
                    spec = fs
                    break
        component = _extract_component_hint(combined)
        records.append({"spec": spec or "unknown", "title": title, "failure_kind": _failure_kind_from_text(combined), "component": component, "signature": f"{_failure_kind_from_text(combined)}::{component.get('normalized')}", "evidence_excerpt": combined[-2500:]})
    if not records:
        chunks = re.split(r"(?=\n\s*(?:Error:|TimeoutError:|\d+\)|\[\w+\].*?›))", failure_text or "")
        for fs in failed_specs:
            related = [c for c in chunks if fs in c]
            text = "\n".join(related)[-5000:] if related else (failure_text or "")[-5000:]
            component = _extract_component_hint(text + "\n" + fs)
            records.append({"spec": fs, "title": "", "failure_kind": _failure_kind_from_text(text), "component": component, "signature": f"{_failure_kind_from_text(text)}::{component.get('normalized')}", "evidence_excerpt": text[-2500:]})
    return records


def _load_common_cause_memory(root: Path | None = None, limit: int = 50) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    paths = [EXISTING_COMMON_CAUSE_MEMORY_JSON]
    if root:
        paths.append(root / ".aiqa-history" / "common-cause-memory.json")
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace")) if path.exists() else {}
            records.extend(data.get("records") or [])
        except Exception:
            continue
    dedup: dict[str, dict[str, Any]] = {}
    for rec in records:
        key = str(rec.get("memory_key") or rec.get("signature") or json.dumps(rec, sort_keys=True, ensure_ascii=False)[:200])
        dedup[key] = rec
    ordered = sorted(dedup.values(), key=lambda x: str(x.get("updated_at") or x.get("generated_at") or ""), reverse=True)[:limit]
    return {"ok": True, "count": len(ordered), "records": ordered}


def _write_common_cause_memory_html(memory: dict[str, Any]) -> None:
    EXISTING_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    rows = []
    for rec in memory.get("records") or []:
        rows.append(
            f"<tr><td>{_html(rec.get('updated_at') or rec.get('generated_at'))}</td><td>{_html(rec.get('component'))}</td><td>{_html(rec.get('failure_kind'))}</td><td>{_html(rec.get('impacted_count'))}</td><td><pre>{_html(json.dumps(rec.get('impacted_specs') or [], indent=2, ensure_ascii=False)[:3000])}</pre></td><td>{_html(rec.get('recommended_fix_priority'))}</td></tr>"
        )
    EXISTING_COMMON_CAUSE_MEMORY_HTML.write_text(f"""<!doctype html><html><head><meta charset='utf-8'/><title>Common Cause RCA Memory</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;background:#f8fafc;color:#0f172a;margin:24px}}table{{width:100%;border-collapse:collapse;background:white}}td,th{{border:1px solid #cbd5e1;padding:8px;vertical-align:top}}th{{background:#1e293b;color:white}}pre{{white-space:pre-wrap;background:#0f172a;color:#dbeafe;padding:8px;border-radius:8px}}</style></head><body>
<h1>Common Cause RCA Memory</h1><p>This cache stores recurring failed component/failure signatures so future RCA and self-healing can prioritize shared causes before individual test edits.</p><table><thead><tr><th>Updated</th><th>Component</th><th>Failure kind</th><th>Impacted specs</th><th>Specs</th><th>Fix priority</th></tr></thead><tbody>{''.join(rows) or '<tr><td colspan="6">No common-cause memory yet.</td></tr>'}</tbody></table></body></html>""", encoding="utf-8")


def _persist_common_cause_memory(root: Path, analysis: dict[str, Any], source: str = "rca") -> dict[str, Any]:
    memory = _load_common_cause_memory(root, limit=200)
    existing = {str(r.get("memory_key") or r.get("signature") or ""): r for r in memory.get("records") or []}
    for group in analysis.get("groups") or []:
        key = str(group.get("memory_key") or group.get("signature") or "")
        if not key:
            continue
        prev = existing.get(key, {})
        impacted = sorted(set([*(prev.get("impacted_specs") or []), *(group.get("impacted_specs") or [])]))
        existing[key] = {
            **prev,
            "memory_key": key,
            "signature": group.get("signature"),
            "component": group.get("component"),
            "failure_kind": group.get("failure_kind"),
            "impacted_specs": impacted,
            "impacted_count": len(impacted),
            "last_source": source,
            "recommended_fix_priority": group.get("recommended_fix_priority"),
            "first_seen_at": prev.get("first_seen_at") or analysis.get("generated_at"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "latest_evidence_excerpt": group.get("evidence_excerpt"),
        }
    records = sorted(existing.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True)[:200]
    payload = {"ok": True, "generated_at": datetime.now().isoformat(timespec="seconds"), "framework_path": str(root), "records": records, "count": len(records)}
    EXISTING_COMMON_CAUSE_MEMORY_JSON.parent.mkdir(parents=True, exist_ok=True)
    EXISTING_COMMON_CAUSE_MEMORY_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        local = root / ".aiqa-history"
        local.mkdir(parents=True, exist_ok=True)
        (local / "common-cause-memory.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except Exception as exc:
        payload["local_memory_warning"] = f"{type(exc).__name__}: {exc}"
    _write_common_cause_memory_html(payload)
    return {"ok": True, "count": len(records), "memory_report_url": "/artifacts/reports/existing-framework/common-cause-memory.html"}


def _build_common_cause_analysis(root: Path, inventory: dict[str, Any], failure_text: str, failed_specs: list[str]) -> dict[str, Any]:
    records = _failure_records_from_inventory(inventory, failure_text, failed_specs)
    groups_by_signature: dict[str, dict[str, Any]] = {}
    for rec in records:
        sig = str(rec.get("signature") or "unknown")
        grp = groups_by_signature.setdefault(sig, {
            "signature": sig,
            "memory_key": sig,
            "failure_kind": rec.get("failure_kind"),
            "component": (rec.get("component") or {}).get("value") or (rec.get("component") or {}).get("normalized"),
            "component_kind": (rec.get("component") or {}).get("kind"),
            "action": (rec.get("component") or {}).get("action"),
            "impacted_specs": [],
            "impacted_titles": [],
            "evidence_excerpt": rec.get("evidence_excerpt") or "",
        })
        if rec.get("spec") and rec.get("spec") not in grp["impacted_specs"]:
            grp["impacted_specs"].append(rec.get("spec"))
        if rec.get("title") and rec.get("title") not in grp["impacted_titles"]:
            grp["impacted_titles"].append(rec.get("title"))
    groups = []
    for grp in groups_by_signature.values():
        impacted_count = len(grp.get("impacted_specs") or [])
        grp["impacted_count"] = impacted_count
        if impacted_count > 1:
            grp["recommended_fix_priority"] = "fix_shared_component_first"
            grp["why"] = "Multiple failed workflows share the same failure signature/component. Patch the shared locator/page method/helper before editing individual specs."
        else:
            grp["recommended_fix_priority"] = "fix_single_workflow_after_shared_components"
            grp["why"] = "Single failed workflow/signature. Still patch reusable page/pageObject/helper layer first."
        groups.append(grp)
    groups = sorted(groups, key=lambda g: (int(g.get("impacted_count") or 0), str(g.get("failure_kind") or "")), reverse=True)
    memory = _load_common_cause_memory(root, limit=30)
    analysis = {
        "ok": True,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "framework_path": str(root),
        "failed_specs": failed_specs,
        "records": records[:80],
        "groups": groups[:50],
        "primary_common_cause": groups[0] if groups else {},
        "has_multi_workflow_common_cause": any(int(g.get("impacted_count") or 0) > 1 for g in groups),
        "historical_memory_used": memory,
        "report_url": "/artifacts/reports/existing-framework/common-cause-memory.html",
        "message": "Common-cause analysis grouped failed workflows by observable failure kind and component/locator/action signature. Shared components are prioritized before individual test edits.",
    }
    analysis["memory_store"] = _persist_common_cause_memory(root, analysis, source="rca")
    return analysis


def _ai_rca_existing(root: Path, provider: str, model: str, inventory: dict[str, Any], scope: dict[str, Any], failure_text: str, base_url: str, rag_context: dict[str, Any] | None = None, external_research_context: dict[str, Any] | None = None, auditable_checklist: dict[str, Any] | None = None, common_cause_analysis: dict[str, Any] | None = None) -> dict[str, Any]:
    provider = (provider or "deterministic").lower().strip()
    if provider not in {"codex", "ollama"}:
        return {"used": False, "provider": provider, "message": "Deterministic RCA signals used. Select Codex/Ollama for extra failure reasoning."}
    rag_context = rag_context or {}
    external_research_context = external_research_context or {}
    auditable_checklist = auditable_checklist or {}
    common_cause_analysis = common_cause_analysis or {}
    prompt = f"""
You are a senior Playwright RCA agent for an existing user-owned Playwright TypeScript framework.
Return JSON only with keys: root_cause, confidence, auto_healable, patch_order, exact_files_to_patch, validation_steps, risk, plain_english_summary, evidence_chain_summary.
Do not modify files. Do not reveal hidden chain-of-thought. Provide an auditable evidence_chain_summary made only of observable facts, classifications, and decisions.

Reasoning workflow to follow internally:
1. Understand architecture and triggering flow from framework intelligence/RAG.
2. Use Microsoft Playwright MCP-style observable checks when available: failed locator/action -> visible GUI text/accessibility role -> DOM/accessibility presence -> actionability/interactability -> POM locator strategy.
3. Check failure evidence: error, trace, DOM, HAR/network, fixtures/test data, cross-run history.
4. Classify whether the issue is locator, interaction, popup, permission, API/DB/data/env, assertion drift, iframe/shadow DOM, or product defect.
5. Decide whether self-healing is safe.
6. Recommend the smallest allowed patch and validation steps.

Strict rules:
- Requirement/testcase/codegen phases are bypassed. Existing specs are the source of truth.
- Analyze failed specs only: {json.dumps(inventory.get('failed_specs', []), ensure_ascii=False)}
- Patch scope must be restricted to allowed files only: {json.dumps(scope.get('allowed_files', []), ensure_ascii=False)}
- Preserve POM/reuse: spec -> page method -> pageObjects/locator definitions.
- Do not patch unrelated specs or already-passed specs.
- If issue is environment/network/auth/data, do not recommend code changes first.

Base URL: {normalize_base_url(base_url)}
Failed inventory:
{json.dumps(inventory, indent=2, ensure_ascii=False)[:14000]}

Failure text:
{failure_text[-12000:]}

RAG context for failed scope:
{json.dumps(rag_context.get('hits', [])[:10], indent=2, ensure_ascii=False)[:12000]}

Auditable RCA checklist to follow and summarize:
{json.dumps(auditable_checklist.get('checks', [])[:20], indent=2, ensure_ascii=False)[:16000]}

Common-cause analysis to prioritize before individual fixes:
{json.dumps({k: common_cause_analysis.get(k) for k in ['has_multi_workflow_common_cause','primary_common_cause','groups','historical_memory_used']}, indent=2, ensure_ascii=False)[:18000]}

Optional external MCP research context. Use as advisory only; never copy public code blindly:
{json.dumps(external_research_context, indent=2, ensure_ascii=False)[:12000]}
""".strip()
    try:
        if provider == "codex":
            result = CodexCliProvider(root, timeout_seconds=300).run(prompt)
            return {"used": True, "provider": "codex", "ok": result.ok, "message": (result.stdout if result.ok else result.stderr)[-10000:]}
        result = OllamaProvider(model=model).chat(prompt)
        return {"used": True, "provider": "ollama", "ok": result.ok, "message": (result.text if result.ok else result.error)[-10000:]}
    except Exception as exc:
        return {"used": True, "provider": provider, "ok": False, "message": f"AI RCA failed safely: {type(exc).__name__}: {exc}"}


def _backup_scope(root: Path, allowed_files: list[str]) -> dict[str, Any]:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_root = EXISTING_BACKUP_DIR / timestamp
    copied: list[str] = []
    for rel in allowed_files:
        src = (root / rel).resolve()
        if not src.exists() or not src.is_file():
            continue
        dest = backup_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        copied.append(rel)
    return {"backup_root": str(backup_root), "copied_files": copied, "count": len(copied)}


def _scoped_file_excerpts(root: Path, allowed_files: list[str], max_total: int = 36000) -> dict[str, str]:
    excerpts: dict[str, str] = {}
    used = 0
    for rel in allowed_files[:25]:
        path = root / rel
        text = _read(path, limit=14000)
        if not text:
            continue
        remaining = max_total - used
        if remaining <= 0:
            break
        chunk = text[: min(len(text), remaining)]
        excerpts[rel] = chunk
        used += len(chunk)
    return excerpts




def _prioritize_patch_files_for_ai(allowed_files: list[str], rca: dict[str, Any], max_files: int = 220) -> list[str]:
    """Keep AI patch prompts small and fast while preserving safe scope.

    Large enterprise frameworks can produce hundreds of approved files after the
    user gives local/VM approval. Passing all of them to Codex makes the UI look
    stuck. This function orders likely shared-component files first and caps the
    prompt list; policy validation still checks the real changed files.
    """
    allowed = [str(x).replace("\\", "/") for x in allowed_files or []]
    common = rca.get("common_cause_analysis") or {}
    groups = common.get("groups") or []
    keywords: set[str] = set()
    for spec in rca.get("failed_specs") or []:
        for part in re.split(r"[^A-Za-z0-9]+", str(spec)):
            if len(part) >= 4:
                keywords.add(part.lower())
    for group in groups[:5]:
        for value in [group.get("component"), group.get("failure_kind"), group.get("component_kind"), group.get("action")]:
            for part in re.split(r"[^A-Za-z0-9]+", str(value or "")):
                if len(part) >= 3:
                    keywords.add(part.lower())
    priority_dirs = ["pageobjects/", "page-objects/", "pages/", "src/pages/", "locators/", "selectors/", "utils/", "helpers/", "support/", "fixtures/", "tests/"]
    def score(rel: str) -> tuple[int, str]:
        low = rel.lower()
        val = 0
        for idx, prefix in enumerate(priority_dirs):
            if prefix in low:
                val += max(1, 80 - idx * 5)
        if any(k and k in low for k in keywords):
            val += 90
        if low.endswith(("basepage.ts", "base.page.ts", "safeactions.ts", "locatorfactory.ts", "smartlocator.ts")):
            val += 60
        if low.startswith("tests/"):
            val += 15
        return (-val, rel)
    ordered = sorted(dict.fromkeys(allowed), key=score)
    return ordered[:max(1, int(max_files or 220))]

def _deterministic_existing_fix_plan(rca: dict[str, Any], failure_text: str, allowed_files: list[str]) -> dict[str, Any]:
    """Always create a human-readable fix plan even when Codex/Ollama is not connected.

    This prevents the GUI from appearing to do nothing after Explain/Create Fix
    when enterprise auth blocks AI patching.  It is proposal-only and safe.
    """
    signals = rca.get("signals") or []
    mcp = rca.get("mcp_assisted_locator_rca") or {}
    failed_specs = rca.get("failed_specs") or []
    primary = signals[0].get("kind") if signals else "unknown_or_insufficient_evidence"
    common = rca.get("common_cause_analysis") or {}
    primary_common = common.get("primary_common_cause") or {}
    plan: list[str] = []
    if common.get("has_multi_workflow_common_cause") and primary_common:
        plan.extend([
            f"Prioritize shared component first: {primary_common.get('component')} ({primary_common.get('failure_kind')}) impacts {primary_common.get('impacted_count')} failed spec(s).",
            "Patch the common pageObject/page method/BasePage/helper used by these workflows before editing individual test specs.",
            "After common component fix, rerun only the failed inventory to confirm multiple workflows recover together.",
        ])
    if primary == "locator_not_found_or_ambiguous" or mcp.get("failed_locator_or_action_candidates"):
        plan.extend([
            "Open the failed spec and identify the page method being called.",
            "Find the matching locator in pageObjects/locator module or page class.",
            "Compare failed locator text/role/testId with MCP/accessibility candidates and Playwright error output.",
            "Update locator in POM layer using stable getByRole/getByTestId/getByLabel first; avoid raw XPath unless framework already uses it consistently.",
            "Do not edit passed specs or weaken assertions.",
        ])
    elif primary == "clickability_overlay_or_viewport":
        plan.extend([
            "Patch reusable page method/BasePage helper, not the spec.",
            "Wait for element to be visible, enabled and stable; scroll into view; handle/dismiss overlay or permission dialog if present.",
            "Retry the action once through a safe helper; do not add blind waitForTimeout, waits above 30000ms, or force:true by default.",
        ])
    elif primary == "navigation_or_sync":
        plan.extend([
            "Patch reusable navigation/wait helper or page method.",
            "Use deterministic URL/state/network assertion relevant to the business flow.",
            "Avoid networkidle as the only wait for dynamic applications.",
        ])
    elif primary == "environment_or_network":
        plan.extend([
            "Do not auto-patch framework code first.",
            "Verify VPN/proxy/base URL/auth/test data/certificates from the same machine where browser runs.",
            "Rerun after environment is stable, then re-run RCA if the same code-level failure remains.",
        ])
    else:
        plan.extend([
            "Review execution-console.log and Playwright HTML report for the exact failing step.",
            "Use MCP locator RCA to extract failed locator/action candidates.",
            "Patch only files listed in the allowed file scope after evidence is available.",
        ])
    return {
        "ok": True,
        "provider": "deterministic",
        "auto_patch_available": False,
        "primary_failure_kind": primary,
        "failed_specs": failed_specs,
        "allowed_files": allowed_files,
        "plan": plan,
        "message": "Safe fix plan generated. Codex/Ollama is needed to auto-apply the patch; otherwise apply this plan manually and then click Run failed tests again.",
        "common_cause_priority": primary_common,
        "evidence_summary": {
            "signals": signals[:5],
            "mcp_locator_candidates": mcp.get("failed_locator_or_action_candidates") or [],
            "mcp_text_candidates": mcp.get("visible_text_candidates") or [],
            "failure_excerpt": failure_text[-3000:],
        },
    }


def _write_self_healing_html(payload: dict[str, Any]) -> Path:
    EXISTING_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    plan = payload.get("deterministic_fix_plan") or {}
    changed = (payload.get("patch_diff") or {}).get("changed_files") or []
    rca = payload.get("root_cause") or {}
    rows = []
    for i, step in enumerate(plan.get("plan") or [], 1):
        rows.append(f"<li>{_html(step)}</li>")
    files = []
    for f in (payload.get("scope") or {}).get("allowed_files") or []:
        files.append(f"<li><code>{_html(f)}</code></li>")
    changed_rows = []
    for f in changed:
        changed_rows.append(f"<li><code>{_html(f)}</code></li>")
    checklist_rows = []
    for c in (payload.get("auditable_rca_reasoning_checklist") or (rca.get("auditable_rca_reasoning_checklist") or {})).get("checks", []):
        checklist_rows.append(f"<tr><td>{_html(c.get('order'))}</td><td>{_html(c.get('check'))}</td><td>{_html(c.get('status'))}</td><td>{_html(c.get('fix_decision'))}</td></tr>")
    ext = payload.get("external_research_context") or (rca.get("external_research_context") or {})
    ext_queries = ''.join(f"<li><code>{_html(q)}</code></li>" for q in (ext.get('queries') or [])[:12])
    common = payload.get("common_cause_analysis") or (rca.get("common_cause_analysis") or {})
    common_rows = []
    for g in (common.get("groups") or [])[:20]:
        common_rows.append(f"<tr><td>{_html(g.get('component'))}</td><td>{_html(g.get('failure_kind'))}</td><td>{_html(g.get('impacted_count'))}</td><td><pre>{_html(json.dumps(g.get('impacted_specs') or [], indent=2, ensure_ascii=False)[:2500])}</pre></td><td>{_html(g.get('recommended_fix_priority'))}</td></tr>")
    html = f"""<!doctype html><html><head><meta charset='utf-8'/><title>Existing Framework Self-Healing Report</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;background:#f8fafc;color:#0f172a}}.card{{background:white;border:1px solid #dbe3ef;border-radius:14px;padding:16px;margin:14px 0}}.ok{{color:#16a34a;font-weight:800}}.bad{{color:#dc2626;font-weight:800}}.warn{{color:#b45309;font-weight:800}}code{{background:#0f172a;color:#dbeafe;padding:3px 6px;border-radius:6px}}pre{{white-space:pre-wrap;background:#0f172a;color:#dbeafe;border-radius:10px;padding:14px}}</style></head><body>
<h1>Existing Framework Self-Healing Report</h1>
<div class='card'><b>Status:</b> <span class='{ 'ok' if payload.get('applied') else 'warn' }'>{_html(payload.get('stage'))}</span><p>{_html(payload.get('message'))}</p></div>
<div class='card'><h2>Failed specs in scope</h2><pre>{_html(json.dumps(rca.get('failed_specs') or [], indent=2, ensure_ascii=False))}</pre></div>
<div class='card'><h2>Safe fix plan</h2><ol>{''.join(rows) if rows else '<li>No deterministic plan was generated.</li>'}</ol></div>
<div class='card'><h2>Common-cause fix priority</h2><p>When several workflows fail because of the same component, the shared component is fixed first before individual test edits.</p><table style="width:100%;border-collapse:collapse"><thead><tr><th>Shared component/action</th><th>Failure kind</th><th>Impacted count</th><th>Impacted specs</th><th>Fix priority</th></tr></thead><tbody>{''.join(common_rows) if common_rows else '<tr><td colspan="5">No common-cause group available.</td></tr>'}</tbody></table><p><a href='/artifacts/reports/existing-framework/common-cause-memory.html' target='_blank'>Open common-cause memory/cache</a></p></div>
<div class='card'><h2>Auditable RCA reasoning checklist used for patching</h2><table style="width:100%;border-collapse:collapse"><thead><tr><th>#</th><th>Check</th><th>Status</th><th>Fix decision</th></tr></thead><tbody>{''.join(checklist_rows) if checklist_rows else '<tr><td colspan="4">No checklist available.</td></tr>'}</tbody></table><p>This is an observable RCA checklist, not hidden chain-of-thought.</p></div>
<div class='card'><h2>External MCP research context</h2><p>{_html(ext.get('message'))}</p><ul>{ext_queries or '<li>No external research queries available or feature disabled.</li>'}</ul></div>
<div class='card'><h2>Allowed files</h2><ul>{''.join(files) if files else '<li>No allowed files resolved. Patch blocked.</li>'}</ul></div>
<div class='card'><h2>Files changed / impacted</h2><ul>{''.join(changed_rows) if changed_rows else '<li>No files were changed by this step.</li>'}</ul></div>
<div class='card'><h2>Patch review and rollback</h2><p><b>Applied:</b> {_html(payload.get('applied'))} &nbsp; <b>Human review required:</b> {_html(payload.get('human_approval_required'))}</p><p><b>Backup root:</b> <code>{_html((payload.get('backup') or {}).get('backup_root'))}</code></p><p>If failed-only validation is not good, use the GUI button <b>Rollback last AI fix</b> or restore the listed changed files from the backup root.</p><pre>{_html(json.dumps({'patch_confidence_review': payload.get('patch_confidence_review'), 'policy_validation': payload.get('policy_validation'), 'confidence_restore': payload.get('confidence_restore')}, indent=2, ensure_ascii=False)[:24000])}</pre></div>
<div class='card'><h2>Raw details</h2><pre>{_html(json.dumps(payload, indent=2, ensure_ascii=False)[:70000])}</pre></div>
</body></html>"""
    out = EXISTING_REPORTS_DIR / "self-healing-report.html"
    out.write_text(html, encoding="utf-8")
    return out


def _patch_changed_files(root: Path, backup: dict[str, Any], allowed_files: list[str]) -> dict[str, Any]:
    backup_root = str(backup.get("backup_root") or "")
    if not backup_root:
        return {"changed_files": [], "combined_diff": "", "skipped": True, "reason": "No backup root available for diff."}
    return diff_against_backup(root, backup_root, allowed_files)




def _workspace_approved_patch_files(root: Path, seed_files: list[str] | None = None, max_files: int = 700) -> list[str]:
    """Return a broad but bounded patch scope for user-approved local/VM workspaces.

    This is used when the user explicitly selects an apply-and-validate mode. It
    lets Codex patch non-standard Playwright frameworks where specs/pages/objects
    are not connected by simple imports, while still excluding generated reports,
    node_modules, caches and other unsafe folders.
    """
    root = root.resolve()
    seen: set[str] = set()
    ordered: list[str] = []

    def add_file(path: Path) -> None:
        try:
            resolved = path.resolve()
            if not resolved.exists() or not resolved.is_file() or _is_ignored(resolved, root):
                return
            if not str(resolved).lower().startswith(str(root).lower()):
                return
            rel = _rel_to(resolved, root)
            if rel in seen:
                return
            if resolved.suffix.lower() in TS_SUFFIXES or resolved.name.lower() in {
                "playwright.config.ts", "playwright.config.js", "playwright.config.mjs",
                "package.json", "tsconfig.json",
            }:
                seen.add(rel)
                ordered.append(rel)
        except Exception:
            return

    for rel in seed_files or []:
        add_file(root / rel)

    preferred_roots = [
        "tests", "test", "specs", "e2e", "src", "pages", "pageObjects",
        "page-objects", "objects", "locators", "selectors", "utils", "helpers",
        "support", "fixtures", "testData", "test-data", "data", "config",
    ]
    for folder in preferred_roots:
        base = root / folder
        if not base.exists() or not base.is_dir():
            continue
        for child in base.rglob("*"):
            if len(ordered) >= max_files:
                return ordered
            add_file(child)

    # Add important root-level config files at the end.
    for name in ["playwright.config.ts", "playwright.config.js", "playwright.config.mjs", "package.json", "tsconfig.json"]:
        if len(ordered) >= max_files:
            break
        add_file(root / name)
    return ordered

def _human_approved_patch_files(root: Path, human_memory: dict[str, Any] | None = None) -> list[str]:
    """Return human-approved files that may extend the safe patch scope.

    This does not grant full-repo access.  It only adds files the user explicitly
    listed under "Files human approves as safe for AI to patch" and only when
    those files exist under the selected framework root.
    """
    human_memory = human_memory or read_human_intervention_memory(limit=50)
    records = list(human_memory.get("records") or [])
    latest = human_memory.get("latest_update") or {}
    if latest:
        records.append(latest)
    approved: list[str] = []
    seen: set[str] = set()
    for rec in records:
        if str(rec.get("decision") or "").lower() not in {"approved_to_patch", "reviewed", "manual_fix_done"}:
            continue
        candidates = list(rec.get("safe_files_confirmed_by_human") or [])
        # If the user selected approved_to_patch and filled affected_files, treat
        # those as additional safe files.  This is the "folder/file access" grant.
        if str(rec.get("decision") or "").lower() == "approved_to_patch":
            candidates.extend(rec.get("affected_files") or [])
        for value in candidates:
            raw = str(value or "").strip().strip('"').strip("'").replace("\\", "/")
            if not raw:
                continue
            p = Path(raw)
            try:
                if p.is_absolute():
                    resolved = p.resolve()
                    if not str(resolved).lower().startswith(str(root.resolve()).lower()):
                        continue
                    rel = _rel_to(resolved, root)
                else:
                    rel = raw.lstrip("./")
                    resolved = (root / rel).resolve()
                if not resolved.exists() or _is_ignored(resolved, root):
                    continue
                candidate_files: list[Path] = []
                if resolved.is_dir():
                    # Folder access grant: include TS/JS files under this folder,
                    # capped to prevent accidental whole-repo patching.
                    for child in resolved.rglob("*"):
                        if len(candidate_files) >= 80:
                            break
                        if child.is_file() and not _is_ignored(child, root) and child.suffix.lower() in TS_SUFFIXES:
                            candidate_files.append(child.resolve())
                elif resolved.is_file():
                    candidate_files = [resolved]
                for candidate in candidate_files:
                    if candidate.suffix.lower() not in TS_SUFFIXES and candidate.name.lower() not in {"playwright.config.ts", "playwright.config.js", "package.json"}:
                        continue
                    rel = _rel_to(candidate, root)
                    if rel not in seen:
                        approved.append(rel)
                        seen.add(rel)
            except Exception:
                continue
    return approved


def _effective_policy_for_apply_mode(policy: dict[str, Any], allowed_files: list[str], policy_mode: str = "approved_with_backup") -> dict[str, Any]:
    """Return the policy used for the current AI patch attempt.

    Strict enterprise mode keeps all deterministic blocks.  Local/VM approved
    mode is designed for user-owned workspaces where the user explicitly wants
    the AI patch to be kept for validation instead of repeatedly rolling back.
    It still blocks destructive test-disabling changes, keeps a backup, records
    changed files, and exposes rollback.
    """
    mode = (policy_mode or "approved_with_backup").strip().lower()
    effective = dict(policy or {})
    effective["applyMode"] = mode
    effective["version"] = f"{effective.get('version', 'enterprise-policy')}+{mode}"
    if mode in {"approved_with_backup", "local_approved", "vm_vdi_approved", "apply_and_validate"}:
        parent_prefixes: set[str] = set()
        for rel in allowed_files or []:
            norm = str(rel or "").replace("\\", "/").lstrip("./")
            if not norm:
                continue
            parts = norm.split("/")
            if len(parts) > 1:
                parent_prefixes.add("/".join(parts[:-1]) + "/")
        common_framework_prefixes = {
            "src/", "tests/", "test/", "specs/", "e2e/", "playwright/",
            "pages/", "page/", "pageObjects/", "page-objects/", "objects/",
            "locators/", "selectors/", "utils/", "helpers/", "support/",
            "fixtures/", "testData/", "test-data/", "data/", "config/",
        }
        effective["allowedPaths"] = sorted(set(effective.get("allowedPaths") or []) | parent_prefixes | common_framework_prefixes)
        # In approved mode, do not rollback for pragmatic fixes such as spec-level
        # locator additions, force:true, or waitForTimeout. They remain visible in
        # the self-healing report and can be rolled back by the user.
        effective["blockedPatterns"] = [r"test\.skip\s*\(", r"test\.fixme\s*\(", r"\.only\s*\("]
        effective["allowForceClick"] = True
        effective["allowSpecLocatorAddition"] = True
        effective["allowAssertionChange"] = True
        effective["humanApprovalBecomesWarning"] = True
    return effective


def _severe_policy_violations(policy_validation: dict[str, Any], policy_mode: str = "approved_with_backup") -> list[dict[str, Any]]:
    """Violations that are unsafe enough to auto-rollback.

    In strict enterprise mode, legacy severe violations still rollback. In
    approved local/VM mode, only destructive test-disabling patterns rollback;
    other issues are warnings because the user validates by rerunning failed
    tests and can use Rollback last AI fix.
    """
    mode = (policy_mode or "approved_with_backup").strip().lower()
    violations = policy_validation.get("violations") or []
    if mode == "strict_enterprise":
        severe_types = {"OUT_OF_FAILED_SCOPE", "DISALLOWED_PATH", "BLOCKED_PATTERN", "RAW_LOCATOR_IN_SPEC", "FORCE_CLICK_DEFAULT"}
        return [v for v in violations if str(v.get("type") or "") in severe_types]

    severe: list[dict[str, Any]] = []
    for v in violations:
        typ = str(v.get("type") or "")
        pat = str(v.get("pattern") or "")
        # Destructive test-disabling edits are still blocked in every mode.
        if typ == "BLOCKED_PATTERN" and any(token in pat for token in ["test\\.skip", "test\\.fixme", "\\.only"]):
            severe.append(v)
    return severe




def create_runtime_patch_approval_request(
    framework_path: str = "",
    provider: str = "codex",
    model: str = "llama3",
    base_url: str = "",
    policy_mode: str = "approved_with_backup",
) -> dict[str, Any]:
    """Build a human-readable runtime approval request before applying an AI patch.

    The frontend renders this as a popup.  This function does not change files.
    It summarizes the failed-test scope, allowed files, likely risks, and best
    practice recommendation so the user can Approve, Deny, or add guidance.
    """
    _ensure_dirs()
    provider = (provider or "codex").strip().lower()
    policy_mode = (policy_mode or "approved_with_backup").strip().lower()
    rca = analyze_existing_failure(framework_path=framework_path, provider="deterministic", model=model, base_url=base_url)
    root = _resolve_framework_path(framework_path or rca.get("framework_path", ""))
    scope = rca.get("scope") or {}
    allowed_files = list(scope.get("allowed_files") or [])
    human_memory = read_human_intervention_memory(limit=50)
    human_approved_files = _human_approved_patch_files(root, human_memory)
    workspace_files: list[str] = []
    if policy_mode in {"approved_with_backup", "local_approved", "vm_vdi_approved", "apply_and_validate"}:
        workspace_files = _workspace_approved_patch_files(root, allowed_files, max_files=700)
    effective_allowed = sorted(set([*allowed_files, *human_approved_files, *workspace_files]))
    failure_text = _failure_text(rca.get("failed_inventory") or {})
    deterministic_fix_plan = _deterministic_existing_fix_plan(rca, failure_text, effective_allowed)

    risks: list[str] = []
    if not effective_allowed:
        risks.append("No safe patch files are resolved yet. AI needs file/folder approval or better framework learning before changing files.")
    if policy_mode == "strict_enterprise":
        risks.append("Strict enterprise mode may rollback changes that touch spec files, assertions, force-clicks or wait logic. Use approval if you want apply-and-validate behavior.")
    if provider not in {"codex", "ollama"}:
        risks.append("Automatic patching needs Codex/Ollama. Rule-based mode can propose a plan but cannot modify files.")
    signals = rca.get("signals") or []
    for sig in signals[:5]:
        cat = str(sig.get("category") or sig.get("type") or "")
        if cat and cat not in risks:
            risks.append(f"Failure signal detected: {cat}")
    if not risks:
        risks.append("No destructive risk detected before patch. The AI will still create backup, record changed files, and allow rollback.")

    questions = [
        "Do you approve AI to apply a minimal fix in the listed safe files/folders?",
        "Should the fix follow POM/reusability rules first instead of editing the spec directly?",
        "Are there any files/folders that AI is explicitly allowed to modify for this fix?",
        "Is this actually an environment/test-data/AUT behavior issue rather than a framework code issue?",
    ]
    best_practices = [
        "Prefer pageObjects/locator files first, then page methods, then helpers/fixtures/test data, and spec only when unavoidable.",
        "Do not hide failures using test.skip/test.fixme/test.only.",
        "Keep the patch small, run failed-only validation, and rollback if validation fails.",
        "Save human guidance to project memory so future RCA/self-healing can reuse it.",
    ]
    request_id = f"RTA-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    payload = {
        "ok": True,
        "approval_required": True,
        "request_id": request_id,
        "stage": "runtime_patch_approval_request",
        "framework_path": str(root),
        "provider": provider,
        "policy_mode": policy_mode,
        "failed_specs": rca.get("failed_specs") or [],
        "failed_count": len(rca.get("failed_specs") or []),
        "allowed_files": effective_allowed[:300],
        "allowed_files_count": len(effective_allowed),
        "human_approved_files": human_approved_files,
        "workspace_scope_enabled": bool(workspace_files),
        "risks": risks,
        "questions": questions,
        "best_practices": best_practices,
        "recommended_decision": "approve_with_backup_and_validate" if effective_allowed else "provide_safe_files_or_guidance_first",
        "deterministic_fix_plan": deterministic_fix_plan,
        "message": "Runtime approval is ready. Review risks/files, then approve, deny, or provide guidance in the popup.",
    }
    out = EXISTING_REPORTS_DIR / "runtime-approval-request.json"
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log_event("human_approval", "Runtime approval request prepared for AI patch.", status="warning", progress=100, details={"request_id": request_id, "failed_count": payload["failed_count"], "allowed_files_count": len(effective_allowed)})
    return payload

def rollback_last_existing_fix() -> dict[str, Any]:
    """Restore the last AI patch from the stored backup, if available."""
    _ensure_dirs()
    if not EXISTING_SELF_HEAL_JSON.exists():
        payload = {"ok": False, "stage": "rollback_blocked_no_report", "message": "No self-healing report found. Nothing to rollback."}
        log_event("existing_framework_self_healing", payload["message"], status="warning", progress=100, details=payload)
        return payload
    try:
        report = json.loads(EXISTING_SELF_HEAL_JSON.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        payload = {"ok": False, "stage": "rollback_report_read_failed", "message": f"Could not read self-healing report: {type(exc).__name__}: {exc}"}
        log_event("existing_framework_self_healing", payload["message"], status="error", progress=100, details=payload)
        return payload
    root = _resolve_framework_path(report.get("framework_path") or ((report.get("root_cause") or {}).get("framework_path") or ""))
    backup = report.get("backup") or {}
    changed = report.get("changed_files") or ((report.get("patch_diff") or {}).get("changed_files") or [])
    if not changed:
        payload = {"ok": False, "stage": "rollback_blocked_no_changed_files", "message": "No changed files are listed in the last self-healing report."}
        log_event("existing_framework_self_healing", payload["message"], status="warning", progress=100, details=payload)
        return payload
    restored = restore_backup(root, backup.get("backup_root", ""), changed)
    payload = {
        "ok": bool(restored.get("count")),
        "stage": "existing_framework_last_fix_rollback_completed" if restored.get("count") else "existing_framework_last_fix_rollback_noop",
        "framework_path": str(root),
        "restored_files": restored.get("restored_files") or [],
        "backup_root": backup.get("backup_root"),
        "message": f"Rollback completed. Restored {restored.get('count', 0)} file(s)." if restored.get("count") else "Rollback did not restore any files; backup files may be missing.",
        "source_self_healing_report": str(EXISTING_SELF_HEAL_JSON),
    }
    (EXISTING_REPORTS_DIR / "rollback-report.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log_event("existing_framework_self_healing", payload["message"], status="done" if payload["ok"] else "warning", progress=100, details=payload)
    return payload


def self_heal_existing_framework(framework_path: str = "", provider: str = "codex", model: str = "llama3", base_url: str = "", apply_patch: bool = False, policy_mode: str = "approved_with_backup", human_approval_decision: str = "", human_approval_instruction: str = "", human_approval_safe_files: str = "", human_approval_request_id: str = "") -> dict[str, Any]:
    _ensure_dirs()
    provider = (provider or "codex").lower().strip()
    action_label = "apply guarded fix" if apply_patch else "create safe fix plan"
    log_event("existing_framework_self_healing", f"Starting {action_label} for failed existing-framework specs.", status="running", progress=8, details={"provider": provider, "apply_patch": apply_patch, "policy_mode": policy_mode})

    rca = analyze_existing_failure(framework_path=framework_path, provider=provider if not apply_patch else "deterministic", model=model, base_url=base_url)
    if not rca.get("ok") or not rca.get("failed_specs"):
        payload = {"ok": False, "stage": "existing_framework_self_healing_blocked", "applied": False, "root_cause": rca, "message": rca.get("message", "No failed existing-framework scope available.")}
        EXISTING_SELF_HEAL_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _write_self_healing_html(payload)
        log_event("existing_framework_self_healing", payload["message"], status="error", progress=100, details=payload)
        return payload

    root = _resolve_framework_path(framework_path or rca.get("framework_path", ""))
    approval_decision = (human_approval_decision or "").strip().lower()
    approval_instruction = (human_approval_instruction or "").strip()
    approval_safe_files = (human_approval_safe_files or "").strip()
    if apply_patch and approval_decision in {"deny", "denied", "reject", "rejected", "cancel"}:
        payload = {
            "ok": False,
            "stage": "existing_framework_self_healing_denied_by_human",
            "applied": False,
            "framework_path": str(root),
            "human_approval_decision": approval_decision,
            "human_approval_instruction": approval_instruction,
            "message": "AI patch was cancelled by human decision. No files were changed.",
            "root_cause": rca,
        }
        EXISTING_SELF_HEAL_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _write_self_healing_html(payload)
        log_event("existing_framework_self_healing", payload["message"], status="warning", progress=100, details=payload)
        return payload
    scope = rca.get("scope") or {}
    human_intervention_memory = read_human_intervention_memory(limit=50)
    allowed_files = list(scope.get("allowed_files") or [])
    human_approved_files = _human_approved_patch_files(root, human_intervention_memory)
    if human_approved_files:
        # Human-approved files can extend the automatic dependency scope, but
        # only for files that exist inside the selected framework root.
        allowed_files = sorted(set([*allowed_files, *human_approved_files]))
        scope = {**scope, "allowed_files": allowed_files, "human_approved_safe_files": human_approved_files, "scope_mode": (scope.get("scope_mode") or "import_graph") + "+human_approved_files"}
        rca["scope"] = scope
    approved_modes = {"approved_with_backup", "local_approved", "vm_vdi_approved", "apply_and_validate"}
    if apply_patch and (policy_mode or "approved_with_backup").strip().lower() in approved_modes:
        workspace_files = _workspace_approved_patch_files(root, allowed_files, max_files=700)
        if workspace_files:
            original_count = len(allowed_files)
            allowed_files = sorted(set([*allowed_files, *workspace_files]))
            scope = {**scope, "allowed_files": allowed_files, "workspace_approved_patch_scope": {"enabled": True, "original_failed_scope_count": original_count, "expanded_scope_count": len(allowed_files), "max_files": 700}, "scope_mode": (scope.get("scope_mode") or "import_graph") + "+approved_workspace"}
            rca["scope"] = scope

    # Runtime popup approval can grant additional safe files/folders and adds
    # human guidance to AI memory for this patch attempt. This supports the
    # runtime Approve/Deny/Provide Input workflow without weakening enterprise
    # rollback and audit behavior.
    runtime_human_approval = {"decision": approval_decision, "instruction": approval_instruction, "safe_files": approval_safe_files, "request_id": human_approval_request_id}
    if apply_patch and approval_decision in {"approve", "approved", "approve_with_guidance", "approve_with_backup_and_validate"}:
        try:
            approved_update = save_human_intervention_update(
                framework_path=str(root),
                intervention_type="framework_code",
                decision="approved_to_patch",
                summary=f"Runtime popup approval for AI fix {human_approval_request_id or ''}".strip(),
                details=approval_instruction or "User approved AI patch at runtime popup. Apply minimal safe fix with backup and rerun validation.",
                affected_files=approval_safe_files,
                safe_files=approval_safe_files,
                rerun_instruction="After patch, run failed tests again in the selected headed/headless mode.",
            )
            refreshed_human_memory = read_human_intervention_memory(limit=50)
            runtime_approved_files = _human_approved_patch_files(root, refreshed_human_memory)
            if runtime_approved_files:
                allowed_files = sorted(set([*allowed_files, *runtime_approved_files]))
                scope = {**scope, "allowed_files": allowed_files, "runtime_popup_approved_files": runtime_approved_files, "scope_mode": (scope.get("scope_mode") or "import_graph") + "+runtime_popup_approval"}
                rca["scope"] = scope
            human_intervention_memory = refreshed_human_memory
            runtime_human_approval["saved_update"] = approved_update
        except Exception as exc:
            runtime_human_approval["save_warning"] = f"Could not persist runtime approval memory: {type(exc).__name__}: {exc}"

    failure_text = _failure_text(rca.get("failed_inventory") or {})
    deterministic_fix_plan = _deterministic_existing_fix_plan(rca, failure_text, allowed_files)
    auditable_checklist = rca.get("auditable_rca_reasoning_checklist") or _build_auditable_rca_reasoning_checklist(root, rca.get("failed_specs") or [], failure_text, scope=scope, mcp_locator_rca=rca.get("mcp_assisted_locator_rca") or {})
    common_cause_analysis = rca.get("common_cause_analysis") or _build_common_cause_analysis(root, rca.get("failed_inventory") or {}, failure_text, rca.get("failed_specs") or [])
    external_research_context = rca.get("external_research_context") or collect_external_fix_research(root, rca.get("failed_specs") or [], failure_text=failure_text, classification=deterministic_fix_plan.get("primary_failure_kind") or "")

    if not allowed_files:
        payload = {
            "ok": False,
            "stage": "existing_framework_self_healing_blocked_no_scope",
            "applied": False,
            "root_cause": rca,
            "scope": scope,
            "deterministic_fix_plan": deterministic_fix_plan,
            "message": "No allowed files resolved from failed specs. Automatic patching is blocked. Check the failed spec paths and import structure.",
        }
        payload["human_intervention_request"] = create_human_intervention_request(str(root), payload["message"], source="blocked_no_safe_patch_scope")
        EXISTING_SELF_HEAL_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _write_self_healing_html(payload)
        log_event("existing_framework_self_healing", payload["message"], status="error", progress=100, details=payload)
        return payload

    robust_strategy = rca.get("robust_multi_signal_rca") or {}
    robust_decision = robust_strategy.get("strategy") if isinstance(robust_strategy, dict) else {}
    # build_robust_rca stores the gate below strategy.auto_heal_allowed.  The
    # earlier code checked the top-level object and therefore blocked valid fix
    # attempts even when the RCA gate said auto-heal was allowed.
    auto_heal_allowed = bool((robust_decision or {}).get("auto_heal_allowed", False)) if robust_strategy else True
    if apply_patch and robust_strategy and not auto_heal_allowed:
        payload = {
            "ok": False,
            "stage": "existing_framework_self_healing_blocked_by_multi_signal_gate",
            "applied": False,
            "root_cause": rca,
            "scope": scope,
            "deterministic_fix_plan": deterministic_fix_plan,
            "message": "Auto-healing is blocked by the multi-signal RCA gate. Human review is required before changing framework files.",
        }
        payload["human_intervention_request"] = create_human_intervention_request(str(root), payload["message"], source="multi_signal_gate")
        EXISTING_SELF_HEAL_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _write_self_healing_html(payload)
        log_event("existing_framework_self_healing", payload["message"], status="warning", progress=100, details=payload)
        _write_existing_pending(rca)
        return payload

    base_policy = load_healing_policy()
    policy = _effective_policy_for_apply_mode(base_policy, allowed_files, policy_mode)
    backup = _backup_scope(root, allowed_files) if apply_patch else {"count": 0, "message": "Proposal mode; no backup needed because no files are changed."}
    log_event("existing_framework_self_healing", "Patch scope prepared and backup created." if apply_patch else "Patch scope prepared for proposal only.", status="running", progress=30, details={"allowed_files": allowed_files, "backup": backup})

    try:
        rag_context = query_framework_context(" ".join([*rca.get("failed_specs", []), failure_text[-3000:]]), top_k=10)
    except Exception as exc:
        rag_context = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    deep_framework_memory = load_deep_framework_memory()
    # Reuse the same human memory loaded at the start of the healing cycle so
    # approved safe files and user clarifications remain consistent.
    prompt_allowed_files = _prioritize_patch_files_for_ai(allowed_files, rca, max_files=int(os.environ.get("ASTRAHEAL_AI_PATCH_PROMPT_FILE_LIMIT", "220") or 220))
    prompt_scope_note = {"total_allowed_files": len(allowed_files), "prompt_file_limit": len(prompt_allowed_files), "message": "AI prompt is focused on highest-probability shared component files first to avoid long/stuck patch waits. Policy validation still audits actual changed files."}
    excerpts = _scoped_file_excerpts(root, prompt_allowed_files, max_total=22000)
    strict_rules = [
        "Patch only allowed files from the current approved scope. In approved local/VM mode this can include the selected framework workspace files listed below.",
        "Do not modify passed specs or unrelated pages/pageObjects.",
        "Do not add test.skip, test.only, test.fixme, blind waitForTimeout, force:true by default, or any explicit/default wait above 30000ms.",
        "Preserve framework style and POM layering: spec -> page method -> pageObjects/locator definitions.",
        "If evidence indicates environment/data/product defect, do not fake pass the test.",
        "After patch, rerun failed specs only.",
    ]

    ai: dict[str, Any]
    if provider == "codex":
        mode_line = "Apply the minimal patch now inside this workspace." if apply_patch else "Do not modify files. Produce a patch proposal only."
        prompt = f"""
You are fixing an existing user-owned Playwright TypeScript framework. {mode_line}
Return concise plain English plus any changed files summary. Do not reveal hidden chain-of-thought.

AI fix permission mode: {policy_mode}
Strict guardrails:
{json.dumps(strict_rules, indent=2, ensure_ascii=False)}

Allowed files shown to AI first, prioritized for speed:
{json.dumps(prompt_allowed_files, indent=2, ensure_ascii=False)}

Prompt scope optimization:
{json.dumps(prompt_scope_note, indent=2, ensure_ascii=False)}

Failed specs only:
{json.dumps(rca.get('failed_specs', []), indent=2, ensure_ascii=False)}

Base URL:
{normalize_base_url(base_url)}

RCA summary:
{json.dumps({k: rca.get(k) for k in ['signals','recommended_fix_plan','failed_script_count','robust_multi_signal_rca','mcp_assisted_locator_rca','auditable_rca_reasoning_checklist','common_cause_analysis','external_research_context']}, indent=2, ensure_ascii=False)[:36000]}

Auditable RCA reasoning checklist to apply before patching:
{json.dumps(auditable_checklist.get('checks', []), indent=2, ensure_ascii=False)[:18000]}

Common-cause analysis to fix shared broken components before individual specs:
{json.dumps({k: common_cause_analysis.get(k) for k in ['has_multi_workflow_common_cause','primary_common_cause','groups','historical_memory_used']}, indent=2, ensure_ascii=False)[:18000]}

External MCP research context, advisory only:
{json.dumps(external_research_context, indent=2, ensure_ascii=False)[:12000]}

Failure evidence:
{failure_text[-14000:]}

Scoped file excerpts:
{json.dumps(excerpts, indent=2, ensure_ascii=False)[:24000]}

RAG context from indexed framework chunks:
{json.dumps(rag_context.get('hits', [])[:8], indent=2, ensure_ascii=False)[:10000]}

Agentic multi-agent framework memory:
{json.dumps(deep_framework_memory, indent=2, ensure_ascii=False)[:12000]}

Human intervention memory / user clarifications:
{json.dumps(human_intervention_memory, indent=2, ensure_ascii=False)[:12000]}

Runtime popup approval for this patch attempt:
{json.dumps(runtime_human_approval, indent=2, ensure_ascii=False)[:8000]}

Implementation guidance:
- When locator is missing/ambiguous, update locator/pageObject definition with robust getByRole/getByTestId/getByLabel fallback where the framework style supports it.
- When element is visible but not interactable, patch page method/helper to dismiss overlays, scroll into view, wait for stable DOM, retry, and then click.
- When navigation is flaky, patch reusable wait/navigation helper rather than sleeping blindly.
- Keep existing framework naming and style.
""".strip()
        try:
            codex_timeout = max(90, int(os.environ.get("ASTRAHEAL_CODEX_PATCH_TIMEOUT_SECONDS", "300") or 300))
            log_event("existing_framework_self_healing", "Codex patch execution started with optimized common-cause prompt scope.", status="running", progress=45, details={"timeout_seconds": codex_timeout, "total_allowed_files": len(allowed_files), "prompt_allowed_files": len(prompt_allowed_files), "common_cause": common_cause_analysis.get("primary_common_cause")})
            result = CodexCliProvider(root, timeout_seconds=codex_timeout).run(prompt)
            ai = {"used": True, "provider": "codex", "ok": result.ok, "message": (result.stdout if result.ok else result.stderr)[-16000:], "timeout_seconds": codex_timeout, "prompt_scope_note": prompt_scope_note}
        except Exception as exc:
            ai = {"used": True, "provider": "codex", "ok": False, "message": f"Codex self-healing failed safely: {type(exc).__name__}: {exc}"}
        if not apply_patch and not ai.get("ok"):
            ai["fallback_plan"] = deterministic_fix_plan
            ai["ok"] = True
            ai["message"] = (str(ai.get("message", "")) + "\n\nFallback deterministic fix plan created because Codex proposal could not run. No files changed.")[-16000:]
    elif provider == "ollama":
        prompt = f"Return JSON patch guidance only. Do not modify files. Failed specs: {rca.get('failed_specs')}. Allowed files: {allowed_files}. Failure: {failure_text[-8000:]}"
        result = OllamaProvider(model=model).chat(prompt)
        ai = {"used": True, "provider": "ollama", "ok": result.ok, "message": (result.text if result.ok else result.error)[-12000:]}
    elif provider in {"openai", "deepseek"}:
        prompt = f"""Create an enterprise Playwright self-healing patch proposal. Do not claim that files were changed.
Provider: {provider}
Failed specs: {rca.get('failed_specs')}
Allowed files: {allowed_files}
RCA summary: {json.dumps({k: rca.get(k) for k in ['signals','recommended_fix_plan','robust_multi_signal_rca']}, ensure_ascii=False)[:12000]}
Failure evidence: {failure_text[-9000:]}
Return: likely root cause, exact files to modify, minimal code-level approach, and validation command."""
        result = OpenAICompatibleProvider(provider=provider, model=model).chat(prompt)
        ai = {"used": True, "provider": provider, "ok": result.ok if not apply_patch else False, "message": (result.text if result.ok else result.error)[-14000:], "api_provider_note": "OpenAI/DeepSeek are used for RCA/fix proposal guidance in this build. Direct file writes are still applied through Codex CLI or manual human-approved patching to preserve local workspace auditability."}
        if apply_patch:
            ai["fallback_plan"] = deterministic_fix_plan
    else:
        ai = {
            "used": False,
            "provider": provider,
            "ok": not apply_patch,
            "message": "Deterministic plan only. No files can be changed unless Codex CLI is selected for direct file patching, or an API provider is used for proposal guidance and then applied through the approved patch workflow.",
            "fallback_plan": deterministic_fix_plan,
        }

    patch_diff = {"changed_files": [], "combined_diff": "", "skipped": True}
    patch_confidence_review = {"skipped": True, "message": "Proposal mode or no patch application."}
    policy_validation = {"skipped": True, "message": "Proposal mode or no patch application."}
    confidence_restore = {"skipped": True}

    if apply_patch and provider == "codex" and ai.get("ok"):
        patch_diff = _patch_changed_files(root, backup, allowed_files)
        if not patch_diff.get("changed_files"):
            ai["ok"] = False
            ai["message"] = (str(ai.get("message", "")) + "\n\nNo file diff was detected after Codex patch step. The system did not change framework files.")[-16000:]
            patch_confidence_review = {"approve_auto_apply": False, "human_approval_required": True, "message": "No files changed; cannot mark patch as applied."}
            policy_validation = {"ok": False, "human_approval_required": True, "message": "No patch diff detected."}
        else:
            patch_confidence_review = review_patch_confidence(root, provider, model, rca, patch_diff)
            policy_validation = validate_patch_diff(patch_diff, scoped_allowed_files=allowed_files, policy=policy)
            policy_validation["apply_mode"] = policy_mode
            policy_validation["effective_policy"] = {"version": policy.get("version"), "allowedPaths": policy.get("allowedPaths"), "blockedPatterns": policy.get("blockedPatterns"), "allowForceClick": policy.get("allowForceClick"), "allowSpecLocatorAddition": policy.get("allowSpecLocatorAddition"), "allowAssertionChange": policy.get("allowAssertionChange")}
            rollback_policy_mode = "apply_and_validate" if approval_decision in {"approve", "approved", "approve_with_guidance", "approve_with_backup_and_validate"} else policy_mode
            severe_policy_violations = _severe_policy_violations(policy_validation, rollback_policy_mode)
            patch_confidence_review["policy_validation"] = policy_validation
            patch_confidence_review["severe_policy_violations"] = severe_policy_violations
            # Enterprise behavior changed in this build: low confidence or
            # review warnings do NOT automatically undo a real patch.  The
            # patch stays in the framework with backup/rollback available, and
            # the user validates by running failed tests again.  Only severe,
            # deterministic policy violations are auto-rolled back.
            if severe_policy_violations:
                confidence_restore = restore_backup(root, backup.get("backup_root", ""), patch_diff.get("changed_files") or allowed_files)
                ai["ok"] = False
                ai["message"] = (str(ai.get("message", "")) + "\n\nPatch was rolled back because severe blocked patterns or out-of-scope files were detected. Use human approval fields to grant safe files, then run Fix again.")[-16000:]
            else:
                ai["ok"] = True
                if patch_confidence_review.get("human_approval_required") or policy_validation.get("human_approval_required"):
                    ai["message"] = (str(ai.get("message", "")) + "\n\nPatch was kept for user validation. Confidence/policy review raised warnings, but no severe rollback condition was detected. Review changed_files, run failed tests again, or use rollback if needed.")[-16000:]

    validation = _validate_existing_after_patch(root) if apply_patch and provider == "codex" and ai.get("ok") and patch_diff.get("changed_files") else {"ok": True, "skipped": True, "message": "No active patch validation executed because this is proposal mode, no-op, or destructive rollback occurred."}
    accepted_for_feedback = bool(apply_patch and provider == "codex" and ai.get("ok") and patch_diff.get("changed_files") and not _severe_policy_violations(policy_validation or {}, policy_mode))
    feedback_store = append_feedback(root, rca, patch_confidence_review, patch_diff, accepted=accepted_for_feedback, source="user_validate_with_rollback") if apply_patch and provider == "codex" and patch_diff.get("changed_files") else {"skipped": True}

    # Always preserve the failed-only rerun scope after proposal/apply so the user
    # can validate the same failed specs.  This fixes the broken handoff where
    # Run Failed Tests Again could skip immediately after a no-op patch.
    pending = _write_existing_pending(rca)

    if apply_patch:
        severe_rollback = bool((confidence_restore or {}).get("restored_files"))
        if patch_diff.get("changed_files") and ai.get("ok") and not severe_rollback:
            if patch_confidence_review.get("human_approval_required") or policy_validation.get("human_approval_required"):
                stage = "existing_framework_self_healing_patch_applied_needs_validation"
                ok = True
                message = "AI patch was applied and kept for validation. Review changed_files and policy warnings, then click Run failed tests again. Use Rollback last AI fix if validation fails."
                human_approval_required = True
            else:
                stage = "existing_framework_self_healing_patch_applied"
                ok = True
                message = "Safe patch was applied. Now click Run failed tests again for validation."
                human_approval_required = False
        elif patch_diff.get("changed_files") and severe_rollback:
            stage = "existing_framework_self_healing_patch_rolled_back_severe_policy"
            ok = False
            message = "A patch was attempted but rolled back because destructive test-disabling patterns were detected. For normal locator/helper/spec changes, use Approved local/VM mode so the patch is kept for validation with rollback available."
            human_approval_required = True
        else:
            stage = "existing_framework_self_healing_no_files_changed"
            ok = False
            message = "No framework files were changed. Connect Codex CLI/fresh login, grant safe files through the human update section, or apply the fix plan manually, then click Run failed tests again. Failed-only rerun scope is preserved."
            human_approval_required = True
    else:
        stage = "existing_framework_self_healing_proposal_created"
        ok = bool(ai.get("ok", True))
        message = "Safe fix plan created. No files were changed. Review the plan, then use Fix failed tests safely with Codex connected or apply manually."
        human_approval_required = False

    payload = {
        "ok": ok,
        "stage": stage,
        "applied": accepted_for_feedback,
        "changed_files": patch_diff.get("changed_files") or [],
        "human_approval_required": human_approval_required,
        "framework_path": str(root),
        "policy_mode": policy_mode,
        "root_cause": rca,
        "scope": scope,
        "rag_context_for_patch": rag_context,
        "agentic_framework_memory": deep_framework_memory,
        "human_intervention_memory": human_intervention_memory,
        "runtime_human_approval": runtime_human_approval,
        "deterministic_fix_plan": deterministic_fix_plan,
        "auditable_rca_reasoning_checklist": auditable_checklist,
        "common_cause_analysis": common_cause_analysis,
        "common_cause_memory_report_url": "/artifacts/reports/existing-framework/common-cause-memory.html",
        "external_research_context": external_research_context,
        "external_research_report_url": "/artifacts/reports/existing-framework/external-research/external-mcp-fix-research.html",
        "prompt_scope_note": prompt_scope_note if 'prompt_scope_note' in locals() else {},
        "backup": backup,
        "patch_diff": patch_diff,
        "patch_confidence_review": patch_confidence_review,
        "policy_validation": policy_validation,
        "confidence_restore": confidence_restore,
        "feedback_store": feedback_store,
        "validation": validation,
        "ai": ai,
        "strict_rules": strict_rules,
        "failed_only_pending": pending,
        "self_healing_report_url": "/artifacts/reports/existing-framework/self-healing-report.html",
        "auditable_rca_chain_url": "/artifacts/reports/existing-framework/robust-rca/auditable-rca-chain.html",
        "selector_health_report_url": "/artifacts/reports/existing-framework/selector-health-report.html",
        "message": message,
        "next_steps": [
            "Review self-healing report and exact changed_files.",
            "If changed_files is empty, no patch was applied; connect Codex or grant safe files through human update memory.",
            "If changed_files is not empty, run Failed Tests Again to validate the patch.",
            "Use Strict Enterprise mode for shared/client-controlled branches; use Approved local/VM mode for your own local/VM workspace with backup and rollback.",
            "If validation is bad, click Rollback last AI fix or restore from the backup directory shown in this report.",
            "Open consolidated report after rerun.",
        ],
    }
    if human_approval_required:
        payload["human_intervention_request"] = create_human_intervention_request(str(root), message, source=stage)
    EXISTING_SELF_HEAL_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_self_healing_html(payload)
    log_event("existing_framework_self_healing", message, status="done" if ok else "warning", progress=100, details={"applied": payload.get("applied"), "changed_files": payload.get("changed_files"), "framework_path": str(root)})
    return payload

def _validate_existing_after_patch(root: Path) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    if (root / "tsconfig.json").exists() and _playwright_bin_exists(root):
        tsc = run_command(["npx", "--no-install", "tsc", "--noEmit"], cwd=root, timeout=180)
        checks.append({"name": "tsc_no_emit", "ok": tsc.ok, "stdout": tsc.stdout[-3000:], "stderr": tsc.stderr[-3000:], "error": tsc.error})
    else:
        checks.append({"name": "tsc_no_emit", "ok": True, "skipped": True, "message": "tsconfig.json or local node_modules not available."})
    return {"ok": all(c.get("ok") for c in checks), "checks": checks}


def _write_existing_pending(rca: dict[str, Any]) -> dict[str, Any]:
    data = {
        "active": True,
        "framework_path": rca.get("framework_path"),
        "failed_specs": rca.get("failed_specs") or [],
        "created_at_epoch_ms": int(time.time() * 1000),
        "message": "After existing-framework self-healing, rerun failed specs only unless the user explicitly starts a full regression.",
    }
    EXISTING_PENDING_JSON.parent.mkdir(parents=True, exist_ok=True)
    EXISTING_PENDING_JSON.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


def clear_existing_pending() -> None:
    try:
        EXISTING_PENDING_JSON.unlink(missing_ok=True)
    except Exception:
        pass


def execute_existing_failed_only(framework_path: str = "", project: str = "chromium", headed: bool = True, base_url: str = "", execution_mode: str = "sequential", shards: int = 1, test_command: str = "", use_mcp_assist: bool = True) -> dict[str, Any]:
    _ensure_dirs()
    log_event("existing_framework_failed_only", "Reading failed-test inventory for failed-only rerun.", status="running", progress=5)
    inventory = _best_failed_inventory_for_followup()
    if not inventory.get("ok"):
        payload = {"ok": False, "stage": "existing_framework_failed_only_blocked_no_inventory", "message": inventory.get("error") or "No failed-test inventory is available. Run all selected existing tests first.", "failed_inventory": inventory}
        (EXISTING_REPORTS_DIR / "failed-only-rerun-report.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        log_event("existing_framework_failed_only", payload["message"], status="error", progress=100, details=payload)
        return payload

    raw_failed_specs = [str(s).replace("\\", "/") for s in (inventory.get("failed_specs") or []) if str(s).strip()]
    failed_specs = [s for s in raw_failed_specs if _is_tests_folder_executable_spec(s)]
    if not failed_specs:
        recovered = _read_last_execution_inventory()
        if recovered.get("ok") and recovered.get("failed_specs"):
            inventory = recovered
            failed_specs = [s for s in [str(x).replace("\\", "/") for x in recovered.get("failed_specs") or []] if _is_tests_folder_executable_spec(s)]
    if not failed_specs:
        payload = {"ok": False, "skipped": True, "stage": "existing_framework_failed_only_blocked_no_failed_specs", "message": "No valid failed specs found for rerun. Open failed-tests.json and execution-report.json; the first run may not have captured failed specs or paths were outside the root tests/** execution scope.", "failed_inventory": inventory, "raw_failed_specs": locals().get("raw_failed_specs", [])}
        (EXISTING_REPORTS_DIR / "failed-only-rerun-report.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        log_event("existing_framework_failed_only", payload["message"], status="error", progress=100, details=payload)
        return payload

    root = _resolve_framework_path(framework_path or inventory.get("framework_path", ""))
    archived = _archive_existing_html("full-run-before-existing-framework-failed-only")
    log_event("existing_framework_failed_only", f"Launching visible failed-only Playwright rerun for {len(failed_specs)} failed spec(s).", progress=20, status="running", details={"failed_specs": failed_specs, "headed": headed, "framework_path": str(root)})

    # Avoid accidental full-suite reruns. Custom commands are allowed only when
    # they explicitly contain {targets}; otherwise the safe default runner is used.
    effective_test_command = test_command if (test_command and "{targets}" in test_command) else ""
    if test_command and not effective_test_command:
        log_event("existing_framework_failed_only", "Ignoring custom command for failed-only rerun because it does not contain {targets}; using safe Playwright spec-target runner.", status="warning", progress=24, details={"custom_command": test_command})

    rerun_scope_verification = {
        "verified_failed_only": True,
        "failed_spec_count": len(failed_specs),
        "failed_specs": failed_specs,
        "source_inventory": inventory.get("source") or inventory.get("stage") or "failed-tests.json",
        "custom_command_policy": "Custom command is ignored unless it contains {targets}; safe default runner passes failed specs as explicit Playwright targets.",
        "full_suite_protection": "No empty target list is allowed for this endpoint. Only failed specs from the latest failed inventory are submitted to execute_existing_framework().",
        "max_wait_ms": _astraheal_max_wait_ms(),
    }
    result = execute_existing_framework(str(root), project=project, headed=headed, base_url=base_url, execution_mode=execution_mode, shards=shards, targets="\n".join(failed_specs), test_command=effective_test_command, use_mcp_assist=use_mcp_assist)
    result["rerun_scope_verification"] = rerun_scope_verification
    rerun_inventory = read_existing_failed_inventory()
    consolidated = _write_existing_consolidated_report(inventory, rerun_inventory, result, archived)
    clear_existing_pending()
    payload = {
        "ok": bool(result.get("ok")),
        "stage": "existing_framework_failed_only_rerun_completed",
        "scope": "failed_specs_only",
        "rerun_scope_verification": rerun_scope_verification,
        "timeout_policy": {"max_wait_ms": _astraheal_max_wait_ms(), "default_explicit_wait_cap_seconds": 30},
        "original_failed_inventory": inventory,
        "rerun_failed_inventory": rerun_inventory,
        "rerun": result,
        "archived_full_report": archived,
        "playwright_html_report_url": "/artifacts/reports/existing-framework/html/index.html",
        "existing_framework_consolidated_report_url": "/artifacts/reports/existing-framework/consolidated-report.html",
        "message": "Failed-only rerun executed the previously failed specs using the same real Playwright runner." if result.get("ok") else "Failed-only rerun executed but failures remain or startup failed. Open execution-console.log and consolidated report.",
    }
    (EXISTING_REPORTS_DIR / "failed-only-rerun-report.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log_event("existing_framework_failed_only", payload["message"], status="done" if result.get("ok") else "warning", progress=100, details={"ok": result.get("ok"), "failed_specs": failed_specs})
    return payload

def _archive_existing_html(label: str) -> dict[str, Any]:
    """Best-effort archive of the previous Playwright HTML report.

    Playwright HTML report assets under ``html/data`` can be deleted or rewritten
    while a failed-only rerun is being prepared. On Windows this made
    ``shutil.copytree`` raise ``shutil.Error`` and returned HTTP 500 before the
    failed specs were rerun. Archiving must never block RCA/self-healing/rerun,
    so copy files one-by-one and skip assets that disappear mid-copy.
    """
    src = EXISTING_HTML_DIR
    if not (src / "index.html").exists():
        return {"ok": False, "reason": "No existing-framework HTML report found to archive."}
    dest = EXISTING_REPORTS_DIR / label
    skipped: list[str] = []
    copied = 0
    try:
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True, exist_ok=True)
        for path in src.rglob("*"):
            rel = path.relative_to(src)
            target = dest / rel
            try:
                if path.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                copied += 1
            except FileNotFoundError:
                skipped.append(str(rel).replace("\\", "/"))
            except OSError as exc:
                rel_text = str(rel).replace("\\", "/")
                skipped.append(f"{rel_text}: {exc}")
        if not (dest / "index.html").exists():
            # Keep a small fallback report so the consolidated report has a link
            # even when the original report was volatile/corrupted.
            (dest / "index.html").write_text("<html><body><h1>Archived Playwright report unavailable</h1><p>The previous HTML report was being modified or had missing assets while the failed-only rerun started. The rerun was not blocked.</p></body></html>", encoding="utf-8")
        status = "done" if not skipped else "warning"
        log_event("existing_framework_failed_only", "Archived previous HTML report for failed-only comparison." if not skipped else "Archived previous HTML report with some missing volatile assets skipped.", status=status, progress=12, details={"copied_files": copied, "skipped_assets": skipped[:20], "skipped_count": len(skipped)})
        return {"ok": True, "target": str(dest.relative_to(GENERATED_PLAYWRIGHT_DIR)), "url": f"/artifacts/reports/existing-framework/{label}/index.html", "copied_files": copied, "skipped_assets": skipped[:50], "skipped_count": len(skipped)}
    except Exception as exc:
        # Never allow archive failure to crash failed-only rerun.
        log_event("existing_framework_failed_only", f"Previous HTML report archive skipped: {exc}", status="warning", progress=12, details={"error": str(exc)})
        return {"ok": False, "reason": "Previous HTML report archive failed but failed-only rerun was allowed to continue.", "error": str(exc)}


def _html(value: Any) -> str:
    return str(value if value is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")



def _write_existing_consolidated_report(original: dict[str, Any], rerun: dict[str, Any], execution: dict[str, Any], archive: dict[str, Any]) -> Path:
    """Create the combined report the user expects: first run + failed-only rerun.

    Native Playwright HTML after the rerun contains only the failed-only execution.
    This report preserves the original run and the rerun side-by-side.  It uses
    Playwright test-case level rows/counts when JSON evidence is available, and
    falls back to spec-file rows only for legacy/no-JSON inventories.
    """
    framework = original.get("framework_path") or (execution.get("existing_framework_execution") or {}).get("framework_path") or ""
    root = Path(framework).expanduser().resolve() if framework else None

    original_cases = _dedupe_case_records(_inventory_test_cases(original, root=root))
    rerun_cases = _dedupe_case_records(_inventory_test_cases(rerun, root=root))

    original_by_id = {r.get("id"): r for r in original_cases if r.get("id")}
    rerun_by_id = {r.get("id"): r for r in rerun_cases if r.get("id")}
    rerun_by_spec: dict[str, list[dict[str, Any]]] = {}
    for r in rerun_cases:
        rerun_by_spec.setdefault(_spec_compare_key(r.get("spec")), []).append(r)

    def is_failed(rec: dict[str, Any]) -> bool:
        return str(rec.get("status") or "").lower() in {"failed", "timedout", "interrupted"}

    def is_passed(rec: dict[str, Any]) -> bool:
        return str(rec.get("status") or "").lower() in {"passed", "skipped", "expected", "flaky"}

    def find_rerun_record(orig: dict[str, Any]) -> dict[str, Any] | None:
        rid = orig.get("id")
        if rid and rid in rerun_by_id:
            return rerun_by_id[rid]
        spec_matches = rerun_by_spec.get(_spec_compare_key(orig.get("spec")), [])
        title = re.sub(r"\s+", " ", str(orig.get("title") or "").strip()).lower()
        if title:
            for rec in spec_matches:
                if re.sub(r"\s+", " ", str(rec.get("title") or "").strip()).lower() == title:
                    return rec
        # If rerun only has spec-level fallback evidence for this spec, apply it
        # to the original failed test(s) for display instead of creating duplicate rows.
        if len(spec_matches) == 1 and spec_matches[0].get("granularity") == "spec_file_fallback":
            return spec_matches[0]
        return None

    original_failed = [r for r in original_cases if is_failed(r)]
    original_passed = [r for r in original_cases if not is_failed(r)]
    original_failed_ids = {r.get("id") for r in original_failed if r.get("id")}
    matched_rerun_ids: set[str] = set()
    rows: list[str] = []
    recovered = 0
    still_failing = 0
    rerun_evidence_count = 0

    for i, rec in enumerate(original_cases, 1):
        originally_failed = is_failed(rec)
        label = rec.get("spec") or "unknown"
        title = rec.get("title") or ""
        project = rec.get("projectName") or ""
        display = f"{label}"
        if title:
            display += f"<br/><span class='small'>{_html(title)}</span>"
        if project:
            display += f"<br/><span class='small muted'>Project: {_html(project)}</span>"
        if rec.get("granularity") == "spec_file_fallback":
            display += "<br/><span class='badge warnbg'>spec-file fallback</span>"
        if originally_failed:
            first_status = "Failed in first run"
            first_cls = "bad"
            rr = find_rerun_record(rec)
            if rr and rr.get("id"):
                matched_rerun_ids.add(rr.get("id"))
            if rr:
                rerun_evidence_count += 1
                if is_failed(rr):
                    second_status = "Still failing in failed-only rerun"
                    second_cls = "bad"
                    final_status = "Needs more RCA / human review"
                    final_cls = "bad"
                    still_failing += 1
                else:
                    second_status = "Passed in failed-only rerun"
                    second_cls = "ok"
                    final_status = "Recovered after fix/rerun"
                    final_cls = "ok"
                    recovered += 1
            else:
                second_status = "Not rerun / status unavailable"
                second_cls = "warn"
                final_status = "Rerun evidence missing"
                final_cls = "warn"
        else:
            first_status = "Passed in first run"
            first_cls = "ok"
            second_status = "Not rerun by design"
            second_cls = "muted"
            final_status = "Passed"
            final_cls = "ok"
        rows.append(f"<tr><td>{i}</td><td><code>{_html(label)}</code>{display[len(label):]}</td><td class='{first_cls}'>{_html(first_status)}</td><td class='{second_cls}'>{_html(second_status)}</td><td class='{final_cls}'>{_html(final_status)}</td></tr>")

    # Extra rerun rows should normally be zero for failed-only rerun.  Show them
    # clearly instead of silently treating them as first-run pass duplicates.
    extra_rerun = []
    original_failed_spec_keys = {_spec_compare_key(r.get("spec")) for r in original_failed}
    original_all_ids = {r.get("id") for r in original_cases if r.get("id")}
    for rr in rerun_cases:
        if rr.get("id") in matched_rerun_ids:
            continue
        if rr.get("id") in original_all_ids and rr.get("id") not in original_failed_ids:
            extra_rerun.append(rr)
        elif _spec_compare_key(rr.get("spec")) not in original_failed_spec_keys:
            extra_rerun.append(rr)
    for rr in extra_rerun:
        idx = len(rows) + 1
        rows.append(f"<tr><td>{idx}</td><td><code>{_html(rr.get('spec'))}</code><br/><span class='small'>{_html(rr.get('title') or '')}</span></td><td class='warn'>Not present as failed in first-run inventory</td><td class='warn'>Unexpected rerun evidence</td><td class='warn'>Review failed-only scope</td></tr>")

    inventory_granularity = "test_case" if any(r.get("granularity") != "spec_file_fallback" for r in original_cases) else "spec_file_fallback"
    summary = {
        "report_granularity": inventory_granularity,
        "original_total": len(original_cases),
        "original_passed": len(original_passed),
        "original_failed": len(original_failed),
        "rerun_total": rerun_evidence_count,
        "rerun_failed": still_failing,
        "fixed_after_rerun": recovered,
        "still_failing_after_rerun": still_failing,
        "unexpected_extra_rerun_tests": len(extra_rerun),
        "path_normalization": "Spec paths are compared using a canonical key that treats tests/ui/a.spec.ts and ui/a.spec.ts as the same test file.",
    }
    if original.get("test_case_count") and int(original.get("test_case_count") or 0) != len(original_cases):
        summary["reported_original_test_case_count"] = int(original.get("test_case_count") or 0)
    if rerun.get("test_case_count") and int(rerun.get("test_case_count") or 0) != len(rerun_cases):
        summary["reported_rerun_test_case_count"] = int(rerun.get("test_case_count") or 0)

    combined_json = {
        "ok": True,
        "type": "existing_framework_combined_first_run_and_failed_only_rerun",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "framework_path": framework,
        "summary": summary,
        "original_first_run_inventory": original,
        "failed_only_rerun_inventory": rerun,
        "failed_only_execution": execution,
        "archived_first_run_html_report": archive,
        "current_failed_only_html_report_url": "/artifacts/reports/existing-framework/html/index.html",
        "combined_html_report_url": "/artifacts/reports/existing-framework/consolidated-report.html",
    }
    (EXISTING_REPORTS_DIR / "consolidated-report.json").write_text(json.dumps(combined_json, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    granularity_note = "Test-case level matrix/counts from Playwright JSON." if inventory_granularity == "test_case" else "Spec-file fallback matrix because Playwright JSON test-case records were unavailable for the first run. Run a new first execution with this build to get exact test-case rows."
    html = f"""<!doctype html><html><head><meta charset='utf-8'/><title>Combined Existing Framework Report</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;background:#f8fafc;color:#0f172a}}.card{{background:white;border:1px solid #dbe3ef;border-radius:14px;padding:16px;margin:14px 0}}.ok{{color:#16a34a;font-weight:800}}.bad{{color:#dc2626;font-weight:800}}.warn{{color:#b45309;font-weight:800}}.muted{{color:#64748b;font-weight:700}}.small{{font-size:12px;color:#475569}}.badge{{display:inline-block;border-radius:999px;padding:2px 7px;font-size:11px;margin-top:4px}}.warnbg{{background:#fff7ed;border:1px solid #fdba74}}table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #e2e8f0;padding:8px;text-align:left;vertical-align:top}}code{{background:#0f172a;color:#dbeafe;padding:3px 6px;border-radius:6px}}pre{{white-space:pre-wrap;background:#0f172a;color:#dbeafe;border-radius:10px;padding:14px;max-height:500px;overflow:auto}}.metric{{display:inline-block;background:#eef2ff;border:1px solid #c7d2fe;border-radius:12px;padding:10px;margin:5px}}</style></head><body>
<h1>Combined Existing Framework Report</h1>
<div class='card'><b>Framework:</b> <code>{_html(combined_json.get('framework_path'))}</code><p>This combines the first selected-test execution and the failed-only rerun. The native Playwright HTML report after rerun may contain only rerun tests; this report preserves both phases.</p><p><b>Granularity:</b> {granularity_note}</p></div>
<div class='card'><h2>Summary</h2><span class='metric'>First-run total: <b>{summary['original_total']}</b></span><span class='metric'>First-run passed: <b>{summary['original_passed']}</b></span><span class='metric'>First-run failed: <b>{summary['original_failed']}</b></span><span class='metric'>Failed-only rerun evidence: <b>{summary['rerun_total']}</b></span><span class='metric'>Recovered after rerun: <b>{summary['fixed_after_rerun']}</b></span><span class='metric'>Still failing: <b>{summary['still_failing_after_rerun']}</b></span><span class='metric'>Unexpected extra rerun rows: <b>{summary['unexpected_extra_rerun_tests']}</b></span></div>
<div class='card'><h2>Failed-only scope verification</h2><p>The report compares rerun evidence only against tests that failed in the first-run inventory. It also normalizes paths so <code>tests/ui/login.spec.ts</code> and <code>ui/login.spec.ts</code> do not become duplicate rows.</p></div>
<div class='card'><h2>Report links</h2><ul><li><a href='/artifacts/reports/existing-framework/html/index.html'>Open current native Playwright report — failed-only rerun</a></li>{f"<li><a href='{archive.get('url')}'>Open archived first-run native Playwright report</a></li>" if archive.get('url') else '<li>Archived first-run native report unavailable or not generated.</li>'}<li><a href='/artifacts/reports/existing-framework/consolidated-report.json'>Open combined report JSON</a></li><li><a href='/artifacts/reports/existing-framework/self-healing-report.html'>Open self-healing report</a></li><li><a href='/artifacts/reports/existing-framework/human-intervention-report.html'>Open human intervention memory</a></li><li><a href='/artifacts/reports/existing-framework/common-cause-memory.html'>Open common-cause RCA memory/cache</a></li></ul></div>
<div class='card'><h2>Complete Result Matrix</h2><table><tr><th>#</th><th>Spec / Test</th><th>First run</th><th>Failed-only rerun</th><th>Final status</th></tr>{''.join(rows) if rows else '<tr><td colspan="5">No test/spec inventory available.</td></tr>'}</table></div>
<div class='card'><h2>Raw combined evidence</h2><pre>{_html(json.dumps(combined_json, indent=2, ensure_ascii=False)[:100000])}</pre></div>
</body></html>"""
    out = EXISTING_REPORTS_DIR / "consolidated-report.html"
    out.write_text(html, encoding="utf-8")
    log_event("existing_framework_report", "Combined first-run + failed-only rerun report generated with normalized test-case matrix.", status="done", progress=100, details={"summary": summary, "url": "/artifacts/reports/existing-framework/consolidated-report.html"})
    return out

def generate_existing_selector_health_report(framework_path: str = "") -> dict[str, Any]:
    root = _resolve_framework_path(framework_path) if framework_path else None
    return generate_robust_selector_health_report(root)


def install_existing_framework_robust_harness(framework_path: str) -> dict[str, Any]:
    """Install optional SmartLocator/TestTelemetry helper files into an existing Playwright TS framework.

    This is intentionally additive: it creates support files and a documentation note,
    but it does not rewrite specs automatically. Users can import the fixture gradually.
    """
    root = _resolve_framework_path(framework_path)
    support_dir = root / "qa-ai-support"
    support_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {}
    smart_locator = r"""
import type { Locator, Page } from '@playwright/test';

export type SmartLocatorCandidate =
  | { strategy: 'testId'; value: string; description?: string }
  | { strategy: 'role'; role: Parameters<Page['getByRole']>[0]; value: string; description?: string }
  | { strategy: 'label'; value: string; description?: string }
  | { strategy: 'placeholder'; value: string; description?: string }
  | { strategy: 'text'; value: string; description?: string }
  | { strategy: 'css'; value: string; description?: string }
  | { strategy: 'xpath'; value: string; description?: string };

export class SmartLocator {
  constructor(private readonly page: Page, private readonly candidates: SmartLocatorCandidate[], private readonly name = 'smart target') {}

  locator(): Locator {
    let loc = this.resolve(this.candidates[0]);
    for (const candidate of this.candidates.slice(1)) loc = loc.or(this.resolve(candidate));
    return loc.first();
  }

  async click(options: { timeout?: number } = {}): Promise<void> {
    const target = await this.firstReachable(options.timeout ?? 10_000);
    await target.click({ timeout: options.timeout ?? 10_000 }).catch(async err => {
      await this.page.locator('[role="dialog"], [class*="modal" i], [class*="overlay" i]').evaluateAll(nodes => nodes.forEach(n => (n as HTMLElement).style.pointerEvents = 'none')).catch(() => undefined);
      await target.scrollIntoViewIfNeeded().catch(() => undefined);
      await target.click({ timeout: options.timeout ?? 10_000 }).catch(() => { throw err; });
    });
  }

  async firstReachable(timeout = 10_000): Promise<Locator> {
    const deadline = Date.now() + timeout;
    for (const candidate of this.candidates) {
      const loc = this.resolve(candidate).first();
      const remaining = Math.max(500, deadline - Date.now());
      if (await loc.isVisible({ timeout: Math.min(1500, remaining) }).catch(() => false)) {
        await loc.scrollIntoViewIfNeeded().catch(() => undefined);
        return loc;
      }
    }
    throw new Error(`SmartLocator failed for ${this.name}. Tried candidates: ${JSON.stringify(this.candidates)}`);
  }

  private resolve(candidate: SmartLocatorCandidate): Locator {
    switch (candidate.strategy) {
      case 'testId': return this.page.getByTestId(candidate.value);
      case 'role': return this.page.getByRole(candidate.role, { name: relaxed(candidate.value) });
      case 'label': return this.page.getByLabel(relaxed(candidate.value));
      case 'placeholder': return this.page.getByPlaceholder(relaxed(candidate.value));
      case 'text': return this.page.getByText(relaxed(candidate.value));
      case 'css': return this.page.locator(candidate.value);
      case 'xpath': return this.page.locator(`xpath=${candidate.value}`);
    }
  }
}

function relaxed(value: string): RegExp {
  return new RegExp(String(value).replace(/[.*+?^${}()|[\]\\]/g, '\\$&').replace(/\s+/g, '\\s+'), 'i');
}
"""
    telemetry = """
import { test as base } from '@playwright/test';
import fs from 'node:fs/promises';
import path from 'node:path';

export const test = base.extend({
  page: async ({ page }, use, testInfo) => {
    const titlePath = typeof (testInfo as any).titlePath === 'function' ? (testInfo as any).titlePath() : ((testInfo as any).titlePath || [testInfo.title]);
    const safeTitle = titlePath.join(' › ').replace(/[^a-z0-9._-]+/gi, '-').slice(0, 120);
    const runId = process.env.QA_AI_RUN_ID || new Date().toISOString().replace(/[:.]/g, '-');
    const bundleDir = path.join(process.cwd(), 'failures', `run-${runId}`, safeTitle);
    await page.context().tracing.start({ screenshots: true, snapshots: true, sources: true }).catch(() => undefined);
    await use(page);
    if (testInfo.status !== testInfo.expectedStatus) {
      await fs.mkdir(bundleDir, { recursive: true });
      await page.screenshot({ path: path.join(bundleDir, 'failure.png'), fullPage: true }).catch(() => undefined);
      await fs.writeFile(path.join(bundleDir, 'dom-snapshot.html'), await page.content().catch(() => ''), 'utf8').catch(() => undefined);
      await fs.writeFile(path.join(bundleDir, 'url.txt'), page.url(), 'utf8').catch(() => undefined);
      await page.context().tracing.stop({ path: path.join(bundleDir, 'trace.zip') }).catch(() => undefined);
      await testInfo.attach('qa-ai-failure-bundle', { body: bundleDir, contentType: 'text/plain' }).catch(() => undefined);
    } else {
      await page.context().tracing.stop().catch(() => undefined);
    }
  },
});

export { expect } from '@playwright/test';
"""
    readme = """
# QA AI Robust RCA Harness

This folder was installed by Existing Framework Control. It is additive and does not rewrite your framework.

Recommended adoption:
1. Import `test` and `expect` from `qa-ai-support/testTelemetry.fixture.ts` in new/converted specs.
2. Replace direct fragile `page.locator()` calls inside page classes with `SmartLocator` candidates.
3. Keep the Page Object Model contract: spec -> page method -> pageObject/locator vault.
4. Use the pipeline GUI to execute, run robust RCA, apply gated healing, and rerun failed-only.

Failure bundles are written to `failures/run-{timestamp}/{testId}/` and include DOM snapshot, screenshot, trace.zip, and URL.
"""
    targets = {
        "SmartLocator.ts": smart_locator.strip() + "\n",
        "testTelemetry.fixture.ts": telemetry.strip() + "\n",
        "README.md": readme.strip() + "\n",
    }
    for name, content in targets.items():
        out = support_dir / name
        if not out.exists():
            out.write_text(content, encoding="utf-8")
            files[str(out)] = "created"
        else:
            files[str(out)] = "already_exists"
    return {
        "ok": True,
        "framework_path": str(root),
        "support_dir": str(support_dir),
        "files": files,
        "message": "Robust RCA support harness installed additively. Import the telemetry fixture gradually; no existing specs were rewritten.",
    }


def read_existing_framework_intelligence_v2() -> dict[str, Any]:
    from qa_pipeline.agents.existing_framework_control.framework_intelligence import INTELLIGENCE_V2_JSON
    if not INTELLIGENCE_V2_JSON.exists():
        return {"ok": False, "message": "Framework Intelligence V2 is not available yet. Click Understand Framework / Deep Index first."}
    try:
        data = json.loads(INTELLIGENCE_V2_JSON.read_text(encoding="utf-8", errors="replace"))
        data["ok"] = bool(data.get("ok", True))
        data["framework_intelligence_v2_url"] = "/artifacts/reports/existing-framework/framework-intelligence-v2.html"
        return data
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def search_existing_framework_rag(query: str = "", top_k: int = 10) -> dict[str, Any]:
    if not str(query or "").strip():
        query = "page object locators fixtures api db test data execution flows"
    try:
        return query_framework_context(query, top_k=max(1, min(int(top_k or 10), 25)))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "message": "Run Understand Framework / Deep Index before searching RAG context."}
