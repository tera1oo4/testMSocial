FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/agent

RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 --shell /usr/sbin/nologin agent \
    && mkdir -p /opt/agent /var/lib/agent/state /var/lib/agent/memory /var/lib/agent/backups \
                /var/log/agent /keys \
    && chown -R agent:agent /var/lib/agent /var/log/agent /keys

WORKDIR /opt/agent
COPY agent /opt/agent/agent

# Instructions/policy/code are owned by root and read-only for the agent user.
RUN chmod -R a-w /opt/agent \
    && for cmd in ask status approve reject reply; do \
         printf '#!/bin/sh\nexec python3 -m agent.cli %s "$@"\n' "$cmd" > /usr/local/bin/$cmd; \
         chmod 0755 /usr/local/bin/$cmd; \
       done \
    && printf '#!/bin/sh\nexec python3 -m agent.cli "$@"\n' > /usr/local/bin/agent-cli \
    && chmod 0755 /usr/local/bin/agent-cli

USER agent
CMD ["python3", "-m", "agent.daemon"]
