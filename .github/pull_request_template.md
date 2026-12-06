## What changed

## Why

What problem does this solve? Link the issue if there is one.

## Checklist

- [ ] `make test` passes
- [ ] `make lint` passes
- [ ] `CHANGELOG.md` has an entry for this change
- [ ] Docs updated (`README.md`, `docs/`, role `defaults/main.yml` header comments)
- [ ] Generated docs updated if CLI/docs/alerts changed (`make docs` and `make toc`)
- [ ] No real domains, IP addresses or credentials in the diff (`bash scripts/leak-scan.sh`)

## Release note

Framework releases go through `make release VERSION=X.Y.Z`. It bumps
`version.yml`, `pyproject.toml`, and `uv.lock`, commits, tags and pushes in one
step. Never tag or push a release by hand — operators update with
`bay self update`, and a hand-written tag leaves `version.yml` and
`pyproject.toml` behind.
