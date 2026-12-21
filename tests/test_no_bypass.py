import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "trader"
BROKER = SRC / "broker"
MAY_CALL = {SRC / "router.py"}                # only file that calls place_order
MAY_IMPORT = {SRC / "router.py", SRC / "app.py"}  # app.py = composition root (Plan 04)
GUARDED = {"trader.broker.openalgo", "trader.broker.crypto"}
CLIENT_MODULES = {"openalgo", "crypto"}  # submodules of trader.broker that place orders


def _module_of(path: Path) -> str:
    rel = path.relative_to(SRC.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve(path: Path, node: ast.ImportFrom) -> str:
    """Absolute module named by an ImportFrom, resolving relative imports from ``path``."""
    if not node.level:
        return node.module or ""
    pkg = _module_of(path).split(".")
    if path.name != "__init__.py":
        pkg = pkg[:-1]  # a module's package is its parent
    base = pkg[: len(pkg) - (node.level - 1)] if node.level > 1 else pkg
    return ".".join(base + ([node.module] if node.module else []))


def _guarded(module: str) -> bool:
    return any(module == g or module.startswith(g + ".") for g in GUARDED)


def _import_offence(path: Path, node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        return any(_guarded(a.name) for a in node.names)
    if isinstance(node, ast.ImportFrom):
        mod = _resolve(path, node)
        names = {a.name for a in node.names}
        return (
            _guarded(mod)
            or (mod == "trader.broker" and bool(names & CLIENT_MODULES))
            or (mod == "trader" and "broker" in names)
        )
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _guarded(node.value)  # importlib.import_module / __import__ by name
    if isinstance(node, ast.Attribute) and node.attr in CLIENT_MODULES:
        v = node.value  # trader.broker.openalgo reached as an attribute chain
        return (isinstance(v, ast.Attribute) and v.attr == "broker") or (
            isinstance(v, ast.Name) and v.id == "broker")
    return False


def _offences(path: Path, source: str | None = None):
    """Yield offences in ``source`` (default: the file's text), judged as if it lived at
    ``path`` (which decides both the allow-lists and how relative imports resolve)."""
    if source is None:
        source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        where = f"{path.relative_to(SRC)}:{getattr(node, 'lineno', '?')}"
        if path not in MAY_CALL:
            if isinstance(node, ast.Attribute) and node.attr == "place_order":
                yield f"{where} references .place_order"
            if isinstance(node, ast.Constant) and node.value == "place_order":
                yield f"{where} 'place_order' string (getattr bypass)"
        if path not in MAY_IMPORT and _import_offence(path, node):
            yield f"{where} imports broker client"


def test_only_router_reaches_order_api():
    offenders = [o for p in SRC.rglob("*.py")
                 if BROKER not in p.parents for o in _offences(p)]
    assert offenders == [], f"order bypass: {offenders}"


def test_broker_package_exports_nothing():
    assert (BROKER / "__init__.py").read_text(encoding="utf-8").strip() == ""


# ---------------------------------------------------------------- detector self-tests

OTHER = SRC / "strategies" / "x.py"  # pretend module trader.strategies.x
TOP = SRC / "foo.py"                  # pretend module trader.foo


@pytest.mark.parametrize("path, code", [
    (OTHER, "import trader.broker.openalgo"),
    (OTHER, "import trader.broker.crypto as c"),
    (OTHER, "from trader.broker.openalgo import OpenAlgoClient"),
    (OTHER, "from trader.broker import openalgo"),
    (OTHER, "from trader.broker import crypto as c"),
    (OTHER, "from trader import broker"),
    (OTHER, "from trader import broker as b"),
    (OTHER, "from ..broker import openalgo"),
    (OTHER, "from ..broker.openalgo import OpenAlgoClient"),
    (OTHER, "from .. import broker"),
    (TOP, "from .broker import openalgo"),
    (TOP, "from . import broker"),
    (TOP, "from .broker.crypto import X"),
    (OTHER, "import importlib\nm = importlib.import_module('trader.broker.openalgo')"),
    (OTHER, "__import__('trader.broker.crypto')"),
    (OTHER, "import trader.broker.errors\ntrader.broker.openalgo.OpenAlgoClient"),
    (OTHER, "c.place_order(leg)"),
    (OTHER, "getattr(c, 'place_order')(leg)"),
])
def test_detector_catches(path, code):
    assert list(_offences(path, code)), code


@pytest.mark.parametrize("path, code", [
    (OTHER, "from trader.broker.errors import BrokerError"),
    (OTHER, "from trader.broker.throttle import Throttle"),
    (OTHER, "import trader.broker.errors"),
    (OTHER, "from trader.broker import errors, throttle"),
    (OTHER, "from ..broker import errors"),
    (OTHER, "from ..broker.throttle import Throttle"),
    (TOP, "from .broker import throttle"),
    (OTHER, "from ..risk import limits"),
    (SRC / "router.py", "from trader.broker.openalgo import PRODUCTS\nc.place_order(x)"),
    (SRC / "app.py", ("from trader.broker.openalgo import OpenAlgoClient\n"
                      "from trader import broker\nfrom .broker import openalgo")),
])
def test_detector_allows(path, code):
    assert list(_offences(path, code)) == [], code
