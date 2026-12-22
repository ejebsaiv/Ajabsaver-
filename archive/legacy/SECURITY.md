# Security Policy

## Supported Versions

Only the latest release on the `main` branch receives security fixes.

## Reporting a Vulnerability

Please **do not open a public issue** for security problems.

Use GitHub's private reporting instead:
**Security tab -> Report a vulnerability** in this repository.

Include, if possible:

- A short description of the problem and its impact
- Steps to reproduce
- The affected version or commit

You can expect an initial response within a few days.

## Handling Secrets

This project works with credentials that grant full account access:

- Telegram `.session` files
- `TELEGRAM_API_HASH`, bot tokens and the 2FA vault key
- Google service-account JSON

Never paste these in issues, pull requests or logs. If a secret was exposed:

1. Revoke or regenerate it immediately (BotFather for bot tokens, my.telegram.org for API credentials, and terminate the session from Telegram's Active Sessions).
2. Delete the leaked `.session` file.
3. Removing a secret from the latest commit is **not enough**; it remains in Git history.

## Scope

In scope: vulnerabilities in the code of this repository.
Out of scope: Telegram platform issues, third-party libraries (report those upstream), and misuse of the tool with accounts you are not authorized to use.
