# Testing mlflow_team_tokens.py locally

This runs the service inside Docker Desktop's Kubernetes, the same way it will
run on MeluXina. A fake MLflow (`fake_mlflow.py`) stands in for the real one.

What this tests for real: Kubernetes Secrets, the service's Kubernetes
permissions, encryption, API keys, and every endpoint.
What it does not test: the real MLflow (mlflow-oidc-auth). That needs a test
MLflow server.

All keys in `k8s-test.yaml` are made-up test values.

| File             | What it is                                              |
|------------------|---------------------------------------------------------|
| `fake_mlflow.py` | fake MLflow that answers the service's three calls      |
| `Dockerfile`     | one test image holding the service and the fake MLflow  |
| `requirements.txt` | Python packages for the image                         |
| `k8s-test.yaml`  | everything Kubernetes needs, in namespace `mlflow-tokens-test` |

Commands below are for PowerShell, run from the `jupyterhub_meluxina` folder.

## 1. Turn on Kubernetes (one time)

Docker Desktop, then Settings, then Kubernetes:
1. Tick **Enable Kubernetes**.
2. If asked for a cluster type, choose **kubeadm**. (With kind, the cluster
   cannot see images you build locally.)
3. Click **Apply & restart** and wait until Kubernetes shows as running.

Check:

```powershell
kubectl config use-context docker-desktop
kubectl get nodes          # one node, STATUS Ready
```

## 2. Build the test image

```powershell
docker build -f tests/Dockerfile -t mlflow-team-tokens:test .
```

## 3. Start everything in Kubernetes

```powershell
kubectl apply -f tests/k8s-test.yaml
kubectl get pods -n mlflow-tokens-test -w     # wait for both: READY 1/1, Running. Ctrl+C to stop watching.
```

If a pod is not running, see what went wrong:

```powershell
kubectl describe pod -n mlflow-tokens-test -l app=mlflow-team-tokens
kubectl logs -n mlflow-tokens-test deploy/mlflow-team-tokens
```

## 4. Open the two services on your laptop

Open **two extra terminals** and leave them running:

```powershell
kubectl port-forward -n mlflow-tokens-test svc/mlflow-team-tokens 8000:8000
```
```powershell
kubectl port-forward -n mlflow-tokens-test svc/fake-mlflow 5000:5000
```

- Your service: http://localhost:8000/docs
- Fake MLflow: http://localhost:5000/fake/state (shows `{}` for now)

## 5. Create a team (as the dashboard)

1. Open http://localhost:8000/docs, click **Authorize**, enter `dashboard-test-key`.
2. `POST /teams`, **Try it out**, body `{"team_name": "Solar Lab"}`, **Execute**.
   Expect **201**.
3. Execute it again. Expect **200** with the same `mlflow_username` (no second account).

Check the results:

```powershell
kubectl get secrets -n mlflow-tokens-test
# a Secret named like mlflow-team-solar-lab-2422bbc4
```

See that the stored token is encrypted (it starts with `gAAAAA`):

```powershell
$name = "mlflow-team-solar-lab-2422bbc4"   # the name from the list above
$enc = kubectl get secret $name -n mlflow-tokens-test -o jsonpath="{.data.token_encrypted}"
[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($enc))
```

http://localhost:5000/fake/state now shows the team's account with one token.

## 6. Get the token (as the hub)

1. Click **Authorize**, **Logout**, then enter `hub-test-key`.
2. `GET /teams/{team_name}/token` with team_name `Solar Lab`. Expect **200**,
   with `mlflow_username` and `mlflow_token`.
3. Check that the token really works: open http://localhost:5000/fake/check.
   The browser asks for a username and password: paste `mlflow_username` and
   `mlflow_token`. Expect "Token works".

## 7. Check that the wrong key is refused

- With `hub-test-key`: `POST /teams`. Expect **401**.
- With `dashboard-test-key`: `GET /teams/{team_name}/token`. Expect **401**.

## 8. Rename the team (as the dashboard)

With `dashboard-test-key`: `PUT /teams/{team_name}` with team_name `Solar Lab`
and body `{"new_team_name": "Wind Lab"}`. Expect **200**.

- `kubectl get secrets -n mlflow-tokens-test` shows a new Secret for Wind Lab; the old one is gone.
- With `hub-test-key`, getting the token for `Wind Lab` works and `mlflow_username` is unchanged.
  `Solar Lab` now returns **404**.

## 9. Token renewal (optional)

Make every token look "about to expire", so each request renews it:

```powershell
kubectl set env deployment/mlflow-team-tokens -n mlflow-tokens-test RENEW_BEFORE_DAYS=400
```

The pod restarts, which stops the first port-forward. Start it again (step 4).
Then get the Wind Lab token twice: the token is different each time, and
http://localhost:5000/fake/state still shows one token. The old token now
fails `/fake/check` (401): like the production MLflow, an account has one
token and a new one replaces it.

Undo it:

```powershell
kubectl set env deployment/mlflow-team-tokens -n mlflow-tokens-test RENEW_BEFORE_DAYS-
```

## 10. Delete the team (as the dashboard)

With `dashboard-test-key`: `DELETE /teams/{team_name}` with `Wind Lab`.
Expect **204**. Its Secret is gone and http://localhost:5000/fake/state shows `{}`.
Deleting again also returns 204.

## 11. A new team reusing an old team's name

This checks that a new team never gets an older team's MLflow account. Use
`dashboard-test-key` unless a step says otherwise.

1. `POST /teams` with `{"team_name": "TimeGenLLM"}`.
2. `PUT /teams/{team_name}` with `TimeGenLLM` and `{"new_team_name": "TimeLLM"}`.
3. `POST /teams` with `{"team_name": "TimeGenLLM"}` again. This is a brand-new team. Expect **201**.
4. With `hub-test-key`, get the token for `TimeGenLLM` and for `TimeLLM`.
   The two `mlflow_username` values must be **different** (they end in different random parts).
5. http://localhost:5000/fake/state shows two separate accounts.

Also: `DELETE /teams/{team_name}` with a name that never existed returns
**204** and deletes nothing in MLflow.

## 12. A team the dashboard never created (as the hub)

The hub creates the account itself when `GET` answers 404. Use `hub-test-key`
unless a step says otherwise.

1. `GET /teams/{team_name}/token` with `Geo Lab`. Expect **404**.
2. `POST /teams/{team_name}/token` with `Geo Lab`. Expect **201** with a token.
   Execute it again: **200**, same `mlflow_username` and token.
3. With `dashboard-test-key`: `POST /teams` with `{"team_name": "Geo Lab"}`.
   Expect **200** and the same `mlflow_username`: the dashboard takes over the
   hub's account. http://localhost:5000/fake/state shows one Geo Lab account.
4. Rename while a server starts: with `dashboard-test-key` create `Solar Lab`;
   with `hub-test-key` `POST /teams/{team_name}/token` for `Sun Lab` (201);
   with `dashboard-test-key` `PUT /teams/{team_name}` `Solar Lab` →
   `{"new_team_name": "Sun Lab"}`. Expect **200** with Solar Lab's
   `mlflow_username`. The hub's Sun Lab account is gone from `/fake/state`.
5. With `hub-test-key`, `POST /teams/{team_name}/token` for `Solar Lab` (the
   old name). Expect **409** for 10 minutes after the rename.
6. With `dashboard-test-key`, `DELETE` `Geo Lab`; then with `hub-test-key`
   `POST /teams/{team_name}/token` for `Geo Lab`. Expect **409**, and no new
   account in `/fake/state`.
7. With `dashboard-test-key`, `POST /teams/{team_name}/token`. Expect **401**.

## After changing the code

```powershell
docker build -f tests/Dockerfile -t mlflow-team-tokens:test .
kubectl rollout restart deployment -n mlflow-tokens-test
```

Then start the port-forwards again.

The fake MLflow forgets everything when its pod restarts, but the Secrets stay.
If that happens, delete the leftover team Secrets
(`kubectl delete secret <name> -n mlflow-tokens-test`) or start over.

## Clean up

```powershell
kubectl delete namespace mlflow-tokens-test
docker rmi mlflow-team-tokens:test
```
