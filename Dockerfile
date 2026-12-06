FROM python:3.11-slim

WORKDIR /app

# Pure stdlib core (zero third-party runtime packages required for CLI / local-llm / stdio MCP)
COPY *.py pyproject.toml LICENSE README.md llms.txt ./
COPY plugins ./plugins
COPY skills ./skills
COPY bin ./bin

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV AGY_GEMINI_BRIDGE_ROOT=/tmp/agy-gemini-bridge/bridge_work

CMD ["python3", "-B", "plugins/agy-gemini-bridge/scripts/mcp_server.py"]
