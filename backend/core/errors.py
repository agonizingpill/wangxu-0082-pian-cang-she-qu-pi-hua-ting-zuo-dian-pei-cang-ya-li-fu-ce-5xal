from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg.errors import ForeignKeyViolation, UniqueViolation


class DomainError(Exception):
    def __init__(self, status: int, detail: str, *, code: str | None = None, details: dict | None = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code
        self.details = details


async def domain_error(_request: Request, exc: DomainError):
    content: dict = {"detail": exc.detail}
    if exc.code is not None:
        content["code"] = exc.code
    if exc.details is not None:
        content["details"] = exc.details
    return JSONResponse(status_code=exc.status, content=jsonable_encoder(content))


async def write_conflict(_request: Request, exc: Exception):
    detail = "A referenced record changed" if isinstance(exc, ForeignKeyViolation) else "Record already exists"
    return JSONResponse(status_code=409, content={"detail": detail})


def install(app):
    app.add_exception_handler(DomainError, domain_error)
    app.add_exception_handler(ForeignKeyViolation, write_conflict)
    app.add_exception_handler(UniqueViolation, write_conflict)
