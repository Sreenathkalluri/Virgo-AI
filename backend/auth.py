import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field, SecretStr
from pwdlib import PasswordHash
from psycopg.errors import UniqueViolation


password_hasher = PasswordHash.recommended()
dummy_hash = password_hasher.hash(secrets.token_urlsafe(32))

COOKIE_NAME = "hotel_session"
SESSION_SECONDS = 8 * 60 * 60

# False for local HTTP; enable for HTTPS deployment.
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"


class Credentials(BaseModel):
    email: EmailStr
    password: SecretStr = Field(min_length=15, max_length=128)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def build_auth(connect, *, session_connect=None):
    open_session_connection = session_connect or connect
    def check_origin(request: Request):
        """Reject browser writes from unexpected origins."""
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            return

        origin = request.headers.get("origin")
        allowed = {str(request.base_url).rstrip("/")}

        frontend = os.getenv("FRONTEND_ORIGIN")
        if frontend:
            allowed.add(frontend.rstrip("/"))

        if (origin and origin not in allowed) or (
            not origin and request.headers.get("sec-fetch-site") == "cross-site"
        ):
            raise HTTPException(403, "Request origin is not allowed.")

    router = APIRouter(
        prefix="/auth",
        tags=["Authentication"],
        dependencies=[Depends(check_origin)],
    )

    def current_user(request: Request):
        check_origin(request)

        token = request.cookies.get(COOKIE_NAME)
        if not token:
            raise HTTPException(401, "Please log in.")

        with open_session_connection() as connection:
            user = connection.execute(
                """
                SELECT u.id, u.email
                FROM app_sessions s
                JOIN app_users u ON u.id = s.user_id
                JOIN approved_emails a ON a.email = u.email AND a.is_approved = TRUE
                WHERE s.token_hash = %s
                  AND s.expires_at > NOW()
                  AND u.is_active = TRUE
                """,
                (hash_token(token),),
            ).fetchone()

        if user is None:
            raise HTTPException(401, "Session expired or invalid.")

        return user

    @router.post("/signup", status_code=201)
    def signup(body: Credentials):
        # Consistent case-insensitive account lookup for this application.
        email = str(body.email).strip().lower()
        password_hash = password_hasher.hash(body.password.get_secret_value())

        try:
            with connect() as connection:
                user = connection.execute(
                    """
                    INSERT INTO app_users (email, password_hash)
                    SELECT %s, %s
                    WHERE EXISTS (
                        SELECT 1 FROM approved_emails
                        WHERE email = %s AND is_approved = TRUE
                    )
                    RETURNING id, email
                    """,
                    (email, password_hash, email),
                ).fetchone()
        except UniqueViolation:
            raise HTTPException(
                409, "An account already exists for this email."
            ) from None

        if user is None:
            raise HTTPException(403, "Signup is unavailable for this email. Contact the administrator.")

        return {
            "message": "Account created. Please log in.",
            "user": user,
        }

    @router.post("/login")
    def login(body: Credentials, request: Request, response: Response):
        email = str(body.email).strip().lower()

        with connect() as connection:
            user = connection.execute(
                """
                SELECT u.id, u.email, u.password_hash, u.is_active
                FROM app_users u
                JOIN approved_emails a ON a.email = u.email AND a.is_approved = TRUE
                WHERE u.email = %s
                """,
                (email,),
            ).fetchone()

        # Verify a dummy hash for unknown accounts as well.
        stored_hash = user["password_hash"] if user else dummy_hash
        valid_password = password_hasher.verify(
            body.password.get_secret_value(), stored_hash
        )

        if not user or not valid_password or not user["is_active"]:
            raise HTTPException(401, "Invalid email or password.")

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=SESSION_SECONDS
        )

        with connect() as connection:
            # Replace this browser's previous session.
            previous = request.cookies.get(COOKIE_NAME)
            if previous:
                connection.execute(
                    "DELETE FROM app_sessions WHERE token_hash = %s",
                    (hash_token(previous),),
                )

            session = connection.execute(
                """
                INSERT INTO app_sessions
                    (token_hash, user_id, expires_at)
                SELECT %s, u.id, %s
                FROM app_users u
                JOIN approved_emails a ON a.email = u.email AND a.is_approved = TRUE
                WHERE u.id = %s AND u.is_active = TRUE
                RETURNING user_id
                """,
                (hash_token(token), expires_at, user["id"]),
            ).fetchone()
            if session is None:
                raise HTTPException(401, "Invalid email or password.")

        response.set_cookie(
            key=COOKIE_NAME,
            value=token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=COOKIE_SECURE,
            samesite="lax",
            path="/",
        )

        return {
            "message": "Login successful.",
            "user": {"id": user["id"], "email": user["email"]},
        }

    @router.get("/me")
    def me(user=Depends(current_user)):
        return {"user": user}

    @router.get("/session")
    def session_status(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        try:
            user = current_user(request)
        except HTTPException as exc:
            if exc.status_code != 401:
                raise
            user = None
        return {"user": user}

    @router.post("/logout")
    def logout(request: Request, response: Response):
        token = request.cookies.get(COOKIE_NAME)

        if token:
            with connect() as connection:
                connection.execute(
                    "DELETE FROM app_sessions WHERE token_hash = %s",
                    (hash_token(token),),
                )

        response.delete_cookie(
            key=COOKIE_NAME,
            path="/",
            secure=COOKIE_SECURE,
            httponly=True,
            samesite="lax",
        )

        return {"message": "Logged out."}

    return router, current_user
