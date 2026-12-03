<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# Contributing to BMC Console Kit

## Develop and test

Run `make test-unit` before submitting a change. For changes to Helm, the
operator, or the Kubernetes API, also run the chart and CRD checks. For
console changes, exercise the matching fixture or emulator and include the
backend, protocol, reproduction steps, and expected behavior in the change.
[Tool requirements and test commands](docs/development.md)

For documentation changes, describe the prerequisites, commands and expected
behavior so another developer can repeat the check. Keep dated run reports,
site inventories and raw logs outside the source tree.

## Submit a change

Sign off each commit. For reviews hosted on Gerrit, configure a Git name and
email that match your Gerrit account, then use `git-review` to submit the
change. [Gerrit workflow](https://docs.opendev.org/opendev/infra-manual/latest/gettingstarted.html)

```sh
git review -s
git switch -c describe-your-change
git add -- path/to/changed-file
git commit -s
git review
```

Review the [Developer Certificate of Origin](https://developercertificate.org/)
before signing off. Keep the Gerrit `Change-Id` when uploading another
patchset. Disclose material AI assistance with an `Assisted-By` trailer.
The Gerrit review shows Zuul results and links to the test logs.

## Report a problem

Include the BMC Console Kit version, backend or adapter, and a reproducible
test case. Redact console contents, credentials, identity tokens, and site
addresses from public logs. For suspected security issues, contact a project
maintainer through a private channel before sharing the details.
