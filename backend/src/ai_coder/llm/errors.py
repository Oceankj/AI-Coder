# Author: Ching Kao
# Student ID: 85768427
"""Safe errors exposed by the common model-call boundary."""


class LLMError(Exception):
    def __init__(self, status: int, code: str, message: str, *, metadata: dict | None = None):
        super().__init__(message)
        self.status, self.code = status, code
        self.metadata = metadata or {}

    @property
    def is_transient(self) -> bool:
        """Whether a retry of the same call could plausibly succeed.

        Rate limits (429) and timeouts (504) are transient by nature, as is
        a provider reporting itself unreachable (502 with a provider
        ``*_UNAVAILABLE`` code). Local failures are not: a missing Codex CLI
        binary (``CODEX_*_UNAVAILABLE``) cannot succeed on retry, so those
        fail immediately. Invalid replies and bad requests (other 502s, 400s)
        would fail again the same way, so they are not transient either.
        """
        return self.status in (429, 504) or (
            self.code.endswith("_UNAVAILABLE") and not self.code.startswith("CODEX_")
        )
