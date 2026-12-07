import hashlib
import os
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, status, Security
from fastapi.security import OAuth2PasswordBearer, APIKeyHeader, APIKeyQuery
from sqlalchemy.orm import Session

import models
from config import tenant_id_ctx
from database import get_db, set_tenant_context_for_client

load_dotenv()

MIN_JWT_SECRET_BYTES = 32


def validate_jwt_secret_key(secret: str | None) -> str:
    """Enforce a non-empty, non-placeholder HS256 secret of at least 32 bytes."""
    if not secret or not secret.strip():
        raise RuntimeError("CRITICAL SECURITY RISK: JWT_SECRET_KEY is missing or insecure in .env.")
    if secret == "super-secret-jwt-key-replace-in-prod":
        raise RuntimeError("CRITICAL SECURITY RISK: JWT_SECRET_KEY is missing or insecure in .env.")
    if len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
        raise RuntimeError(
            f"CRITICAL SECURITY RISK: JWT_SECRET_KEY must be at least {MIN_JWT_SECRET_BYTES} bytes for HS256."
        )
    return secret


# Constants
SECRET_KEY = validate_jwt_secret_key(os.getenv("JWT_SECRET_KEY"))
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # 7 Days for dashboard

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
api_key_query = APIKeyQuery(name="api_key", auto_error=False)

# Passwords
def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))

def get_password_hash(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

# Tokens
def create_access_token(data: dict, expires_delta: timedelta = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

# Dependency for Dashboard (JWT)
def get_current_client(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        client_id: str = payload.get("sub")
        if client_id is None:
            raise credentials_exception
    except jwt.PyJWTError:
        raise credentials_exception

    client = db.query(models.Client).filter(models.Client.id == int(client_id)).first()
    if client is None or not client.is_active:
        raise credentials_exception

    tenant_id_ctx.set(f"Client_{client.id}")
    set_tenant_context_for_client(db, client.id)
    return client

# Dependency for Ingestion/Webhooks (API Key)
def get_client_by_api_key(
    api_key_h: str = Security(api_key_header),
    api_key_q: str = Security(api_key_query),
    db: Session = Depends(get_db)
):
    # Reject API keys passed via query strings to prevent credential leakage in web server access logs
    if api_key_q is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API keys in URL query parameters are strictly forbidden. Pass credentials via 'X-API-Key' header.",
        )

    if not api_key_h:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-API-Key header",
        )

    raw_key = api_key_h.strip()
    hashed_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    client = db.query(models.Client).filter(
        (
            (models.Client.is_api_key_hashed.is_(True)) & (models.Client.api_key == hashed_key)
        ) | (
            (models.Client.is_api_key_hashed.is_(False)) & (models.Client.api_key == raw_key)
        )
    ).first()

    if not client or not client.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API Key",
        )

    tenant_id_ctx.set(f"Client_{client.id}")
    set_tenant_context_for_client(db, client.id)
    return client