.PHONY: test-unit test-crds test-load test-backend test-firmware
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

test-firmware:
ifdef FIRMWARE_PROFILE
	uv run --locked --all-extras python -m tests.firmware.run --profile "$(FIRMWARE_PROFILE)"
else
	uv run --locked --all-extras python -m tests.firmware.reference --credentials-directory "$(FIRMWARE_CREDENTIALS)"
endif
