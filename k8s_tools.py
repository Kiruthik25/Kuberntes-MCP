"""Read-only Kubernetes lookups for the MCP server."""

import json
import os
import re
from typing import Any

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from langchain_core.tools import tool
from urllib3.exceptions import HTTPError

POD_LIMIT = 100
HISTORY_LIMIT = 50
REQUEST_TIMEOUT = (5, 20)


def kubernetes_client() -> client.ApiClient:
    kubeconfig = os.getenv("KUBECONFIG")
    if not kubeconfig and os.getenv("KUBERNETES_SERVICE_HOST"):
        configuration = client.Configuration()
        config.load_incluster_config(client_configuration=configuration)
        return client.ApiClient(configuration=configuration)
    return config.new_client_from_config(config_file=kubeconfig or None)


def resource_target(name: str, namespace: str, prefixes: set[str]) -> tuple[str, str]:
    name, namespace = name.strip(), namespace.strip()
    prefix, _, basename = name.partition("/")
    if prefix in prefixes and "/" in name:
        name = basename
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", name) or not re.fullmatch(
        r"[a-z0-9][a-z0-9-]*", namespace
    ):
        raise ValueError("Specify a valid resource name and a single namespace.")
    return name, namespace


@tool(parse_docstring=True)
def get_pod_logs(
    pod: str,
    namespace: str = "default",
    container: str | None = None,
    tail_lines: int = 100,
    previous: bool = False,
) -> str:
    """Fetch timestamped Kubernetes logs for troubleshooting or incident analysis.

    Args:
        pod: Pod name, optionally prefixed with pod/, pods/, or po/.
        namespace: Namespace containing the pod. Defaults to default.
        container: Container name when needed to identify the log stream.
        tail_lines: Positive number of recent lines to request. Defaults to 100.
        previous: Fetch the previous terminated container instance when true.

    Returns:
        The timestamped log text from the requested container instance.
    """
    pod, namespace = resource_target(pod, namespace, {"po", "pod", "pods"})
    if tail_lines < 1:
        raise ValueError("Choose a positive number of log lines.")
    with kubernetes_client() as api_client:
        api = client.CoreV1Api(api_client)
        options = dict(
            name=pod, namespace=namespace, container=container,
            tail_lines=tail_lines, previous=previous, timestamps=True,
            _request_timeout=REQUEST_TIMEOUT,
        )
        try:
            logs = api.read_namespaced_pod_log(**options)
        except ApiException as error:
            raise ValueError(log_error(error, namespace, pod)) from error
    if not logs.strip():
        raise ValueError("The pod returned no logs. Check the container or try --previous.")
    return logs


def log_error(error: ApiException, namespace: str, pod: str) -> str:
    message = f"Could not fetch logs for {namespace}/{pod} (HTTP {error.status})."
    if error.status == 400:
        try:
            detail = json.loads(error.body or "{}")
        except (ValueError, TypeError):
            detail = {}
        if isinstance(detail, dict) and isinstance(detail.get("message"), str):
            return f"{message} {detail['message']}"
        return f"{message} Check the container name and whether the container has started."
    if error.status == 403:
        return f"{message} Check get permission on pods/log."
    if error.status == 404:
        return f"{message} Check the pod name and namespace."
    return message


def list_pages(list_resources, *args, **options):
    continuation = None
    while True:
        page = list_resources(
            *args, limit=100, _continue=continuation,
            _request_timeout=REQUEST_TIMEOUT, **options,
        )
        yield from page.items
        continuation = page.metadata._continue if page.metadata else None
        if not continuation:
            return


def event_details(event):
    series = event.series
    observed = (
        (series.last_observed_time if series else None)
        or event.last_timestamp or event.event_time
        or event.first_timestamp or event.metadata.creation_timestamp
    )
    return {
        "timestamp": observed.isoformat() if observed else None,
        "type": event.type,
        "reason": event.reason,
        "message": event.message,
        "count": (series.count if series else event.count) or 1,
    }


@tool(parse_docstring=True)
def get_node(node: str, include_events: bool = False) -> dict[str, Any]:
    """Read live details for one Kubernetes node and optionally its retained events.

    Args:
        node: Exact cluster-scoped node name, optionally prefixed with node/.
        include_events: Fetch retained events when investigating a node issue.

    Returns:
        Node conditions, cordon state, taints, capacity, allocatable resources,
        system information, and optional events.
    """
    node, _ = resource_target(node, "default", {"node"})
    with kubernetes_client() as api_client:
        api = client.CoreV1Api(api_client)
        try:
            target = api.read_node(node, _request_timeout=REQUEST_TIMEOUT)
        except ApiException as error:
            if error.status == 403:
                raise ValueError("Node lookup denied. Check get permission on nodes.") from error
            if error.status == 404:
                raise ValueError(f"Node {node} was not found.") from error
            raise
        status = target.status
        result = api_client.sanitize_for_serialization({
            "node": node,
            "conditions": status.conditions or [],
            "cordoned": bool(target.spec.unschedulable),
            "taints": target.spec.taints or [],
            "capacity": status.capacity or {},
            "allocatable": status.allocatable or {},
            "node_info": status.node_info,
        })
        if include_events:
            selector = f"involvedObject.kind=Node,involvedObject.uid={target.metadata.uid}"
            try:
                events = [
                    event_details(event) for event in list_pages(
                        api.list_event_for_all_namespaces, field_selector=selector
                    )
                ]
            except (ApiException, HTTPError) as error:
                result["events_error"] = (
                    f"Event lookup failed (HTTP {error.status})."
                    if isinstance(error, ApiException) else "Event lookup failed."
                )
            else:
                events.sort(key=lambda event: event["timestamp"] or "", reverse=True)
                result["events"] = events[:HISTORY_LIMIT]
                result["events_truncated"] = len(events) > HISTORY_LIMIT
    return result


@tool(parse_docstring=True)
def get_pod_status(pod: str, namespace: str = "default") -> dict[str, Any]:
    """Read one pod's live readiness, scheduling conditions, and container states.

    Args:
        pod: Exact pod name, optionally prefixed with pod/, pods/, or po/.
        namespace: Namespace containing the pod. Defaults to default.

    Returns:
        Pod phase, node, conditions, and regular and init container states.
    """
    pod, namespace = resource_target(pod, namespace, {"po", "pod", "pods"})
    with kubernetes_client() as api_client:
        api = client.CoreV1Api(api_client)
        target = api.read_namespaced_pod(pod, namespace, _request_timeout=REQUEST_TIMEOUT)
        status = target.status
        return api_client.sanitize_for_serialization({
            "pod": pod,
            "namespace": namespace,
            "pod_uid": target.metadata.uid,
            "node": target.spec.node_name,
            "phase": status.phase,
            "reason": status.reason,
            "message": status.message,
            "conditions": status.conditions or [],
            "containers": status.container_statuses or [],
            "init_containers": status.init_container_statuses or [],
        })


@tool(parse_docstring=True)
def get_pod_events(pod: str, namespace: str = "default", pod_uid: str | None = None) -> dict[str, Any]:
    """Fetch retained Kubernetes events for a named pod, including warnings.

    Args:
        pod: Pod name, optionally prefixed with pod/, pods/, or po/.
        namespace: Namespace containing the pod. Defaults to default.
        pod_uid: UID from get_pod_status to limit events to the current pod.

    Returns:
        The pod and namespace, up to 50 event records newest first, and a
        truncated flag. An empty list means no matching events are retained.
    """
    pod, namespace = resource_target(pod, namespace, {"po", "pod", "pods"})
    events = []
    with kubernetes_client() as api_client:
        api = client.CoreV1Api(api_client)
        selector = f"involvedObject.kind=Pod,involvedObject.name={pod}"
        if pod_uid is not None:
            if not re.fullmatch(r"[a-zA-Z0-9-]+", pod_uid):
                raise ValueError("Specify a valid pod UID.")
            selector += f",involvedObject.uid={pod_uid}"
        for event in list_pages(api.list_namespaced_event, namespace, field_selector=selector):
            events.append({**event_details(event), "pod_uid": event.involved_object.uid})
    events.sort(key=lambda event: event["timestamp"] or "", reverse=True)
    return {
        "pod": pod, "namespace": namespace, "events": events[:HISTORY_LIMIT],
        "truncated": len(events) > HISTORY_LIMIT,
    }


@tool(parse_docstring=True)
def get_deployment_history(deployment: str, namespace: str = "default") -> dict[str, Any]:
    """Fetch retained rollout revisions for a named Kubernetes Deployment.

    Args:
        deployment: Deployment name, optionally prefixed with deploy/, deployment/, or deployments/.
        namespace: Namespace containing the Deployment. Defaults to default.

    Returns:
        The deployment and namespace, up to 50 revisions newest first with
        ReplicaSet names, container images and change causes, and a truncated flag.
    """
    deployment, namespace = resource_target(
        deployment, namespace, {"deploy", "deployment", "deployments"}
    )
    revisions = []
    with kubernetes_client() as api_client:
        api = client.AppsV1Api(api_client)
        target = api.read_namespaced_deployment(
            deployment, namespace, _request_timeout=REQUEST_TIMEOUT
        )
        for replica_set in list_pages(api.list_namespaced_replica_set, namespace):
            metadata = replica_set.metadata
            if not any(
                owner.controller and owner.kind == "Deployment" and owner.uid == target.metadata.uid
                for owner in metadata.owner_references or []
            ):
                continue
            annotations = metadata.annotations or {}
            revision = annotations.get("deployment.kubernetes.io/revision", "")
            if not re.fullmatch(r"[0-9]+", revision):
                continue
            revisions.append({
                "revision": int(revision),
                "replica_set": metadata.name,
                "images": {
                    container.name: container.image
                    for container in replica_set.spec.template.spec.containers
                },
                "change_cause": annotations.get("kubernetes.io/change-cause"),
            })
    revisions.sort(key=lambda revision: revision["revision"], reverse=True)
    return {
        "deployment": deployment, "namespace": namespace,
        "revisions": revisions[:HISTORY_LIMIT], "truncated": len(revisions) > HISTORY_LIMIT,
    }


@tool(parse_docstring=True)
def list_pods(namespace: str = "default") -> dict[str, Any]:
    """List live Kubernetes pods and their phase, readiness, and restart counts.

    Args:
        namespace: Namespace to list. Use '*' for all namespaces.

    Returns:
        A dictionary with the requested namespace, pod summaries, and a
        truncated flag indicating whether more pods are available.
    """
    namespace = namespace.strip()
    if not namespace:
        raise ValueError("Provide a namespace name or '*' for all namespaces.")

    with kubernetes_client() as api_client:
        api = client.CoreV1Api(api_client)
        options = {"limit": POD_LIMIT, "_request_timeout": (5, 20)}
        if namespace == "*":
            page = api.list_pod_for_all_namespaces(**options)
        else:
            page = api.list_namespaced_pod(namespace, **options)

    pods = []
    for pod in page.items:
        statuses = pod.status.container_statuses or []
        pods.append(
            {
                "namespace": pod.metadata.namespace,
                "name": pod.metadata.name,
                "phase": pod.status.phase,
                "ready_containers": sum(status.ready for status in statuses),
                "total_containers": len(pod.spec.containers),
                "restarts": sum(status.restart_count for status in statuses),
            }
        )

    return {
        "namespace": namespace,
        "pods": pods,
        "truncated": bool(page.metadata and page.metadata._continue),
    }
