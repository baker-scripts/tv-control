# Contributing

## Development

Run `pre-commit install` once per clone. It installs the commit and push hooks.
Commit-stage hooks run the PII guard, lint, format, and type checks. Pre-push runs the tests. These match CI.
Run everything with `pre-commit run --all-files --hook-stage pre-push`.
See the Development section of the README for the full setup.
