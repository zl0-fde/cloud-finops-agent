# The API, which also serves the React UI (web/) at /, and the daily memory job.
#
#   docker compose up            # the usual way, see compose.yaml
#   docker build -t finops-agent .
#
# One image, two commands:
#   python -m finops_agent.api.serve      (default; UI and API on port 8000)
#   python -m finops_agent.memory         (the daily summary, from cron)
#
# Nothing secret is built in. The image holds code and synthetic data only; the
# Claude API key and the database password come from the environment at run time.

# The base image can come from a mirror, e.g. --build-arg PYTHON_IMAGE=<registry>/python:3.11-slim
ARG PYTHON_IMAGE=python:3.11-slim
ARG NODE_IMAGE=node:22-slim

# The React UI: a static build, no Node at run time.
FROM ${NODE_IMAGE} AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# The base image's pip and setuptools can carry known vulnerabilities.
RUN pip install --upgrade pip "setuptools>=84.1"
# Dependencies first, so a code change does not reinstall them.
COPY pyproject.toml README.md ./
RUN mkdir finops_agent && touch finops_agent/__init__.py \
    && pip install ".[personal]" \
    && pip uninstall -y cloud-finops-agent
COPY finops_agent ./finops_agent
RUN pip install --no-deps ".[personal]"
# Nothing installs packages at run time: drop the installers from the app's venv
# too (pip vendors parts of an old setuptools, a known-vulnerability finding).
# No runtime dependency imports pkg_resources.
RUN pip uninstall --yes setuptools wheel \
    && python -m pip uninstall --yes pip \
    && ! ls /opt/venv/lib/python*/site-packages | grep -E '^(pip|setuptools|wheel)([-_.]|$)'

FROM ${PYTHON_IMAGE}
# /app/gold: synthetic Gold data, part of the image and opened read-only.
# /data:     only used without Postgres (SQLite files); mount a volume there to keep them.
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    FINOPS_HOST=0.0.0.0 \
    FINOPS_PORT=8000 \
    FINOPS_GOLD_PATH=/app/gold/small.duckdb \
    FINOPS_STORE_URL=/data/finops.db \
    FINOPS_WEB_DIR=/app/web
# Security updates for the OS packages of the base image (glibc, OpenSSL...).
RUN apt-get update \
    && apt-get upgrade --yes --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
# The app runs from /opt/venv (copied below). The base image's own installers,
# including the copies ensurepip keeps, are not needed at run time; left in the
# image they are known-vulnerability findings.
RUN find /usr/local/lib -depth \( -name 'pip' -o -name 'pip-*' -o -name 'setuptools' \
        -o -name 'setuptools-*' -o -name 'wheel' -o -name 'wheel-*' -o -name '_distutils_hack' \
        -o -name 'distutils-precedence.pth' \) -path '*python3*' -exec rm -rf {} + \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3* \
    && ! find / -xdev \( -name 'setuptools-*' -o -name 'pip-*' \) -not -path '/proc/*' | grep .
RUN useradd --create-home --uid 10001 finops \
    && mkdir -p /data /app \
    && chown finops:finops /data /app
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY --from=web --chown=finops:finops /web/dist ./web
USER finops
# Build the synthetic Gold data into the image: a cold start then takes seconds.
RUN python -m finops_agent.synthetic --small --output /app/gold/small.duckdb
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --retries=5 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ['FINOPS_PORT']+'/healthz',timeout=2)"
CMD ["python", "-m", "finops_agent.api.serve"]
