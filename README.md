# jupyterhub_meluxina

JupyterHub deployment for the EnergyGuard project. The Hub runs on **Kubernetes**
and starts each single-user server as a **Slurm job on MeluXina** through the
[SlurmRESTAPISpawner](https://github.com/EnergyGuardProject/slurmrestapispawner).

Users log in with **Keycloak** (OIDC). When a user starts a server, the Hub looks
up the user's email and asks the
[token-store service](https://github.com/EnergyGuardProject/keycloak_meluxina_map)
for the Slurm token, MeluXina project and service user of the user's team. The
token authenticates the Slurm job submission. The project sets the Slurm account
and the working directory. The service user is the Slurm username for the REST
requests. Users who do not belong to a team with a token cannot use the HPC.

Each team also has its own **MLflow account**. The Hub gets the team's MLflow
username and token from the [team MLflow token service](#mlflow) and passes
them to the job, so notebooks log to MLflow as the team. Users' personal MLflow
tokens, which the EnergyGuard hub uses, are never created or changed here.

## Login and spawn flow

1. The user clicks sign in and logs in with Keycloak.
2. The Hub reads the user's email from the encrypted OAuth `auth_state`. If no
   email is present, it uses the Hub username.
3. `pre_spawn_hook` calls `GET /users/{email}/token` on the token store with the
   `X-API-Key` header. The token store finds the user's team and returns its
   `slurm_token`, `meluxina_project_name`, `service_user` and `team_name`.
4. The Hub sets these values on the user's spawner.
   - `slurm_token` authenticates the job submission.
   - `account` is the MeluXina project name.
   - `slurm_user` is the team's service user.
   - `current_working_directory` is `/project/home/<project>/jovyan/work`.

   Users cannot change any of these in the spawn form.
5. The Hub calls `GET /teams/{team_name}/token` on the team MLflow token service
   and adds `MLFLOW_TRACKING_URI`, `MLFLOW_TRACKING_USERNAME` and
   `MLFLOW_TRACKING_PASSWORD` to this spawn's environment, together with
   `EG_MLFLOW_PERSONAL_TOKEN=0`. If the team has no MLflow account yet (the
   service answers 404), the Hub asks the service to create one with
   `POST /teams/{team_name}/token`, which returns the new token. See
   [MLflow](#mlflow).
6. The Hub submits the job to `slurmrestd`.

If the token store answers 400 or 404, or returns no token, project or service
user, the user sees a "no HPC access" page. If the token store cannot be reached
or returns another error, the user sees a message that the HPC token service is
unavailable. The check runs on every spawn, so changes to teams and tokens apply
at the next spawn.

MLflow never blocks a spawn. If the MLflow token service is not configured,
cannot give the team a token, or cannot be reached, the Hub logs a warning and
the server starts without MLflow credentials.

Logging out of JupyterHub also ends the Keycloak session.

The Keycloak client `jupyterhub-meluxina` must list
`https://jupyterhub-meluxina.energy-guard.eu/hub/oauth_callback` as a valid
redirect URI and `https://jupyterhub-meluxina.energy-guard.eu/hub/login` as a
valid post logout redirect URI. Both come from `_public_url` in `values.yaml`.

## MLflow

MLflow allows one personal access token per user, and the EnergyGuard hub
already uses it. Creating another one for MeluXina would replace it and break
MLflow on the EnergyGuard hub. So on MeluXina every team uses its own MLflow
service account and token instead.

- **Team MLflow token service** (`mlflow_team_tokens.py`). When the dashboard
  creates a team, the service creates the team's MLflow service account and
  token and stores the token encrypted in a Kubernetes Secret. The Hub asks it
  for the team's token on every spawn. It runs in its own namespace,
  `mlflow-team-tokens`, and is reached in the cluster at
  `http://mlflow-team-tokens.mlflow-team-tokens.svc:8000`. Deployment steps are
  in [`deploy/mlflow-team-tokens/README.md`](deploy/mlflow-team-tokens/README.md).
- **Personal tokens off.** The Hub sets `EG_MLFLOW_PERSONAL_TOKEN=0` on every
  spawn, so `energyguard-sdk` never creates a personal token on MeluXina and
  uses the team credentials from the environment.
- **Settings.** The Hub reads the service's address and API key from
  `MLFLOW_TOKENS_URL` and `MLFLOW_TOKENS_API_KEY` (the `mlflow-tokens-url` and
  `mlflow-tokens-api-key` keys in [Secrets](#secrets)).

## Slurm job settings

| Setting | Value |
|---------|-------|
| `slurmrestd_url` | `https://slurm.cloud.lxp.lu` |
| `slurm_api_version` | `v0.0.44` |
| `partition` | `gpu` |
| `qos` | `default` |
| `time_limit` | `02:00:00` |
| `start_timeout` | `2400` seconds |

Users can adjust the job options in the spawn form. The job prologue loads the
`Python` module and creates a venv at `$HOME/test_restapi` with JupyterHub and
JupyterLab on the first run. It also expects a CA certificate at
`$HOME/certs/mkcert-ca.crt` in the service user's home directory.

## EnergyGuard kernel (`eg-default`)

The kernel reproduces the one in
[EnergyGuard-JupyterHub](https://github.com/epu-ntua/EnergyGuard-JupyterHub)'s
`Dockerfile.singleuser`, built as a venv on shared storage in place of a
container image.

It includes `energyguard-sdk` from the `energyguard-sdk` folder of this
repository, installed from GitHub (`EG_SDK_SOURCE` in `values.yaml` sets the
branch). On MeluXina its personal-token step is turned off
(`EG_MLFLOW_PERSONAL_TOKEN=0`), so MLflow uses the team credentials the Hub
provides. Without that variable the SDK behaves as on the EnergyGuard hub.

There are two differences from the upstream image.

- **PyTorch comes from the MeluXina module**
  `PyTorch/2.9.1-foss-2025a-CUDA-12.8.0-whl`, which is built against the
  cluster's CUDA. Upstream pins `torch==2.10.0`, and 2.9.1 is the closest
  version available on MeluXina. A constraints file pins the module's torch
  version so that pip does not install a PyPI torch over it. `numpy` is not
  pinned, so it stays compatible with the module's torch.
- **`jupyterhub` is not pinned to 4.1.6**, because the Hub runs 5.x and the
  single-user server has to match it.

The job prologue builds the kernel and creates these files.

| Path | Purpose |
|------|---------|
| `$HOME/eg-kernel/` | Kernel venv with the PyTorch module, mlflow, energyguard-sdk, pandas, scikit-learn and other packages |
| `$HOME/eg-kernel/bin/eg-kernel-launch` | Loads the PyTorch module and starts `ipykernel_launcher` |
| `$VENV/share/jupyter/kernels/eg-default/kernel.json` | Registers the kernel in JupyterLab |
| `$VENV/etc/jupyter/jupyter_server_config.py` | Sets `eg-default` as the default kernel |
| `$HOME/eg-kernel/.eg-complete-v${EG_VERSION}` | Marks a finished build. If it is missing, the next spawn builds the kernel again |

All members of a team run their jobs as the same Slurm service user, so the
kernel is built once per team. The first spawn for a team builds it and later
spawns reuse it. A team with a different `service_user` gets its own build. To
rebuild the kernel for all teams after changing packages, increase `EG_VERSION`
in `values.yaml`.

The build behaves as follows.

- The build needs at least 30 minutes of job time. If less time is left, the
  build is skipped and the server starts without the kernel. Start one spawn
  with a longer time limit to build it.
- If the build fails, the partial venv is removed and no stamp file is written,
  so the next spawn tries again. The server still starts.
- Only one build runs at a time, guarded by the lock directory
  `$HOME/.eg-kernel-build.lock`. A lock older than 60 minutes is removed. A
  spawn that finds a build in progress waits up to 5 minutes and then starts
  the server without the kernel.

To use a different PyTorch module, set `EG_TORCH_MODULE` in `values.yaml` to the
exact name shown by `module spider PyTorch` on a login node, and increase
`EG_VERSION`.

## Repository contents

| File | Purpose |
|------|---------|
| `values.yaml` | Helm values with the hub image, environment and all spawner and authenticator settings (`hub.extraConfig`) |
| `Dockerfile` | Custom `k8s-hub` image with the SlurmRESTAPISpawner (`keycloak_integration` branch) |
| `ingress.yaml` | Cilium Ingress with TLS for the public hostname |
| `mlflow_team_tokens.py` | Team MLflow token service (FastAPI) |
| `deploy/mlflow-team-tokens/` | Image, Kubernetes files and deployment steps for the token service |
| `energyguard-sdk/` | EnergyGuard SDK installed in the kernel, with the `EG_MLFLOW_PERSONAL_TOKEN` switch |
| `tests/` | Fake MLflow and a local Kubernetes setup for testing the token service |

## Secrets

`meluxina-secret.yaml` is not in the repository. Create it as a Kubernetes
`Secret` named `meluxina-credentials` in the `jupyterhub` namespace with these
keys under `stringData`.

| Key | Content |
|-----|---------|
| `compute-hub-base` | Public URL of the Hub that compute nodes use to reach the Hub API |
| `keycloak_base_url` | Keycloak base URL |
| `keycloak_realm` | Keycloak realm |
| `keycloak_client_id` | Keycloak client ID |
| `keycloak_client_secret` | Keycloak client secret |
| `token-store-url` | Base URL of the token-store service |
| `token-store-api-key` | API key for the token-store service |
| `jupyterhub-crypt-key` | Key that encrypts `auth_state`, for example from `openssl rand -hex 32` |
| `mlflow-tokens-url` | Optional. Address of the team MLflow token service, `http://mlflow-team-tokens.mlflow-team-tokens.svc:8000` |
| `mlflow-tokens-api-key` | Optional. The token service's `HUB_API_KEY` |

Without the two `mlflow-tokens-*` keys the Hub still works, and servers start
without MLflow credentials.

## Deploy

Build and push the Hub image.

```bash
docker build --no-cache --platform linux/amd64 \
  -t theopnt12/jupyterhub-meluxina:v4-amd64 .
docker push theopnt12/jupyterhub-meluxina:v4-amd64
```

Apply the secret and install the chart.

```bash
kubectl apply -n jupyterhub -f meluxina-secret.yaml
helm upgrade --install jupyterhub jupyterhub/jupyterhub \
  -n jupyterhub --create-namespace -f values.yaml
```

For public access, create the TLS secret `jupyter-cert` and apply the ingress.

```bash
kubectl create secret tls jupyter-cert -n jupyterhub \
  --cert=<hostname>.pem --key=<hostname>-key.pem
HOSTNAME=<hostname> envsubst < ingress.yaml | kubectl apply -f -
```

Deploy the team MLflow token service as described in
[`deploy/mlflow-team-tokens/README.md`](deploy/mlflow-team-tokens/README.md).
The kernel installs `energyguard-sdk` from this repository's `main` branch, so
merge the `energyguard-sdk` folder into `main` before deploying this
`values.yaml`.
