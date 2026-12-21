import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "trader"
BROKER = SRC / "broker"
MAY_CALL = {SRC / "router.py"}                # only file that calls place_order
MAY_IMPORT = {SRC / "router.py", SRC / "app.py"}  # app.py = composition root (Plan 04)
GUARDED = {"trader.broker.openalgo", "trader.broker.crypto"}


def _offences(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        where = f"{path.relative_to(SRC)}:{getattr(node, 'lineno', '?')}"
        if path not in MAY_CALL:
            if isinstance(node, ast.Attribute) and node.attr == "place_order":
                yield f"{where} references .place_order"
            if isinstance(node, ast.Constant) and node.value == "place_order":
                yield f"{where} 'place_order' string (getattr bypass)"
        if path not in MAY_IMPORT:
            if isinstance(node, ast.Import) and any(a.name in GUARDED for a in node.names):
                yield f"{where} imports broker client"
            if isinstance(node, ast.ImportFrom):  # noqa: SIM102  (kept as specified)
                if node.module in GUARDED or (
                    node.module == "trader.broker"
                    and any(a.name in {"openalgo", "crypto"} for a in node.names)
                ):
                    yield f"{where} imports broker client"


def test_only_router_reaches_order_api():
    offenders = [o for p in SRC.rglob("*.py")
                 if BROKER not in p.parents for o in _offences(p)]
    assert offenders == [], f"order bypass: {offenders}"


def test_broker_package_exports_nothing():
    assert (BROKER / "__init__.py").read_text(encoding="utf-8").strip() == ""
