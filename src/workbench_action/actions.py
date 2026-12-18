from dataclasses import dataclass
from enum import IntEnum

from .errors import ActionValidationError

MAX_BATCH_LINES = 32


class RiskLevel(IntEnum):
    R0 = 0
    R1 = 1
    R2 = 2
    R3 = 3
    R4 = 4


@dataclass(frozen=True)
class Action:
    lines: tuple[str, ...]
    risk: RiskLevel
    run_id: str
    input_hash: str

    def __post_init__(self):
        if not self.run_id:
            raise ActionValidationError("run_id is required")
        if not self.input_hash:
            raise ActionValidationError("input_hash is required")
        lines = tuple(str(line).strip() for line in self.lines)
        if not lines:
            raise ActionValidationError("batch requires at least one line")
        if len(lines) > MAX_BATCH_LINES:
            raise ActionValidationError(
                f"batch exceeds {MAX_BATCH_LINES} lines"
            )
        for line in lines:
            if not line:
                raise ActionValidationError("batch contains an empty line")
            if "\n" in line or "\r" in line:
                raise ActionValidationError("line contains a line break")
        object.__setattr__(self, "lines", lines)
