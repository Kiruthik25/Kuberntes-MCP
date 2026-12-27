import asyncio
import io
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import uvicorn
from kubernetes.client.exceptions import ApiException
from langchain_core.messages import AIMessage
from langchain_groq import ChatGroq
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from streamlit.testing.v1 import AppTest

import cluster_agent
import investigate
import telemetry
from mcp_client import KubernetesToolError, call_kubernetes_tool
from mcp_Server import create_server

ROOT = Path(__file__).resolve().parents[1]
MARKER = "private-content-682c85"


@pytest.fixture
def mcp_server():
    return create_server()


@pytest.fixture
def signals(monkeypatch):
    spans = InMemorySpanExporter()
    traces = TracerProvider(shutdown_on_exit=False)
    traces.add_span_processor(SimpleSpanProcessor(spans))
    reader = InMemoryMetricReader()
    metrics = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    monkeypatch.setattr(telemetry, "_runtime", telemetry.Telemetry(traces, metrics))
    yield spans, reader
    # Check all span fields (including status, events and resource), metric
    # attributes and exemplars, even for exceptions handled by the model.
    assert all(MARKER not in span.to_json() for span in spans.get_finished_spans())
    data = reader.get_metrics_data()
    if data:
        assert MARKER not in data.to_json()
    traces.shutdown()
    metrics.shutdown()


def points(reader, name):
    data = reader.get_metrics_data()
    return [
        point for resource in data.resource_metrics for scope in resource.scope_metrics
        for metric in scope.metrics if metric.name == name for point in metric.data.data_points
    ]


def lookup(name="list_pods", **arguments):
    return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": "test"}])


@contextmanager
def http_mcp():
    app = create_server().streamable_http_app(stateless_http=True, json_response=True)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def submit_pod_lookup():
    with patch.object(ChatGroq, "bind_tools") as bind:
        bind.return_value.invoke.side_effect = [lookup(), AIMessage(content="No pods found.")]
        app = AppTest.from_file(str(ROOT / "streamlit_app.py"), default_timeout=20).run()
        app.text_area[0].input("List pods. " + MARKER)
        app.button[0].click().run()
        assert not app.exception
        run = app.session_state["investigations"][0]
        assert run.answer == "No pods found."
        assert run.trace_id in [code.value for code in app.code]
        app.selectbox[0].select(None).run()
        assert not app.code
        app.selectbox[0].select(0).run()
        assert run.trace_id in [code.value for code in app.code]
        assert bind.return_value.invoke.call_count == 2
        return run.trace_id


def test_streamlit_http_trace_and_history(signals, monkeypatch):
    spans, metrics = signals
    monkeypatch.setenv("GROQ_API_KEY", "fake-key")
    with (
        http_mcp() as url,
        patch("k8s_tools.kubernetes_client"),
        patch("k8s_tools.client.CoreV1Api") as api,
    ):
        api.return_value.list_namespaced_pod.return_value = SimpleNamespace(items=[], metadata=None)
        monkeypatch.setenv("K8S_MCP_URL", url)
        trace_id = submit_pod_lookup()

    trace = spans.get_finished_spans()
    assert all(f"{span.context.trace_id:032x}" == trace_id for span in trace)
    assert sorted(span.name for span in trace) == sorted([
        "investigation", "mcp.connect", "mcp.list_tools", "groq.invoke", "mcp.call_tool",
        "kubernetes.lookup", "groq.invoke",
    ])
    by_name = {span.name: span for span in trace}
    parent = by_name["kubernetes.lookup"].parent
    assert parent.is_remote and parent.span_id == by_name["mcp.call_tool"].context.span_id
    assert by_name["investigation"].parent is None
    assert by_name["mcp.call_tool"].parent.span_id == by_name["investigation"].context.span_id
    run, = points(metrics, "investigations")
    assert run.value == 1 and run.attributes == {"entry_point": "streamlit", "outcome": "completed"}


def test_recovered_permission_failure(signals, in_process_mcp, monkeypatch, capsys):
    spans, metrics = signals
    monkeypatch.setenv("GROQ_API_KEY", "fake-key")
    monkeypatch.setattr(sys, "argv", ["cluster_agent.py", MARKER])
    with (
        patch.object(ChatGroq, "bind_tools") as bind,
        patch("k8s_tools.kubernetes_client"),
        patch("k8s_tools.client.CoreV1Api") as api,
    ):
        bind.return_value.invoke.side_effect = [lookup("get_pod_logs", pod=MARKER), AIMessage(content="Denied")]
        api.return_value.read_namespaced_pod_log.side_effect = ApiException(status=403, reason=MARKER)
        assert cluster_agent.main() == 0
    output = capsys.readouterr()
    assert output.out == "Denied\n" and re.search(r"Trace ID: [0-9a-f]{32}", output.err)
    run, = points(metrics, "investigations")
    tool, = points(metrics, "tool.duration")
    assert run.value == 1 and run.attributes["outcome"] == "completed"
    assert tool.count == 1 and tool.attributes == {
        "tool": "get_pod_logs", "outcome": "failed", "error_category": "tool_error",
    }
    server = next(span for span in spans.get_finished_spans() if span.name == "kubernetes.lookup")
    assert server.attributes["error_category"] == "permission_denied"
    assert server.status.is_ok is False and not server.events


def test_missing_and_partial_node(signals, in_process_mcp):
    async def run():
        async with in_process_mcp() as client:
            with pytest.raises(KubernetesToolError):
                await call_kubernetes_tool(client, "get_node", {"node": MARKER})
            return await call_kubernetes_tool(client, "get_node", {"node": MARKER, "include_events": True})

    with patch("k8s_tools.kubernetes_client") as kube, patch("k8s_tools.client.CoreV1Api") as api:
        api.return_value.read_node.side_effect = [ApiException(status=404, reason=MARKER), api.return_value]
        api.return_value.list_event_for_all_namespaces.side_effect = ApiException(status=403, reason=MARKER)
        kube.return_value.__enter__.return_value.sanitize_for_serialization.return_value = {"node": MARKER}
        assert "events_error" in asyncio.run(run())
    outcomes = {(p.attributes["outcome"], p.attributes["error_category"])
                for p in points(signals[1], "lookup.duration")}
    assert outcomes == {("failed", "not_found"), ("partial", "events_unavailable")}


@pytest.mark.parametrize("path", ["retry", "round_limit"])
def test_model_control_paths(path, signals, in_process_mcp):
    model = ChatGroq(model=investigate.DEFAULT_MODEL, api_key="fake-key")
    with (
        patch.object(ChatGroq, "bind_tools") as bind,
        patch.object(ChatGroq, "invoke", return_value=AIMessage(content="summary")),
        patch("cluster_agent.call_kubernetes_tool", return_value={}),
    ):
        if path == "retry":
            malformed = AIMessage(content="", invalid_tool_calls=[{"name": "invalid", "args": MARKER}])
            bind.return_value.invoke.side_effect = [malformed, AIMessage(content="retried")]
        else:
            bind.return_value.invoke.return_value = lookup()
        with telemetry.investigation("cluster_cli"):
            cluster_agent.ask_cluster(MARKER, model)

    spans, metrics = signals
    calls = [span.attributes for span in spans.get_finished_spans() if span.name == "groq.invoke"]
    if path == "retry":
        assert [(c["phase"], c["outcome"]) for c in calls] == [("selection", "failed"), ("retry", "completed")]
        assert points(metrics, "model.retries")[0].value == 1
        assert not points(metrics, "investigation.round_limits")
    else:
        assert [c["round"] for c in calls] == [1, 2, 3, 4, 5, 6, 6]
        assert calls[-1]["phase"] == "round_limit_summary"
        assert points(metrics, "investigation.round_limits")[0].value == 1
        assert not points(metrics, "model.retries")


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_offline_logs(source, signals, tmp_path, monkeypatch):
    path = tmp_path / "input"
    path.write_text(MARKER)
    monkeypatch.setattr(sys, "stdin", io.StringIO(MARKER))
    monkeypatch.setattr(sys, "argv", ["investigate.py", str(path) if source == "file" else "-"])
    monkeypatch.setenv("GROQ_API_KEY", MARKER)
    observation = investigate.Observation(analysis="unknown", lines=[1])
    report = investigate.Investigation(
        incident="Test", status="unknown", severity="unknown", confidence="low", summary=MARKER,
        rca=observation, impact=observation, remediation=[],
    )
    with patch.object(ChatGroq, "with_structured_output") as analyst:
        analyst.return_value.invoke.return_value = report
        assert investigate.main() == 0
    spans = signals[0].get_finished_spans()
    assert [span.name for span in spans] == ["groq.invoke", "logs.analyze", "investigation"]
    assert spans[0].parent.span_id == spans[1].context.span_id


def test_pod_log_payload_stays_out_of_telemetry(signals, in_process_mcp, monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", MARKER)
    monkeypatch.setattr(sys, "argv", ["cluster_agent.py", MARKER])
    with (
        patch.object(ChatGroq, "bind_tools") as bind,
        patch("k8s_tools.kubernetes_client"),
        patch("k8s_tools.client.CoreV1Api") as api,
    ):
        bind.return_value.invoke.return_value = lookup("get_pod_logs", pod=MARKER)
        api.return_value.read_namespaced_pod_log.return_value = MARKER
        assert cluster_agent.main() == 0
    assert capsys.readouterr().out == MARKER + "\n"
    assert {span.name for span in signals[0].get_finished_spans()} >= {
        "groq.invoke", "kubernetes.lookup", "mcp.call_tool", "investigation",
    }


def test_cli_without_collector():
    # Run through interpreter exit, including SDK atexit handlers.
    program = """
from unittest.mock import patch
import sys, investigate
sys.argv = ['investigate.py', '-']
with patch('investigate.investigate', return_value='report'):
    raise SystemExit(investigate.main())
"""
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        for endpoint in ("", f"http://127.0.0.1:{unused.getsockname()[1]}"):
            env = {**os.environ, "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint, "GROQ_API_KEY": "fake-key"}
            result = subprocess.run(
                [sys.executable, "-c", program], env=env, cwd=ROOT, input=MARKER,
                capture_output=True, text=True, timeout=10, check=False,
            )
            assert result.returncode == 0 and result.stdout == "report\n"
            assert bool(re.search(r"Trace ID: [0-9a-f]{32}", result.stderr)) == bool(endpoint)
            assert MARKER not in result.stderr
