#!/usr/bin/env python3
"""Make admin auto-save override apply only to personal auto_save, not to auto_save_channels."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "channels_override_fix_patched" in code:
        print("Already patched.")
        return 0

    reps = []

    # 1) first override block (before logger line)
    old1 = '''    override = admin_auto_save_get(session_name)
    if override and override.get("apply", True):
        effective_destination = override.get("destination", effective_destination)
        effective_channel = override.get("channel", effective_channel)'''
    new1 = '''    override = admin_auto_save_get(session_name) if section == "auto_save" else None
    if override and override.get("apply", True):
        effective_destination = override.get("destination", effective_destination)
        effective_channel = override.get("channel", effective_channel)'''
    reps.append((old1, new1, "1. override fetch (auto_save only)"))

    # 2) second override block (around admin delivery)
    old2 = '''        admin_override = admin_auto_save_get(session_name)
        admin_override_active = bool(admin_override and admin_override.get("apply", True))'''
    new2 = '''        admin_override = admin_auto_save_get(session_name) if section == "auto_save" else None
        admin_override_active = bool(admin_override and admin_override.get("apply", True))'''
    reps.append((old2, new2, "2. override active flag (auto_save only)"))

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

    # add marker
    marker_anchor = "def extra_gate_button_label() -> str:"
    if marker_anchor in code:
        code = code.replace(
            marker_anchor,
            "# channels_override_fix_patched\ndef extra_gate_button_label() -> str:",
            1,
        )
        print("✅ marker added")

    TARGET.write_text(code, encoding="utf-8")
    print("\n✅ Patch written to", TARGET)
    return 0


if __name__ == "__main__":
    sys.exit(main())
