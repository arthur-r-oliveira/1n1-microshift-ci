# Security policy

## Reporting a vulnerability

Please don't open a public issue. Use GitHub's private reporting instead: **Security → Report a vulnerability** on this repository. Expect a first reply within five working days.

Reports are especially welcome for:
- anything that would let a pull request or an outside contributor run code on the self-hosted lab runner;
- lab identifiers (hostnames, IPs, MACs, domain) or secrets in workflow logs, artifacts or the published dashboard;
- weaknesses in the test workloads (`apps/`) that would matter if someone copied them into production.

## How the lab is protected

- Pull requests run only the `lint` job, on a GitHub-hosted runner. Deploy, test, publish and teardown run on the self-hosted runner only for `main` (push, schedule and dispatch by maintainers).
- Lab identifiers are GitHub secrets, masked in logs. `tools/run_tests.py` redacts them from every result, and `tools/publish.py` refuses to publish a result that still contains a private IP, a MAC address or a lab hostname.
- `tools/secret_scan.py` runs in CI and as a pre-commit hook.

## Scope

The workloads in `apps/` are test fixtures: OPC-UA runs with security mode None and the store has no authentication. Don't deploy them outside a lab.
