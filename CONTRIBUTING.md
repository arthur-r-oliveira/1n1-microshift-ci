# Contributing

Issues and pull requests are welcome, especially new scenarios, corrections to the doc findings, and results from other hardware.

## What runs on your pull request

Only the `lint` job, on a GitHub-hosted runner: secret scan, yamllint, ansible-lint, Python syntax and the unit tests. The lab pipeline (deploy, test, publish, teardown) runs after a maintainer merges to `main`, because the lab is a self-hosted runner that must not execute unreviewed code.

Run the same checks locally before you push:

```bash
pip install -r requirements-ci.txt
python tools/secret_scan.py
yamllint -s ansible apps .github
(cd ansible && ansible-lint site.yml teardown.yml storage.yml)
python -m pytest -q tests
```

Enable the pre-commit secret scan once: `git config core.hooksPath .githooks`.

## Ground rules

- **No lab identifiers.** Hostnames, IPs, MACs and domains belong in `.env` or GitHub secrets, never in tracked files, issues or pasted logs.
- **Findings need evidence.** A change to `tools/findings.json` should say which tests and how many runs support it, and quote the article sentence it refers to. Single observations are reported as unconfirmed.
- **Gates follow the claim.** A test that checks a claim from the article should gate on a threshold close to that claim, and say so in its details.
- **Failures get an entry.** A failure you diagnose goes into `user-docs/FAILURES.md` with its root cause, fix and the test that guards it.
