"""Typed, machine-readable errors. The engine fails closed: it never returns a guess."""

from __future__ import annotations

from typing import Any


class BondCertError(Exception):
    """Base class. `code` is stable and machine readable; `message` is for humans."""

    code = "BONDCERT_ERROR"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


class ValidationError(BondCertError):
    code = "INVALID_INPUT"


class ScheduleError(BondCertError):
    code = "INVALID_SCHEDULE"


class SolverError(BondCertError):
    code = "SOLVER_FAILURE"


class CertificationError(BondCertError):
    code = "CERTIFICATION_FAILURE"


class DeadlineError(BondCertError):
    code = "DEADLINE_EXCEEDED"
