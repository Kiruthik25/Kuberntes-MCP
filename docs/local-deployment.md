# Local deployment with Docker Compose and kind

Run the commands from the project directory in Bash. You need Docker with
Compose v2, `kind`, `kubectl`, and a working Groq API key in `.env` or the shell.
The commands use a kind cluster named `kind` and target `kind-kind` explicitly.
If `kind get clusters` does not list `kind`, create it with
`kind create cluster --name kind`.

Both deployments use the same three locally built images. MCP and Streamlit
stay running. The agent CLI runs once for each question. Streamlit uses the
same agent code and connects directly to the MCP service.

Use the [plain-text Kubernetes runbook](../deplyoment.txt) for a shorter
deployment checklist. The [Docker build notes](../docker.txt) describe each
image, and the [architecture walkthrough](../Archituer.txt) follows a request
from the CLI or UI to Groq and Kubernetes.

## Build the images and prepare access

```bash
docker compose --profile cli config --quiet
docker compose --profile cli build
kubectl --context kind-kind apply -f k8s/access.yaml
```

The MCP service account can read pods, pod logs, events, deployment history,
and nodes across the local cluster. Compose uses a short-lived token for the
same service account. Create a kubeconfig for the Docker network with the
following block. Run it again when the token expires.

```bash
export LOCAL_UID="$(id -u)" LOCAL_GID="$(id -g)"
export MCP_KUBECONFIG="$PWD/.local/mcp-kubeconfig"
mkdir -p .local
(
  set -eu
  umask 077
  kind_api="$(kind get kubeconfig --name kind --internal | awk '/^[[:space:]]*server:/{print $2}')"
  kind_ca="$(kubectl --context kind-kind config view --minify --flatten --raw \
    -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')"
  mcp_token="$(kubectl --context kind-kind -n kubernetes-investigation create token mcp --duration=2h)"
  test -n "$kind_api" && test -n "$kind_ca" && test -n "$mcp_token"
  cat > "$MCP_KUBECONFIG" <<EOF
apiVersion: v1
kind: Config
clusters:
  - name: kind
    cluster:
      server: $kind_api
      certificate-authority-data: $kind_ca
users:
  - name: mcp
    user:
      token: $mcp_token
contexts:
  - name: mcp
    context:
      cluster: kind
      user: mcp
current-context: mcp
EOF
)
```

## Run and verify with Compose

```bash
docker compose up -d --wait mcp streamlit
curl --fail http://127.0.0.1:8501/_stcore/health
docker compose run --rm agent 'List pods in the kubernetes-investigation namespace'
```

Open [Streamlit](http://127.0.0.1:8501), submit `List pods in the
kubernetes-investigation namespace`, and check **Agent activity** for a
`list_pods` call. An empty list is valid if the Kubernetes workloads have yet
to be created. Compare the answer with
`kubectl --context kind-kind -n kubernetes-investigation get pods`.

To check tool discovery and the Kubernetes call without Groq, run this from
the agent image while Compose is running.

```bash
docker compose run --rm -T --no-deps --entrypoint python agent - <<'PY'
import asyncio

from k8s_mcp_client import call_kubernetes_tool, list_kubernetes_tools, open_kubernetes_mcp


async def main():
    async with open_kubernetes_mcp() as mcp:
        print(sorted(tool.name for tool in await list_kubernetes_tools(mcp)))
        print(await call_kubernetes_tool(mcp, "list_pods", {"namespace": "kubernetes-investigation"}))


asyncio.run(main())
PY
```

Use `docker compose logs --tail=100 mcp streamlit` for startup errors and
`docker compose down` to stop Compose and free port 8501 before port-forwarding.

## Deploy and verify on kind

To enable telemetry, create the optional `investigation-telemetry` ConfigMap
in the workload namespace after applying `k8s/access.yaml`. Set its `endpoint`
key to an OTLP/HTTP collector reachable from the pods. For example, if your
collector Service is named `otel-collector` in the `monitoring` namespace,
use the following command.

```bash
kubectl --context kind-kind -n kubernetes-investigation create configmap investigation-telemetry \
  --from-literal=endpoint=http://otel-collector.monitoring.svc:4318 \
  --dry-run=client -o yaml | kubectl --context kind-kind apply -f -
```

The MCP and Streamlit Deployments and each new CLI Job read this key into
`OTEL_EXPORTER_OTLP_ENDPOINT`. Restart existing Deployments after changing
the endpoint. For the local Grafana option, see
[Inspect an investigation in Grafana](../README.md#inspect-an-investigation-in-grafana).

Kustomize applies these manifests to the `kubernetes-investigation` namespace.

| Component | Workload manifest | ClusterIP Service manifest |
| --- | --- | --- |
| MCP | [`mcp-deployment.yaml`](../k8s/mcp-deployment.yaml) | [`mcp-service.yaml`](../k8s/mcp-service.yaml), port 8765 |
| Streamlit | [`streamlit-deployment.yaml`](../k8s/streamlit-deployment.yaml) | [`streamlit-service.yaml`](../k8s/streamlit-service.yaml), port 8501 |
| Agent CLI | [`agent-job.yaml`](../k8s/agent-job.yaml), created once per question | — |

Load the images directly into kind. Apply the access manifest first if you
skipped the Compose steps.

```bash
kind load docker-image --name kind \
  multi-agent-agent:local multi-agent-mcp:local multi-agent-streamlit:local
kubectl --context kind-kind apply -f k8s/access.yaml
```

Create the `groq` Secret using your configured key. If `GROQ_API_KEY` is unset
in the shell, this prompts for it without echoing it. An exported `GROQ_MODEL`
is optional.

```bash
(
  set -o pipefail
  if [[ -z "${GROQ_API_KEY:-}" ]]; then
    read -rs -p 'Groq API key: ' GROQ_API_KEY
    printf '\n' >&2
  fi
  test -n "$GROQ_API_KEY" || exit 1
  printf '%s' "$GROQ_API_KEY" |
    kubectl --context kind-kind -n kubernetes-investigation create secret generic groq \
      --from-file=GROQ_API_KEY=/dev/stdin --from-literal=GROQ_MODEL="${GROQ_MODEL:-}" \
      --dry-run=client -o yaml |
    kubectl --context kind-kind apply --server-side -f -
)

kubectl --context kind-kind apply --dry-run=server -k k8s
kubectl --context kind-kind apply -k k8s
kubectl --context kind-kind -n kubernetes-investigation rollout status deployment/mcp --timeout=120s
kubectl --context kind-kind -n kubernetes-investigation rollout status deployment/streamlit --timeout=120s
kubectl --context kind-kind -n kubernetes-investigation get service mcp streamlit
kubectl --context kind-kind -n kubernetes-investigation get endpointslices
agent_job="$(kubectl --context kind-kind create -f k8s/agent-job.yaml -o name)"
kubectl --context kind-kind -n kubernetes-investigation wait --for=condition=complete "$agent_job" --timeout=300s
kubectl --context kind-kind -n kubernetes-investigation logs "$agent_job"
```

In a terminal, forward Streamlit and leave the command running while you use it.

```bash
kubectl --context kind-kind -n kubernetes-investigation port-forward service/streamlit 8501:8501
```

From another terminal, check `curl --fail http://127.0.0.1:8501/_stcore/health`.
Repeat the pod-list question in [Streamlit](http://127.0.0.1:8501) and compare
the names with `kubectl --context kind-kind -n kubernetes-investigation get pods`.
To keep Compose running on port 8501, forward `8502:8501` and use port 8502
for the Kubernetes checks.
Check failures with `kubectl --context kind-kind -n kubernetes-investigation
logs deployment/mcp`, `logs deployment/streamlit`, or `logs "$agent_job"`.
After rebuilding and reloading the same local tags, restart both Deployments
with `kubectl --context kind-kind -n kubernetes-investigation rollout restart
deployment/mcp deployment/streamlit`.

Stop port forwarding with `Ctrl+C`. To remove the stack and its namespace,
stop Compose and run `kubectl --context kind-kind delete -k k8s`. Remove the
temporary kubeconfig at `.local/mcp-kubeconfig` when you are done.
