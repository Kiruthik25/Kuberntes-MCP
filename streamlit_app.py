"""Local Streamlit interface for the Kubernetes cluster agent."""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv
from groq import APIConnectionError, APIError, AuthenticationError, BadRequestError
from langchain_core.exceptions import OutputParserException
from langchain_groq import ChatGroq

import cluster_agent
import telemetry
from mcp_client import KubernetesMCPConnectionError


@dataclass
class InvestigationRun:
    question: str
    tool_calls: list[tuple[str, dict]] = field(default_factory=list)
    answer: str | None = None
    error: str | None = None
    trace_id: str | None = None


def run_agent(
    question: str, on_tool_call: Callable[[str, dict], None]
) -> tuple[str | None, str | None]:
    load_dotenv(Path(__file__).resolve().with_name(".env"))
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None, "Set GROQ_API_KEY in .env or in your shell and try again."

    try:
        model = ChatGroq(
            model=os.getenv("GROQ_MODEL") or cluster_agent.DEFAULT_MODEL,
            api_key=api_key,
            temperature=0,
            timeout=60,
        )
        answer = cluster_agent.ask_cluster(question, model, on_tool_call=on_tool_call)
    except AuthenticationError:
        return None, "Groq rejected the credentials. Check GROQ_API_KEY and try again."
    except APIConnectionError:
        return None, "Could not reach Groq. Check your network connection and try again."
    except BadRequestError as error:
        if cluster_agent.groq_error_code(error) == "tool_use_failed":
            return None, "The Groq model could not select a tool. Try rephrasing your question."
        return None, "Groq rejected the request. Check GROQ_MODEL and try again."
    except APIError:
        return None, "Groq could not complete the request. Check your account or try again later."
    except KubernetesMCPConnectionError as error:
        return None, str(error)
    except (ValueError, OutputParserException):
        return None, "The agent could not process the response. Try rephrasing your question."

    if not answer.strip():
        return None, "The agent returned an empty response. Try again."
    return answer, None


def show_tool_call(container, name: str, arguments: dict) -> None:
    container.code(f"{name}({json.dumps(arguments, ensure_ascii=False)})", language=None)


def show_investigation(run: InvestigationRun, should_run: bool) -> None:
    state = "error" if run.error else "complete"
    activity = st.status("Agent activity", expanded=True, state="running" if should_run else state)
    if should_run:
        def record_tool_call(name: str, arguments: dict) -> None:
            run.tool_calls.append((name, arguments))
            show_tool_call(activity, name, arguments)

        load_dotenv(Path(__file__).resolve().with_name(".env"))
        with telemetry.investigation("streamlit") as investigation:
            run.trace_id = investigation.trace_id
            run.answer, run.error = run_agent(run.question, record_tool_call)
            if run.error:
                investigation.fail("agent_error")
        activity.update(state="error" if run.error else "complete")
    else:
        for name, arguments in run.tool_calls:
            show_tool_call(activity, name, arguments)

    if not run.tool_calls:
        activity.caption("No Kubernetes tools called.")
    if getattr(run, "trace_id", None):
        activity.caption("Trace ID")
        activity.code(run.trace_id, language=None)
    if run.error:
        st.error(run.error)
    elif run.answer:
        st.markdown(run.answer)


def main() -> None:
    st.set_page_config(page_title="Kubernetes Investigation", initial_sidebar_state="expanded")
    st.title("Kubernetes Investigation")
    st.caption("Ask about pods, nodes, deployments, and logs in your active cluster.")
    st.divider()

    history = st.session_state.setdefault("investigations", [])
    with st.form("investigation", clear_on_submit=True):
        question = st.text_area(
            "Kubernetes question", placeholder="List pods in the default namespace"
        ).strip()
        submitted = st.form_submit_button("Run investigation", type="primary")

    new_index = None
    if submitted:
        if question:
            new_index = len(history)
            history.append(InvestigationRun(question))
            st.session_state["selected_investigation"] = new_index
        else:
            st.warning("Enter a Kubernetes question to run an investigation.")

    st.sidebar.header("Conversation history")
    if not history:
        st.sidebar.caption("Your investigations will appear here.")
        return

    selected_index = st.sidebar.selectbox(
        "Open an investigation",
        options=list(reversed(range(len(history)))),
        index=None,
        format_func=lambda i: f"{i + 1}. {' '.join(history[i].question.split())}",
        key="selected_investigation",
    )
    if selected_index is None:
        return

    run = history[selected_index]
    with st.chat_message("user"):
        st.text(run.question)
    with st.chat_message("assistant"):
        show_investigation(run, should_run=selected_index == new_index)


if __name__ == "__main__":
    main()
