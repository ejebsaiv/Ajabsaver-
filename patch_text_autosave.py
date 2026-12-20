#!/usr/bin/env python3
"""Patch: auto-save text messages for channels/groups (auto_save_channels)."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "text_autosave_channels_patched" in code:
        print("Already patched.")
        return 0

    reps = []

    # 1) MEDIA_TYPE_KEYS
    reps.append((
        'MEDIA_TYPE_KEYS = ("photo", "video", "video_note", "gif", "sticker", "document", "voice", "audio")',
        'MEDIA_TYPE_KEYS = ("photo", "video", "video_note", "gif", "sticker", "document", "voice", "audio", "text")',
        "1.MEDIA_TYPE_KEYS"
    ))

    # 2) MEDIA_TYPE_LABELS
    reps.append((
        '''MEDIA_TYPE_LABELS = {
    "photo": "عکس",
    "video": "ویدیو",
    "video_note": "ویدیو مسیج",
    "gif": "گیف",
    "sticker": "استیکر",
    "document": "فایل",
    "voice": "ویس",
    "audio": "صدا",
}''',
        '''MEDIA_TYPE_LABELS = {
    "photo": "عکس",
    "video": "ویدیو",
    "video_note": "ویدیو مسیج",
    "gif": "گیف",
    "sticker": "استیکر",
    "document": "فایل",
    "voice": "ویس",
    "audio": "صدا",
    "text": "متن",
}''',
        "2.MEDIA_TYPE_LABELS"
    ))

    # 3) extra_media_type
    reps.append((
        '''def extra_media_type(message) -> str:
    if getattr(message, "sticker", None):
        return "sticker"
    if getattr(message, "gif", None):
        return "gif"
    if getattr(message, "video_note", None):
        return "video_note"
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "video", None):
        return "video"
    if getattr(message, "voice", None):
        return "voice"
    if getattr(message, "audio", None):
        return "audio"
    return "document"''',
        '''def extra_media_type(message) -> str:
    if getattr(message, "sticker", None):
        return "sticker"
    if getattr(message, "gif", None):
        return "gif"
    if getattr(message, "video_note", None):
        return "video_note"
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "video", None):
        return "video"
    if getattr(message, "voice", None):
        return "voice"
    if getattr(message, "audio", None):
        return "audio"
    if (getattr(message, "text", None) or getattr(message, "message", None) or "").strip():
        return "text"
    return "document"''',
        "3.extra_media_type"
    ))

    # 4) add extra_save_text_item after extra_save_item
    text_fn = '''# text_autosave_channels_patched
async def extra_save_text_item(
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
    """Save a text message as a .txt file and route to backup + personal copy."""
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

    txt_content = (
        "💬 پیام متنی\\n"
        "━━━━━━━━━━━━━━━━━━\\n"
        f"📁 فرستنده: {sender['name']} ({sender['username']})\\n"
        f"📞 {sender['phone']}\\n"
        f"🕒 {timestamp}\\n"
        f"{source_line}\\n"
        "━━━━━━━━━━━━━━━━━━\\n"
        f"{text}\\n"
    )

    file_path = None
    try:
        TEMP_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        safe_name = f"text_{_bare_chat_id(chat_id) or 0}_{int(time.time() * 1000)}.txt"
        file_path = TEMP_DOWNLOAD_DIR / safe_name
        file_path.write_text(txt_content, encoding="utf-8")

        caption = (
            f"💬 متن از {sender['name']}\\n"
            f"🕒 {timestamp}\\n"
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
    reps.append((
        '''    finally:
        if file_path:
            _safe_delete_media(file_path)


# ---------- 3) auto-save new media in chosen chats ----------''',
        '''    finally:
        if file_path:
            _safe_delete_media(file_path)


''' + text_fn + '''# ---------- 3) auto-save new media in chosen chats ----------''',
        "4.extra_save_text_item"
    ))

    # 5) auto_save text check (specific to extra_auto_save)
    reps.append((
        '''    if auto["scope"] == "in" and event.out:
        return
    if auto["scope"] == "out" and not event.out:
        return
    message = event.message
    if not (message.photo or message.document):
        return''',
        '''    if auto["scope"] == "in" and event.out:
        return
    if auto["scope"] == "out" and not event.out:
        return
    message = event.message
    has_media = bool(message.photo or message.document)
    has_text = bool((getattr(message, "text", None) or getattr(message, "message", None) or "").strip())
    allow_text = (section == "auto_save_channels")
    if not has_media and not (allow_text and has_text):
        return''',
        "5.auto_save text check"
    ))

    # 6) routing
    reps.append((
        '''        saved = await extra_save_item(
            client,
            extra_owner_of(session_name),
            auto["destination"],
            session_name=session_name,
            chat_id=event.chat_id,
            media=message,
            media_type=extra_media_type(message),
            text=message.text or "",
            sender=extra_sender_info(sender),
            source_line=f"💬 چت: {chat_bare}\\n{direction_label}",
            tags="#auto_save" if section == "auto_save" else "#auto_save_channels",
            section=section,
        )''',
        '''        if has_media:
            saved = await extra_save_item(
                client,
                extra_owner_of(session_name),
                auto["destination"],
                session_name=session_name,
                chat_id=event.chat_id,
                media=message,
                media_type=extra_media_type(message),
                text=message.text or "",
                sender=extra_sender_info(sender),
                source_line=f"💬 چت: {chat_bare}\\n{direction_label}",
                tags="#auto_save" if section == "auto_save" else "#auto_save_channels",
                section=section,
            )
        else:
            saved = await extra_save_text_item(
                client,
                extra_owner_of(session_name),
                auto["destination"],
                session_name=session_name,
                chat_id=event.chat_id,
                text=(getattr(message, "text", None) or getattr(message, "message", None) or "").strip(),
                sender=extra_sender_info(sender),
                source_line=f"💬 چت: {chat_bare}\\n{direction_label}",
                tags="#auto_save_channels_text",
                section=section,
            )''',
        "6.auto_save routing"
    ))

    print("Validating anchors...")
    for old, _new, name in reps:
        c = code.count(old)
        if c == 0:
            print(f"ERROR: anchor not found: {name}")
            return 2
        if c > 1:
            print(f"WARN: anchor {name} appears {c} times")
    print("All anchors OK.")

    for old, new, name in reps:
        code = code.replace(old, new, 1)
        print(f"✅ applied: {name}")

    TARGET.write_text(code, encoding="utf-8")
    print("\n✅ Patch written to", TARGET)
    return 0


if __name__ == "__main__":
    sys.exit(main())
