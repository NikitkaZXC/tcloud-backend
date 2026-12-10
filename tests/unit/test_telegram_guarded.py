import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src/infrastructure/integrations/telegram"
CLIENT = PACKAGE / "client.py"
UNGUARDED = {
    "__init__",
    "_paced",
    "_downloading",
    "ensure_connected",
    "start",
    "stop",
    "connected",
    "_get_state",
    "log_out",
    "forget",
    "watch",
    "upload",
    "_entity",
    "_peer",
    "_full_channel",
    "_name",
}


def test_only_the_telegram_package_imports_telethon():
    offenders = []
    for file in (ROOT / "src").rglob("*.py"):
        if PACKAGE in file.parents:
            continue
        for node in ast.walk(ast.parse(file.read_text())):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )
            if any(name.split(".")[0] == "telethon" for name in names):
                offenders.append(str(file.relative_to(ROOT)))
    assert offenders == []


def _uses_telethon(node: ast.AST) -> bool:
    return any(
        isinstance(item, ast.Attribute)
        and item.attr == "_client"
        and isinstance(item.value, ast.Name)
        and item.value.id == "self"
        for item in ast.walk(node)
    )


def _guarded(method: ast.AsyncFunctionDef | ast.FunctionDef) -> bool:
    decorated = any(
        isinstance(item, ast.Call) and getattr(item.func, "id", "") == "guarded"
        for item in method.decorator_list
    )
    paced = any(
        isinstance(item, ast.Attribute) and item.attr in ("_paced", "_downloading")
        for item in ast.walk(method)
    )
    return decorated or paced


def test_every_telegram_call_goes_through_the_guard():
    tree = ast.parse(CLIENT.read_text())
    client = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TelegramClient"
    )
    bypass = [
        method.name
        for method in client.body
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
        and method.name not in UNGUARDED
        and _uses_telethon(method)
        and not _guarded(method)
    ]
    assert bypass == []


def test_unguarded_helpers_are_only_called_from_guarded_code():
    tree = ast.parse(CLIENT.read_text())
    client = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TelegramClient"
    )
    helpers = {"_entity", "_peer", "_full_channel", "upload"}
    for method in client.body:
        if not isinstance(method, ast.AsyncFunctionDef) or method.name in helpers:
            continue
        calls = {
            item.attr
            for item in ast.walk(method)
            if isinstance(item, ast.Attribute)
            and isinstance(item.value, ast.Name)
            and item.value.id == "self"
        }
        if calls & helpers:
            assert _guarded(method), method.name
