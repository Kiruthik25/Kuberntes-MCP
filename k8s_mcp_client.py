"""Local MCP connection used by the investigation entry points."""

import os
from contextlib import AsyncExitStack, asynccontextmanager

from httpx2 import AsyncClient, Timeout
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent, Tool

POD_LOGS_TOOL = "get_pod_logs"


class KubernetesMCPConnectionError(RuntimeError):
    """The local MCP server could not complete a protocol request."""


class KubernetesToolError(ValueError):
    """Kubernetes could not complete an MCP tool call."""


def mcp_port() -> int:
    try:
        port = int(os.getenv("K8S_MCP_PORT", "8765"))
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise ValueError("K8S_MCP_PORT must be an integer from 1 to 65535.")
    return port


def mcp_url() -> str:
    return os.getenv("K8S_MCP_URL") or f"http://127.0.0.1:{mcp_port()}/mcp"


def connection_error() -> KubernetesMCPConnectionError:
    hint = (
        "Check that the MCP service is running and verify K8S_MCP_URL."
        if os.getenv("K8S_MCP_URL")
        else "Run `python k8s_mcp_server.py` and check that both processes use the same K8S_MCP_PORT."
    )
    return KubernetesMCPConnectionError(
        f"Could not reach the Kubernetes MCP server at {mcp_url()}. {hint}"
    )


@asynccontextmanager
async def open_kubernetes_mcp():
    endpoint = mcp_url()
    async with AsyncClient(trust_env=False, timeout=Timeout(45, connect=5)) as http:
        stack = AsyncExitStack()
        transport = streamable_http_client(endpoint, http_client=http)
        try:
            mcp = await stack.enter_async_context(Client(transport, read_timeout_seconds=45))
        except Exception as error:
            # The HTTP transport can also raise a task-group error during negotiation.
            raise connection_error() from error
        try:
            yield mcp
        finally:
            await stack.aclose()


async def list_kubernetes_tools(mcp: Client) -> list[Tool]:
    try:
        return (await mcp.list_tools()).tools
    except Exception as error:
        raise connection_error() from error


def result_text(result: CallToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


async def call_kubernetes_tool(mcp: Client, name: str, arguments: dict) -> dict | str:
    try:
        result = await mcp.call_tool(name, arguments)
    except Exception as error:
        raise connection_error() from error
    if result.is_error:
        raise KubernetesToolError(result_text(result) or f"Kubernetes tool {name} failed.")
    if name == POD_LOGS_TOOL:
        logs = result_text(result)
        if logs:
            return logs
    elif isinstance(result.structured_content, dict):
        return result.structured_content
    raise KubernetesMCPConnectionError(f"The Kubernetes MCP server returned invalid data for {name}.")


async def fetch_pod_logs(arguments: dict) -> str:
    async with open_kubernetes_mcp() as mcp:
        logs = await call_kubernetes_tool(mcp, POD_LOGS_TOOL, arguments)
    assert isinstance(logs, str)
    return logs
