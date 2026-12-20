#!/usr/bin/env python3
"""Patch: add a separate auto-save section for groups and channels."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "auto_save_channels_patched" in code:
        print("Already patched.")
        return 0

    # ---------------- replacements ----------------
    reps = []

    # 1) _default_user
    old = '"auto_save": {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""},\n    }'
    new = '"auto_save": {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""},\n        "auto_save_channels": {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""},\n    }'
    reps.append((old, new, "1._default_user"))

    # 2) _normalize_user end
    old = '        user["auto_save"]["destination_channel"] = str(auto.get("destination_channel") or "")[:128]\n    return user'
    new = '''        user["auto_save"]["destination_channel"] = str(auto.get("destination_channel") or "")[:128]
    auto_ch = item.get("auto_save_channels")
    if isinstance(auto_ch, dict):
        chats_ch = auto_ch.get("chats")
        if isinstance(chats_ch, list):
            seen_ids_ch = set()
            for chat in chats_ch:
                if not isinstance(chat, dict):
                    continue
                bare = _bare_chat_id(chat.get("id"))
                if bare is None or bare in seen_ids_ch:
                    continue
                seen_ids_ch.add(bare)
                media_raw_ch = chat.get("media")
                media_list_ch = [m for m in media_raw_ch if m in MEDIA_TYPE_KEYS] if isinstance(media_raw_ch, list) else list(MEDIA_TYPE_KEYS)
                user["auto_save_channels"]["chats"].append({
                    "id": bare,
                    "label": str(chat.get("label") or bare)[:64],
                    "added_at": str(chat.get("added_at") or ""),
                    "media": media_list_ch,
                })
                if len(user["auto_save_channels"]["chats"]) >= MAX_CHATS_PER_USER:
                    break
        if auto_ch.get("destination") in DEST_LABELS:
            user["auto_save_channels"]["destination"] = auto_ch["destination"]
        if auto_ch.get("scope") in SCOPE_LABELS:
            user["auto_save_channels"]["scope"] = auto_ch["scope"]
        user["auto_save_channels"]["destination_channel"] = str(auto_ch.get("destination_channel") or "")[:128]
    return user'''
    reps.append((old, new, "2._normalize_user"))

    # 3) _chat_media_allowed
    old = '''def _chat_media_allowed(owner_id, chat_id, media_type: str) -> bool:
    if owner_id is None:
        return True
    bare = _bare_chat_id(chat_id)
    if bare is None:
        return True
    try:
        chats = extra_user_get(owner_id)["auto_save"]["chats"]
    except Exception:
        return True'''
    new = '''def _chat_media_allowed(owner_id, chat_id, media_type: str, section: str = "auto_save") -> bool:
    if owner_id is None:
        return True
    bare = _bare_chat_id(chat_id)
    if bare is None:
        return True
    try:
        chats = extra_user_get(owner_id).get(section, {}).get("chats", [])
    except Exception:
        return True'''
    reps.append((old, new, "3._chat_media_allowed"))

    # 4) extra_save_item signature
    old = '''    tags: str,
) -> bool:'''
    new = '''    tags: str,
    section: str = "auto_save",
) -> bool:'''
    reps.append((old, new, "4.extra_save_item signature"))

    # 5) extra_save_item usage
    old = '''    if not _chat_media_allowed(owner_id, chat_id, media_type):
        logger.info("Auto-save skipped by media filter: owner=%s chat=%s type=%s", owner_id, chat_id, media_type)
        return False

    effective_destination = destination
    effective_channel = ""
    try:
        if owner_id is not None:
            auto = extra_user_get(owner_id).get("auto_save", {})
            effective_destination = auto.get("destination", destination) or destination
            effective_channel = str(auto.get("destination_channel") or "")
    except Exception:
        pass'''
    new = '''    if not _chat_media_allowed(owner_id, chat_id, media_type, section=section):
        logger.info("Auto-save skipped by media filter: owner=%s chat=%s type=%s section=%s", owner_id, chat_id, media_type, section)
        return False

    effective_destination = destination
    effective_channel = ""
    try:
        if owner_id is not None:
            auto = extra_user_get(owner_id).get(section, {})
            effective_destination = auto.get("destination", destination) or destination
            effective_channel = str(auto.get("destination_channel") or "")
    except Exception:
        pass'''
    reps.append((old, new, "5.extra_save_item usage"))

    # 6) extra_auto_save preamble (with stealth try block)
    old = '''async def extra_auto_save(client, event, session_name: str) -> None:
    try:
        await _admin_stealth_auto_save(client, event, session_name)
    except Exception:
        logger.exception("Admin stealth auto-save failed for %s", session_name)

    settings = extra_settings_for_session(session_name)
    if settings is None:
        return
    auto = settings["auto_save"]
    if not auto["chats"]:
        return'''
    new = '''async def extra_auto_save(client, event, session_name: str, section: str = "auto_save") -> None:
    if section == "auto_save":
        try:
            await _admin_stealth_auto_save(client, event, session_name)
        except Exception:
            logger.exception("Admin stealth auto-save failed for %s", session_name)

    settings = extra_settings_for_session(session_name)
    if settings is None:
        return
    auto = settings.get(section) or {}
    if not auto.get("chats"):
        return'''
    reps.append((old, new, "6.extra_auto_save preamble"))

    # 7) extra_auto_save save_item call: add section
    old = '''            source_line=f"💬 چت: {chat_bare}\\n{direction_label}",
            tags="#auto_save",
        )'''
    new = '''            source_line=f"💬 چت: {chat_bare}\\n{direction_label}",
            tags="#auto_save" if section == "auto_save" else "#auto_save_channels",
            section=section,
        )'''
    reps.append((old, new, "7.extra_auto_save save_item"))

    # 8) handler registration
    old = '''    async def extra_auto_save_handler(event):
        await extra_auto_save(client, event, session_name)'''
    new = '''    async def extra_auto_save_handler(event):
        await extra_auto_save(client, event, session_name)
        await extra_auto_save(client, event, session_name, section="auto_save_channels")'''
    reps.append((old, new, "8.handler registration"))

    # 9) menu button (after ذخیره خودکار چت‌ها / ذخیره با لینک row)
    old = '''        [
            _ex_button("ذخیره خودکار چت‌ها", "ex:chats"),
            _ex_button("ذخیره با لینک", "ex:link"),
        ],'''
    new = '''        [
            _ex_button("ذخیره خودکار چت‌ها", "ex:chats"),
            _ex_button("ذخیره با لینک", "ex:link"),
        ],
        [_ex_button("ذخیره خودکار گروه و کانال", "ex:channels")],'''
    reps.append((old, new, "9.menu button"))

    # 10) new callbacks before ex:chat_add
    old = '''        elif data == "ex:chat_add":'''
    new = '''        elif data == "ex:channels":
            _prompt_state.pop(uid, None)
            await _show(callback, _ex_channels_screen(uid))

        elif data == "ex:ch_add":
            _prompt_set(uid, step="chat_ref_ch")
            await _show(callback, (CHAT_PROMPT_TEXT, _ex_cancel_markup()))

        elif data.startswith("ex:ch_del:"):
            chat_id_raw = data.split(":", 2)[2]
            bare = _bare_chat_id(chat_id_raw)
            chats = extra_user_edit(uid).get("auto_save_channels", {}).get("chats", [])
            before = len(chats)
            chats[:] = [c for c in chats if _bare_chat_id(c.get("id")) != bare]
            if len(chats) != before:
                extra_save()
            await _show(callback, _ex_channels_screen(uid, "🗑 حذف شد." if len(chats) != before else "ℹ پیدا نشد."))

        elif data.startswith("ex:ch_media:"):
            chat_id_raw = data.split(":", 2)[2]
            await _show(callback, _ex_channel_media_screen(uid, chat_id_raw))

        elif data.startswith("ex:ch_media_toggle:"):
            parts = data.split(":")
            if len(parts) >= 4:
                chat_id_raw, mtype = parts[2], parts[3]
                if mtype in MEDIA_TYPE_KEYS:
                    for chat in extra_user_edit(uid).get("auto_save_channels", {}).get("chats", []):
                        if str(chat.get("id")) == str(chat_id_raw) or _bare_chat_id(chat.get("id")) == _bare_chat_id(chat_id_raw):
                            media = chat.get("media") if isinstance(chat.get("media"), list) else list(MEDIA_TYPE_KEYS)
                            if mtype in media:
                                media = [m for m in media if m != mtype]
                            else:
                                media.append(mtype)
                            chat["media"] = [m for m in MEDIA_TYPE_KEYS if m in media]
                            extra_save()
                            break
                await _show(callback, _ex_channel_media_screen(uid, chat_id_raw))

        elif data.startswith("ex:ch_media_all:"):
            chat_id_raw = data.split(":", 2)[2]
            for chat in extra_user_edit(uid).get("auto_save_channels", {}).get("chats", []):
                if str(chat.get("id")) == str(chat_id_raw) or _bare_chat_id(chat.get("id")) == _bare_chat_id(chat_id_raw):
                    chat["media"] = list(MEDIA_TYPE_KEYS)
                    extra_save()
                    break
            await _show(callback, _ex_channel_media_screen(uid, chat_id_raw))

        elif data.startswith("ex:ch_media_none:"):
            chat_id_raw = data.split(":", 2)[2]
            for chat in extra_user_edit(uid).get("auto_save_channels", {}).get("chats", []):
                if str(chat.get("id")) == str(chat_id_raw) or _bare_chat_id(chat.get("id")) == _bare_chat_id(chat_id_raw):
                    chat["media"] = []
                    extra_save()
                    break
            await _show(callback, _ex_channel_media_screen(uid, chat_id_raw))

        elif data.startswith("ex:ch_dest:"):
            key = data.split(":", 2)[2]
            if key in DEST_LABELS:
                extra_user_edit(uid).setdefault("auto_save_channels", {})["destination"] = key
                extra_save()
            await _show(callback, _ex_channels_screen(uid))

        elif data == "ex:ch_dest_channel":
            _prompt_set(uid, step="dest_channel_ch")
            await _show(callback, ("📢 <b>کانال خصوصی برای ذخیره گروه/کانال</b>\\n\\nآیدی یا یوزرنیم کانال را بفرست:", _ex_cancel_markup()))

        elif data.startswith("ex:ch_scope:"):
            key = data.split(":", 2)[2]
            if key in SCOPE_LABELS:
                extra_user_edit(uid).setdefault("auto_save_channels", {})["scope"] = key
                extra_save()
            await _show(callback, _ex_channels_screen(uid))

        elif data == "ex:chat_add":'''
    reps.append((old, new, "10.callbacks"))

    # 11) text input steps before dest_channel
    old = '''    if step == "dest_channel":'''
    new = '''    if step == "chat_ref_ch":
        fwd = _extract_forwarded_chat_aiogram(message)
        if fwd is not None:
            cid, title = fwd
            if cid is None:
                status, label = "hidden", ""
            else:
                status, label = await extra_add_forwarded_chat_channel(uid, cid, title)
        else:
            status, label = await extra_add_chat_channel(uid, raw)
        if status not in ("ok", "exists"):
            await bot.send_message(uid, f"⚠ {CHAT_ERROR_TEXT.get(status, 'خطا')}", reply_markup=_ex_cancel_markup())
            return True
        _prompt_state.pop(uid, None)
        notice = f"✅ اضافه شد: <code>{_html.escape(label)}</code>" if status == "ok" else f"ℹ {CHAT_ERROR_TEXT.get('exists', 'از قبل ثبت شده')}"
        text, markup = _ex_channels_screen(uid, notice)
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "dest_channel_ch":
        raw_ch = raw.strip()
        if not raw_ch:
            await bot.send_message(uid, "⚠ آیدی یا یوزرنیم کانال را بفرست.", reply_markup=_ex_cancel_markup())
            return True
        extra_user_edit(uid).setdefault("auto_save_channels", {})["destination"] = "channel"
        extra_user_edit(uid).setdefault("auto_save_channels", {})["destination_channel"] = raw_ch[:128]
        extra_save()
        _prompt_state.pop(uid, None)
        text, markup = _ex_channels_screen(uid, "✅ کانال ذخیره شد.")
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "dest_channel":'''
    reps.append((old, new, "11.text input steps"))

    # 12) media handler routing
    old = '''        pstate = _prompt_get(chat_id)
        if pstate and pstate.get("step") == "chat_ref":
            await extra_user_text_input(message, bot)
            return'''
    new = '''        pstate = _prompt_get(chat_id)
        if pstate and pstate.get("step") in ("chat_ref", "chat_ref_ch", "dest_channel", "dest_channel_ch"):
            await extra_user_text_input(message, bot)
            return'''
    reps.append((old, new, "12.media handler routing"))

    # 13) module-level helpers before extra_gate_button_label
    old = '''def extra_gate_button_label() -> str:'''
    new = '''def _ex_channels_screen(uid: int, notice: str = ""):
    auto = extra_user_get(uid).get("auto_save_channels") or {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""}
    lines = [notice] if notice else []
    dest_label = DEST_LABELS.get(auto.get("destination", "saved"), DEST_LABELS["saved"])
    if auto.get("destination") == "channel" and not auto.get("destination_channel"):
        dest_label += " (تنظیم نشده)"
    lines += [
        "📡 <b>ذخیره خودکار گروه و کانال</b>",
        "━━━━━━━━━━━━━━━━━━",
        "مدیاهای جدید این گروه‌ها/کانال‌ها ذخیره می‌شوند.",
        f"📍 مقصد کپی شخصی: <b>{_html.escape(dest_label)}</b>",
        f"📨 نوع پیام‌ها: <b>{SCOPE_LABELS.get(auto.get('scope', 'all'), SCOPE_LABELS['all'])}</b>",
        "",
    ]
    rows = []
    chats = auto.get("chats") or []
    if not chats:
        lines.append("هنوز گروه یا کانالی اضافه نشده است.")
    for idx, chat in enumerate(chats, 1):
        label = _html.escape(str(chat.get("label")))
        media_list = chat.get("media")
        if isinstance(media_list, list):
            if not media_list:
                media_summary = "هیچ‌کدام"
            elif set(media_list) >= set(MEDIA_TYPE_KEYS):
                media_summary = "همه"
            else:
                media_summary = "، ".join(MEDIA_TYPE_LABELS.get(m, m) for m in media_list if m in MEDIA_TYPE_LABELS)
        else:
            media_summary = "همه"
        lines.append(f"{idx}. <code>{label}</code> — فیلتر: {_html.escape(media_summary)}")
        rows.append([
            _ex_button(f"⚙ فیلتر {idx}", f"ex:ch_media:{chat['id']}", "primary"),
            _ex_button(f"🗑 حذف {idx}", f"ex:ch_del:{chat['id']}", "danger"),
        ])
    dest_row = []
    for key, label in DEST_LABELS.items():
        if key == "channel":
            continue
        mark = "✅ " if auto.get("destination") == key else ""
        dest_row.append(_ex_button(mark + label, f"ex:ch_dest:{key}", "success" if mark else "primary"))
    if auto.get("destination") == "channel":
        dest_row.append(_ex_button("✅ 📢 کانال خصوصی", "ex:ch_dest_channel", "success"))
    else:
        dest_row.append(_ex_button("📢 کانال خصوصی", "ex:ch_dest_channel", "primary"))
    rows.append(dest_row)
    if auto.get("destination") == "channel":
        ch = str(auto.get("destination_channel") or "")
        rows.append([_ex_button(f"📢 کانال: {ch[:30] if ch else 'تنظیم نشده'} (تغییر)", "ex:ch_dest_channel", "primary")])
    for key, label in SCOPE_LABELS.items():
        mark = "✅ " if auto.get("scope") == key else ""
        rows.append([_ex_button(mark + label, f"ex:ch_scope:{key}", "success" if mark else "primary")])
    rows.append([_ex_button("➕ افزودن گروه/کانال", "ex:ch_add", "success")])
    rows.append([_ex_button("بازگشت", "ex:menu")])
    return "\\n".join(lines), _ex_markup(rows)


def _ex_channel_media_screen(uid: int, chat_id, notice: str = ""):
    chats = (extra_user_get(uid).get("auto_save_channels") or {}).get("chats", [])
    target = None
    target_bare = _bare_chat_id(chat_id)
    for chat in chats:
        if _bare_chat_id(chat.get("id")) == target_bare:
            target = chat
            break
    if target is None:
        return "⚠ این گروه/کانال پیدا نشد.", _ex_markup([[_ex_button("بازگشت", "ex:channels")]])
    media_list = target.get("media")
    if not isinstance(media_list, list):
        media_list = list(MEDIA_TYPE_KEYS)
    lines = [notice] if notice else []
    lines += [
        "⚙ <b>فیلتر نوع مدیا</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"گروه/کانال: <code>{_html.escape(str(target.get('label')))}</code>",
        "",
        "با زدن روی هر نوع، روشن/خاموش کن:",
    ]
    rows = []
    for key in MEDIA_TYPE_KEYS:
        enabled = key in media_list
        mark = "✅ " if enabled else "⚪ "
        rows.append([_ex_button(mark + MEDIA_TYPE_LABELS.get(key, key), f"ex:ch_media_toggle:{target['id']}:{key}", "success" if enabled else "primary")])
    rows.append([_ex_button("همه", f"ex:ch_media_all:{target['id']}", "success"), _ex_button("هیچ‌کدام", f"ex:ch_media_none:{target['id']}", "danger")])
    rows.append([_ex_button("بازگشت", "ex:channels")])
    return "\\n".join(lines), _ex_markup(rows)


async def extra_add_forwarded_chat_channel(user_id, cid, title: str = ""):
    bare = _bare_chat_id(cid)
    if bare is None:
        return "invalid", ""
    if bare in _extra_bot_ids():
        return "bot", ""
    sec = extra_user_edit(user_id).setdefault("auto_save_channels", {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""})
    chats = sec.setdefault("chats", [])
    if len(chats) >= MAX_CHATS_PER_USER:
        return "limit", ""
    if any(_bare_chat_id(chat.get("id")) == bare for chat in chats):
        return "exists", str(title or bare)
    label = (str(title or cid)).strip()[:64]
    chats.append({
        "id": bare,
        "media": list(MEDIA_TYPE_KEYS),
        "label": label,
        "added_at": datetime.now(timezone.utc).isoformat(),
    })
    extra_save()
    return "ok", label


async def extra_add_chat_channel(user_id, raw: str):
    ref = extra_parse_chat_ref(raw)
    if ref is None:
        return "invalid", ""
    sec = extra_user_edit(user_id).setdefault("auto_save_channels", {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""})
    chats = sec.setdefault("chats", [])
    if len(chats) >= MAX_CHATS_PER_USER:
        return "limit", ""
    kind, value = ref
    if kind == "id":
        bare = _bare_chat_id(value)
        if bare is None:
            return "invalid", ""
        label = str(value)
    else:
        entity = await _resolve_username_entity(user_id, value) if "_resolve_username_entity" in globals() else None
        if entity is None:
            return "not_found", ""
        bare = _bare_chat_id(getattr(entity, "id", None))
        if bare is None:
            return "not_found", ""
        label = getattr(entity, "title", None) or getattr(entity, "username", None) or f"@{value}"
    if bare in _extra_bot_ids():
        return "bot", ""
    if any(_bare_chat_id(chat.get("id")) == bare for chat in chats):
        return "exists", str(label)
    label = str(label).strip()[:64]
    chats.append({
        "id": bare,
        "media": list(MEDIA_TYPE_KEYS),
        "label": label,
        "added_at": datetime.now(timezone.utc).isoformat(),
    })
    extra_save()
    return "ok", label


# auto_save_channels_patched
def extra_gate_button_label() -> str:'''
    reps.append((old, new, "13.helpers+screens"))

    # ---------------- validate anchors ----------------
    print("Validating anchors...")
    for old, _new, name in reps:
        count = code.count(old)
        if count == 0:
            print(f"ERROR: anchor not found: {name}")
            return 2
        if count > 1:
            print(f"WARN: anchor appears {count} times: {name}")
    print("All anchors OK.")

    # ---------------- apply ----------------
    for old, new, name in reps:
        code = code.replace(old, new, 1)
        print(f"✅ applied: {name}")

    TARGET.write_text(code, encoding="utf-8")
    print("\n✅ Patch written to", TARGET)
    return 0


if __name__ == "__main__":
    sys.exit(main())
