# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

.PHONY: test-unit test-crds test-load test-backend test-firmware
COVERAGE_DIR ?= $(CURDIR)/artifacts/coverage
coverage_path := $(abspath $(COVERAGE_DIR))

.PHONY: test-coverage
test-coverage: export COVERAGE_FILE := $(coverage_path)/.coverage
test-coverage:
	mkdir -p "$(COVERAGE_DIR)"
	uv run --locked --all-extras coverage erase
	uv run --locked --all-extras coverage run -m pytest -q
	uv run --locked --all-extras coverage combine
	uv run --locked --all-extras coverage report --show-missing
	uv run --locked --all-extras coverage html -d "$(COVERAGE_DIR)/python"
	cd operator && go test -count=1 -coverprofile="$(coverage_path)/go.out" ./... && go tool cover -html="$(coverage_path)/go.out" -o "$(coverage_path)/operator.html"

test-unit:
	uv run --locked --all-extras pytest -q
	uv run --locked --all-extras ruff check .
	cd operator && go test ./...

test-crds:
	cd operator && go test -tags=integration -count=1 -run '^TestCRDSchemas$$' -v .

test-load:
	uv run --locked --all-extras python -m tests.load

test-backend:
	uv run --locked --all-extras python -m tests.backend_adoption

.PHONY: test-serial test-firmware-serial
test-firmware-serial:
	uv run --locked --all-extras python -m tests.firmware.serial --credentials-directory "$(FIRMWARE_CREDENTIALS)"

test-serial:
	uv run --locked --all-extras python -m tests.serial_recovery

test-firmware:
ifdef FIRMWARE_PROFILE
	uv run --locked --all-extras python -m tests.firmware.run --profile "$(FIRMWARE_PROFILE)"
else
	uv run --locked --all-extras python -m tests.firmware.reference --credentials-directory "$(FIRMWARE_CREDENTIALS)"
endif

.PHONY: test-serial-rack test-serial-sol
test-serial-rack:
	uv run --locked --with pyserial==3.5 python -m tests.rack_serial

test-serial-sol:
	uv run --locked python -m tests.sol_emulator

.PHONY: test-serial-load test-rfc2217-load
test-serial-load:
	uv run --locked --all-extras python -m tests.serial_load

test-rfc2217-load:
	uv run --locked python -m tests.rfc2217_load
