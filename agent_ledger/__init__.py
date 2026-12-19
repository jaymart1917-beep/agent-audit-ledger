"""agent-audit-ledger: tamper-evident, append-only audit ledger for AI agents.

Python agents:

    import agent_ledger as ledger
    with ledger.session(agent="my-agent"):
        ledger.record("tool_call", {"tool": "search", "input": {"q": "..."}, "status": "ok"})
"""

__version__ = "0.1.0"

from .canonical import GENESIS  # noqa: E402
from .store import Entry, Ledger  # noqa: E402

_WRAPPER = {"session", "current", "record", "record_tool", "record_file_write", "record_command",
            "record_http", "record_llm_call", "traced_chat", "trace_llm"}

__all__ = ["GENESIS", "Entry", "Ledger", "__version__", *sorted(_WRAPPER)]


def __getattr__(name):
    # Lazy, so the Claude Code hook (which imports this package) doesn't pay
    # for the wrapper's imports on every event.
    if name in _WRAPPER:
        from . import wrapper
        return getattr(wrapper, name)
    raise AttributeError(f"module 'agent_ledger' has no attribute {name!r}")
