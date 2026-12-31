from typing import Annotated

from pydantic import StringConstraints

from app.core.errors import APIResponse, ErrorDetail

# A person's reason or note for the record. It is stripped before its length is checked, so
# "   " is refused here rather than by a database check inside a workflow, where it would be
# retried for ever (review S1-01, S1-02). 500 is the audit ledger's reason column.
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]
OptionalReason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None

__all__ = ["APIResponse", "ErrorDetail", "OptionalReason", "Reason"]
