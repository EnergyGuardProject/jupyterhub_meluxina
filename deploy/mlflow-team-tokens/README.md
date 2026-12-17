# Deploying the MLflow team tokens service

The service (`mlflow_team_tokens.py`) gives each EnergyGuard team one MLflow
service account and token, stored encrypted in Kubernetes Secrets. The
MeluXina hub asks it for the team's token when a user starts a server.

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

## Updating

```bash
IMAGE=<registry>/<user>/mlflow-team-tokens:<new version>
docker build --platform linux/amd64 -f deploy/mlflow-team-tokens/Dockerfile -t $IMAGE .
docker push $IMAGE
kubectl set image -n mlflow-team-tokens deployment/mlflow-team-tokens mlflow-team-tokens=$IMAGE
```

## Not covered yet

- **The dashboard's access.** The dashboard (at ICCS) calls the create and
  delete endpoints. It cannot reach this cluster until the ICCS to MeluXina
  VPN exists, and the network rule does not allow it yet. Add a rule when that
  connection is decided.
- **MLflow from the compute nodes.** Notebooks run on MeluXina compute nodes
  and must be able to reach `https://mlflow.energy-guard.eu`.
