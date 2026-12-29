# Contributing

## Local development

Use Python 3.11 or newer. CI runs regression tests on 3.11 and 3.15.
Python 3.12 through 3.14 remain supported but
are not individual matrix entries. Python 3.10 is no longer supported following
its upstream end of life in October 2026. Code quality checks and dependency
auditing run on Python 3.15.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

`requirements-dev.txt` includes runtime requirements and pinned development tools.
Production installations continue to use only `requirements.txt`; the existing
`python -m deye2mqtt` and systemd installation paths are unchanged. Keep your local
configuration outside the repository. Development and tests need no hardware,
serial device, external MQTT broker or production credentials.

Renovate is the selected dependency update tool; its configuration is handled
separately. Dependabot Alerts remain enabled for security monitoring. All updates
require manual review before merging.

## Branches, commits and pull requests

Branch from `main`. Use a descriptive name such as `fix/config-loading`,
`feat/sensor-validation` or `<issue-number>-short-description`.
Use short English commit subjects with a prefix such as `fix:`, `feat:`, `docs:`,
`test:` or `ci:`. Keep related changes together.

Check existing issues and open pull requests before starting overlapping work.
For substantial changes, discuss the intended behavior in an issue first.
Open a pull request against `main` describing the outcome, relevant changes and
validation. Link related issues with `Refs #123`, or `Closes #123` when resolved.
Explain compatibility changes and any effect on bus safety. Keep the diff focused;
avoid unrelated formatting. Preserve contributor attribution and copyright notices.
One maintainer reviews this project; no separate approval process is required for
routine contributions. All new public documentation and discussions should be in
English. Contributions use the repository's existing MIT license.

## Testing and code quality

Run the same checks as CI from the repository root with the virtual environment
active:

```sh
python -m ruff check .
python -m yamllint --strict .
python -m pip check
python -m compileall -q deye2mqtt main.py tests
python -m pytest
python -m pip_audit -r requirements-dev.txt --strict --progress-spinner off
```

The audit runs on Python 3.15 in a separate `Dependency audit` job and resolves
runtime and development requirements for that interpreter. This job is advisory:
keep it out of the required status checks. Findings and service errors leave the
job failed so they remain visible, while the other jobs run independently.
Required checks are `Code quality`, `Tests (Python 3.11)` and `Tests (Python 3.15)`;
update the main ruleset when changing the matrix or check names.

The audit needs internet access to PyPI; the tests run offline. On a restricted
machine, pass `--cache-dir /tmp/deye-audit-cache` to `pip_audit` if needed.
Run on the CI Python versions when changing compatibility-sensitive code.
Ruff checks likely defects without enforcing a new formatting style. YAML checks
cover syntax, duplicate keys and ambiguous boolean values, including future workflow
and Compose files. Neither tool rewrites files automatically.

Add regression tests under `tests/` using pytest's normal `test_*.py` naming;
CI discovers new tests automatically. Prefer behavior visible to callers and
synthetic fixtures or mocks over internal state assertions. Preserve isolation:
never open production devices or contact a live broker in tests. Tests using
local sockets or virtual serial ports must clean up resources and have bounded
waits. Existing defects have narrowly scoped `xfail(strict=True)` tests of the
correct behavior, with a reason explaining each known limitation.
Do not broaden expected failures or suppress warnings to make a check pass.
When fixing a known defect, remove its marker in the same PR.

## Backward compatibility and passive monitoring

Preserve both `ivg_reader` and standalone `polling`, existing YAML keys and aliases,
sensor conversions, MQTT topics and installation paths. Document intentional
changes and provide migration guidance. Runtime dependencies remain separate from
development tools; dependency upgrades belong in focused changes.

The IVG NetSync must remain the only active Modbus master on a shared RS485 bus.
In `ivg_reader`, never initialize an active Modbus client or transmit requests.
Observe existing traffic only; validate CRC and correlate requests and responses
before exposing sensor values. Monitoring is strictly read-only in both modes:
no inverter writes, MQTT control commands, forwarding, manipulation, middleware or
proxying. Use active `polling` only on a bus without another master.

## Security

Remove passwords, tokens, private addresses, hostnames, serial numbers and raw
production traffic from examples, logs and attachments. Debug logs can contain
register values and local device identifiers; review them before sharing. Do not
log entire configurations or credentials. Use synthetic values in tests.

CI uses read-only repository access, pinned action commits, hosted runners and no
production secrets. Keep external pull requests unprivileged; never execute their
code through `pull_request_target` or a privileged downstream workflow. Review
dependency changes and licenses. Report suspected security vulnerabilities through
GitHub's private vulnerability reporting if enabled; do not post exploit details
or credentials in a public issue.
