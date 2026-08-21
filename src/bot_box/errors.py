"""Errors that are the user's problem, not a traceback's."""


class BotBoxError(Exception):
    """Base for anything we want to print as a clean one-line failure.

    `hint` is a second line suggesting what to do about it.
    """

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class NotSetUp(BotBoxError):
    def __init__(self, detail: str = "bot_box is not set up") -> None:
        super().__init__(detail, hint="run `bb setup`")


class NameTaken(BotBoxError):
    pass


class NoSuchEntity(BotBoxError):
    pass


class SessionLive(BotBoxError):
    pass


class UnsupportedSubstrate(BotBoxError):
    pass
