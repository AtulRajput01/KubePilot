FROM python:3.12-slim

WORKDIR /app

# Install core runtime dependencies
RUN pip install --no-cache-dir kubernetes requests

# Copy application source files, static UI, and skill (no sample README bundled as default context)
COPY server.py k8s_gateway.py parlant_agent.py app.py context_store.py auth.py skill_harness.py ./
COPY static/ ./static/
COPY skills/ ./skills/

RUN mkdir -p /app/data

ENV PORT=8080
ENV DEFAULT_NAMESPACE="all"
ENV KUBEPILOT_DB_PATH="/app/data/kubepilot.db"
ENV KUBEPILOT_CONTEXT_DOCS=""

EXPOSE 8080

CMD ["python3", "server.py"]
