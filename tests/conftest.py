from contextlib import AsyncExitStack, asynccontextmanager

import pytest
from mcp import Client

import cluster_agent
import k8s_mcp_client
import mcp_client
from k8s_mcp_server import create_server


@pytest.fixture
def mcp_server():
    return create_server()


@pytest.fixture
def in_process_mcp(monkeypatch, mcp_server):
    """Use the real MCP tool handlers with synthetic Kubernetes data."""
    @asynccontextmanager
    async def connect():
        stack = AsyncExitStack()
        mcp = await stack.enter_async_context(Client(mcp_server))
        try:
            yield mcp
        finally:
            await stack.aclose()

    monkeypatch.setattr(cluster_agent, "open_kubernetes_mcp", connect)
    monkeypatch.setattr(k8s_mcp_client, "open_kubernetes_mcp", connect)
    monkeypatch.setattr(mcp_client, "open_kubernetes_mcp", connect)
    return connect
