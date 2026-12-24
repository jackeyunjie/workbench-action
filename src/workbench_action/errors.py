class WorkbenchActionError(Exception):
    """Base class for execution-kernel errors.

    Messages carry a stable machine code only; they must never contain
    screen captures, form bodies or other sensitive content.
    """

    code = "ERR_WORKBENCH_ACTION"

    def __init__(self, detail: str = ""):
        message = self.code if not detail else f"{self.code}: {detail}"
        super().__init__(message)


class ActionValidationError(WorkbenchActionError):
    """Raised when an Action fails structural validation."""

    code = "ERR_ACTION_VALIDATION"


class ScreenLockedError(WorkbenchActionError):
    """Raised when the screen is locked or shows lock-screen thumbnails."""

    code = "ERR_SCREEN_LOCKED"


class FrameGeometryChangedError(WorkbenchActionError):
    """Raised when the capture frame no longer matches the expected size."""

    code = "ERR_FRAME_GEOMETRY_CHANGED"


class StaleTargetError(WorkbenchActionError):
    """Raised when the observed target no longer matches the action."""

    code = "ERR_STALE_TARGET"


class DuplicateRunError(WorkbenchActionError):
    """Raised when a run_id or terminal event is recorded more than once."""

    code = "ERR_DUPLICATE_RUN"


class UIActionGuardError(WorkbenchActionError):
    """Raised when pre-dispatch UI target precheck fails closed."""

    code = "ERR_UI_ACTION_GUARD"


class HumanTakeoverActiveError(WorkbenchActionError):
    """Raised when human keyboard/mouse input stays active past the defer budget."""

    code = "ERR_HUMAN_TAKEOVER_ACTIVE"
