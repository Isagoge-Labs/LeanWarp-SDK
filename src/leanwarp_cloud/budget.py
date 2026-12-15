"""What work can still commit, and what to do when a limit stops it: one wording for
Python, the CLI and MCP. Amounts stay exact microdollars; words use USD."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Which limit a tie names: the ones a person sets first, credit last.
_ORDER = ("account", "workspace", "credit")


def usd(microusd: int) -> str:
    """``microusd`` in dollars, with cents always and further digits only when needed."""
    whole, fraction = divmod(microusd, 1_000_000)
    return f"${whole:,}.{f'{fraction:06d}'.rstrip('0').ljust(2, '0')}"


def summarized(budget: Mapping[str, Any]) -> dict[str, Any]:
    """``budget``, as `GET /v1/leanwarp/budget` answers, with the most new work can
    commit now (the least of what is available), the limit that sets it, and all of it
    in words. A snapshot: it reserves nothing."""
    account, workspace = budget["account"], budget.get("workspace")
    hold = _hold(budget)
    available = {
        "account": account.get("available_microusd"),
        "workspace": None if workspace is None else workspace.get("available_microusd"),
        "credit": budget["credit"]["available_microusd"],
    }
    amounts = {name: int(value) for name, value in available.items() if isinstance(value, str)}
    limited_by = min(_ORDER, key=lambda name: (amounts.get(name, float("inf")), _ORDER.index(name)))
    least = amounts[limited_by]
    return {
        **budget,
        "available_microusd": str(least),
        "limited_by": limited_by,
        "summary": " ".join(
            (
                _shared(account),
                *(() if workspace is None else (_local(workspace),)),
                f"Prepaid credit: {usd(amounts['credit'])} available.",
                f"New work can commit at most {usd(least)} now, set by "
                f"{_NAMES[limited_by]}; a running worker keeps working until its next "
                "increment does not fit.",
                *(() if hold is None else (f"Starting its worker needs {usd(hold)}.",)),
            )
        ),
    }


def room_note(budget: Mapping[str, Any]) -> str | None:
    """A warning when ``budget``, as `summarized` returns it, leaves less than the
    worker's next hold; None otherwise, or when that hold is unknown."""
    hold, available = _hold(budget), int(budget["available_microusd"])
    if hold is None or available >= hold:
        return None
    limit = budget["limited_by"]
    return (
        f"only {usd(available)} is available for new work, set by {_NAMES[limit]}, and "
        f"starting this workspace's worker needs {usd(hold)}. A worker already running "
        "keeps working until its next increment does not fit; a check stopped then keeps "
        f"the files it finished. {_RAISE[_raised_by(budget, limit)]}"
    )


def _hold(budget: Mapping[str, Any]) -> int | None:
    """What the workspace's worker reserves when it starts, when the budget says."""
    hold = (budget.get("workspace") or {}).get("startup_hold_microusd")
    return int(hold) if isinstance(hold, str) else None


def _raised_by(budget: Mapping[str, Any], limit: str) -> str:
    if limit == "workspace" and budget["workspace"].get("editable_by") == "agent":
        return "agent"
    return limit


_RAISE = {
    "account": "Only the account owner raises the shared limit, in the dashboard; stopping "
    "idle workers (`leanwarp stop`) frees room.",
    "workspace": "Only the account owner changes this workspace's limit, in the dashboard.",
    "agent": "An agent set this workspace's limit: `leanwarp budget set USD`, with a key "
    "for the whole account that can write and execute, raises it within what you were given.",
    "credit": "The account owner adds credit in the dashboard; stopping idle workers "
    "(`leanwarp stop`) frees some.",
}


_NAMES = {
    "account": "the shared limit",
    "workspace": "the workspace's limit",
    "credit": "prepaid credit",
}


def _shared(account: Mapping[str, Any]) -> str:
    charged = usd(int(account["charged_microusd"]))
    since = str(account.get("since") or "")[:10]
    if account.get("limit_microusd") is None:
        chosen = "" if account.get("chosen") else ", until the account owner chooses a limit"
        counted = f"; {charged} charged since {since}" if since else ""
        return f"Shared limit: Unlimited{chosen}{counted}."
    return (
        f"Shared limit: {usd(account['limit_microusd'])} for every key, workspace and build, "
        f"which only the account owner changes: {charged} charged since {since}, "
        f"{usd(int(account['available_microusd']))} available."
    )


def _local(workspace: Mapping[str, Any]) -> str:
    charged = usd(int(workspace["charged_microusd"]))
    if workspace.get("limit_microusd") is None:
        return (
            f"Workspace: no limit, {charged} charged; `leanwarp budget set USD` sets one for "
            "a task, with a key for the whole account that can write and execute."
        )
    who = "an agent" if workspace.get("editable_by") == "agent" else "the account owner"
    return (
        f"Workspace limit: {usd(workspace['limit_microusd'])}, set by {who}: {charged} "
        f"charged, {usd(int(workspace['available_microusd']))} available."
    )


def stop_now(stop: dict[str, Any], budget: Mapping[str, Any]) -> dict[str, Any]:
    """``stop`` with ``now``: what its limit has available as ``budget`` was read, at
    ``as_of``, and what starting the workspace's worker needs, when known. That is
    now, not when the work was refused: a worker stopped since can have freed room."""
    limit = stop["limit"]
    source = budget.get(limit)
    if not isinstance(source, Mapping):
        # A workspace's stop read without that workspace: nothing to say about it.
        return stop
    available = source.get("available_microusd")
    if available is None and limit != "credit" and source.get("limit_microusd") is None:
        # The limit that stopped the work was cleared since.
        cleared = {"account": "the shared limit is Unlimited", "workspace": "it has no limit"}
        summary = f"As of {budget['as_of']}, {cleared[limit]}."
        return {
            **stop,
            "now": {"as_of": budget["as_of"], "available_microusd": None, "summary": summary},
        }
    if not isinstance(available, str):
        return stop
    now: dict[str, Any] = {"as_of": budget["as_of"], "available_microusd": available}
    words = f"As of {budget['as_of']}, {usd(int(available))} is available under {_NAMES[limit]}"
    hold = _hold(budget)
    if hold is not None:
        short = max(hold - int(available), 0)
        now.update(needed_microusd=str(hold), shortfall_microusd=str(short))
        words += f"; starting this workspace's worker needs {usd(hold)}" + (
            f", {usd(short)} more than that" if short else ""
        )
    return {**stop, "now": {**now, "summary": f"{words}."}}


def money_stop(code: object, scope: object) -> dict[str, str] | None:
    """Which limit stopped work with ``code`` and ``scope``, who can change it, and what
    to do next; None for any other failure. Never retry a money stop as it is."""
    # A build's own codes for the same stops.
    code = {"insufficient_credit": "leanwarp_insufficient_credit"}.get(str(code), code)
    if code == "budget_exceeded" and scope == "account":
        code = "leanwarp_budget_exceeded"
    if code == "leanwarp_insufficient_credit":
        return {
            "limit": "credit",
            "changed_by": "owner",
            "next": "Keep finished results and report the stop: the account owner adds "
            "credit in the dashboard. Stopping idle workers (`leanwarp stop`) can free some. "
            "Then run only the unfinished work again.",
        }
    if code != "leanwarp_budget_exceeded":
        return None
    if scope == "account":
        return {
            "limit": "account",
            "changed_by": "owner",
            "next": "Keep finished results and report the stop: only the account owner raises "
            "the shared limit, in the dashboard. Stopping idle workers (`leanwarp stop`) can "
            "free room. Never switch keys or folders to continue.",
        }
    return {
        "limit": "workspace",
        "changed_by": "owner or agent",
        "next": "Keep finished results and run `leanwarp budget`. Raise a limit an agent set "
        "(`leanwarp budget set USD`) only within what you were given; otherwise ask whoever "
        "set it. Never switch keys or folders to continue.",
    }
