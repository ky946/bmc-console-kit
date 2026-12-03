# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

FROM python:3.12-slim-bookworm AS python-base
COPY --from=ghcr.io/astral-sh/uv:0.10.9 /uv /uvx /usr/local/bin/
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never PYTHONDONTWRITEBYTECODE=1
WORKDIR /build
COPY pyproject.toml uv.lock LICENSE NOTICE ./
COPY bmc_console_kit ./bmc_console_kit

FROM python-base AS runtime-build
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm AS runtime
RUN apt-get update && apt-get install --no-install-recommends -y ipmitool && rm -rf /var/lib/apt/lists/*
COPY --from=runtime-build /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
ENTRYPOINT ["consolekit-runtime"]

FROM python-base AS gateway-build
RUN uv sync --locked --no-dev --no-editable --extra gateway

FROM debian:bookworm-slim AS fixture-viewer
RUN apt-get update && apt-get install --no-install-recommends -y novnc websockify && rm -rf /var/lib/apt/lists/*
USER 65532:65532

FROM python:3.12-slim-bookworm AS gateway
COPY --from=fixture-viewer /usr/share/novnc /usr/share/novnc
COPY --from=gateway-build /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
ENTRYPOINT ["consolekit-gateway"]
