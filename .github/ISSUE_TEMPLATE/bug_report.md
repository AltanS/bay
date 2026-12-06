---
name: Bug report
about: Something in Bay does not do what it says it does
title: "[bug] "
labels: bug
---

## Before you file

**Redact your infrastructure.** Do not paste real domains, IP addresses, API
tokens, SSH keys or vault contents into this issue. Replace them with
placeholder values (`example.com`, `192.0.2.10`, `<token>`). This repository is
scrubbed of that data on purpose and a leak scan runs in CI.

## Version

Output of `bay self version` (and optionally `bay status` from your fleet), or
the framework tag you are on:

```
```

## Where it happens

- [ ] Framework (this repo)
- [ ] Fleet repo (hosts, group_vars, bay.fleet.toml)
- [ ] Not sure

## The exact command

```bash
```

## What happened

Describe the failure. Paste the relevant output, redacted.

```
```

## What you expected

## Diagnostics

Output of `bay validate` and/or `bay doctor`, redacted:

```
```

## Environment

- Control machine OS:
- Target host OS:
- Python / `uv` version:
