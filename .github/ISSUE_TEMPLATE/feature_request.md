---
name: Feature request
about: Propose a change to the framework
title: "[feature] "
labels: enhancement
---

## The problem

What are you trying to do, and where does Bay get in the way? Describe the
situation before the solution.

## Proposed behaviour

What should Bay do instead? Be concrete: the command, the variable, or the
`bay.toml` / `bay.fleet.toml` field.

## Alternatives considered

What did you try, and why was it not enough?

## Where does it belong?

- [ ] The framework (a role, the CLI, a playbook)
- [ ] A fleet's `bay.toml`, `bay.fleet.toml`, or `group_vars/`
- [ ] Not sure

Bay is deliberately small. Anything a fleet can already express in its own
`bay.toml`, `bay.fleet.toml`, or `group_vars/` usually belongs there, not here.

## Anything else

Links, prior art, a sketch of the config you want to write.
