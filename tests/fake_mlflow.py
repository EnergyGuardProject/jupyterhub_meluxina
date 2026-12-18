"""
A fake MLflow for testing mlflow_team_tokens.py. TEST ONLY.

It answers the three mlflow-oidc-auth calls the service makes, the way the
production server (mlflow-oidc-auth before v8, no named tokens) does, and
keeps everything in memory (a restart forgets everything):

    POST   /api/2.0/mlflow/users                    create an account
    PATCH  /api/2.0/mlflow/users/access-token       set the account's token
    DELETE /api/2.0/mlflow/users                    delete an account

An account has one token: a new one replaces the old one, which then stops
working.

Two extra pages help you check the results:

    GET /fake/state   every account and how many tokens it has (0 or 1, no tokens shown)
    GET /fake/check   log in with a team's username and token; 200 if it works

Only the admin account (FAKE_ADMIN_USERNAME / FAKE_ADMIN_TOKEN) may use the
three MLflow calls, like the key-maker account on the real server.

Run: uvicorn fake_mlflow:app --host 0.0.0.0 --port 5000
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Body, Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

ADMIN_USERNAME = os.environ.get("FAKE_ADMIN_USERNAME", "key-maker")
ADMIN_TOKEN = os.environ.get("FAKE_ADMIN_TOKEN", "key-maker-test-token")

# username -> {"display_name", "is_service_account", "tokens": {"default": {"token", "expires_at"}}}
USERS: dict[str, dict] = {}

app = FastAPI(title="Fake MLflow (test only)")
basic = HTTPBasic()


def _admin(creds: HTTPBasicCredentials = Depends(basic)) -> None:
    ok = secrets.compare_digest(creds.username, ADMIN_USERNAME) and secrets.compare_digest(
        creds.password, ADMIN_TOKEN
    )
    if not ok:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin only")


@app.post("/api/2.0/mlflow/users", status_code=201, dependencies=[Depends(_admin)])
def create_user(body: dict = Body(...)) -> dict:
    username = body.get("username")
    if not username or not body.get("display_name"):
        raise HTTPException(400, "username and display_name are required")
    if username in USERS:
        raise HTTPException(409, f"User {username} already exists")
    USERS[username] = {
        "display_name": body["display_name"],
        "is_service_account": bool(body.get("is_service_account")),
        "tokens": {},
    }
    return {"message": f"User {username} has been created"}


@app.patch("/api/2.0/mlflow/users/access-token", dependencies=[Depends(_admin)])
def set_access_token(body: dict = Body(...)) -> dict:
    # The real server also lets a user set their own token without "username";
    # the service always names the account, as the admin.
    username, expiration = body.get("username"), body.get("expiration")
    user = USERS.get(username)
    if user is None:
        raise HTTPException(404, f"User {username} not found")
    if not expiration:
        raise HTTPException(400, "expiration is required")
    expires_at = datetime.fromisoformat(expiration.replace("Z", "+00:00"))
    if expires_at - datetime.now(timezone.utc) > timedelta(days=366):
        raise HTTPException(400, "Expiration date must be less than 1 year in the future")
    token = secrets.token_urlsafe(24)
    user["tokens"] = {"default": {"token": token, "expires_at": expires_at.isoformat()}}  # replaces the old one
    return {"token": token, "message": f"Token for {username} has been created"}


@app.delete("/api/2.0/mlflow/users", dependencies=[Depends(_admin)])
def delete_user(body: dict = Body(...)) -> dict:
    if USERS.pop(body.get("username"), None) is None:
        raise HTTPException(404, "User not found")
    return {"message": "User deleted"}


@app.get("/fake/state")
def state() -> dict:
    return {
        username: {
            "display_name": u["display_name"],
            "is_service_account": u["is_service_account"],
            "tokens": sorted(u["tokens"]),
        }
        for username, u in USERS.items()
    }


@app.get("/fake/check")
def check(creds: HTTPBasicCredentials = Depends(basic)) -> dict:
    user = USERS.get(creds.username)
    if user and any(secrets.compare_digest(t["token"], creds.password) for t in user["tokens"].values()):
        return {"result": f"Token works: logged in as {creds.username}"}
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong username or token", {"WWW-Authenticate": "Basic"})
