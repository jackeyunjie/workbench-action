"""Result models for the Hermass connector (H01–H05)."""

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class NavigationResult:
    """Outcome of a page navigation; a login wall is a stop, not an error."""

    requested_path: str
    url: str
    status_code: int
    reached: bool
    login_required: bool


@dataclass(frozen=True)
class ValidationResult:
    """Server-side DSL validation; red lines surface as triggered_rules."""

    passed: bool
    triggered_rules: tuple[str, ...]
    trace_id: str
    raw: Mapping[str, Any]


@dataclass(frozen=True)
class CompiledStrategy:
    """Deterministically compiled strategy draft with evidence anchors."""

    dsl: Mapping[str, Any]
    trace_id: str
    input_hash: str
    raw_validation: Mapping[str, Any] | None
