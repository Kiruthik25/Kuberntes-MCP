"""Serve read-only Kubernetes lookups over MCP."""

import asyncio
import os
from functools import wraps

from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from urllib3.exceptions import HTTPError

from k8s_mcp_client import mcp_port
from k8s_tools import (
    get_deployment_history,
    get_node,
    get_pod_events,
    get_pod_logs,
    get_pod_status,
    list_pods,
)


def kubernetes_tool(fn):
    @wraps(fn)
    async def run(**arguments):
        try:
            return await asyncio.to_thread(fn, **arguments)
        except ConfigException as error:
            raise ToolError("Could not load kubeconfig or in-cluster credentials.") from error
        except ApiException as error:
            if error.status in (401, 403):
                message = "Check the server's Kubernetes credentials and resource permissions."
            elif error.status == 404:
                message = "Check the resource name, namespace, and active context."
            else:
                message = "Check the active context and requested resource."
            raise ToolError(f"Kubernetes returned HTTP {error.status}. {message}") from error
        except (HTTPError, OSError) as error:
            raise ToolError("Could not reach Kubernetes. Check the server's context and network.") from error
        except ValueError as error:
            raise ToolError(str(error)) from error

    return run


def create_server() -> MCPServer:
    server = MCPServer("kubernetes-investigation")

    for tool in (list_pods, get_pod_status, get_pod_logs, get_pod_events, get_deployment_history, get_node):
        
        server.add_tool(
            kubernetes_tool(tool.func),
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
            structured_output=tool is not get_pod_logs,
        )
    return server


if __name__ == "__main__":
    port = mcp_port()
    hosts = [item.strip() for item in os.getenv("K8S_MCP_ALLOWED_HOSTS", "").split(",") if item.strip()]
    create_server().run(
        "streamable-http", host=os.getenv("K8S_MCP_HOST", "127.0.0.1"), port=port,
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", *hosts],
            allowed_origins=[f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}"],
        ),
    )
