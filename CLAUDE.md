@AGENTS.md

# Prism

This repository is Prism, a fork of Dify, deployed at https://prism.uiocloud.no.
The repository is public: never write secrets, server addresses or log output
into files, commits, issues or pull requests.

## On the production or staging server

- Configuration tasks (monitoring/Grafana, GitHub, Google and Feide sign-in)
  are in `deploy/production-setup.md`. Follow its ground rules.
- Never print `docker/.env` or any secret value. Tell the person which setting
  names to add; they type the values themselves. Check a setting only with a
  count, e.g. `grep -c '^NAME=.' docker/.env`.
- Ask before running `deploy/rebuild`, restarting or recreating containers, or
  deleting data or volumes.
- Ask before committing or pushing anything from the server.
