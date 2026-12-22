# Changelog

All notable changes to this project are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [14.5.0] - 2026-10-05

First tagged release (Serv00 edition).

### Added
- Multi-account Telegram session management (Telethon)
- Remote admin bot (aiogram) with phone and QR login flows
- Two-factor authentication with an encrypted local vault
- Media saving with a custom reply command and backup-channel delivery
- Local SQLite history and optional Google Drive synchronization
- Serv00 deployment guide (`docs/SERV00.md`) and startup script
- MIT license, CI workflow and `.env.example`

### Changed
- Codebase split into the `telegram_master/` package; the original monolithic version is preserved in `archive/`

[14.5.0]: https://github.com/Theupx/Telegram-Master/releases/tag/v14.5.0
