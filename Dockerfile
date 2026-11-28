# One image definition, two targets that share every layer but the last:
#   docker build .                     -> the FastAPI service (last stage is the default)
#   docker build --target agentcore .  -> AgentCore Runtime (CDK builds this one, for ARM64)
FROM python:3.12-slim AS base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY triage ./triage
COPY app ./app
COPY policies ./policies
RUN useradd --create-home appuser
USER appuser
# /app is owned by root, so a SQLite file there can't be created by appuser. Only used
# with STORE=sqlite; in AWS the runtime uses DynamoDB.
ENV TRIAGE_DB=/home/appuser/triage.db

FROM base AS agentcore
# BedrockAgentCoreApp serves POST /invocations and GET /ping on 0.0.0.0:8080.
EXPOSE 8080
CMD ["python", "-m", "app.agentcore_entry"]

FROM base AS api
EXPOSE 8000
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
