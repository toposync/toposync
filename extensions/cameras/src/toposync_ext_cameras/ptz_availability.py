from fastapi import HTTPException


class PtzAvailabilityError(HTTPException):
    """A device capability or source binding prevents a PTZ operation."""

    def __init__(self, status_code: int, detail: str, *, issue_code: str):
        super().__init__(status_code=status_code, detail=detail)
        self.issue_code = issue_code
