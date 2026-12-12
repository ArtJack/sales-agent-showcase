"""Execution grants — the gate in front of irreversible actions.

Some actions cannot be undone by the system that took them: changing the price of
a live listing, sending an offer to a buyer, replying to a customer. An agent that
can do those on its own authority is one bad inference away from real money.

So in this architecture the agent never performs them directly. It *proposes*; a
human approves; and only then does the executor open an :func:`execution_grant`
for exactly one ``(action, approval_id)`` pair around the adapter call.

The part that matters is where the refusal lives. The adapter method itself calls
:func:`assert_execution_grant` before touching anything — not its caller. Invoked
outside the executor there is no grant, so it raises. That is what makes the gate
structural rather than a convention: you cannot get past it by finding a different
code path to the adapter, only by going through an approval.

The grant is held in a :class:`contextvars.ContextVar`, which gives it two
properties worth having:

* it is scoped to the ``with`` block and released on exit, including on exception,
  so a grant cannot outlive the action it authorized; and
* it follows the call chain within a task rather than being global, so a grant
  opened for one action never authorizes a sibling action running beside it.

A grant authorizes **one named action**. Holding a grant for ``change_price``
does nothing for ``send_offer`` — see :func:`assert_execution_grant`.

It also authorizes **only the terms the person approved**: for a price change, the
listing, the marketplace and the new price. The adapter names the values it is
about to write, and anything that differs is refused with the approved and the
attempted value side by side. That is what keeps a retry honest: an approval for
$48 that failed once stays good for $48, and a retry that would write $54 needs an
approval of its own.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class _Grant:
    action: str
    approval_id: int
    terms: Mapping[str, object]


class _NotApproved:
    """A term the approval never named. Equal to nothing, so it can never match a call."""

    def __repr__(self) -> str:
        return "nothing"


NOT_APPROVED: object = _NotApproved()

_execution_grant: contextvars.ContextVar[_Grant | None] = contextvars.ContextVar(
    "execution_grant",
    default=None,
)


class ExecutionGrantError(RuntimeError):
    """Raised when a gated action runs without a matching execution grant."""


class GrantTermsError(ExecutionGrantError):
    """A grant is open for this action, but the call asks for something not approved.

    ``differences`` maps each disagreeing term to ``(approved, attempted)``, so
    whoever reviews the refusal sees what changed without reading the approval's
    history. A term the approval never named shows as :data:`NOT_APPROVED`.
    """

    def __init__(
        self,
        action: str,
        approval_id: int,
        approved: Mapping[str, object],
        differences: Mapping[str, tuple[object, object]],
    ) -> None:
        self.action = action
        self.approval_id = approval_id
        self.differences = dict(differences)
        covers = ", ".join(f"{name}={value}" for name, value in approved.items()) or "no terms"
        changed = "; ".join(
            f"{name} approved {was}, attempted {now}"
            for name, (was, now) in self.differences.items()
        )
        super().__init__(
            f"approval #{approval_id} covers {action} with {covers}; this call differs: "
            f"{changed}. A changed value needs a fresh approval."
        )


@contextmanager
def execution_grant(
    action: str,
    approval_id: int,
    terms: Mapping[str, object] | None = None,
) -> Iterator[None]:
    """Authorize ``action`` under ``approval_id``, on ``terms``, for this block.

    Opened by the executor once it has verified a human-approved approval row, with
    the terms read from that row. Application code should not call this directly —
    that would be handing out the authority the gate exists to withhold.
    """
    grant = _Grant(action, approval_id, MappingProxyType(dict(terms or {})))
    token = _execution_grant.set(grant)
    try:
        yield
    finally:
        # Reset rather than clear: restores whatever grant (or none) was active
        # before, so nesting is safe and an inner action can't strip an outer one.
        _execution_grant.reset(token)


def assert_execution_grant(action: str, **attempted: object) -> int:
    """Return the approving approval id, or raise if no grant covers this call.

    Called at the top of every adapter method that does something irreversible,
    with the values that method is about to write. The action name must match
    exactly: a grant for ``change_price`` will not authorize ``send_offer``, so one
    approval cannot be used to smuggle through a different operation. Each value
    must equal the approved term of the same name; a term the approval never named
    matches nothing (:class:`GrantTermsError`).
    """
    grant = _execution_grant.get()
    if grant is None or grant.action != action:
        raise ExecutionGrantError(
            f"{action} requires an approved approval; no execution grant is active"
        )
    differences = {
        name: (grant.terms.get(name, NOT_APPROVED), value)
        for name, value in attempted.items()
        if grant.terms.get(name, NOT_APPROVED) != value
    }
    if differences:
        raise GrantTermsError(action, grant.approval_id, grant.terms, differences)
    return grant.approval_id


def current_grant() -> tuple[str, int] | None:
    """The active ``(action, approval_id)`` grant, if any. Introspection only."""
    grant = _execution_grant.get()
    return None if grant is None else (grant.action, grant.approval_id)
