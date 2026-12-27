import asyncio
import io
import socket
import sys
from unittest.mock import patch

import pytest
from kubernetes.client.exceptions import ApiException
from langchain_core.messages import AIMessage
from langchain_groq import ChatGroq

import cluster_agent
import investigate
import streamlit_app
from k8s_mcp_client import (
    KubernetesToolError,
    call_kubernetes_tool,
    list_kubernetes_tools,
)


def test_mcp_tool_schemas_and_kubernetes_errors(in_process_mcp):
    async def check_tools():
        async with in_process_mcp() as mcp:
            tools = {tool.name: tool for tool in await list_kubernetes_tools(mcp)}
            assert set(tools) == {
                "list_pods", "get_pod_status", "get_pod_logs", "get_pod_events",
                "get_deployment_history", "get_node",
            }
            assert all(tool.annotations.read_only_hint for tool in tools.values())
            assert "investigate" not in tools["get_pod_logs"].input_schema["properties"]
            with pytest.raises(KubernetesToolError):
                await call_kubernetes_tool(mcp, "get_pod_logs", {"pod": "test-pod", "tail_lines": 0})
            with pytest.raises(KubernetesToolError, match="HTTP 403.*permissions"):
                await call_kubernetes_tool(mcp, "get_pod_status", {"pod": "test-pod"})

    with patch("k8s_tools.kubernetes_client"), patch("k8s_tools.client.CoreV1Api") as core:
        core.return_value.read_namespaced_pod.side_effect = ApiException(status=403)
        asyncio.run(check_tools())


def test_agent_and_pod_cli_fetch_raw_logs_over_mcp(in_process_mcp, monkeypatch, capsys):
    logs = "2026-12-10T12:00:00Z test log\n"

    class LogModel:
        def bind_tools(self, tools):
            log_tool = next(tool["function"] for tool in tools if tool["function"]["name"] == "get_pod_logs")
            assert "investigate" in log_tool["parameters"]["properties"]
            return self

        def invoke(self, messages):
            return AIMessage(content="", tool_calls=[{
                "name": "get_pod_logs", "args": {"pod": "test-pod", "previous": True}, "id": "logs",
            }])

    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("GROQ_MODEL", investigate.DEFAULT_MODEL)
    monkeypatch.setattr(sys, "argv", ["investigate.py", "--pod", "test-pod", "--previous"])
    callbacks = []

    with (
        patch("k8s_tools.kubernetes_client"),
        patch("k8s_tools.client.CoreV1Api") as core,
        patch("investigate.investigate_pod_logs", return_value="test report") as analyze,
    ):
        read_logs = core.return_value.read_namespaced_pod_log
        read_logs.return_value = logs
        assert cluster_agent.ask_cluster(
            "Read the previous logs", LogModel(), on_tool_call=lambda *args: callbacks.append(args)
        ) == logs
        assert investigate.main() == 0
        analyze.assert_called_once_with(logs, investigate.DEFAULT_MODEL, "test-key")
        assert read_logs.call_count == 2
        assert all(call.kwargs["previous"] for call in read_logs.call_args_list)

    assert callbacks == [("get_pod_logs", {"pod": "test-pod", "previous": True})]
    assert capsys.readouterr().out == "test report\n"


def test_cluster_agent_analyzes_mcp_logs(in_process_mcp):
    model = ChatGroq(model=investigate.DEFAULT_MODEL, api_key="test-key")
    response = AIMessage(content="", tool_calls=[{
        "name": "get_pod_logs", "args": {"pod": "test-pod", "investigate": True}, "id": "logs",
    }])
    with (
        patch.object(ChatGroq, "bind_tools") as bind_tools,
        patch("k8s_tools.kubernetes_client"),
        patch("k8s_tools.client.CoreV1Api") as core,
        patch("cluster_agent.investigate_pod_logs", return_value="test report") as analyze,
        patch("cluster_agent.call_kubernetes_tool", wraps=call_kubernetes_tool) as call_tool,
    ):
        bind_tools.return_value.invoke.return_value = response
        core.return_value.read_namespaced_pod_log.return_value = "pod log\n"
        assert cluster_agent.ask_cluster("Analyze test-pod's logs", model) == "test report"

    assert call_tool.await_args.args[1:] == ("get_pod_logs", {"pod": "test-pod"})
    analyze.assert_called_once_with("pod log\n", investigate.DEFAULT_MODEL, "test-key")


def test_agent_uses_pod_identity_from_status_for_event_lookup(in_process_mcp):
    model = ChatGroq(model=investigate.DEFAULT_MODEL, api_key="test-key")
    status_target = {"pod": "test-pending", "namespace": "test-namespace"}
    mismatched_target = {**status_target, "pod": "test-pod", "pod_uid": "test-uid"}
    with (
        patch.object(ChatGroq, "bind_tools") as bind_tools,
        patch("cluster_agent.call_kubernetes_tool") as call_tool,
    ):
        bind_tools.return_value.invoke.side_effect = [
            AIMessage(content="", tool_calls=[{
                "name": "get_pod_status", "args": status_target, "id": "status",
            }]),
            AIMessage(content="", tool_calls=[{
                "name": "get_pod_events", "args": mismatched_target, "id": "events",
            }]),
            AIMessage(content="test answer"),
        ]
        call_tool.side_effect = [{**status_target, "pod_uid": "test-uid"}, {"events": []}]
        assert cluster_agent.ask_cluster("Investigate test-pending", model) == "test answer"

    assert call_tool.await_args.args[1:] == (
        "get_pod_events", {**status_target, "pod_uid": "test-uid"},
    )


def test_server_unavailable_and_offline_log_inputs(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("GROQ_MODEL", investigate.DEFAULT_MODEL)
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        monkeypatch.setenv("K8S_MCP_PORT", str(unused.getsockname()[1]))
        monkeypatch.setattr(sys, "argv", ["cluster_agent.py", "List pods"])
        assert cluster_agent.main() == 1
        assert "python k8s_mcp_server.py" in capsys.readouterr().err
        answer, error = streamlit_app.run_agent("List pods", lambda *_: None)
        assert answer is None and "python k8s_mcp_server.py" in error

        source = tmp_path / "pod.log"
        source.write_text("local log\n", encoding="utf-8")
        for argument in (str(source), "-"):
            monkeypatch.setattr(sys, "argv", ["investigate.py", argument])
            monkeypatch.setattr(sys, "stdin", io.StringIO("local log\n"))
            with patch("investigate.investigate", return_value="offline report") as analyze:
                assert investigate.main() == 0
                analyze.assert_called_once_with("local log\n", investigate.DEFAULT_MODEL, "test-key")
