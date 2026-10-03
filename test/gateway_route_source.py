"""Collect real gateway route bodies while business tests substitute external systems."""
import ast


def parse_gateway(root):
    paths = [root / "run/server.py", *(root / "run/api").glob("*.py")]
    body = []
    for path in paths:
        if path.name in {"gateway_schemas.py", "__init__.py"}: continue
        body.extend(ast.parse(path.read_text(encoding="utf-8")).body)
    return ast.Module(body=body, type_ignores=[])
