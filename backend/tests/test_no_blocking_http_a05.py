"""
A-05 — no synchronous HTTP call remains in any `async def` route.

Static check over app/api: inside an `async def`, a direct call to a known
blocking HTTP function (Twilio, Razorpay SDK, Cloudinary, requests, or a helper
in the same module that calls one) is an error. Passing the function to
`asyncio.to_thread(...)` / `run_in_threadpool(...)` is fine because that is a
reference, not a call.
"""
import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

# Functions that perform blocking network I/O when called.
BLOCKING = {
    "create_razorpay_order", "fetch_order_payments",           # razorpay SDK (requests)
    "send_doctor_credentials", "send_staff_credentials",       # Twilio
    "_twilio_send_sms", "_twilio_send_whatsapp",
    "generate_and_upload_prescription_pdf", "_upload_to_cloudinary",
}
BLOCKING_ATTRS = {("uploader", "upload"), ("uploader", "destroy"), ("requests", "get"), ("requests", "post"),
                  ("messages", "create")}


def _call_name(call: ast.Call):
    func = call.func
    if isinstance(func, ast.Name):
        return func.id, None
    if isinstance(func, ast.Attribute):
        owner = func.value.id if isinstance(func.value, ast.Name) else (
            func.value.attr if isinstance(func.value, ast.Attribute) else None)
        return func.attr, owner
    return None, None


def _own_calls(fn):
    """Calls in fn's body, not in nested function definitions."""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _violations(path: Path):
    tree = ast.parse(path.read_text())
    functions = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    blocking = set(BLOCKING)

    def is_blocking(call):
        name, owner = _call_name(call)
        return name in blocking or (owner, name) in BLOCKING_ATTRS

    changed = True
    while changed:  # sync helpers in this module that call something blocking are blocking too
        changed = False
        for name, fn in functions.items():
            if isinstance(fn, ast.FunctionDef) and name not in blocking and any(is_blocking(c) for c in _own_calls(fn)):
                blocking.add(name)
                changed = True

    for fn in functions.values():
        if isinstance(fn, ast.AsyncFunctionDef):
            for call in _own_calls(fn):
                if is_blocking(call):
                    yield f"{path.relative_to(APP.parent)}:{call.lineno} {fn.name}() calls {_call_name(call)[0]}"


def test_no_blocking_http_call_in_async_routes():
    found = [v for path in sorted((APP / "api").rglob("*.py")) for v in _violations(path)]
    assert found == [], "blocking HTTP calls inside async functions:\n" + "\n".join(found)


def test_checker_detects_direct_and_indirect_blocking_calls(tmp_path):
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import asyncio\n"
        "def helper():\n    create_razorpay_order(amount=1)\n"
        "async def bad():\n    helper()\n"
        "async def bad2():\n    cloudinary.uploader.upload(b'x')\n"
        "async def good():\n    await asyncio.to_thread(create_razorpay_order, amount=1)\n"
    )
    global APP
    saved, APP = APP, tmp_path
    try:
        found = list(_violations(sample))
    finally:
        APP = saved
    assert len(found) == 2
    assert any("bad()" in v for v in found) and any("bad2()" in v for v in found)
