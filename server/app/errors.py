from fastapi import Request
from fastapi.responses import JSONResponse

class AppError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, *, retry_after: int | None = None):
        self.code, self.message, self.status = code, message, status
        self.retry_after = retry_after

async def app_error_handler(_request: Request, exc: AppError):
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
    return JSONResponse(status_code=exc.status, headers=headers,
                        content={"error": {"code": exc.code, "message": exc.message}})
