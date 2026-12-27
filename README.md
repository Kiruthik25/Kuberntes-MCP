# Kubernetes investigation agent

Use the command-line agent or Streamlit to investigate a Kubernetes cluster. A
local Model Context Protocol (MCP) server provides six read-only tools for
looking up pods, logs, events, deployments, and nodes.

For container builds and local deployments, see the [Docker Compose and kind
guide](docs/local-deployment.md).

## 1. Set up the project

Run these commands from the project directory. Use Python 3.10 or later.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

If you already use the project's virtual environment, skip creating it. For a
virtual environment created by `uv` without `pip`, install dependencies with
`uv pip install -r requirements.txt` after activating it.

Set your Groq key in `.env` in the project directory for the agent CLI,
log investigation CLI, and Streamlit.

```dotenv
GROQ_API_KEY=your_groq_api_key
```

These entry points load `.env` and give shell variables precedence. The default
model is `openai/gpt-oss-120b`. Set `GROQ_MODEL` to override it, or pass `--model`
to either CLI. Log analysis needs a model that supports strict structured
outputs. The MCP server and the direct client example below run without a Groq key.

## 2. Start the MCP server

In the first terminal, activate the virtual environment and check the cluster
that your kubeconfig targets.

```bash
source .venv/bin/activate
kubectl config current-context
kubectl get pods -n default
python k8s_mcp_server.py
```

Keep this terminal running. The server listens at
`http://127.0.0.1:8765/mcp` and uses the active context in its kubeconfig. If you
choose another port, export `K8S_MCP_PORT` with the same value in the server,
client, and UI terminals before running their commands. Press `Ctrl+C` in the
server terminal to stop it.

## 3. Run the MCP client directly

In a second terminal, run this from the project directory. It discovers the
tools and calls `list_pods` directly. An empty `pods` list is a valid result when
the namespace has no pods.

```bash
source .venv/bin/activate
python - <<'PYCODE'
import asyncio
import json

from k8s_mcp_client import call_kubernetes_tool, list_kubernetes_tools, open_kubernetes_mcp


async def main():
    async with open_kubernetes_mcp() as mcp:
        tools = await list_kubernetes_tools(mcp)
        print("Tools:", ", ".join(tool.name for tool in tools))
        pods = await call_kubernetes_tool(mcp, "list_pods", {"namespace": "default"})
        print(json.dumps(pods, indent=2))


asyncio.run(main())
PYCODE
```

To ask a question in natural language, run the agent in the same terminal.
The agent uses `mcp_client.py`, which supports optional telemetry and works
with either server. Groq chooses tools and explains their results.

```bash
python cluster_agent.py "List pods in the default namespace"
```

Other questions you can pass to `cluster_agent.py` include:

- `Which pods in staging have restarted?`
- `Show the rollout history for the frontend Deployment in boutique.`
- `Investigate why node worker-1 is NotReady.`

Use resource and namespace names from your cluster. Ask to show logs for raw
text, or ask the agent to analyze the logs for an incident report.

## 4. Start the Streamlit UI

In another terminal, run this from the project directory:

```bash
source .venv/bin/activate
python -m streamlit run streamlit_app.py --server.address 127.0.0.1
```

Open [the Streamlit app](http://127.0.0.1:8501). Enter `List pods in the default
namespace` in **Kubernetes question** and select **Run investigation**.
**Agent activity** shows the tools and arguments as the agent calls them. The
answer or error appears below. **Conversation history** reopens previous
questions and results in the current browser session. Each new submission starts
its own investigation.

## Inspect an investigation in Grafana

The optional Compose overlay starts Grafana on localhost and exports traces
and metrics from both the agent and the MCP server. After preparing the
Compose kubeconfig, run these commands from the project directory.

```bash
docker compose -f compose.yaml -f compose.observability.yaml --profile cli build
docker compose -f compose.yaml -f compose.observability.yaml up -d --wait
```

1. Submit `List pods` in [Streamlit](http://127.0.0.1:8501) and copy the trace ID from **Agent activity**. Reopening the history entry shows the same ID.
2. Open [Grafana Explore](http://127.0.0.1:3000/explore), select **Tempo**, choose **Trace ID**, and paste the ID. Expand the MCP tool call to see its Kubernetes lookup. Each Groq invocation has its own span, including retries and the round-limit summary.
3. Open the [Kubernetes investigations dashboard](http://127.0.0.1:3000/d/k8s-investigations). It shows run volume, failure rate, p95 durations and failed tool calls in the selected time range. A lookup can fail while the investigation completes. Allow a few seconds for export.

The CLIs write their trace ID to stderr when export is enabled. Without
the overlay or an OTLP endpoint, telemetry is disabled. To use a separate
collector with native processes, export `OTEL_EXPORTER_OTLP_ENDPOINT` in
both the MCP and agent environments. Start the server with `python mcp_Server.py`
for traced lookups. The original `k8s_mcp_client.py` and `k8s_mcp_server.py`
run without telemetry. Supply the OTLP/HTTP base URL, for
example `http://localhost:4318`. The exporters append `/v1/traces` and
`/v1/metrics`. CLI processes wait up to two seconds to flush.

Telemetry describes operation names, model, round, tool, elapsed time and
outcomes. Questions, resource names, arguments, returned data, logs, exception
text and credentials are excluded. Trace IDs are available in traces and
histogram exemplars. For deployment prerequisites and the Kubernetes endpoint
setting, see the [local deployment guide](docs/local-deployment.md).

## How the pieces work together

| Component | Role |
| --- | --- |
| [`streamlit_app.py`](streamlit_app.py) | Takes browser input, calls the same investigation function as the CLI, and displays tool activity and results. |
| [`cluster_agent.py`](cluster_agent.py) | Accepts a question, discovers MCP tool schemas, gives Groq the schemas, runs the selected calls, and summarizes the evidence. Each investigation is limited to six tool rounds. |
| [`k8s_mcp_client.py`](k8s_mcp_client.py) | Opens a local Streamable HTTP connection, lists tools, and sends tool names and arguments to the MCP server. It returns dictionaries or raw log text to the caller. |
| [`k8s_mcp_server.py`](k8s_mcp_server.py) | Registers the six tools, dispatches tool requests, and reports Kubernetes lookup errors to the client. |
| [`k8s_tools.py`](k8s_tools.py) | Loads the kubeconfig, calls the Kubernetes API through the Python client, and shapes the data returned by each tool. |
| [`investigate.py`](investigate.py) | Fetches pod logs via MCP or takes logs from a file or stdin. It numbers the lines, sends them to Groq, validates the cited line numbers, and renders the incident report. |

For example, when you ask why a pod is restarting, the agent first requests
`get_pod_status` to get its state and exact identity. It can use the pod's name,
namespace, and UID to fetch events for that instance. If the evidence points
to an application failure and a log stream is available, it can fetch the
container logs. Kubernetes sends the results back through the MCP server to
the client. The agent uses the evidence to produce the answer shown in the
terminal or browser.

The server uses Kubernetes credentials to fetch evidence. The investigation
agent sends the question and structured tool results to Groq. When you request
log analysis, the log text is also sent to Groq. Redact sensitive logs before
supplying them to the analyzer.

### MCP tools and Kubernetes permissions

| Tool | Inputs and results | Required permissions |
| --- | --- | --- |
| `list_pods` | Defaults to `default`. Pass a namespace or `*` for all namespaces. Returns up to 100 pod summaries with phase, ready and total container counts, restarts, and a truncation flag. | `list` on `pods` in the requested scope. `*` requires cluster-wide permission. |
| `get_pod_status` | Takes a pod and namespace. Returns its UID, phase, assigned node, conditions, and regular and init container states. | `get` on `pods`. |
| `get_pod_logs` | Takes a pod, namespace, and optional container. Returns timestamped text. Defaults to 100 recent lines. Set `previous` to read the prior container instance. | `get` on `pods/log`. |
| `get_pod_events` | Takes a pod and namespace. Pass `pod_uid` to limit the result to a particular pod instance. Returns up to 50 retained events, newest first. | `list` on `events` in the pod namespace. |
| `get_deployment_history` | Takes a Deployment and namespace. Returns up to 50 retained revisions, newest first, with ReplicaSets, images, and recorded change causes. | `get` on `deployments` and `list` on `replicasets` in that namespace. |
| `get_node` | Takes a node name. Returns readiness conditions, cordon status, taints, capacity, allocatable resources, and system information. Set `include_events` for up to 50 retained node events. | `get` on `nodes` and cluster-wide `list` on `events` when requesting node events. |

The namespaced tools default to the `default` namespace. Kubernetes phase and
container readiness are reported as separate fields. Events and rollout
history reflect the records Kubernetes still retains.

## Run a log investigation directly

Provide a pod name and namespace. Replace `checkout-abc`, `staging`, and `app`
with the pod, namespace, and container from your cluster. Add `--previous`
when investigating a restarted container. Use `--tail` to request fewer lines.

```bash
python investigate.py --pod checkout-abc -n staging -c app --previous > investigation.md
```

For file or stdin input, the log analyzer runs independently of MCP.

```bash
python investigate.py pod.log > investigation.md
kubectl logs -n default pod/my-pod -c app --timestamps --prefix --tail=100 |
  python investigate.py - > investigation.md
```

Inputs are limited to 20,000 characters per report. The Markdown output covers
incident status, severity, confidence in the root cause analysis, summary,
evidence, impact, and remediation. Citations refer to numbered input lines.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| The client cannot reach MCP | Check that the server terminal is running and that both processes use the same `K8S_MCP_PORT`. Try the direct client before the CLI or UI. |
| Kubernetes access is denied | Check the server's active kubeconfig and resource permissions. For example, run `kubectl auth can-i list pods -n default` from the server terminal. |
| A pod or its logs are missing | Check the pod name and namespace with `kubectl get pods -n <namespace>`. For a multi-container pod select the container explicitly. Previous logs depend on Kubernetes retaining that container instance. |
| Groq reports an authentication error | Check `GROQ_API_KEY` in the shell or `.env` used by the agent or UI. |
| The browser cannot open the UI | Confirm Streamlit is running and open the local URL it printed. The MCP endpoint and UI use separate ports. |

## Pod listing evaluation

The DeepEval case asks the agent to list pods in `boutique`. It uses an
in-process MCP connection with synthetic Kubernetes data and uses Groq for both
the agent response and the answer judge. Set `GROQ_API_KEY` in the environment or
`.env`. The judge defaults to the agent model. Set `GROQ_JUDGE_MODEL` to choose
another Groq model for judging.

```bash
uv run --no-project --with-requirements requirements-eval.txt deepeval test run tests/test_pod_listing_eval.py
```

The run reports Tool Correctness and Pod Listing Correctness scores and reasons.
Both must pass. Edit `tests/pod_listing.json` to update the prompt, expected tool
call, or reference answer.
