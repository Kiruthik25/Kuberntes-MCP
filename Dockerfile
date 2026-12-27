FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 app
USER app
COPY telemetry.py ./

FROM runtime AS agent-runtime
COPY cluster_agent.py investigate.py k8s_mcp_client.py mcp_client.py ./

FROM agent-runtime AS agent
ENTRYPOINT ["python", "cluster_agent.py"]

FROM runtime AS mcp
COPY k8s_mcp_server.py k8s_mcp_client.py mcp_Server.py mcp_client.py k8s_tools.py ./
EXPOSE 8765
ENTRYPOINT ["python", "mcp_Server.py"]

FROM agent-runtime AS streamlit
COPY streamlit_app.py ./
EXPOSE 8501
ENTRYPOINT ["python", "-m", "streamlit", "run", "streamlit_app.py", "--server.address=0.0.0.0", "--server.headless=true", "--browser.gatherUsageStats=false"]
