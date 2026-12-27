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
    commit now (the least of what is available), the limit that sets it, what work can
    spend of it before the worker stops (`usable_microusd`, null when its hold is
    unknown), and all of it in words. A snapshot: it reserves nothing."""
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
    held = _held(workspace)
    # What is held for the workspace's worker is out of `least`: said beside it, it adds
    # up. A hold says no more than that: a stopped worker's lasts until its charge settles.
    beside = f", besides the {usd(held)} held for this workspace's worker" if held else ""
    if hold is None:
        usable = None
        reserve = (
            "A running worker keeps up to its next few minutes at its highest rate reserved, "
            "and stops when a limit cannot cover its last minute."
        )
    else:
        final = _final_hold(budget)
        usable = _usable(workspace, least, hold, final)
        if not held and least < hold:
            spend = (
                f"so no new worker can start: that needs {usd(hold - least)} more than is "
                "available."
            )
        else:
            who = "the worker holding it" if held else "a worker"
            spend = f"so {who} can spend at least {usd(usable)} before it stops."
        reserve = (
            f"A worker needs {usd(hold)} to start and keeps up to that much reserved while it "
            "runs (its next few minutes at its highest rate): it stops when less than "
            f"{usd(final)} is left, {spend}"
        )
    return {
        **budget,
        "available_microusd": str(least),
        "limited_by": limited_by,
        "usable_microusd": None if usable is None else str(usable),
        "summary": " ".join(
            (
                _shared(account),
                *(() if workspace is None else (_local(workspace),)),
                f"Prepaid credit: {usd(amounts['credit'])} available.",
                f"New work can commit at most {usd(least)} now, set by "
                f"{_NAMES[limited_by]}{beside}.",
                reserve,
            )
        ),
    }


def _usable(workspace: Mapping[str, Any] | None, least: int, hold: int, final: int) -> int:
    """What work can spend of ``least`` before the workspace's worker stops: it needs
    ``hold`` to start, and a running one stops when less than ``final`` is left. What a
    running worker holds already is out of every available figure, so it is added
    back. It is known only under a workspace limit (the limit less what is charged and
    available); without one nothing is added back, which is exact while no worker runs
    and less than a running worker can spend."""
    held = _held(workspace)
    if not held and least < hold:
        return 0
    return max(least + held - final, 0)


def _held(workspace: Mapping[str, Any] | None) -> int:
    """What the workspace's running worker holds, as its limit shows it: none without a
    limit, where it is not known."""
    if workspace is None or not isinstance(workspace.get("available_microusd"), str):
        return 0
    return (
        int(workspace["limit_microusd"])
        - int(workspace["charged_microusd"])
        - int(workspace["available_microusd"])
    )


def room_note(budget: Mapping[str, Any]) -> str | None:
    """A warning when ``budget``, as `summarized` returns it, leaves less than the
    worker's next hold; None otherwise, or when that hold is unknown."""
    hold, available = _hold(budget), int(budget["available_microusd"])
    if hold is None or available >= hold:
        return None
    limit = budget["limited_by"]
    usable = budget.get("usable_microusd")
    if _held(budget.get("workspace")) and usable is not None:
        # Something is held for its worker: a running one's next minutes, or a stopped
        # one's until its charge settles. What matters is what a running one has left.
        return (
            f"{usd(_held(budget.get('workspace')))} is held for this workspace's worker. "
            f"Running, it can spend {usd(int(usable))} more before it stops, when less than "
            f"{usd(_final_hold(budget))} is left; stopped, it keeps the hold until its charge "
            f"settles. Starting it again needs {usd(hold)}, and {usd(available)} is available, "
            f"set by {_NAMES[limit]}. A check stopped then keeps the files it finished. "
            f"{_RAISE[_raised_by(budget, limit)]}"
        )
    return (
        f"only {usd(available)} is available for new work, set by {_NAMES[limit]}. "
        f"Starting this workspace's worker needs {usd(hold)}; a worker already running "
        f"holds up to that already, and stops when less than {usd(_final_hold(budget))} is "
        "left. A check stopped "
        f"then keeps the files it finished. {_RAISE[_raised_by(budget, limit)]}"
    )


def _hold(budget: Mapping[str, Any]) -> int | None:
    """What the workspace's worker reserves when it starts, when the budget says."""
    hold = (budget.get("workspace") or {}).get("startup_hold_microusd")
    return int(hold) if isinstance(hold, str) else None


def _final_hold(budget: Mapping[str, Any]) -> int:
    """What the workspace's running worker needs left to keep running: its final
    lease's hold, or, from a service that names none, its whole hold. Read only when
    the startup hold is known."""
    workspace = budget["workspace"]
    return int(workspace.get("final_hold_microusd") or workspace["startup_hold_microusd"])


def _raised_by(budget: Mapping[str, Any], limit: str) -> str:
    if limit == "workspace" and budget["workspace"].get("editable_by") == "agent":
        return "agent"
    return limit


# Where a stop can free room: this workspace's own worker is already stopped, or is
# the one that needs it.
_OTHERS = "other workspaces' idle workers (`leanwarp stop` in their folders)"


_RAISE = {
    "account": "Only the account owner raises the shared limit, in the dashboard; stopping "
    f"{_OTHERS} frees room.",
    "workspace": "Only the account owner changes this workspace's limit, in the dashboard.",
    "agent": "An agent set this workspace's limit: `leanwarp budget set USD`, with a key "
    "for the whole account that can write and execute, raises it within what you were given.",
    "credit": f"The account owner adds credit in the dashboard; stopping {_OTHERS} frees some.",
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
    ``as_of``, and what the workspace's worker needs left to start and to keep running,
    when known. That is now, not when the work was refused: a worker stopped since can have
    freed room."""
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
        words += (
            f"; starting this workspace's worker needs {usd(hold)}"
            + (f", {usd(short)} more than is available" if short else "")
            + f", and a running one stops when less than {usd(_final_hold(budget))} is left"
        )
        if short and int(available):
            words += f". The {usd(int(available))} left cannot be used until {_RAISED[limit]}"
    if limit == "workspace" and source.get("editable_by") in _WORKSPACE_STOPS:
        # Who set this workspace's limit, as the budget says: the one who changes it.
        stop = {**stop, **_WORKSPACE_STOPS[source["editable_by"]]}
    return {**stop, "now": {**now, "summary": f"{words}."}}


# What lets the rest of a limit be used.
_RAISED = {
    "account": "the shared limit is raised",
    "workspace": "the workspace's limit is raised",
    "credit": "credit is added",
}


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
            f"credit in the dashboard. Stopping {_OTHERS} can free some. Then run only the "
            "unfinished work again.",
        }
    if code != "leanwarp_budget_exceeded":
        return None
    if scope == "account":
        return {
            "limit": "account",
            "changed_by": "owner",
            "next": "Keep finished results and report the stop: only the account owner raises "
            f"the shared limit, in the dashboard. Stopping {_OTHERS} can free room. Never "
            "switch keys or folders to continue.",
        }
    return {
        "limit": "workspace",
        "changed_by": "owner or agent",
        "next": "Keep finished results and run `leanwarp budget`. Raise a limit an agent set "
        "(`leanwarp budget set USD`) only within what you were given; otherwise ask whoever "
        "set it. Never switch keys or folders to continue.",
    }


# A workspace limit's stop once the budget says who set the limit.
_WORKSPACE_STOPS = {
    "owner": {
        "changed_by": "owner",
        "next": "Keep finished results and report the stop: only the account owner changes "
        "this workspace's limit, in the dashboard. Never switch keys or folders to continue.",
    },
    "agent": {
        "changed_by": "agent",
        "next": "Keep finished results. Raise this limit, which an agent set, with "
        "`leanwarp budget set USD` only within what you were given; otherwise ask whoever "
        "set it. Never switch keys or folders to continue.",
    },
}
