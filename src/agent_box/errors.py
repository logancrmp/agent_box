"""Errors that are the user's problem, not a traceback's."""


class AgentBoxError(Exception):
    """Base for anything we want to print as a clean one-line failure.

    `hint` is a second line suggesting what to do about it.
    """

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class NotSetUp(AgentBoxError):
    def __init__(self, detail: str = "agent_box is not set up") -> None:
        super().__init__(detail, hint="run `ab setup`")


class NameTaken(AgentBoxError):
    pass


class NoSuchEntity(AgentBoxError):
    pass


class SessionLive(AgentBoxError):
    pass


class UnsupportedSubstrate(AgentBoxError):
    pass
