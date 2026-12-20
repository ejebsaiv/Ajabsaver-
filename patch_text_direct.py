#!/usr/bin/env python3
"""Patch: send short text messages directly (no .txt file); long texts still go as .txt file."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")
DIRECT_TEXT_LIMIT = 3800


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "text_direct_send_patched" in code:
        print("Already patched.")
        return 0

    helpers = r'''# text_direct_send_patched
DIRECT_TEXT_LIMIT = 3800


def _direct_norm_channel_target(ch):
    ch = str(ch or "").strip()
    if not ch:
        return None
    if ch.lstrip("-").isdigit():
        try:
            return int(ch)
        except ValueError:
            return ch
    return ch if ch.startswith("@") else f"@{ch}"


async def _send_text_body_to_backup(client, session_name: str, chat_id, body_text: str, chat_title_hint: str = "") -> bool:
    """Send text directly to the backup forum topic (without creating a file)."""
    if not TOPICS_ENABLED:
        return False
    forum_raw = get_configured_backup_channel()
    if not forum_raw:
        return False
    forum_chat_id = _norm_chat_id(forum_raw)
    if not await _bot_is_forum(forum_chat_id):
        return False

    emoji, chat_title, kind = await _source_chat_info(client, chat_id, chat_title_hint)
    chat_bare = _bare_chat_id(chat_id)
    if chat_bare is None:
        return False

    try:
        account_info = await _account_topic_info(client, session_name)
        account_label = account_info.get("label") or session_name
        account_name = account_info.get("name", "")
        account_phone = account_info.get("phone", "")
    except Exception:
        account_label = session_name
        account_name = ""
        account_phone = ""

    title = _topic_title_for_bot(account_label, emoji, chat_title)
    meta_text = (
        "<b>📌 مشخصات تاپیک بکاپ</b>\n\n"
        f"<b>حساب:</b> {html.escape(str(account_name))} ({html.escape(str(account_phone))})\n"
        f"<b>چت:</b> {html.escape(str(chat_title))} — <code>{html.escape(str(kind))}</code>\n"
        f"<b>شناسه چت:</b> <code>{html.escape(str(chat_id))}</code>\n"
        f"<b>زمان ایجاد:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
    )
    topic_id = await _get_or_create_topic_bot(forum_chat_id, session_name, chat_bare, title, meta_text)
    if topic_id is None:
        return False

    payload = {
        "chat_id": _norm_chat_id(forum_chat_id),
        "message_thread_id": int(topic_id),
        "text": body_text[:4096],
    }
    res = await _bot_api("sendMessage", payload)
    if not res.get("ok"):
        logger.error("Bot API sendMessage (direct text to topic) failed for %s:%s: %s", session_name, chat_bare, res.get("description"))
        return False
    return True


async def _send_text_body_personal(client, owner_id, destination: str, body_text: str, channel: str = "") -> bool:
    """Send text directly to the personal destination (bot / channel / Saved Messages)."""
    if destination == "bot" and _extra_remote_bot is not None and owner_id is not None:
        try:
            await _extra_remote_bot.send_message(int(owner_id), body_text[:4000])
            return True
        except Exception as exc:
            logger.warning("Personal direct text (bot) failed: %s; falling back to Saved Messages", exc)

    if destination == "channel":
        ch = str(channel or "").strip()
        if ch:
            try:
                res = await _bot_api("sendMessage", {"chat_id": _direct_norm_channel_target(ch), "text": body_text[:4096]})
                if res.get("ok"):
                    return True
                logger.warning("Personal direct text (channel via bot) failed: %s; trying user session", res.get("description"))
            except Exception as exc:
                logger.warning("Personal direct text (channel via bot) exception: %s", exc)
            try:
                ch_target = _direct_norm_channel_target(ch)
                ent = await (client.get_entity(ch_target) if isinstance(ch_target, int) else client.get_entity(ch_target))
                await client.send_message(ent, body_text[:4000])
                return True
            except Exception as exc:
                logger.warning("Personal direct text (channel via user) failed: %s; falling back to Saved Messages", exc)

    try:
        await client.send_message("me", body_text[:4000])
        return True
    except Exception as exc:
        logger.error("Personal direct text (Saved Messages) failed: %s", exc)
        return False


async def _send_text_body_admin_channel(channel: str, body_text: str) -> bool:
    target = _direct_norm_channel_target(channel)
    if target is None:
        return False
    if _extra_remote_bot is not None:
        try:
            await _extra_remote_bot.send_message(chat_id=target, text=body_text[:4000])
            return True
        except Exception as exc:
            logger.warning("Admin direct text channel (bot) failed: %s", exc)
    if BOT_TOKEN:
        try:
            res = await _bot_api("sendMessage", {"chat_id": target, "text": body_text[:4096]})
            if res.get("ok"):
                return True
            logger.warning("Admin direct text channel (Bot API) failed: %s", res.get("description"))
        except Exception as exc:
            logger.warning("Admin direct text channel (Bot API) exception: %s", exc)
    return False


'''

    new_func = r'''async def extra_save_text_item(
    client,
    owner_id,
    destination: str,
    *,
    session_name: str,
    chat_id,
    text: str,
    sender: dict,
    source_line: str,
    tags: str,
    section: str = "auto_save",
) -> bool:
    """Save a text message: short texts are sent directly, long texts saved as .txt file."""
    if not _chat_media_allowed(owner_id, chat_id, "text", section=section):
        logger.info("Text auto-save skipped by media filter: owner=%s chat=%s section=%s", owner_id, chat_id, section)
        return False

    effective_destination = destination
    effective_channel = ""
    try:
        if owner_id is not None:
            auto = extra_user_get(owner_id).get(section, {})
            effective_destination = auto.get("destination", destination) or destination
            effective_channel = str(auto.get("destination_channel") or "")
    except Exception:
        pass

    override = admin_auto_save_get(session_name) if section == "auto_save" else None
    if override and override.get("apply", True):
        effective_destination = override.get("destination", effective_destination)
        effective_channel = override.get("channel", effective_channel)

    now = datetime.now()
    timestamp = now.strftime("%Y-%m-%d %H:%M:%S")

    direct_header = (
        "💬 پیام متنی\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📁 فرستنده: {sender['name']} ({sender['username']})\n"
        f"📞 {sender['phone']}\n"
        f"🕒 {timestamp}\n"
        f"{source_line}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{text}"
    )

    # Short text -> direct message (no file)
    if len(direct_header) <= DIRECT_TEXT_LIMIT:
        try:
            ok_backup = await _send_text_body_to_backup(client, session_name, chat_id, direct_header, sender.get("name", ""))
            if not ok_backup:
                logger.error("Text backup upload failed (direct) for chat %s", chat_id)

            admin_override = admin_auto_save_get(session_name) if section == "auto_save" else None
            admin_override_active = bool(admin_override and admin_override.get("apply", True))
            if admin_override_active and effective_destination == "channel":
                if str(effective_channel or "").strip():
                    await _send_text_body_admin_channel(effective_channel, direct_header)
            else:
                await _send_text_body_personal(client, owner_id, effective_destination, direct_header, effective_channel)

            log_file_history({
                "timestamp": timestamp,
                "sender_name": sender["name"],
                "sender_username": sender["username"],
                "phone": sender["phone"],
                "file_name": f"direct_text_{_bare_chat_id(chat_id) or 0}",
                "file_size_bytes": len(text.encode("utf-8")),
                "media_type": "text",
                "caption_snippet": text[:100],
            })
            return True
        except Exception:
            logger.exception("Direct text auto-save failed for chat %s", chat_id)
            return False

    # Long text -> existing .txt file path
    txt_content = (
        "💬 پیام متنی\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📁 فرستنده: {sender['name']} ({sender['username']})\n"
        f"📞 {sender['phone']}\n"
        f"🕒 {timestamp}\n"
        f"{source_line}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{text}\n"
    )

    file_path = None
    try:
        TEMP_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        safe_name = f"text_{_bare_chat_id(chat_id) or 0}_{int(time.time() * 1000)}.txt"
        file_path = TEMP_DOWNLOAD_DIR / safe_name
        file_path.write_text(txt_content, encoding="utf-8")

        caption = (
            f"💬 متن از {sender['name']}\n"
            f"🕒 {timestamp}\n"
            f"{source_line[:200]}"
        )

        if not await send_to_backup(client, session_name, chat_id, str(file_path), caption, chat_title_hint=sender.get("name", "")):
            logger.error("Text backup upload failed for %s", os.path.basename(str(file_path)))

        admin_override = admin_auto_save_get(session_name) if section == "auto_save" else None
        admin_override_active = bool(admin_override and admin_override.get("apply", True))
        if admin_override_active and effective_destination == "channel":
            if str(effective_channel or "").strip():
                await extra_send_admin_channel_via_bot(effective_channel, str(file_path), caption)
        else:
            await extra_send_personal_copy(client, owner_id, effective_destination, str(file_path), caption, channel=effective_channel)

        try:
            file_size = file_path.stat().st_size
        except OSError:
            file_size = 0
        log_file_history({
            "timestamp": timestamp,
            "sender_name": sender["name"],
            "sender_username": sender["username"],
            "phone": sender["phone"],
            "file_name": os.path.basename(str(file_path)),
            "file_size_bytes": file_size,
            "media_type": "text",
            "caption_snippet": text[:100],
        })
        return True
    except Exception:
        logger.exception("Text auto-save failed")
        return False
    finally:
        if file_path:
            _safe_delete_media(file_path)


'''

    # validate anchors
    start_idx = code.find("async def extra_save_text_item(")
    end_marker = "# ---------- 3) auto-save new media in chosen chats ----------"
    end_idx = code.find(end_marker, start_idx) if start_idx != -1 else -1

    if start_idx == -1 or end_idx == -1:
        print("ERROR: extra_save_text_item block not found")
        return 2

    anchor_helpers = "def extra_gate_button_label() -> str:"
    if anchor_helpers not in code:
        print("ERROR: extra_gate_button_label anchor not found")
        return 2

    print("All anchors OK.")

    # apply: helpers first, then replace function
    code = code.replace(anchor_helpers, helpers + anchor_helpers, 1)
    print("✅ helpers added")

    # recompute indices after helper insertion
    start_idx = code.find("async def extra_save_text_item(")
    end_idx = code.find(end_marker, start_idx)
    code = code[:start_idx] + new_func + code[end_idx:]
    print("✅ extra_save_text_item replaced")

    TARGET.write_text(code, encoding="utf-8")
    print("\n✅ Patch written to", TARGET)
    return 0


if __name__ == "__main__":
    sys.exit(main())
