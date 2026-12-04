"""Dedicated history data-plane task entrypoint.

The broker payload is only a command id. Durable HistoryBuild state and the
worker authority decide whether a mutation may begin; a repeated delivery
never takes over an already-running build.
"""

from .history_runtime import run_history


def run(command_id):
    """Run one prepared history intent and return its durable terminal state."""
    if not isinstance(command_id, str) or not command_id:
        raise ValueError("history_command_id_required")
    return run_history(command_id)
