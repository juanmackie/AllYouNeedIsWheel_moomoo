"""Repository scan proving no order-capable runtime surface remains.

An AST scan over runtime source (api/, core/, db/, app.py, config.py,
run_api.py) asserts that no forbidden SDK member (unlock/order/cancel/modify)
is ever called, imported, or aliased. Tests are intentionally excluded from
the scan; they are allowed to *reference* the names for assertions.
"""

import ast
import unittest
from pathlib import Path

from core.broker_protocol import FORBIDDEN_SDK_MEMBERS

REPO_ROOT = Path(__file__).parent.parent
SCAN_PATHS = [
    REPO_ROOT / "api",
    REPO_ROOT / "core",
    REPO_ROOT / "db",
    REPO_ROOT / "app.py",
    REPO_ROOT / "config.py",
    REPO_ROOT / "run_api.py",
    REPO_ROOT / "tools",
]
EXCLUDED_DIRS = {"__pycache__"}


EXECUTION_ISOLATION_PATHS = [
    REPO_ROOT / "execution",
    REPO_ROOT / "run_execution.py",
]
SOLE_EXECUTION_ADAPTER = (REPO_ROOT / "execution" / "broker.py").resolve()
EXECUTION_FORBIDDEN = tuple(dict.fromkeys((*FORBIDDEN_SDK_MEMBERS, "cancel_all_order")))


def _iter_files(roots):
    for path in roots:
        if path.is_file() and path.suffix == ".py":
            yield path
        elif path.is_dir():
            for py in sorted(path.rglob("*.py")):
                if not any(part in EXCLUDED_DIRS for part in py.parts):
                    yield py


def _iter_source_files():
    yield from _iter_files(SCAN_PATHS)


def _scan_for_forbidden(roots=None, *, allow_file: Path | None = None, members=FORBIDDEN_SDK_MEMBERS):
    findings = []
    for path in _iter_files(roots or SCAN_PATHS):
        if allow_file is not None and path.resolve() == allow_file:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            findings.append(f"{path}: SYNTAX ERROR {exc}")
            continue

        for node in ast.walk(tree):
            # Attribute access: ctx.place_order(...) or any member mention
            if isinstance(node, ast.Attribute) and node.attr in members:
                findings.append(f"{path}:{node.lineno}: member access .{node.attr}")
            # Imported names: from moomoo import place_order / import alias
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    imported = alias.name.split(".")[-1]
                    if imported in members:
                        findings.append(f"{path}:{node.lineno}: import of {alias.name}")
    return findings


class TestNoExecutionSurface(unittest.TestCase):
    def test_runtime_source_has_no_forbidden_member_calls(self):
        findings = _scan_for_forbidden()
        self.assertEqual(findings, [], "order/unlock surface found in runtime source:\n" + "\n".join(findings))

    def test_execution_sdk_calls_are_confined_to_execution_broker(self):
        findings = _scan_for_forbidden(
            EXECUTION_ISOLATION_PATHS,
            allow_file=SOLE_EXECUTION_ADAPTER,
            members=EXECUTION_FORBIDDEN,
        )
        self.assertEqual(
            findings,
            [],
            "order/unlock SDK surface leaked outside execution/broker.py:\n" + "\n".join(findings),
        )
        self.assertTrue(SOLE_EXECUTION_ADAPTER.is_file())

    def test_forbidden_members_are_defined(self):
        # Sanity: the forbidden list is non-empty and the scan actually
        # traverses files.
        self.assertTrue(FORBIDDEN_SDK_MEMBERS)
        files = list(_iter_source_files())
        self.assertGreater(len(files), 10)
        self.assertTrue(any(f.name == "connection_manager.py" for f in files))


if __name__ == "__main__":
    unittest.main()
