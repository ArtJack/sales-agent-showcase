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
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager

_execution_grant: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar(
    "execution_grant",
    default=None,
)


class ExecutionGrantError(RuntimeError):
    """Raised when a gated action runs without a matching execution grant."""


@contextmanager
def execution_grant(action: str, approval_id: int) -> Iterator[None]:
    """Authorize ``action`` under ``approval_id`` for the duration of this block.

    Opened by the executor once it has verified a human-approved approval row.
    Application code should not call this directly — that would be handing out
    the authority the gate exists to withhold.
    """
    token = _execution_grant.set((action, approval_id))
    try:
        yield
    finally:
        # Reset rather than clear: restores whatever grant (or none) was active
        # before, so nesting is safe and an inner action can't strip an outer one.
        _execution_grant.reset(token)


def assert_execution_grant(action: str) -> int:
    """Return the approving approval id, or raise if no grant covers ``action``.

    Called at the top of every adapter method that does something irreversible.
    The action name must match exactly: a grant for ``change_price`` will not
    authorize ``send_offer``, so one approval cannot be used to smuggle through a
    different operation.
    """
    grant = _execution_grant.get()
    if grant is None or grant[0] != action:
        raise ExecutionGrantError(
            f"{action} requires an approved approval; no execution grant is active"
        )
    return grant[1]


def current_grant() -> tuple[str, int] | None:
    """The active ``(action, approval_id)`` grant, if any. Introspection only."""
    return _execution_grant.get()
