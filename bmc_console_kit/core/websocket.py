# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Open a WebSocket to the approved origin only."""

from websockets.asyncio.client import connect


class DirectConnect(connect):
    def process_redirect(self, exc):
        # Credentials and the session route belong to the original origin.
        return exc
