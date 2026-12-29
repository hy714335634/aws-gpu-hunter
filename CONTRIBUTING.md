# Contributing

Issues and pull requests are welcome.

## Set up

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r tests/requirements.txt
python3 -m unittest discover -s tests
python3 tests/local_sim.py          # console without an AWS account, http://127.0.0.1:8765/#key=demo
```

Lint the scripts with `shellcheck -S warning -x -e SC1090,SC1091,SC2034 deploy/*.sh prepare-regions.sh` and check the
console with `node --check web/app.js`. CI runs all of these.

## Guidelines

- Shell scripts must stay idempotent, default to a dry run, and run on both AWS CloudShell and macOS bash 3.2.
- Add or update a test for behaviour changes in `src/`.
- Scope IAM permissions to this project's resources (tag or name conditions).
- Never commit account IDs, credentials, `deploy/config.env` or `deploy/out/`.
- Describe how you verified a change, especially anything that touches AWS resources.
