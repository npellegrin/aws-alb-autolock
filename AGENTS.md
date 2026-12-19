# Agent instructions

## Language
- Write code, comments, documentation and user-facing messages in English.

## Token economy
- Be concise: no filler, no restating the obvious.
- Read only the files the task needs; no broad repository scans.
- Ignore build output and caches: `.aws-sam/`, `__pycache__/`, `.pytest_cache/`, `.venv/`.

## Code
- Keep it simple, stupid (KISS): choose the simplest solution that works.
- Prefer readability and performance over complex solutions.
- Follow clean code and clean architecture: clear names, small single-purpose functions,
  separated concerns, no speculative abstractions.
- Comment only when useful: explain why, not what.
- Humans review this code: keep it readable and diffs focused.

## Project
- `src/app.py`: both Lambda handlers; `template.yaml`: AWS SAM stack;
  `scripts/unlock.sh`: operator CLI; `tests/`: pytest with moto.
- The poll function must never be able to unlock: do not grant it `DeleteRule`.
- Run `pytest` after changing `src/` or `tests/`.
