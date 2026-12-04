"""Errors that agent handlers can report to the shared queue."""

import re


class RecoverableJobError(Exception):
    """Stop one job with a stable diagnostic code and an optional safe retry."""

    def __init__(self, code: str, *, retryable: bool = False):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            raise ValueError("Expected a stable, lowercase job error code")
        super().__init__(code)
        self.code = code
        self.retryable = retryable
