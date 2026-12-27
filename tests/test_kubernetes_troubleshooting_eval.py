import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from deepeval import assert_test
from deepeval.metrics import GEval, ToolCorrectnessMetric
from deepeval.test_case import LLMTestCase, SingleTurnParams, ToolCall, ToolCallParams
from dotenv import load_dotenv
from kubernetes import client
from langchain_groq import ChatGroq

import cluster_agent
from test_pod_listing_eval import GroqJudge


CASES = json.loads(Path(__file__).with_name("kubernetes_troubleshooting.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_kubernetes_troubleshooting(case, in_process_mcp):
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        pytest.skip("Set GROQ_API_KEY to run the Groq-backed evaluation.")
    model = ChatGroq(
        model=os.getenv("GROQ_MODEL") or cluster_agent.DEFAULT_MODEL,
        api_key=key, temperature=0, timeout=60,
    )
    judge = GroqJudge(ChatGroq(
        model=os.getenv("GROQ_JUDGE_MODEL") or model.model_name,
        api_key=key, temperature=0, timeout=60,
    ))
    target = case["target"]
    uid = f'{target}-uid'
    namespace = case.get("namespace")
    evidence = case["evidence"]
    calls = []

    def record_call(name, arguments):
        calls.append(ToolCall(name=name, input_parameters=arguments))

    with (
        client.ApiClient() as serializer,
        patch("k8s_tools.config.new_client_from_config") as config,
        patch("k8s_tools.client.CoreV1Api", spec=client.CoreV1Api) as core_api,
        patch("k8s_tools.client.AppsV1Api", spec=client.AppsV1Api) as apps_api,
    ):
        config.return_value.__enter__.return_value = serializer
        api = core_api.return_value
        for method in (
            "read_namespaced_pod", "read_node", "list_namespaced_event",
            "list_event_for_all_namespaces", "read_namespaced_pod_log",
            "list_namespaced_pod", "list_pod_for_all_namespaces",
        ):
            getattr(api, method).side_effect = AssertionError(f"Unexpected API call: {method}")
        apps_api.return_value.read_namespaced_deployment.side_effect = AssertionError(
            "Unexpected deployment lookup"
        )
        events = [
            client.CoreV1Event(
                metadata=client.V1ObjectMeta(),
                involved_object=client.V1ObjectReference(uid=uid),
                reason=reason, message=message, type="Warning",
            )
            for reason, message in evidence.get("events", [])
        ]

        if namespace is None:
            def read_node(name, **_):
                assert name == target
                return client.V1Node(
                    metadata=client.V1ObjectMeta(name=target, uid=uid),
                    spec=client.V1NodeSpec(),
                    status=client.V1NodeStatus(conditions=evidence["conditions"]),
                )

            def list_node_events(*, field_selector, **_):
                assert field_selector == f"involvedObject.kind=Node,involvedObject.uid={uid}"
                return client.CoreV1EventList(items=events)

            api.read_node.side_effect = read_node
            api.list_event_for_all_namespaces.side_effect = list_node_events
            expected_tools = [ToolCall(
                name="get_node", input_parameters={"node": target, "include_events": True},
            )]
        else:
            def read_pod(name, pod_namespace, **_):
                assert (name, pod_namespace) == (target, namespace)
                return client.V1Pod(
                    metadata=client.V1ObjectMeta(name=target, namespace=namespace, uid=uid),
                    spec=client.V1PodSpec(
                        containers=[client.V1Container(name="app")],
                        node_name=evidence.get("node"),
                    ),
                    status=client.V1PodStatus(
                        phase=evidence["phase"],
                        conditions=evidence.get("conditions"),
                        container_statuses=evidence.get("containers"),
                    ),
                )

            def list_pod_events(event_namespace, *, field_selector, **_):
                assert event_namespace == namespace
                assert field_selector == (
                    f"involvedObject.kind=Pod,involvedObject.name={target},involvedObject.uid={uid}"
                )
                return client.CoreV1EventList(items=events)

            api.read_namespaced_pod.side_effect = read_pod
            api.list_namespaced_event.side_effect = list_pod_events
            arguments = {"pod": target, "namespace": namespace}
            expected_tools = [ToolCall(name="get_pod_status", input_parameters=arguments)]
            if events:
                expected_tools.append(ToolCall(
                    name="get_pod_events", input_parameters={**arguments, "pod_uid": uid},
                ))

        output = cluster_agent.ask_cluster(case["prompt"], model, on_tool_call=record_call)

    assert_test(
        LLMTestCase(
            input=case["prompt"], actual_output=output,
            expected_output=case["expected_output"],
            tools_called=calls, expected_tools=expected_tools,
        ),
        [
            ToolCorrectnessMetric(
                model=judge, threshold=1.0, should_exact_match=True,
                evaluation_params=[ToolCallParams.INPUT_PARAMETERS],
            ),
            GEval(
                name="Kubernetes incident diagnosis",
                evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
                evaluation_steps=[
                    case["criterion"],
                    "Accept equivalent wording and ordering. Score below 8 out of 10 if "
                    "the diagnosis omits decisive evidence or asserts an unsupported cause.",
                ],
                threshold=0.8, model=judge,
            ),
        ],
    )
