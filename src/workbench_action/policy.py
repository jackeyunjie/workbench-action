from .actions import Action, RiskLevel


class LocalPolicy:
    """Fail-closed local authorization; never calls a model."""

    def authorize(self, action: Action, workflow_grant: bool = False) -> bool:
        if action.risk <= RiskLevel.R1:
            return True
        if action.risk == RiskLevel.R2:
            return bool(workflow_grant)
        return False
