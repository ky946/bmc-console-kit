.PHONY: test-unit test-firmware
test-unit:
	uv run --locked --all-extras pytest -q
	uv run --locked --all-extras ruff check .
	cd operator && go test ./...

test-firmware:
	uv run --locked --all-extras python -m tests.firmware.run $(if $(FIRMWARE_PROFILE),--profile "$(FIRMWARE_PROFILE)",)
