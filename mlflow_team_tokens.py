"""
MLflow team tokens service for the MeluXina JupyterHub.

Every EnergyGuard team gets one MLflow service account and one MLflow
access token. The token is encrypted with Fernet and stored in a
Kubernetes Secret, one Secret per team. Users' own MLflow tokens are
never created or rotated here, so the on-premises EnergyGuard JupyterHub
keeps working.

Who calls what
    Dashboard     POST   /teams                     a team was created
                  PUT    /teams/{team_name}         a team was renamed
                  DELETE /teams/{team_name}         a team was deleted
    MeluXina hub  GET    /teams/{team_name}/token   a user of that team starts a server
                  POST   /teams/{team_name}/token   GET said 404: the team has no account yet
    Anyone        GET    /health

Every call except /health needs an X-API-Key header. The dashboard and
the hub have different keys, so only the hub can read tokens.

MLflow calls (mlflow-oidc-auth), made as the "key maker" admin account
    POST   /api/2.0/mlflow/users                    create the team account
    PATCH  /api/2.0/mlflow/users/access-token       set the account's token
    DELETE /api/2.0/mlflow/users                    delete the team account

Accounts the hub creates
    A MeluXina team may have no account: it was made before this service
    existed, or the dashboard's POST /teams failed. Then the hub's GET gets
    404, and the hub asks for one with POST /teams/{team_name}/token. That
    account is like any other (random name, one Secret, one token), with
    created_by "hub" in its Secret. Three rules keep it from clashing with
    the dashboard's own calls:
    - The dashboard's POST /teams for such a team keeps that account and
      marks it created_by "dashboard". A team never gets two accounts.
    - A rename onto a name whose account the hub made (a user started a
      server between the rename in the dashboard and its PUT) keeps the
      team's own account, as every rename does, and deletes the hub's new
      one. Onto a name the dashboard made, it is refused (409), as before.
    - For RECREATE_GRACE_SECONDS after the dashboard deletes a team, or
      renames it away, the hub cannot create an account under that old
      name (409), so a request still in flight leaves no account behind.
      The dashboard's own POST /teams may, at any time.
    Changes to one team (create, rename, delete, renewal) run one at a time.

Tokens expire (mlflow-oidc-auth allows at most 366 days). When the hub
asks for a token that expires within RENEW_BEFORE_DAYS, a new one is
created and stored. An account has ONE token (production's mlflow-oidc-auth
has no named tokens): the new one replaces the old one at once, so a job
that is running at that moment loses MLflow access until it restarts.
Renewals of one team are therefore done one at a time (a lock per team),
and the service runs as a single pod (the locks live in the pod).

Environment variables
    MLFLOW_TRACKING_URI      MLflow base URL, e.g. https://mlflow.energy-guard.eu
    MLFLOW_ADMIN_USERNAME    key-maker account username   (from a Secret)
    MLFLOW_ADMIN_TOKEN       key-maker account token      (from a Secret)
    FERNET_KEY               encryption key               (from a separate Secret)
    DASHBOARD_API_KEY        key the dashboard sends      (from a Secret)
    HUB_API_KEY              key the MeluXina hub sends   (from a Secret)
    K8S_NAMESPACE            optional, defaults to the pod's own namespace
    TOKEN_LIFETIME_DAYS      optional, default 365, at most 366
    RENEW_BEFORE_DAYS        optional, default 30
    ENABLE_DOCS              optional, "true" turns on the /docs test page; default off
    ACCOUNT_PREFIX           optional, start of MLflow account names; default "meluxina-team-"
    RECREATE_GRACE_SECONDS   optional, default 600: how long after the dashboard deletes or
                             renames a team the hub may not create an account under the old name

Requirements: fastapi, uvicorn, requests, cryptography, kubernetes
Run:          uvicorn mlflow_team_tokens:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, FastAPI, HTTPException, Path, Response, Security, status
from fastapi.security import APIKeyHeader
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from pydantic import BaseModel, Field

log = logging.getLogger("mlflow_team_tokens")
logging.basicConfig(level=logging.INFO)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable {name}")
    return value


MLFLOW_URL = _required_env("MLFLOW_TRACKING_URI").rstrip("/")
MLFLOW_ADMIN_USERNAME = _required_env("MLFLOW_ADMIN_USERNAME")
MLFLOW_ADMIN_TOKEN = _required_env("MLFLOW_ADMIN_TOKEN")
DASHBOARD_API_KEY = _required_env("DASHBOARD_API_KEY")
HUB_API_KEY = _required_env("HUB_API_KEY")
FERNET = Fernet(_required_env("FERNET_KEY").encode())

TOKEN_LIFETIME_DAYS = min(int(os.environ.get("TOKEN_LIFETIME_DAYS", "365")), 366)
RENEW_BEFORE_DAYS = int(os.environ.get("RENEW_BEFORE_DAYS", "30"))
RECREATE_GRACE_SECONDS = int(os.environ.get("RECREATE_GRACE_SECONDS", "600"))
# The /docs, /redoc and /openapi.json pages are for testing. Off unless asked for.
ENABLE_DOCS = os.environ.get("ENABLE_DOCS", "false").strip().lower() == "true"

SECRET_PREFIX = "mlflow-team-"
# Start of every MLflow account name this service creates. Stage sets its own
# (e.g. "meluxina-stage-team-") so its accounts are easy to find and remove.
ACCOUNT_PREFIX = os.environ.get("ACCOUNT_PREFIX", "meluxina-team-")
SECRET_LABELS = {"app.kubernetes.io/name": "mlflow-team-tokens"}
HTTP_TIMEOUT = 30


def _namespace() -> str:
    ns = os.environ.get("K8S_NAMESPACE", "").strip()
    if ns:
        return ns
    try:
        with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace") as f:
            return f.read().strip()
    except OSError:
        return "default"


NAMESPACE = _namespace()


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------

def _readable(team_name: str) -> str:
    """"Solar Lab" -> "solar-lab": only characters Kubernetes and MLflow accept."""
    readable = re.sub(r"[^a-z0-9]+", "-", team_name.lower()).strip("-")[:40].strip("-")
    return readable or "team"


def _secret_name(team_name: str) -> str:
    """"Solar Lab" -> "mlflow-team-solar-lab-1a2b3c4d".

    The same team name always gives the same Secret name, so the Secret can be
    found from the name alone. The short hash of the exact name keeps names
    that look alike ("Solar Lab", "solar-lab") apart.
    """
    digest = hashlib.sha256(team_name.encode()).hexdigest()[:8]
    return f"{SECRET_PREFIX}{_readable(team_name)}-{digest}"


def _new_account_name(team_name: str) -> str:
    """"Solar Lab" -> "meluxina-team-solar-lab-7f3a9c01".

    Called once, when the team is created; the result is stored in the Secret
    and never changes, even when the team is renamed. The random part makes
    every account unique, so a new team that reuses an old team's name never
    gets the old team's account.
    """
    return f"{ACCOUNT_PREFIX}{_readable(team_name)}-{secrets.token_hex(4)}"


# --------------------------------------------------------------------------
# MLflow (as the key-maker account)
# --------------------------------------------------------------------------

def _mlflow(method: str, path: str, **kwargs) -> requests.Response:
    try:
        return requests.request(
            method,
            f"{MLFLOW_URL}{path}",
            auth=(MLFLOW_ADMIN_USERNAME, MLFLOW_ADMIN_TOKEN),
            timeout=HTTP_TIMEOUT,
            **kwargs,
        )
    except requests.RequestException as exc:
        log.error("MLflow %s %s failed: %s", method, path, exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "MLflow is not reachable") from exc


def _mlflow_error(action: str, resp: requests.Response) -> HTTPException:
    # The response body never contains a token here, but keep it short.
    log.error("MLflow %s failed: %s %s", action, resp.status_code, resp.text[:300])
    return HTTPException(status.HTTP_502_BAD_GATEWAY, f"MLflow could not {action} ({resp.status_code})")


def _create_account(username: str, team_name: str) -> None:
    """Create the team's service account.

    An account that already exists is never reused: it could belong to
    another team. Account names are random, so this should never happen.
    """
    resp = _mlflow(
        "POST",
        "/api/2.0/mlflow/users",
        json={
            "username": username,
            "display_name": f"MeluXina team {team_name}",
            "is_admin": False,
            "is_service_account": True,
        },
    )
    if not resp.ok:
        raise _mlflow_error("create the service account", resp)


def _create_token(username: str) -> tuple[str, str]:
    """Give the account a new token. Returns (token, expires_at).

    PATCH /users/access-token exists in every mlflow-oidc-auth version; the
    named-token call (POST /users/{username}/tokens) only from v8, and the
    production server answers it with 404. As an admin, the key maker may
    set the token of another account by naming it in "username".

    The new token REPLACES the account's previous one at once.
    """
    expiration = (datetime.now(timezone.utc) + timedelta(days=TOKEN_LIFETIME_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    resp = _mlflow(
        "PATCH",
        "/api/2.0/mlflow/users/access-token",
        json={"username": username, "expiration": expiration},
    )
    if not resp.ok:
        raise _mlflow_error("create a token", resp)
    body = resp.json()
    return body["token"], body.get("expires_at") or expiration


def _delete_account(username: str) -> None:
    """Delete the account and, with it, all of its tokens."""
    resp = _mlflow("DELETE", "/api/2.0/mlflow/users", json={"username": username})
    if not resp.ok and resp.status_code != 404:
        raise _mlflow_error("delete the service account", resp)


# --------------------------------------------------------------------------
# Kubernetes Secrets
# --------------------------------------------------------------------------

_core_api: client.CoreV1Api | None = None


def _k8s() -> client.CoreV1Api:
    global _core_api
    if _core_api is None:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()  # running on a laptop, for testing
        _core_api = client.CoreV1Api()
    return _core_api


def _read_secret(name: str) -> client.V1Secret | None:
    try:
        return _k8s().read_namespaced_secret(name, NAMESPACE)
    except ApiException as exc:
        if exc.status == 404:
            return None
        raise


def _fields(secret: client.V1Secret) -> dict[str, str]:
    return {k: base64.b64decode(v).decode() for k, v in (secret.data or {}).items()}


def _secret_body(name: str, fields: dict[str, str], resource_version: str | None = None) -> client.V1Secret:
    return client.V1Secret(
        metadata=client.V1ObjectMeta(name=name, labels=SECRET_LABELS, resource_version=resource_version),
        type="Opaque",
        data={k: base64.b64encode(v.encode()).decode() for k, v in fields.items()},
    )


def _new_fields(team_name: str, username: str, token: str, expires_at: str, created_by: str) -> dict[str, str]:
    return {
        "team_name": team_name,
        "mlflow_username": username,
        "token_encrypted": FERNET.encrypt(token.encode()).decode(),
        "expires_at": expires_at,
        # "dashboard" or "hub". Secrets from before this field count as "dashboard".
        "created_by": created_by,
    }


def _created_by(fields: dict[str, str]) -> str:
    return fields.get("created_by", "dashboard")


def _decrypt(fields: dict[str, str]) -> str:
    try:
        return FERNET.decrypt(fields["token_encrypted"].encode()).decode()
    except (InvalidToken, KeyError) as exc:
        log.error("Stored token for team %r cannot be decrypted", fields.get("team_name"))
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Stored token is unreadable") from exc


def _expires_soon(expires_at: str) -> bool:
    try:
        expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry - datetime.now(timezone.utc) < timedelta(days=RENEW_BEFORE_DAYS)


# --------------------------------------------------------------------------
# One change at a time per team, and names the dashboard just gave up
# --------------------------------------------------------------------------

_team_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)


@contextlib.contextmanager
def _locked(*secret_names: str):
    """Hold the locks of these teams (by Secret name) for one change.

    Creating, renaming, deleting and renewing never overlap for one team.
    The locks are in this pod, which is why the service runs as one pod.
    They are always taken in the same order, so two renames can never wait
    for each other.
    """
    with contextlib.ExitStack() as stack:
        for name in sorted(set(secret_names)):
            stack.enter_context(_team_locks[name])
        yield


# Secret name -> when the dashboard deleted that team or renamed it away.
# Kept in memory: a restart forgets them, which matters only for a request
# that was in flight during the restart.
_gone: dict[str, float] = {}


def _mark_gone(secret_name: str) -> None:
    now = time.monotonic()
    for name, when in list(_gone.items()):
        if now - when >= RECREATE_GRACE_SECONDS:
            del _gone[name]
    _gone[secret_name] = now


def _gone_recently(secret_name: str) -> bool:
    when = _gone.get(secret_name)
    return when is not None and time.monotonic() - when < RECREATE_GRACE_SECONDS


# --------------------------------------------------------------------------
# API keys
# --------------------------------------------------------------------------

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _api_key(expected: str):
    def check(x_api_key: str | None = Security(_api_key_header)) -> None:
        if not x_api_key or not hmac.compare_digest(x_api_key.encode(), expected.encode()):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing X-API-Key")
    return check


dashboard_only = Depends(_api_key(DASHBOARD_API_KEY))
hub_only = Depends(_api_key(HUB_API_KEY))


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

class TeamCreate(BaseModel):
    team_name: str = Field(min_length=1, max_length=200)


class TeamRename(BaseModel):
    new_team_name: str = Field(min_length=1, max_length=200)


class TeamInfo(BaseModel):
    team_name: str
    mlflow_username: str


class TeamToken(BaseModel):
    team_name: str
    mlflow_tracking_uri: str
    mlflow_username: str
    mlflow_token: str
    expires_at: str


app = FastAPI(
    title="MLflow team tokens",
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/teams", response_model=TeamInfo, status_code=status.HTTP_201_CREATED, dependencies=[dashboard_only])
def create_team(body: TeamCreate, response: Response) -> TeamInfo:
    """Create the team's MLflow service account and token. Safe to call twice."""
    team_name = body.team_name
    secret_name = _secret_name(team_name)
    with _locked(secret_name):
        # The dashboard made this team on purpose: the hub may create its
        # account again, even if a team of that name was just deleted.
        _gone.pop(secret_name, None)
        secret, created = _ensure_team(team_name, "dashboard")
        fields = _fields(secret)
        if not created and _created_by(fields) == "hub":
            # The hub created it first: it becomes the dashboard's team, and
            # keeps its account and token.
            fields["created_by"] = "dashboard"
            _k8s().replace_namespaced_secret(
                secret_name, NAMESPACE, _secret_body(secret_name, fields, secret.metadata.resource_version)
            )
            log.info("Team %r, created by the hub, is now registered by the dashboard", team_name)
    if not created:
        # Never a second account or token for a team that already has one.
        response.status_code = status.HTTP_200_OK
    return TeamInfo(team_name=team_name, mlflow_username=fields["mlflow_username"])


def _ensure_team(team_name: str, created_by: str) -> tuple[client.V1Secret, bool]:
    """Return (the team's Secret, whether it was created now).

    Creates the MLflow account, its token and the Secret if the team has no
    Secret. Call only while holding the team's lock.
    """
    secret_name = _secret_name(team_name)
    existing = _read_secret(secret_name)
    if existing is not None:
        return existing, False

    username = _new_account_name(team_name)
    _create_account(username, team_name)
    try:
        token, expires_at = _create_token(username)
        secret = _k8s().create_namespaced_secret(
            NAMESPACE, _secret_body(secret_name, _new_fields(team_name, username, token, expires_at, created_by))
        )
    except Exception as exc:
        # Something failed after the account was created: remove it, so no
        # unused account is left behind.
        try:
            _delete_account(username)
        except HTTPException:
            log.error("Could not remove unused MLflow account %s; delete it by hand", username)
        if isinstance(exc, ApiException) and exc.status == 409:
            # Another call for the same team saved its Secret first. Keep that one.
            winner = _read_secret(secret_name)
            if winner is not None:
                return winner, False
        raise

    log.info("Created MLflow service account %s for team %r (asked by the %s)", username, team_name, created_by)
    return secret, True


@app.put("/teams/{team_name}", response_model=TeamInfo, dependencies=[dashboard_only])
def rename_team(team_name: str, body: TeamRename) -> TeamInfo:
    """Move the team's Secret to the new name. The team keeps its MLflow account."""
    with _locked(_secret_name(team_name), _secret_name(body.new_team_name)):
        return _rename_team(team_name, body)


def _rename_team(team_name: str, body: TeamRename) -> TeamInfo:
    old = _read_secret(_secret_name(team_name))
    if old is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Team not found")
    fields = _fields(old)
    if body.new_team_name == team_name:
        return TeamInfo(team_name=team_name, mlflow_username=fields["mlflow_username"])

    new_secret_name = _secret_name(body.new_team_name)
    target = _read_secret(new_secret_name)
    if target is not None:
        target_fields = _fields(target)
        if _created_by(target_fields) != "hub":
            raise HTTPException(status.HTTP_409_CONFLICT, "A team with the new name already exists")
        # A user of this team started a server after the dashboard renamed it
        # and before this call, and the hub created an account under the new
        # name. The team keeps its own account, as on every rename: remove the
        # hub's. Account first, so a retry after a failure finds the Secret.
        _delete_account(target_fields["mlflow_username"])
        _k8s().delete_namespaced_secret(new_secret_name, NAMESPACE)
        log.warning(
            "Removed MLflow account %s that the hub created for %r just before the rename",
            target_fields["mlflow_username"], body.new_team_name,
        )

    fields["team_name"] = body.new_team_name
    _k8s().create_namespaced_secret(NAMESPACE, _secret_body(new_secret_name, fields))
    _k8s().delete_namespaced_secret(old.metadata.name, NAMESPACE)
    _mark_gone(old.metadata.name)
    _gone.pop(new_secret_name, None)

    log.info("Renamed team %r to %r", team_name, body.new_team_name)
    return TeamInfo(team_name=body.new_team_name, mlflow_username=fields["mlflow_username"])


@app.delete("/teams/{team_name}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[dashboard_only])
def delete_team(team_name: str) -> Response:
    """Delete the team's MLflow account (and its tokens) and its Secret. Safe to call twice."""
    secret_name = _secret_name(team_name)
    with _locked(secret_name):
        # Before anything else: from now on the hub cannot create it again.
        _mark_gone(secret_name)
        return _delete_team(team_name, secret_name)


def _delete_team(team_name: str, secret_name: str) -> Response:
    secret = _read_secret(secret_name)
    if secret is None:
        # Nothing stored for this name. Never guess an account name: it
        # could belong to another team.
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    username = _fields(secret)["mlflow_username"]
    _delete_account(username)
    try:
        _k8s().delete_namespaced_secret(secret.metadata.name, NAMESPACE)
    except ApiException as exc:
        if exc.status != 404:
            raise

    log.info("Deleted team %r (MLflow account %s)", team_name, username)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/teams/{team_name}/token", response_model=TeamToken, dependencies=[hub_only])
def get_team_token(team_name: str) -> TeamToken:
    """Return the team's MLflow token, renewing it first if it expires soon."""
    secret = _read_secret(_secret_name(team_name))
    if secret is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Team has no MLflow token")
    fields = _fields(secret)

    if _expires_soon(fields.get("expires_at", "")):
        # One renewal per team at a time: a second token would replace the
        # first, and the Secret could end up holding the replaced one.
        with _locked(secret.metadata.name):
            secret, fields = _renew_if_still_needed(team_name, secret.metadata.name)

    return TeamToken(
        team_name=fields["team_name"],
        mlflow_tracking_uri=MLFLOW_URL,
        mlflow_username=fields["mlflow_username"],
        mlflow_token=_decrypt(fields),
        expires_at=fields["expires_at"],
    )


@app.post("/teams/{team_name}/token", response_model=TeamToken, dependencies=[hub_only])
def create_team_token(
    response: Response, team_name: str = Path(min_length=1, max_length=200)
) -> TeamToken:
    """Give a team that has no account one, then return its token as GET does.

    The hub calls this when GET answered 404. A team that has an account
    keeps it (200); a new account answers 201. Refused (409) when the name
    has no account and the dashboard deleted or renamed it away within
    RECREATE_GRACE_SECONDS.
    """
    secret_name = _secret_name(team_name)
    with _locked(secret_name):
        if _read_secret(secret_name) is None and _gone_recently(secret_name):
            raise HTTPException(status.HTTP_409_CONFLICT, "The dashboard just deleted or renamed this team")
        _, created = _ensure_team(team_name, "hub")
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return get_team_token(team_name)


def _renew_if_still_needed(team_name: str, secret_name: str) -> tuple[client.V1Secret, dict]:
    """Renew the team's token, unless a request that held the lock before did.

    Call only while holding the team's lock (_locked(secret_name)).
    """
    secret = _read_secret(secret_name)
    if secret is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Team has no MLflow token")
    fields = _fields(secret)
    if not _expires_soon(fields.get("expires_at", "")):
        return secret, fields

    try:
        token, expires_at = _create_token(fields["mlflow_username"])
    except HTTPException:
        # MLflow is down. Hand out the current token if it still works.
        log.warning("Could not renew MLflow token for team %r; using the current one", team_name)
        return secret, fields

    # From here on only the new token works, so it must be saved.
    for _ in range(3):
        renewed = _new_fields(fields["team_name"], fields["mlflow_username"], token, expires_at, _created_by(fields))
        try:
            _k8s().replace_namespaced_secret(
                secret_name, NAMESPACE, _secret_body(secret_name, renewed, secret.metadata.resource_version)
            )
            log.info("Renewed MLflow token for team %r", team_name)
            return secret, renewed
        except ApiException as exc:
            if exc.status != 409:
                raise
            # The Secret changed since it was read: read it again and retry.
            secret = _read_secret(secret_name)
            if secret is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Team has no MLflow token")
            fields = _fields(secret)
    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Could not save the renewed token, try again")
