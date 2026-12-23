"""FENCE: no scheduler code reaches HTTP while a database session is open (TBD-454).

An HTTP call inside a session holds a transaction, its metadata locks and a
pooled connection for as long as the other side takes to answer. Jobs collect
their emails (``defer_email_to=``) and return them on ``JobResult``; the runner
sends them after its session block closes.

How: a call graph over ``app/``, resolved through imports. A function "sends"
when it calls an ``httpx`` client or verb, or calls a function that does. The
fence then flags every call to such a function made from ``services/scheduler/``
where a session is open: anywhere in a function that is handed a session, or
inside an ``async with`` block. Every ``async with`` counts, whatever the
factory is called, except asyncio's and httpx's own. That is stricter than
"between open and commit" on purpose, so nobody has to reason about which
commit was the last one.

⚠ Ceiling: resolution is lexical. A call through an object (``adapter.chat()``,
``job.run()``) or a name built at runtime is not followed, and a session opened
without ``async with`` is not seen. The behaviour is covered by
``test_job_emails_after_commit.py``.
"""
from __future__ import annotations

import ast
from functools import lru_cache
from pathlib import Path

import pytest

import app as app_package

APP = Path(app_package.__file__).parent
SCHEDULER = "app.services.scheduler"
JOBS = f"{SCHEDULER}.jobs"
HTTPX_CALLS = {
    "AsyncClient", "Client", "request", "stream",
    "get", "post", "put", "patch", "delete", "head", "options",
}
FANOUT = ("app.services.notification_service", "dispatch_notification_to_org_members")

Ref = tuple[str, str]  # (module, function)
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


@lru_cache(maxsize=None)
def _parse(text: str) -> ast.Module:
    return ast.parse(text)


@lru_cache(maxsize=1)
def _app_sources() -> dict[str, str]:
    out = {}
    for path in APP.rglob("*.py"):
        parts = ("app", *path.relative_to(APP).with_suffix("").parts)
        out[".".join(parts).removesuffix(".__init__")] = path.read_text()
    return out


def _is_deferred_fanout(ref: Ref, call: ast.Call) -> bool:
    """The member fan-out sends nothing when it defers or is told not to email."""
    if ref != FANOUT:
        return False
    kwargs = {k.arg: k.value for k in call.keywords}
    to, send = kwargs.get("defer_email_to"), kwargs.get("send_email")
    deferred = to is not None and not (isinstance(to, ast.Constant) and to.value is None)
    return deferred or (isinstance(send, ast.Constant) and send.value is False)


class _Module:
    def __init__(self, name: str, text: str, modules: set[str]):
        self.name = name
        self.tree = _parse(text)
        self.functions: dict[str, list[FunctionNode]] = {}
        self.names: dict[str, tuple[str, str | None]] = {}  # local name -> (module, attribute)
        for node in ast.walk(self.tree):
            if isinstance(node, FunctionNode):
                self.functions.setdefault(node.name, []).append(node)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname or "." not in a.name:
                        self.names[a.asname or a.name] = (a.name, None)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for a in node.names:
                    full = f"{node.module}.{a.name}"
                    self.names[a.asname or a.name] = (
                        (full, None) if full in modules else (node.module, a.name)
                    )

    def resolve(self, expr: ast.expr, fn: FunctionNode) -> Ref | None:
        if isinstance(expr, ast.Name):
            args = fn.args
            defaults = dict(zip([a.arg for a in args.args][::-1], args.defaults[::-1]))
            defaults |= {a.arg: d for a, d in zip(args.kwonlyargs, args.kw_defaults) if d}
            if isinstance(defaults.get(expr.id), ast.Name):  # ``fetch=fetch_feeds``
                expr = defaults[expr.id]
            if expr.id in self.functions:
                return self.name, expr.id
            module, attribute = self.names.get(expr.id, (None, None))
            return (module, attribute) if module and attribute else None
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            if expr.value.id in ("self", "cls"):
                return self.name, expr.attr
            module, attribute = self.names.get(expr.value.id, (None, None))
            return (module, expr.attr) if module and attribute is None else None
        return None

    def calls(self, body: ast.AST, fn: FunctionNode):
        for node in ast.walk(body):
            if isinstance(node, ast.Call):
                ref = self.resolve(node.func, fn)
                if ref and not _is_deferred_fanout(ref, node):
                    yield ref, node.lineno


def _is_http(ref: Ref) -> bool:
    return ref[0] == "httpx" and ref[1] in HTTPX_CALLS


def _senders(modules: dict[str, _Module]) -> set[Ref]:
    edges: dict[Ref, set[Ref]] = {}
    for m in modules.values():
        for name, nodes in m.functions.items():
            edges[m.name, name] = {ref for fn in nodes for ref, _ in m.calls(fn, fn)}
    senders = {caller for caller, callees in edges.items() if any(map(_is_http, callees))}
    while more := {c for c, callees in edges.items() if c not in senders and callees & senders}:
        senders |= more
    return senders


def _may_open_session(m: _Module, expr: ast.expr, fn: FunctionNode) -> bool:
    """Any context manager counts, whatever its name, unless it is asyncio's or httpx's."""
    ref = m.resolve(expr.func, fn) if isinstance(expr, ast.Call) else None
    return ref is None or ref[0] not in ("asyncio", "httpx")


def _session_regions(m: _Module, fn: FunctionNode) -> list[ast.AST]:
    """The parts of ``fn`` that run with a session open."""
    args = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    if any(a.arg == "db" or (a.annotation and "AsyncSession" in ast.unparse(a.annotation)) for a in args):
        return [fn]
    return [
        stmt
        for node in ast.walk(fn)
        if isinstance(node, ast.AsyncWith)
        and any(_may_open_session(m, item.context_expr, fn) for item in node.items)
        for stmt in node.body
    ]


def _scan(overrides: dict[str, str] | None = None) -> tuple[set[str], set[Ref], set[Ref]]:
    """``(offenders, senders, scheduler functions with an open session)``."""
    sources = _app_sources() | (overrides or {})
    modules = {name: _Module(name, text, set(sources)) for name, text in sources.items()}
    senders = _senders(modules)
    offenders, holders = set(), set()
    for m in modules.values():
        if not f"{m.name}.".startswith(f"{SCHEDULER}."):
            continue
        for name, nodes in m.functions.items():
            for fn in nodes:
                for region in _session_regions(m, fn):
                    holders.add((m.name, name))
                    offenders |= {
                        f"{m.name}.{name}:{line} calls {ref[1]}"
                        for ref, line in m.calls(region, fn)
                        if ref in senders or _is_http(ref)
                    }
    return offenders, senders, holders


def test_no_scheduler_code_sends_http_with_a_session_open():
    offenders, _, _ = _scan()
    assert not offenders, (
        "HTTP reached while a database session is open. Collect the emails with "
        "defer_email_to= and return them on JobResult(emails=...), or move the call "
        f"after the session block: {sorted(offenders)}"
    )


def test_the_scan_sees_the_senders_and_the_sessions():
    """Without these the fence above would be green because it looked at nothing."""
    _, senders, holders = _scan()
    assert {
        ("app.services.email_service", "send_notification_email"),
        FANOUT,
        (f"{JOBS}.platform_ai_catalog", "fetch_feeds"),
    } <= senders
    assert (SCHEDULER + ".runner", "run_all_due") in holders
    for job in ("billing_close", "billing_reminder", "cc_statement_close", "cc_statement_reminder",
                "recurring_generation"):
        assert (f"{JOBS}.{job}", "run") in holders


MUTANTS = {
    "job stops deferring": (
        f"{JOBS}.cc_statement_close", "defer_email_to=card_emails", "defer_email_to=None"),
    "runner sends inside its session block": (
        f"{SCHEDULER}.runner",
        "result = await job.run(db, org, today)",
        "result = await job.run(db, org, today); await send_deferred_emails(result.emails)"),
    "job sends directly after its commit": (
        f"{JOBS}.billing_reminder",
        "await db.commit()",
        "await db.commit(); from app.services import email_service; "
        "await email_service.send_notification_email('a', title='t', body='b')"),
    "job sends through a helper of its own": (
        f"{JOBS}.recurring_generation",
        "class RecurringGenerationJob:",
        "async def _mail(emails):\n"
        "    from app.services.notification_service import send_deferred_emails\n"
        "    await send_deferred_emails(emails)\n\n\n"
        "class RecurringGenerationJob:\n"
        "    async def extra(self, db):\n"
        "        await _mail([])\n"),
    "injected fetcher called inside a session": (
        f"{JOBS}.platform_ai_catalog",
        "rows = {r.openrouter_id",
        "await fetch(); rows = {r.openrouter_id"),
    **{
        f"session opened by {opener}": (
            f"{JOBS}.platform_ai_catalog",
            "async with session_factory() as db:\n            rows = {r.openrouter_id",
            f"async with {opener} as db:\n            await fetch(); rows = {{r.openrouter_id")
        for opener in ("factory()", "SessionLocal()", "asyncio.timeout(5), factory()")
    },
}


@pytest.mark.parametrize(("module", "old", "new"), MUTANTS.values(), ids=MUTANTS.keys())
def test_the_fence_goes_red_on(module, old, new):
    source = _app_sources()[module]
    assert old in source, "the mutant no longer applies: update it"
    offenders, _, _ = _scan({module: source.replace(old, new, 1)})
    assert offenders and all(o.startswith(f"{module}.") for o in offenders)
