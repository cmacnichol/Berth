# Domain docs

This repository has a single context: one glossary and one design document. There are no ADR files.

## Before exploring, read these

- **`CONTEXT.md`** at the repo root: the glossary.
- **`docs/design.md`**: every decision and why. Read the sections that touch the area you are about to work in. "Considered and not chosen" lists options that were already turned down.
- **`CONTEXT.local.md`** (gitignored, may be absent): real paths and host facts. Never copy them into tracked files, commit messages or issues.

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a proposal, a hypothesis or a test name), use the term as `CONTEXT.md` defines it, and not a word it lists under "Avoid". If the concept is missing there, either the project does not use it or it is a real gap: note it for `domain-modeling`.

## Say so when a proposal goes against a decision

Name the section of `docs/design.md` that it contradicts. Do not override the decision silently.
