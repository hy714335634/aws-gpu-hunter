# Instructions for AI agents

- To deploy, configure, update or remove this project in an AWS account, read [SKILL.md](SKILL.md) and follow it.
- To work on the code: Python 3.9 or later; `pip install -r tests/requirements.txt`; `python3 -m unittest discover -s tests`;
  `shellcheck -S warning -x -e SC1090,SC1091,SC2034 deploy/*.sh prepare-regions.sh`; `python3 tests/local_sim.py` runs the
  console without an AWS account.
- Never commit `deploy/config.env`, `deploy/out/`, account IDs or credentials.
