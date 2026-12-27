import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from deepeval import assert_test
from deepeval.metrics import GEval, ToolCorrectnessMetric
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import LLMTestCase, SingleTurnParams, ToolCall, ToolCallParams
from dotenv import load_dotenv
from kubernetes import client
from langchain_groq import ChatGroq
from pydantic import BaseModel

import cluster_agent


class GroqJudge(DeepEvalBaseLLM):
    def __init__(self, chat: ChatGroq):
        self.chat = chat
        super().__init__(model=chat.model_name)

    def load_model(self):
        return self.chat

    def get_model_name(self) -> str:
        return f"Groq ({self.chat.model_name})"

    def generate(self, prompt: str, schema: type[BaseModel] | None = None):
        if schema is None:
            return self.chat.invoke(prompt).text
        return self.chat.with_structured_output(schema, method="json_mode").invoke(
            self.json_prompt(prompt, schema)
        )

    async def a_generate(self, prompt: str, schema: type[BaseModel] | None = None):
        if schema is None:
            return (await self.chat.ainvoke(prompt)).text
        return await self.chat.with_structured_output(
            schema, method="json_mode"
        ).ainvoke(self.json_prompt(prompt, schema))

    @staticmethod
    def json_prompt(prompt: str, schema: type[BaseModel]) -> str:
        return f"{prompt}\nReturn only JSON conforming to this schema: {json.dumps(schema.model_json_schema())}"


def test_list_pods_in_namespace(in_process_mcp):
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    if not os.getenv("GROQ_API_KEY"):
        pytest.skip("Set GROQ_API_KEY to run the Groq-backed evaluation.")
    case = json.loads(Path(__file__).with_name("pod_listing.json").read_text())
    model = ChatGroq(
        model=os.getenv("GROQ_MODEL") or cluster_agent.DEFAULT_MODEL,
        api_key=os.environ["GROQ_API_KEY"],
        temperature=0,
        timeout=60,
    )
    judge = GroqJudge(
        ChatGroq(
            model=os.getenv("GROQ_JUDGE_MODEL") or model.model_name,
            api_key=os.environ["GROQ_API_KEY"],
            temperature=0,
            timeout=60,
        )
    )
    namespace = case["expected_tool"]["input_parameters"]["namespace"]
    pods = []
    for pod in case["pods"]:
        containers = [
            client.V1Container(name=f"app-{index}") for index in range(pod["total"])
        ]
        pods.append(
            client.V1Pod(
                metadata=client.V1ObjectMeta(name=pod["name"], namespace=namespace),
                status=client.V1PodStatus(
                    phase=pod["phase"],
                    container_statuses=[
                        client.V1ContainerStatus(
                            name=container.name,
                            image="app:test",
                            image_id="",
                            ready=index < pod["ready"],
                            restart_count=pod["restarts"] if index == 0 else 0,
                        )
                        for index, container in enumerate(containers)
                    ],
                ),
                spec=client.V1PodSpec(containers=containers),
            )
        )
    calls = []

    def record_call(name: str, arguments: dict) -> None:
        calls.append(ToolCall(name=name, input_parameters=arguments))

    with (
        patch("k8s_tools.config.new_client_from_config"),
        patch("k8s_tools.client.CoreV1Api") as core_api,
    ):
        core_api.return_value.list_namespaced_pod.side_effect = (
            lambda namespace, **_: client.V1PodList(
                items=pods if namespace == "boutique" else []
            )
        )
        actual_output = cluster_agent.ask_cluster(
            case["prompt"], model, on_tool_call=record_call
        )

    test_case = LLMTestCase(
        input=case["prompt"],
        actual_output=actual_output,
        expected_output=case["expected_output"],
        tools_called=calls,
        expected_tools=[ToolCall(**case["expected_tool"])],
    )
    assert_test(
        test_case,
        [
            ToolCorrectnessMetric(
                model=judge,
                threshold=1.0,
                should_exact_match=True,
                evaluation_params=[ToolCallParams.INPUT_PARAMETERS],
            ),
            GEval(
                name="Pod listing correctness",
                evaluation_params=[
                    SingleTurnParams.ACTUAL_OUTPUT,
                    SingleTurnParams.EXPECTED_OUTPUT,
                ],
                evaluation_steps=[
                    "Check that all ten expected pod names are listed in boutique, with "
                    "the expected readiness and restart counts.",
                    "Accept Succeeded for Completed and Pending for ImagePullBackOff. "
                    "Ignore pod age and time since restart because the tool omits them.",
                    "Accept any wording or ordering. Score below 8 out of 10 for any "
                    "missing or extra pod, incorrect namespace, readiness, status, or restart count.",
                ],
                threshold=0.8,
                model=judge,
            ),
        ],
    )
