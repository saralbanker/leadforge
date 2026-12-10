"""Fail-closed quarantine guards for unsafe legacy execution paths (V2 Recovery P0-4)."""

from typing import NoReturn


class QuarantinedExecutionPathError(RuntimeError):
    """Raised when a quarantined legacy outbound, server, daemon, or script path is invoked."""


def raise_quarantined(entrypoint: str, detail: str = "") -> NoReturn:
    """Fail closed with QuarantinedExecutionPathError."""
    suffix = f" ({detail})" if detail else ""
    raise QuarantinedExecutionPathError(
        f"Execution path '{entrypoint}' is quarantined by LeadForge V2 recovery (P0-4){suffix}."
    )
