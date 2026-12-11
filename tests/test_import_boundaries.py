"""Import 邊界強制測試（agent-platform Phase 1 / #1445，Extraction Gate 1）。

以 AST 靜態掃描強制三個套件的相依邊界：
- `trustforge_core` 必須純：不得 import AWS/HTTP/DB/LLM/web/app/kit。
- `agent_platform_kit` 不得 import `trustforge_core` 或 `trustforge`（app），
  也不得含 domain type（AST 識別符依 `_` / CamelCase 切詞比對，避免
  `isinstance` 誤判，同時攔截 `classify_stance` / `Evidence` / `TrustScore`）。
- `trustforge_core` 不得 import `agent_platform_kit`。
`trustforge-app`（src/trustforge）是唯一允許同時知道 core 與 kit 的 composition root。
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"

# trustforge_core 禁止的外部／上層相依（保持純計算核心）
CORE_FORBIDDEN_PREFIXES = (
    "boto3", "botocore", "requests", "urllib3", "httpx", "aiohttp",
    "psycopg", "sqlite3", "asyncpg", "pymysql",
    "flask", "fastapi", "starlette", "django",
    "trustforge",          # app 層
    "agent_platform_kit",  # kit 層（core 不得依賴 kit）
)

# agent_platform_kit 禁止的相依（不得依賴 core 或 app，不得含 domain）
KIT_FORBIDDEN_PREFIXES = (
    "trustforge_core",
    "trustforge",
)

# kit 不得出現的 domain 詞彙（型別/概念；經識別符切詞後比對）
KIT_FORBIDDEN_DOMAIN_TERMS = (
    "coin", "Evidence", "Report", "trust_weight", "TrustScore",
    "hermes", "Hermes", "stance", "market_judgment", "gyre",
)

# Single-point, reviewed backward-compatibility aliases only (never new domain
# logic): ``PolicyDecision.evidence`` is a read-only alias / init kwarg for
# the canonical domain-neutral ``PolicyDecision.details`` (#1447).
KIT_DOMAIN_TERM_ALLOWLIST: dict[str, frozenset[str]] = {
    "security.py": frozenset({"evidence"}),
}


def _split_identifier(name: str) -> list[str]:
    """Split snake_case and CamelCase identifiers into lowercase word tokens."""
    step1 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    step2 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", step1)
    return [part.lower() for part in re.split(r"_+", step2) if part]


def identifier_ngrams(tree: ast.AST) -> set[str]:
    """Collect word tokens and 2/3-word n-grams from all AST identifiers."""
    tokens: list[str] = []
    for node in ast.walk(tree):
        ident: str | None = None
        if isinstance(node, ast.Name):
            ident = node.id
        elif isinstance(node, ast.Attribute):
            ident = node.attr
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            ident = node.name
        elif isinstance(node, ast.arg):
            ident = node.arg
        elif isinstance(node, ast.keyword):
            ident = node.arg
        if ident:
            tokens.extend(_split_identifier(ident))
    grams = set(tokens)
    for width in (2, 3):
        for idx in range(len(tokens) - width + 1):
            grams.add("_".join(tokens[idx : idx + width]))
    return grams


def forbidden_domain_terms(forbidden: tuple[str, ...] = KIT_FORBIDDEN_DOMAIN_TERMS) -> set[str]:
    terms: set[str] = set()
    for term in forbidden:
        terms.add(term.lower())
        terms.add("_".join(_split_identifier(term)))
    return terms


def kit_domain_term_hits(relative_path: Path, tree: ast.AST) -> list[str]:
    forbidden = forbidden_domain_terms() - KIT_DOMAIN_TERM_ALLOWLIST.get(
        relative_path.name, frozenset()
    )
    return sorted(identifier_ngrams(tree) & forbidden)


def _imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue  # 相對 import（套件內部）不屬跨層相依
            if node.module:
                names.add(node.module)
    return names


def _py_files(pkg: str) -> list[Path]:
    root = SRC / pkg
    return sorted(root.rglob("*.py")) if root.is_dir() else []


def _violations(pkg: str, forbidden: tuple[str, ...]) -> list[str]:
    out = []
    for f in _py_files(pkg):
        for mod in _imports_of(f):
            top = mod.split(".")[0]
            if any(mod == p or top == p or mod.startswith(p + ".") for p in forbidden):
                out.append(f"{f.relative_to(SRC)}: imports {mod}")
    return out


def test_trustforge_core_is_pure():
    v = _violations("trustforge_core", CORE_FORBIDDEN_PREFIXES)
    assert not v, "trustforge_core 必須純（無 AWS/HTTP/DB/LLM/web/app/kit 相依）：\n" + "\n".join(v)


def test_agent_platform_kit_does_not_depend_on_core_or_app():
    v = _violations("agent_platform_kit", KIT_FORBIDDEN_PREFIXES)
    assert not v, "agent_platform_kit 不得依賴 trustforge_core / trustforge(app)：\n" + "\n".join(v)


def test_agent_platform_kit_has_no_domain_types():
    hits = []
    for f in _py_files("agent_platform_kit"):
        tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        leaked = kit_domain_term_hits(f.relative_to(SRC / "agent_platform_kit"), tree)
        if leaked:
            hits.append(f"{f.relative_to(SRC)}: domain terms {leaked}")
    assert not hits, "agent_platform_kit 不得含 domain type：\n" + "\n".join(hits)


def test_identifier_tokenizer_catches_domain_names_without_isinstance_false_positive():
    builtin_grams = identifier_ngrams(ast.parse("isinstance(item, str)"))
    assert "isinstance" in builtin_grams
    assert "stance" not in builtin_grams

    tree = ast.parse(
        "def classify_stance(coin_id, TrustScore):\n"
        "    isinstance(coin_id, str)\n"
        "    return Evidence\n"
    )
    grams = identifier_ngrams(tree)
    assert {"classify", "stance", "coin", "trust_score", "evidence"} <= grams


def test_agent_platform_kit_import_loads_no_trustforge_modules():
    code = """
import json
import sys
import agent_platform_kit  # noqa: F401

loaded = sorted(
    name for name in sys.modules
    if name == "trustforge"
    or name.startswith("trustforge.")
    or name == "trustforge_core"
    or name.startswith("trustforge_core.")
)
print(json.dumps(loaded))
"""
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    result = subprocess.run(
        [sys.executable, "-P", "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert json.loads(result.stdout) == []


def test_trustforge_core_does_not_import_kit():
    for f in _py_files("trustforge_core"):
        assert "agent_platform_kit" not in _imports_of(f), \
            f"{f.relative_to(SRC)} 不得 import agent_platform_kit"
