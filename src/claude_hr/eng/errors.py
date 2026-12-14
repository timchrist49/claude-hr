"""One exception type for everything the engineering workflow refuses to do, with a hint for the person or the model."""

from __future__ import annotations


class EngError(ValueError):
    """A refusal with a reason a person can act on. `claude-hr-ctl eng` prints it as `eng: <message>` and exits 2.

    `code` is a short machine-readable tag (tests match on it, hooks never show it); `hint` is the next thing to try.
    """

    def __init__(self, message: str, *, code: str = "error", hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.hint = hint

    def __str__(self) -> str:
        base = super().__str__()
        return f"{base} ({self.hint})" if self.hint else base
