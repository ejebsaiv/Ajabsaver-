#!/usr/bin/env python3
"""Replace custom Secret Chat block with painor/telethon-secret-chat standard API (exact text match)."""

from pathlib import Path

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")
BACKUP = TARGET.with_suffix(".py.bak2")
REQUIREMENTS = Path("Railway_version/requirements.txt")


def main():
    if not BACKUP.exists():
        BACKUP.write_text(TARGET.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"✅ Backup: {BACKUP}")

    code = TARGET.read_text(encoding="utf-8")

    if "standard_sc_pragmatic_v2_marker" in code:
        print("Already patched.")
        return

    # ── 1) requirements.txt ──
    if REQUIREMENTS.exists():
        req = REQUIREMENTS.read_text(encoding="utf-8")
        lines = [l for l in req.splitlines() if l.strip() and not l.strip().startswith("tg-secret")]
        joined = "\n".join(lines)
        if "telethon-secret-chat" not in joined:
            lines.append("telethon-secret-chat>=0.2")
        REQUIREMENTS.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("✅ requirements.txt updated (tg-secret removed, telethon-secret-chat kept)")

    # ── 2) Fix import block ──
    old_import = (
        "try:\n"
        "    from tg_secret import SecretChatManager\n"
        "except ImportError:\n"
        "    try:\n"
        "        from telethon_secret_chat import SecretChatManager\n"
        "    except ImportError:\n"
        "        SecretChatManager = None, Button"
    )
    new_import = (
        "try:\n"
        "    from telethon_secret_chat import SecretChatManager\n"
        "except ImportError:\n"
        "    SecretChatManager = None"
    )
    if old_import in code:
        code = code.replace(old_import, new_import, 1)
        print("✅ Import fixed (tg-secret removed, None, Button bug fixed)")
    else:
        print("ℹ Import block already correct or different")

    # ── 3) Replace SC init block (exact text) ──
    old_block = '''    if SecretChatManager is not None:
        try:
            def _on_secret_created(chat, created_by_me):
                if created_by_me:
                    logger.info("Secret chat: our request was accepted by %s", chat)
                else:
                    logger.info("Secret chat: we accepted request from %s", chat)

            secret_mgr = SecretChatManager(
                client,
                auto_accept=True,
                new_chat_created=_on_secret_created,
            )

            async def _secret_replier(event):
                try:
                    text = getattr(getattr(event, "decrypted_event", None), "message", None)
                    if text:
                        chat_id = getattr(event, "chat_id", 0)
                        await _sc_save_text(client, session_name, chat_id, 0, str(text))
                        logger.info("Secret chat message saved from %s", chat_id)
                except Exception:
                    logger.exception("Secret chat replier failed")

            secret_mgr.add_secret_event_handler(func=_secret_replier)
            logger.info("SecretChatManager initialized for %s", session_name)
            for _v in list(locals().values()):
                if hasattr(_v, 'new_chat_created'):
                    _sc_install_manager_hook(_v, session_name)
        except Exception:
            logger.exception("SecretChatManager init failed for %s; falling back", session_name)
            client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)
    else:
        client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)'''

    new_block = '''    # standard_sc_pragmatic_v2: painor/telethon-secret-chat standard API only
    if SecretChatManager is not None:
        try:
            def _on_secret_created(chat, created_by_me):
                if created_by_me:
                    logger.info("Secret chat: our request accepted by %s", chat)
                else:
                    logger.info("Secret chat: we accepted request from %s", chat)

            secret_mgr = SecretChatManager(
                client,
                auto_accept=True,
                new_chat_created=_on_secret_created,
                session=client.session,
            )

            async def _secret_replier(event):
                try:
                    decrypted = getattr(event, "decrypted_event", None)
                    if decrypted is None:
                        return
                    chat_id = getattr(event, "chat_id", 0) or 0
                    text = getattr(decrypted, "message", None)
                    if text:
                        await _sc_save_text(client, session_name, chat_id, 0, str(text))
                        logger.info("Secret chat text saved from %s", chat_id)
                    media = getattr(decrypted, "media", None)
                    if media is not None:
                        await _sc_save_media_standard(client, session_name, chat_id, media)
                except Exception:
                    logger.exception("Secret chat replier failed")

            secret_mgr.add_secret_event_handler(func=_secret_replier)
            logger.info("SecretChatManager initialized (standard API) for %s", session_name)
        except Exception:
            logger.exception("SecretChatManager init failed for %s", session_name)'''

    if old_block in code:
        code = code.replace(old_block, new_block, 1)
        print("✅ SC init block replaced with standard API (exact match)")
    else:
        print("ERROR: old SC block not found with exact match")
        print("Trying more flexible approach...")
        return 2

    # ── 4) Add _sc_save_media_standard helper ──
    if "def _sc_save_media_standard(" not in code:
        helper = '''
# standard_sc_pragmatic_v2: media handler for standard SecretChatManager API
async def _sc_save_media_standard(client, session_name: str, chat_id: int, media) -> None:
    """Download Secret Chat media and save via existing backup pipeline."""
    file_path = None
    try:
        file_path = await client.download_media(media, file=str(TEMP_DOWNLOAD_DIR))
        if not file_path:
            logger.warning("Secret media download returned no file")
            return
        now = datetime.now()
        timestamp = now.strftime("%Y-%m-%d %H:%M:%S")
        caption = f"🔒 Secret Media • {timestamp}"
        try:
            await send_to_backup(client, session_name, chat_id, file_path, caption,
                                 chat_title_hint=f"🔒 Secret: {chat_id}")
        except Exception:
            logger.exception("Secret media backup failed")
    except Exception:
        logger.exception("_sc_save_media_standard failed")
    finally:
        if file_path:
            try:
                _safe_delete_media(Path(file_path))
            except Exception:
                pass


'''
        anchor = "def extra_gate_button_label() -> str:"
        if anchor in code:
            code = code.replace(anchor, helper + anchor, 1)
            print("✅ _sc_save_media_standard helper added")
        else:
            print("ERROR: anchor for helper not found")
            return 2

    # ── 5) Mark ──
    code = code.replace(
        "def extra_gate_button_label() -> str:",
        "# standard_sc_pragmatic_v2_marker\ndef extra_gate_button_label() -> str:",
        1
    )

    TARGET.write_text(code, encoding="utf-8")
    print("✅ Patch v2 complete")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main() or 0)
