FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY runner.py tools.py prompts.py /app/

# Non-root user; /workspace is the only place the agent can touch.
RUN useradd --create-home --uid 1000 agent \
    && mkdir /workspace && chown agent:agent /workspace
USER agent
WORKDIR /workspace

ENTRYPOINT ["python", "/app/runner.py"]
