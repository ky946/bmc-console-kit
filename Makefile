.PHONY: test-unit test-firmware
test-unit:
	uv run --locked --all-extras pytest -q
	uv run --locked --all-extras ruff check .
	cd operator && go test ./...

test-firmware:
ifdef FIRMWARE_PROFILE
	uv run --locked --all-extras python -m tests.firmware.run --profile "$(FIRMWARE_PROFILE)"
else
	uv run --locked --all-extras python -m tests.firmware.reference --credentials-directory "$(FIRMWARE_CREDENTIALS)"
endif
