# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

ARG CONSOLEKIT_RUNTIME_IMAGE
FROM ghcr.io/astral-sh/uv:0.10.9 AS uv-tool
FROM $CONSOLEKIT_RUNTIME_IMAGE AS plugin-build
USER 0
COPY --from=uv-tool /uv /usr/local/bin/uv
COPY example_transport-0.1.0-py3-none-any.whl /tmp/
RUN uv pip install --python /opt/venv/bin/python --no-deps /tmp/example_transport-0.1.0-py3-none-any.whl \
    && uv pip check --python /opt/venv/bin/python \
    && /opt/venv/bin/python -c "from bmc_console_kit.core.backend import backend_factory; backend_factory('example-loopback')"

FROM $CONSOLEKIT_RUNTIME_IMAGE
COPY --from=plugin-build /opt/venv /opt/venv
