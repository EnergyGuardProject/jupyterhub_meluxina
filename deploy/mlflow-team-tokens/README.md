# Deploying the MLflow team tokens service

The service (`mlflow_team_tokens.py`) gives each EnergyGuard team one MLflow
service account and token, stored encrypted in Kubernetes Secrets. The
MeluXina hub asks it for the team's token when a user starts a server.

Accounts are normally created by the dashboard (`POST /teams`) when a team is
created. A MeluXina team can still have none: it is older than the service, or
the dashboard's call failed. Then the hub's `GET /teams/{team}/token` gets 404,
and the hub creates the account with `POST /teams/{team}/token` (hub key only).
That account is like any other, marked `created_by: hub` in its Secret, and:

- **Dashboard creates the team later:** `POST /teams` keeps the hub's account
  and token (200) and marks it `created_by: dashboard`. A team never gets two
  accounts, also when the hub and the dashboard ask at the same moment.
- **Dashboard renames a team** while a user starts a server under the new
  name (the hub created an account for it before the dashboard's `PUT`):
  the rename still succeeds, the team keeps its own account, and the hub's
  new account is deleted from MLflow. A rename onto a team the dashboard made
  is still refused (409).
- **Dashboard deletes a team, or renames it away:** for
  `RECREATE_GRACE_SECONDS` (default 600) the hub cannot create an account
  under the old name (409), so a server that was starting at that moment
  leaves no account behind. The dashboard's own `POST /teams` can at any time.

Changes to one team (create, rename, delete, token renewal) run one at a time.
The locks for that are in the pod, one more reason the service runs as a single
pod.

It runs in its **own namespace, `mlflow-team-tokens`**, separate from the
hub's `jupyterhub` namespace. Its permission covers Secrets in its own
namespace only, so it cannot read the hub's Secrets (such as
`meluxina-credentials`).

| File              | What it is                                                    |
|-------------------|---------------------------------------------------------------|
| `Dockerfile`      | the service's image                                           |
| `requirements.txt`| Python packages for the image                                 |
| `k8s.yaml`        | namespace, permissions, Deployment, Service and network rule  |

Commands are for bash, run from the `jupyterhub_meluxina` folder, with
`kubectl` pointing at the MeluXina cluster.

## Before you start

- **Key-maker account in MLflow.** A service account in MLflow that is an
  MLflow admin (or is allowed through the MLflow proxy), with an access token.
  The service uses it to create the team accounts.
- **An image registry** the MeluXina cluster can download from (Docker Hub,
  GitHub Container Registry, ...).

## 1. Build and push the image

```bash
IMAGE=<registry>/<user>/mlflow-team-tokens:0.1.0
docker build --platform linux/amd64 -f deploy/mlflow-team-tokens/Dockerfile -t $IMAGE .
docker push $IMAGE
```

## 2. Create the namespace and the Secrets

The keys are created with `kubectl` so they are never written to a file in git.

```bash
kubectl create namespace mlflow-team-tokens --save-config

# Key maker and API keys. Generate each API key with:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
kubectl create secret generic mlflow-team-tokens-config -n mlflow-team-tokens \
  --from-literal=MLFLOW_ADMIN_USERNAME=<key-maker username> \
  --from-literal=MLFLOW_ADMIN_TOKEN=<key-maker token> \
  --from-literal=DASHBOARD_API_KEY=<new random key for the dashboard> \
  --from-literal=HUB_API_KEY=<new random key for the hub>

# Encryption key, in its own Secret.
kubectl create secret generic mlflow-team-tokens-fernet -n mlflow-team-tokens \
  --from-literal=FERNET_KEY=$(python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
```

Keep a safe copy of `FERNET_KEY`. If it is lost, the stored tokens cannot be
decrypted and every team needs a new token.

If the registry is private, also create a pull secret in this namespace and
uncomment `imagePullSecrets` in `k8s.yaml`.

## 3. Deploy

```bash
# Production. For stage: TOKENS_NS=mlflow-team-tokens-stage HUB_NS=jupyterhub-stage
IMAGE=$IMAGE TOKENS_NS=mlflow-team-tokens HUB_NS=jupyterhub \
  envsubst '$IMAGE $TOKENS_NS $HUB_NS' < deploy/mlflow-team-tokens/k8s.yaml | kubectl apply -f -
kubectl get pods -n mlflow-team-tokens        # READY 1/1, Running
kubectl logs -n mlflow-team-tokens deploy/mlflow-team-tokens
```

## 4. Connect the hub

The hub calls the service at:

```
http://mlflow-team-tokens.mlflow-team-tokens.svc:8000
```

with the header `X-API-Key: <HUB_API_KEY>`. Give the hub this address and
key the same way as the token store's (for example as new keys in
`meluxina-credentials`).

The network rule in `k8s.yaml` lets only the hub pod in the `jupyterhub`
namespace connect. If the hub's own network policy limits where the hub may
connect to, it must allow this address too.

## 5. Connect the dashboard

The dashboard (at ICCS) reaches the cluster over the ICCS to MeluXina VPN,
through the shared Cilium ingress at `10.40.250.35`. `ingress.yaml` adds an
Ingress for a host name that only routes (it needs no DNS record) and a
CiliumNetworkPolicy that lets the ingress reach the pod for the dashboard's
calls and `/health` only. `GET` and `POST /teams/{team}/token` through the
ingress get 403 from Cilium, so tokens stay readable, and the hub's account
creation usable, from the hub pods only.

```bash
# Production. For stage: TOKENS_NS=mlflow-team-tokens-stage TOKENS_HOST=mlflow-team-tokens-stage.p201115.cloud.lxp.lu
TOKENS_NS=mlflow-team-tokens TOKENS_HOST=mlflow-team-tokens.p201115.cloud.lxp.lu \
  envsubst '$TOKENS_NS $TOKENS_HOST' < deploy/mlflow-team-tokens/ingress.yaml | kubectl apply -f -
curl -H "Host: mlflow-team-tokens.p201115.cloud.lxp.lu" http://10.40.250.35/health   # {"status":"ok"}
```

The dashboard calls `http://10.40.250.35` with that `Host` header (or maps
the name to `10.40.250.35` in its hosts file) and its `X-API-Key`. The hop
is plain HTTP inside the VPN.

## Updating

```bash
IMAGE=<registry>/<user>/mlflow-team-tokens:<new version>
docker build --platform linux/amd64 -f deploy/mlflow-team-tokens/Dockerfile -t $IMAGE .
docker push $IMAGE
kubectl set image -n mlflow-team-tokens deployment/mlflow-team-tokens mlflow-team-tokens=$IMAGE
```

## Not covered yet

- **MLflow from the compute nodes.** Notebooks run on MeluXina compute nodes
  and must be able to reach `https://mlflow.energy-guard.eu`.
