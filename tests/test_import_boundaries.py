"""Import 邊界強制測試（agent-platform Phase 1 / #1445，Extraction Gate 1）。

以 AST 靜態掃描強制三個套件的相依邊界：
- `trustforge_core` 必須純：不得 import AWS/HTTP/DB/LLM/web/app/kit。
- `agent_platform_kit` 不得 import `trustforge_core` 或 `trustforge`（app），
  也不得含 domain type。
- `trustforge_core` 不得 import `agent_platform_kit`。
`trustforge-app`（src/trustforge）是唯一允許同時知道 core 與 kit 的 composition root。
"""
from __future__ import annotations

import ast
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

# kit 不得出現的 domain 詞彙（型別/概念）
KIT_FORBIDDEN_DOMAIN_TERMS = (
    "coin", "Evidence", "Report", "trust_weight", "TrustScore",
    "hermes", "Hermes", "stance", "market_judgment",
)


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
        text = f.read_text(encoding="utf-8")
        for term in KIT_FORBIDDEN_DOMAIN_TERMS:
            if term in text:
                hits.append(f"{f.relative_to(SRC)}: domain term {term!r}")
    assert not hits, "agent_platform_kit 不得含 domain type：\n" + "\n".join(hits)


def test_trustforge_core_does_not_import_kit():
    for f in _py_files("trustforge_core"):
        assert "agent_platform_kit" not in _imports_of(f), \
            f"{f.relative_to(SRC)} 不得 import agent_platform_kit"
