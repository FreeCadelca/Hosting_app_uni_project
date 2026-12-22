from pydantic import BaseModel, Field, field_validator
from datetime import datetime

CLIENT_RIGHTS = {
    "orders.create",
    "orders.pay",
    "servers.read",
    "servers.control",
    "servers.reset",
}


class Credentials(BaseModel, extra="forbid"):
    email: str = Field(max_length=255, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    password: str

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if not 8 <= len(value.encode()) <= 72:
            raise ValueError("Password must contain 8 to 72 UTF-8 bytes")
        return value


class UserResponse(BaseModel):
    id: int
    email: str
    created_at: datetime
    role_id: int
    role: str
    permissions: list[str]


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class Assignment(BaseModel, extra="forbid"):
    role_id: int


class Role(BaseModel, extra="forbid"):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,39}$")
    permissions: set[str]
