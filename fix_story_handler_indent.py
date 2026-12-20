#!/usr/bin/env python3
"""Fix: move _make_story_handler registration after the if/else block."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "story_handler_indent_fixed" in code:
        print("Already fixed.")
        return 0

    # الگوی اشتباه فعلی: خط استوری بین except و else
    old = (
        '            client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)\n'
        '    client.add_event_handler(_make_story_handler(client, session_name), events.Raw)\n'
        '    else:\n'
        '        client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)\n'
    )

    new = (
        '            client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)\n'
        '    else:\n'
        '        client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)\n'
        '    client.add_event_handler(_make_story_handler(client, session_name), events.Raw)  # story_handler_indent_fixed\n'
    )

    if old not in code:
        print("ERROR: expected broken block not found")
        # چاپ زمینه برای تشخیص
        idx = code.find("_make_story_handler")
        if idx != -1:
            print("Context around _make_story_handler:")
            print(code[max(0, idx - 400):idx + 200])
        return 2

    code = code.replace(old, new, 1)
    TARGET.write_text(code, encoding="utf-8")
    print("✅ indentation fixed: story handler moved after if/else block")
    return 0


if __name__ == "__main__":
    sys.exit(main())
