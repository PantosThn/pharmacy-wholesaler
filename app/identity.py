"""Who is calling. The auth gateway in front of this service sets two headers."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException


@dataclass(frozen=True)
class User:
    id: str
    is_planner: bool


def current_user(
    user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
    user_role: Annotated[str | None, Header(alias="X-User-Role")] = None,
) -> User:
    """Read X-User-Id and X-User-Role.

    They are optional here so that a missing header gives 401, not FastAPI's 422.
    """
    if not user_id or user_role not in ("planner", "viewer"):
        raise HTTPException(401, "Missing or unknown X-User-Id / X-User-Role headers")
    return User(id=user_id, is_planner=user_role == "planner")


CurrentUser = Annotated[User, Depends(current_user)]
