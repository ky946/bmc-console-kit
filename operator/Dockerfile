# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

FROM golang:1.26.11-bookworm AS build
WORKDIR /build
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN CGO_ENABLED=0 go build -p 4 -trimpath -ldflags="-s -w" -o /consolekit-operator .

FROM scratch
COPY --from=build /consolekit-operator /consolekit-operator
USER 65532:65532
ENTRYPOINT ["/consolekit-operator"]
