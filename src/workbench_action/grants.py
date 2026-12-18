"""Deterministic workflow authorization for the execution kernel.

Grants bind a run to a workflow, a connector version, a run_id and an
input hash, and expire at a fixed timestamp. PolicyEngine is fail-closed
and never calls a model.
"""

from dataclasses import dataclass
from datetime import datetime, timezone

from .actions import Action, RiskLevel

CODE_OK = "OK"
CODE_WORKFLOW_GRANT = "ERR_WORKFLOW_GRANT"
CODE_FORBIDDEN = "ERR_FORBIDDEN"


@dataclass(frozen=True)
class WorkflowGrant:
    workflow_id: str
    connector_version: str
    run_id: str
    input_hash: str
    expires_at: datetime


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    code: str
    requires_human: bool


class PolicyEngine:
    """Fail-closed authorization for Hermass connector workflows.

    R0/R1 are allowed without a grant. R2 requires a fully matching,
    unexpired WorkflowGrant. R3/R4 are always denied.
    """

    def __init__(self, workflow_id: str | None = None,
                 connector_version: str | None = None):
        self._workflow_id = workflow_id
        self._connector_version = connector_version

    def authorize(self, action: Action, grant: WorkflowGrant | None = None,
                  now: datetime | None = None) -> PolicyDecision:
        if action.risk <= RiskLevel.R1:
            return PolicyDecision(True, CODE_OK, False)
        if action.risk >= RiskLevel.R3:
            # R3 may be taken over by a human; R4 is a hard deny.
            return PolicyDecision(False, CODE_FORBIDDEN,
                                  action.risk == RiskLevel.R3)
        if self._grant_matches(action, grant, now):
            return PolicyDecision(True, CODE_OK, False)
        return PolicyDecision(False, CODE_WORKFLOW_GRANT, True)

    def _grant_matches(self, action: Action, grant: WorkflowGrant | None,
                       now: datetime | None) -> bool:
        if grant is None:
            return False
        if self._workflow_id is not None \
                and grant.workflow_id != self._workflow_id:
            return False
        if self._connector_version is not None \
                and grant.connector_version != self._connector_version:
            return False
        if grant.run_id != action.run_id:
            return False
        if grant.input_hash != action.input_hash:
            return False
        expires_at = grant.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if now is None:
            now = datetime.now(timezone.utc)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return expires_at > now
