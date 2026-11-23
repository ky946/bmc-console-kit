# Develop ConsoleKit

Run the examples from the repository root. The development environment uses
Python 3.12 to match the container images, [uv](https://docs.astral.sh/uv/),
Go 1.23.1 or newer, and Make. `uv sync` creates a project-local `.venv` and
installs both Kubernetes extras and the development dependencies from `uv.lock`.

```sh
uv sync --locked --python 3.12 --all-extras
make test-unit
```

`make test-unit` runs pytest, Ruff, and `go test ./...` in the operator
module. Once the dependencies are installed, the suite runs locally using
fake API clients and controlled protocol fixtures.

## Find the code

| Change | Start here | Focused tests |
| --- | --- | --- |
| Ironic start, observe, stop or reopen | [Conductor provider](../consolekit/integrations/ironic.py) and [Kubernetes session client](../consolekit/core/kube.py) | `uv run --locked --all-extras pytest -q tests/test_ironic.py tests/test_kube.py` |
| General API, access tickets or browser routes | [Gateway](../consolekit/gateway/app.py) and [identity and ticket format](../consolekit/gateway/auth.py) | `uv run --locked --all-extras pytest -q tests/test_gateway.py tests/test_auth.py` |
| Target claims, credentials, proxy or admission | [Operator](../operator/) and [CRD schemas](../chart/bmc-console-kit-crds/crds/) | `(cd operator && go test ./...)` |
| RFB input, deadlines or backend transport | [Runtime](../consolekit/runtime/) and [backends](../consolekit/backends/) | `uv run --locked --all-extras pytest -q tests/test_rfb.py tests/test_runtime.py tests/test_backends.py` |
| New backend plugin or platform adapter | [Extension interfaces](../contracts/README.md) and [site profiles](profiles/README.md) | Run the relevant focused tests, then exercise the plugin or adapter through the corresponding fixture or emulator. |

## Build images

Docker builds the Python runtime and gateway from the repository root. The Go
operator has its own build context. Set `image_root` to a registry path your
test cluster can pull, and choose a unique tag for the build.

```sh
image_root=registry.example.org/consolekit
tag=dev-$(git rev-parse --short HEAD)

docker build --target runtime -t "$image_root/runtime:$tag" .
docker build --target gateway -t "$image_root/gateway:$tag" .
docker build -t "$image_root/operator:$tag" operator/

for component in runtime gateway operator; do
  image="$image_root/$component:$tag"
  docker push "$image"
  docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image"
done
```

Use the matching registry digest references in the
[Helm values](deployment.md#prepare-the-namespace-and-values). The gateway
image is needed for general BMC access. The Ironic provider is a Python wheel
installed in the existing conductor image.

## Choose a verification path

| Check | Required environment | What to verify |
| --- | --- | --- |
| `make test-unit` | CPU workstation with the development tools | Session lifecycle, admission, proxy ownership, RFB handling, gateway and backend behavior with local fixtures. |
| [`make test-load`](verification.md#load-and-backend-adoption) | CPU workstation with the development tools | Concurrent loopback RFB streams, reconnects, pacing, and gateway socket limits. |
| [`make test-backend`](operator-guide.md#adopt-a-backend) | CPU workstation with uv and Python 3.12 | Build and install a separate backend wheel, then exercise its entry point and console transport in a fresh environment. |
| [Browser fixture](firmware.md#fixture-smoke-test) | Docker with Compose and Playwright Chromium | Stock noVNC shows the fixture framebuffer, types `KIT42` once, and reconnects. |
| [Chart lint and render](#check-the-charts) | Helm 3 | Both workload configurations render, along with the CRDs. |
| [CRD API integration](#test-the-crds) | Go and Kubernetes envtest binaries | The API server installs both CRDs, accepts valid resources and status updates, and enforces the lifecycle rules. |
| [Kubernetes install and smoke tests](deployment.md#verify-the-installation) | Disposable Kubernetes cluster with NetworkPolicy support, an approved target and either the general HTTPS route or an Ironic conductor | The webhook admits the configured producer, sessions reach `Ready`, an unrelated Pod cannot reach RFB directly, the browser can attach, and close reaches `Closed`. |
| [OpenBMC reference firmware](firmware.md#required-openbmc-reference-test) | CPU Linux machine with QEMU and the pinned firmware | Required firmware qualification for trusted TLS, authenticated video, input, reconnect, read-only mode, and cleanup. |
| [Supplied firmware in emulation](firmware-emulation.md) | A compatible emulator, bootable BMC image, test login, and controlled host screen | Reach the firmware's own KVM endpoint and verify video, exact input, reconnect, read-only mode, and cleanup without a physical node. |
| Site hardware qualification | The intended BMC model, firmware and browser route | Validate display, keyboard, pointer, long connections, reconnect, and recovery on the exact deployment profile. |

Use the [graphical validation guide](verification.md) for browser, firmware
and native proxy checks.

## Check the charts

These checks run without a Kubernetes API. The example values contain
placeholder CA data and digest references for offline rendering.

```sh
helm lint chart/bmc-console-kit-crds
helm template consolekit-crds chart/bmc-console-kit-crds --include-crds
for values in docs/examples/site-values.yaml docs/examples/ironic-values.yaml; do
  helm lint chart/bmc-console-kit -f "$values"
  helm template consolekit chart/bmc-console-kit --namespace consolekit -f "$values"
done
```

Follow the deployment smoke tests to verify webhook TLS, admission, and traffic
policy against a real Kubernetes API.

## Test the CRDs

Use [envtest](https://book.kubebuilder.io/reference/envtest) binaries for
Kubernetes 1.32. The test starts an ephemeral API server and etcd locally and
installs the CRD files shipped in the Helm chart. To fetch the test binaries
and run the suite from the repository root:

```sh
KUBEBUILDER_ASSETS=$(
  go run sigs.k8s.io/controller-runtime/tools/setup-envtest@release-0.20 use -p path 1.32.0
)
export KUBEBUILDER_ASSETS
make test-crds
```

If the binaries are already available, set `KUBEBUILDER_ASSETS` to their
directory. Expect `TestCRDSchemas/ConsoleSession` and
`TestCRDSchemas/IronicConsoleProxy` to pass. The suite checks creation,
status writes, immutable session identity, close and reopen rules, and
External and Managed proxy schema constraints. It shuts down the local
control plane when finished. Use the [cluster smoke test](deployment.md#verify-the-installation)
to verify the webhook, reconciler, network policy, and browser route together.
