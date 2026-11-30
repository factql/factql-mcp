"""FactQL MCP server — a thin wrapper over ``POST /query``.

Configure with environment variables:

    FACTQL_API_KEY       required. A FactQL API key (a query-only key is enough).
    FACTQL_BASE_URL      default https://api.factql.ai
    FACTQL_WORKSPACE_ID  default workspace when the tenant uses workspaces.
    FACTQL_END_USER_ID   who is asking; default "mcp:<os user>". Query-only keys
                         require it on tenant routes.

Every question is a fresh, stateless ``/query`` call: the MCP client carries the
conversation, so a follow-up must restate what it refers to.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import os
import re
from typing import Any

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations

BASE_URL = os.environ.get("FACTQL_BASE_URL", "https://api.factql.ai").rstrip("/")
ROW_CAP = 50
PROGRESS_EVERY = 5.0  # seconds between "still working" notes on a slow answer
DECLINED_NOTE = (
    "FactQL could not verify an answer, so it gave none rather than guess. "
    "This is deliberate, not a tool failure: tell the user the reason and do "
    "not supply a figure yourself."
)
ERROR_NOTE = (
    "FactQL could not produce an answer to this question. Tell the user the "
    "reason and do not supply a figure yourself."
)
# Setup states: a normal result with its own code and one sentence saying what
# to do next, so the model relays it. Same codes and words as the hosted server.
NO_DATA = (
    "No data is connected to this FactQL workspace yet. Add a database or "
    "upload a CSV or Excel file at https://factql.ai, then ask again."
)
SCHEMA_NOT_READY = "Your data is still being prepared. Try again in a minute or two."
EMAIL_UNVERIFIED = (
    "Verify your email to start asking. Check your inbox for the link from FactQL."
)
_PASS_THROUGH = (
    "type",
    "result",
    "explanation",
    "answer",
    "sql",
    "total_rows",
    "clarification_request",
    "suggestions",
    "sources",
    "chart",
    "chart_spec",
    "locale",
    "budget_alerts",
    "error",
    "detail",
)
TABLE_CAP = 100


def _pick(d: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: d[k] for k in keys if d.get(k)} if isinstance(d, dict) else {}


def _catalog(payload: dict[str, Any]) -> dict[str, Any]:
    """The table list, or one table's columns, from a "what tables" answer.
    Without it a client hears "You have 19 table(s)" and no names."""
    out: dict[str, Any] = {}
    tables = payload.get("tables")
    if isinstance(tables, list):
        out["tables"] = [
            _pick(t, ("name", "business_name", "summary")) for t in tables[:TABLE_CAP]
        ]
        if len(tables) > TABLE_CAP:
            out["note"] = f"Showing the first {TABLE_CAP} of {len(tables)} tables."
    table = payload.get("table")
    if isinstance(table, dict):
        detail = _pick(
            table, ("name", "business_name", "summary", "grain", "primary_key")
        )
        detail["columns"] = [
            _pick(c, ("name", "data_type", "business_title", "description"))
            for c in table.get("columns") or []
        ]
        joins = [_pick(j, ("view", "join_key")) for j in table.get("joins_to") or []]
        if joins:
            detail["joins_to"] = joins
        out["table"] = detail
    return out


server = MCPServer(
    "factql",
    instructions=(
        "Ask plain-English questions about the connected business data. Call "
        "`whoami` first when the tenant may use workspaces, then pass the "
        "workspace_id to `ask`. Call `list_tables` to see which tables and "
        "columns there are. Each `ask` is stateless: restate the subject in "
        "follow-up questions."
    ),
)


def _headers() -> dict[str, str]:
    key = os.environ.get("FACTQL_API_KEY")
    if not key:
        raise RuntimeError("FACTQL_API_KEY is not set")
    return {
        "X-API-Key": key,
        "X-End-User-Id": os.environ.get("FACTQL_END_USER_ID")
        or f"mcp:{getpass.getuser()}",
    }


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, headers=_headers(), timeout=120.0)


async def _with_progress(ctx: Context, coro):
    """Await ``coro``, sending a progress note every PROGRESS_EVERY seconds.

    The SDK only sends a note when the client asked for progress, so this is
    silent otherwise. A failed note never fails the question."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(coro)
    start = loop.time()
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=PROGRESS_EVERY)
            if done:
                return task.result()
            secs = int(loop.time() - start)
            with contextlib.suppress(Exception):
                await ctx.report_progress(
                    secs, message=f"FactQL is still working on the answer ({secs}s)…"
                )
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def _post_query(body: dict[str, Any]) -> httpx.Response:
    async with httpx.AsyncClient(
        base_url=BASE_URL, headers=_headers(), timeout=120.0
    ) as c:
        return await c.post("/query", json=body)


def _error(res: httpx.Response) -> dict[str, Any]:
    try:
        detail = res.json()
    except ValueError:
        detail = res.text
    return {"error": f"HTTP {res.status_code}", "detail": detail}


def _state(code: str, message: str) -> dict[str, Any]:
    return {"result": code, "message": message}


def explain(res: httpx.Response) -> dict[str, Any] | None:
    """The setup states FactQL signals (no data, schema not ready, email not
    verified, plan limit), as a tool result; ``None`` for anything else."""
    try:
        body = res.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    code = detail.get("error") if isinstance(detail, dict) else None
    if res.status_code == 403 and code == "email_unverified":
        return _state("email_unverified", EMAIL_UNVERIFIED)
    if res.status_code == 402 and code == "budget_exceeded":
        return _state("limit_reached", detail.get("message") or "")
    if res.status_code == 422 and res.headers.get("x-factql-reason") == "no_data":
        return _state("no_data", NO_DATA)
    if res.is_success and body.get("kind") == "workspace_preparing":
        return _state("schema_not_ready", SCHEMA_NOT_READY)
    return None


def shape_answer(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep what a model needs from an /ask-shaped payload; cap the rows.
    Same shape as the hosted server."""
    if payload.get("result") == "error":
        reason = payload.get("error") or payload.get("explanation")
        if payload.get("kind") == "decline":
            # FactQL chose not to give a figure it couldn't verify. Say so, so
            # the client doesn't read it as a broken tool.
            return {"result": "declined", "reason": reason, "note": DECLINED_NOTE}
        return {"result": "error", "reason": reason, "note": ERROR_NOTE}
    out = {k: payload[k] for k in _PASS_THROUGH if payload.get(k) is not None}
    out.update(_catalog(payload))
    data = payload.get("data") or {}
    rows = data.get("rows") or []
    if rows or data.get("columns"):
        out["columns"] = data.get("columns") or []
        out["rows"] = rows[:ROW_CAP]
        out["row_count"] = payload.get("total_rows") or len(rows)
        if len(rows) > ROW_CAP:
            out["note"] = f"Showing the first {ROW_CAP} of {len(rows)} returned rows."
    return out


def _read_only(title: str) -> dict[str, Any]:
    """The labels a client shows before it runs a tool, and app directories
    require: a title, and that the tool only reads. True of every tool here
    (FactQL runs read-only queries), and none reaches beyond the key's own
    FactQL data."""
    return {
        "title": title,
        "annotations": ToolAnnotations(
            title=title,
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=False,
        ),
    }


@server.tool(**_read_only("Account and workspaces"))
def whoami() -> dict[str, Any]:
    """What this API key can see: tenant, plan, and the workspaces it may query.

    Use it to find a `workspace_id` before calling `ask` on a tenant that
    uses workspaces. `has_data` false means nothing is connected yet: `ask`
    would return `no_data`, so pass the `note` on instead."""
    with _client() as c:
        res = c.get("/whoami")
    if not res.is_success:
        return explain(res) or _error(res)
    out = res.json()
    if isinstance(out, dict) and out.get("has_data") is False:
        out["note"] = NO_DATA
    return out


async def _answer(
    ctx: Context,
    question: str,
    workspace_id: str | None = None,
    locale: str | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """Put one question to ``POST /query``. Returns ``(payload, None)``, or
    ``(None, result)`` when there is nothing to shape: a setup state or an
    HTTP error."""
    body: dict[str, Any] = {"q": question}
    ws = workspace_id or os.environ.get("FACTQL_WORKSPACE_ID")
    if ws:
        body["workspace_id"] = ws
    if locale:
        body["locale"] = locale
    res = await _with_progress(ctx, _post_query(body))
    special = explain(res)
    if special:
        return None, special
    if not res.is_success:
        return None, _error(res)
    return res.json(), None


@server.tool(**_read_only("Ask a question"))
async def ask(
    question: str,
    ctx: Context,
    workspace_id: str | None = None,
    locale: str | None = None,
) -> dict[str, Any]:
    """Ask a plain-English question about the connected data.

    Returns the answer, the query that ran (when any), and up to 50 rows.
    `workspace_id` scopes the question when the tenant uses workspaces
    (see `whoami`); `locale` is "en-GB" or "en-US" for the answer's wording.
    A `needs_clarification` result means the question was too vague: ask the
    user, then call again with the detail. A `declined` result means FactQL
    could not verify an answer and chose not to guess: pass the `reason` on
    and don't invent a figure. A `no_data`, `schema_not_ready`,
    `email_unverified` or `limit_reached` result means FactQL can't answer
    yet: tell the user the `message`, which says what to do next."""
    payload, early = await _answer(ctx, question, workspace_id, locale)
    if early is not None:
        return early
    return shape_answer(payload) if isinstance(payload, dict) else {"answer": payload}


# `list_tables` asks FactQL one of these two questions. Rules, not a model,
# recognise them there, so the catalogue comes back without a model writing
# it. Same questions as the hosted server.
LIST_TABLES_Q = "What tables are available?"
TABLE_COLUMNS_Q = "What columns are in {}?"
# The names the catalogue can look up: `orders`, `public.orders`, `db.public.orders`.
_TABLE_NAME = re.compile(r"[A-Za-z_]\w{0,127}(?:\.[A-Za-z_]\w{0,127}){0,2}")
_CATALOG_TYPES = ("catalog", "catalog_table_detail")
NO_TABLES = (
    "No tables are ready to ask about here yet. Data that was only just "
    "connected can take a minute or two to prepare."
)
NOT_CATALOG = "FactQL did not return the table list for this request."


@server.tool(**_read_only("List tables"))
async def list_tables(
    ctx: Context,
    workspace_id: str | None = None,
    table: str | None = None,
) -> dict[str, Any]:
    """The tables you can ask about, or one table's columns.

    Call it before `ask` when you don't know what data there is. With no
    `table` it returns each table's name, business name and summary (the
    first 100). With `table`, a name from that list, it returns that table's
    columns, grain, primary key and joins. `workspace_id` scopes it as it
    does for `ask` (see `whoami`). Only data this key is allowed to query is
    listed. A `not_found` result means there is no such table: call it again
    with no `table` to see the names. A `no_data`, `schema_not_ready`,
    `email_unverified` or `limit_reached` result means FactQL can't answer
    yet: tell the user the `message`, which says what to do next."""
    # It is a question to FactQL like any other: the key's own access rules
    # apply, and it counts as one question against the key's limits.
    name = (table or "").strip()
    if name and not _TABLE_NAME.fullmatch(name):
        return {
            "result": "not_found",
            "message": (
                "`table` must be a name from `list_tables`, such as `orders` "
                "or `public.orders`."
            ),
        }
    # Only the name's last part goes into the question: FactQL matches a
    # stored `public.orders` by `orders`.
    question = (
        TABLE_COLUMNS_Q.format(name.rsplit(".", 1)[-1]) if name else LIST_TABLES_Q
    )
    payload, early = await _answer(ctx, question, workspace_id)
    if early is not None:
        return early
    if not isinstance(payload, dict) or payload.get("type") not in _CATALOG_TYPES:
        # FactQL answered something else. Say so: never pass a different
        # answer off as the list.
        reason = None
        if isinstance(payload, dict) and payload.get("result") == "error":
            reason = payload.get("error") or payload.get("explanation")
        return {"result": "error", "reason": reason or NOT_CATALOG}
    out = _catalog(payload)
    if name:
        found = out.pop("table", None)
        # A qualified name must come back as itself: `orders` alone also
        # matches another schema's `orders`.
        if found and (
            "." not in name or str(found.get("name") or "").lower() == name.lower()
        ):
            return {"table": found}
        if payload.get("suggestions"):
            out["suggestions"] = payload["suggestions"]
        return {
            "result": "not_found",
            "message": (
                f"There is no table called `{name}` here. Call `list_tables` "
                "with no `table` to see the names."
            ),
            **out,
        }
    if not out.get("tables"):
        return {"tables": [], "note": NO_TABLES}
    return out


def main() -> None:
    _headers()  # fail at startup, not on the first question
    server.run("stdio")


if __name__ == "__main__":
    main()
