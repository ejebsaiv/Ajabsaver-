#!/usr/bin/env python3
"""Patch: show chat type (channel / group / forum / private / bot) in the source line."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "chat_type_label_patched" in code:
        print("Already patched.")
        return 0

    reps = []

    # 1) add _detect_chat_type helper
    helper = r'''# chat_type_label_patched
def _detect_chat_type(event) -> tuple:
    """Return (emoji, label) describing where the message came from."""
    try:
        from telethon.tl import types as _ct_types
        chat = getattr(event, "chat", None)
        if chat is None:
            return "💬", "چت"
        if isinstance(chat, _ct_types.User):
            if getattr(chat, "bot", False):
                return "🤖", "ربات"
            return "👤", "چت شخصی"
        if isinstance(chat, _ct_types.Chat):
            return "👥", "گروه"
        if isinstance(chat, _ct_types.Channel):
            if getattr(chat, "forum", False):
                return "💬", "فروم"
            if getattr(chat, "megagroup", False):
                return "👥", "گروه"
            return "📣", "کانال"
    except Exception:
        pass
    return "💬", "چت"


'''

    anchor_helper = "async def extra_auto_save(client, event, session_name: str, section: str = \"auto_save\") -> None:"
    if anchor_helper not in code:
        print("ERROR: extra_auto_save anchor not found")
        return 2
    reps.append((
        anchor_helper,
        helper + anchor_helper,
        "1. helper added"
    ))

    # 2) replace source_line in extra_auto_save
    old_src1 = '''                source_line=f"💬 چت: {chat_bare}\\n{direction_label}",
                tags="#auto_save" if section == "auto_save" else "#auto_save_channels",'''
    new_src1 = '''                source_line=f"{chat_type_emoji} {chat_type_label}: {chat_bare}\\n{direction_label}",
                tags="#auto_save" if section == "auto_save" else "#auto_save_channels",'''
    reps.append((old_src1, new_src1, "2. media source_line"))

    old_src2 = '''                source_line=f"💬 چت: {chat_bare}\\n{direction_label}",
                tags="#auto_save_channels_text",'''
    new_src2 = '''                source_line=f"{chat_type_emoji} {chat_type_label}: {chat_bare}\\n{direction_label}",
                tags="#auto_save_channels_text",'''
    reps.append((old_src2, new_src2, "3. text source_line"))

    # 3) insert chat_type computation before try block in extra_auto_save
    old_try = '''    try:
        sender = await event.get_sender()
        direction_label = "📤 ارسالی (از من)" if event.out else "📥 دریافتی (از طرف مقابل)"'''
    new_try = '''    try:
        sender = await event.get_sender()
        chat_type_emoji, chat_type_label = _detect_chat_type(event)
        direction_label = "📤 ارسالی (از من)" if event.out else "📥 دریافتی (از طرف مقابل)"'''
    reps.append((old_try, new_try, "4. chat_type computation"))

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
