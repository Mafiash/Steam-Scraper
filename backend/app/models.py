from typing import Any, Literal, Optional

from pydantic import BaseModel


class UploadResponse(BaseModel):
    file_id: str
    filename: str
    detected_format: str


class ETLAttemptLog(BaseModel):
    attempt: int
    status: Optional[str] = None
    error: Optional[str] = None
    code: Optional[str] = None


class ETLJobStatus(BaseModel):
    job_id: str
    file_id: str
    status: str
    generated_code: Optional[str] = None
    logs: list[ETLAttemptLog] = []
    result: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    current_step: Optional[str] = None
    mapping: Optional[list[dict[str, str]]] = None


class SqlQueryRequest(BaseModel):
    sql: str


class ApiKeyRequest(BaseModel):
    api_key: str


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage]


class ChatStep(BaseModel):
    tool: str
    label: str
    args: dict[str, Any] = {}
    sql: Optional[str] = None
    columns: list[str] = []
    rows: list[list[Any]] = []
    row_count: int = 0
    error: Optional[str] = None
    elapsed_ms: float = 0


class ChatResponse(BaseModel):
    reply: str
    steps: list[ChatStep] = []
    model: str
