class BuilderError(RuntimeError):
    """Expected, user-actionable builder failure."""


class ValidationError(BuilderError):
    pass


class ConflictError(BuilderError):
    pass


class SafetyError(BuilderError):
    pass
