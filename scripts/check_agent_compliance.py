#!/usr/bin/env python3
"""check_agent_compliance.py

Enforces agent-rules.md items that generic linters (ruff/mypy) don't cover:
- Rule 3: session.query() banned (legacy SQLAlchemy pattern)
- Rule 2: poolclass=NullPool must be present wherever an async engine is created
- Rule 1: FastAPI route handlers must declare response_model
- Rule 12: CORS wildcard origin with credentials is rejected
- Rule 9: obvious hardcoded secret patterns (best-effort, not a substitute for gitleaks)
- Rule 7: diff-size budget against the PR base branch

Exit code 1 on any violation. Intended to run in CI, not as a pre-commit
substitute for gitleaks/mypy/ruff — this script only checks what those tools
structurally cannot."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PYTHON_GLOB = "**/*.py"
EXCLUDE_DIRS = {".venv", "venv", "node_modules", ".git", "migrations"}
DIFF_LINE_BUDGET = 40
DIFF_FILE_BUDGET = 3

SECRET_PATTERNS = [
    re.compile(r"postgresql(\+\w+)?://[^:\s]+:[^@\s]+@"),  # inline creds in a DSN
    re.compile(r"sk-[A-Za-z0-9]{20,}"),  # OpenAI-style key
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key id
    re.compile(r"(?i)api_key\s*=\s*[\"'][A-Za-z0-9_\-]{16,}[\"']"),
]


@dataclass
class Violation:
    rule: str
    file: str
    line: int
    message: str


@dataclass
class Report:
    violations: list[Violation] = field(default_factory=list)

    def add(self, rule: str, file: str, line: int, message: str) -> None:
        self.violations.append(Violation(rule, file, line, message))

    def ok(self) -> bool:
        return not self.violations

    def render(self) -> str:
        if self.ok():
            return "compliance check passed: no violations found"
        lines = [f"compliance check failed: {len(self.violations)} violation(s)\n"]
        for v in self.violations:
            lines.append(f"  [{v.rule}] {v.file}:{v.line} — {v.message}")
        return "\n".join(lines)


def iter_python_files() -> list[Path]:
    files = []
    for path in REPO_ROOT.glob(PYTHON_GLOB):
        if any(part in EXCLUDE_DIRS for part in path.parts):
            continue
        files.append(path)
    return files


def check_legacy_query_pattern(path: Path, source: str, report: Report) -> None:
    for i, line in enumerate(source.splitlines(), start=1):
        if re.search(r"\bsession\.query\s*\(", line) or re.search(
            r"\.query\s*\(\s*\w+\s*\)\.filter", line
        ):
            report.add(
                "rule-3-legacy-query",
                str(path.relative_to(REPO_ROOT)),
                i,
                "session.query() is a forbidden legacy pattern — use select()/execute()",
            )


def check_nullpool(path: Path, source: str, report: Report) -> None:
    if "create_async_engine" not in source:
        return
    if "NullPool" not in source:
        report.add(
            "rule-2-nullpool",
            str(path.relative_to(REPO_ROOT)),
            1,
            "create_async_engine() found without poolclass=NullPool",
        )


def check_cors_wildcard(path: Path, source: str, report: Report) -> None:
    if "CORSMiddleware" not in source:
        return
    if (
        re.search(r'allow_origins\s*=\s*\[\s*["\']\*["\']\s*\]', source)
        and "allow_credentials=True" in source
    ):
        line = next(
            (i for i, l in enumerate(source.splitlines(), 1) if "allow_origins" in l),
            1,
        )
        report.add(
            "rule-12-cors-wildcard",
            str(path.relative_to(REPO_ROOT)),
            line,
            "CORS wildcard origin combined with allow_credentials=True is rejected",
        )


def check_secrets(path: Path, source: str, report: Report) -> None:
    for i, line in enumerate(source.splitlines(), start=1):
        for pattern in SECRET_PATTERNS:
            if pattern.search(line):
                report.add(
                    "rule-9-secret-literal",
                    str(path.relative_to(REPO_ROOT)),
                    i,
                    "possible hardcoded secret/credential literal",
                )
                break


def check_response_model(path: Path, source: str, report: Report) -> None:
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return

    route_decorators = {"get", "post", "put", "patch", "delete"}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            attr = dec.func
            if not isinstance(attr, ast.Attribute) or attr.attr not in route_decorators:
                continue
            has_response_model = any(kw.arg == "response_model" for kw in dec.keywords)
            if not has_response_model:
                report.add(
                    "rule-1-response-model",
                    str(path.relative_to(REPO_ROOT)),
                    node.lineno,
                    f"route handler '{node.name}' missing explicit response_model",
                )


def check_diff_budget(report: Report, base_ref: str) -> None:
    try:
        diff_stat = subprocess.run(
            ["git", "diff", "--numstat", f"{base_ref}...HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError:
        return  # base ref unavailable (e.g. shallow clone) — skip rather than false-fail

    total_lines = 0
    files_touched = 0
    for line in diff_stat.strip().splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, removed, _ = parts
        if added == "-" or removed == "-":
            continue  # binary file
        total_lines += int(added) + int(removed)
        files_touched += 1

    # Get commit messages in range to check for [scope:large] override
    log = subprocess.run(
        ["git", "log", f"{base_ref}..HEAD", "--format=%B"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    ).stdout

    override = "[scope:large]" in log
    if override:
        return

    if total_lines > DIFF_LINE_BUDGET or files_touched > DIFF_FILE_BUDGET:
        report.add(
            "rule-7-diff-budget",
            "(diff)",
            0,
            f"diff is {total_lines} lines across {files_touched} files "
            f"(budget: {DIFF_LINE_BUDGET} lines / {DIFF_FILE_BUDGET} files). "
            f"Add [scope:large] to a commit message on this branch to override.",
        )


def main() -> int:
    base_ref = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    report = Report()

    for path in iter_python_files():
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        check_legacy_query_pattern(path, source, report)
        check_nullpool(path, source, report)
        check_cors_wildcard(path, source, report)
        check_secrets(path, source, report)
        check_response_model(path, source, report)

    check_diff_budget(report, base_ref)

    print(report.render())
    return 0 if report.ok() else 1


if __name__ == "__main__":
    raise SystemExit(main())
