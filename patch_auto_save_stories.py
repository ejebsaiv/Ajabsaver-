#!/usr/bin/env python3
"""Patch: add auto-save for stories (users/groups/channels)."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "auto_save_stories_patched" in code:
        print("Already patched.")
        return 0

    reps = []

    # 1) _default_user
    old_def = '''        "auto_save_channels": {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""},
    }'''
    new_def = '''        "auto_save_channels": {"chats": [], "destination": "saved", "scope": "all", "destination_channel": ""},
        "auto_save_stories": {"sources": [], "destination": "saved", "destination_channel": ""},
    }'''
    reps.append((old_def, new_def, "1._default_user"))

    # 2) _normalize_user
    old_norm = '''        user["auto_save_channels"]["destination_channel"] = str(auto_ch.get("destination_channel") or "")[:128]
    return user'''
    new_norm = '''        user["auto_save_channels"]["destination_channel"] = str(auto_ch.get("destination_channel") or "")[:128]
    stories = item.get("auto_save_stories")
    if isinstance(stories, dict):
        sources = stories.get("sources")
        if isinstance(sources, list):
            seen_src = set()
            for src in sources:
                if not isinstance(src, dict):
                    continue
                bare = _bare_chat_id(src.get("id"))
                if bare is None or bare in seen_src:
                    continue
                seen_src.add(bare)
                user["auto_save_stories"]["sources"].append({
                    "id": bare,
                    "label": str(src.get("label") or bare)[:64],
                    "kind": str(src.get("kind") or "unknown")[:16],
                    "added_at": str(src.get("added_at") or ""),
                })
        if stories.get("destination") in DEST_LABELS:
            user["auto_save_stories"]["destination"] = stories["destination"]
        user["auto_save_stories"]["destination_channel"] = str(stories.get("destination_channel") or "")[:128]
    return user'''
    reps.append((old_norm, new_norm, "2._normalize_user"))

    # 3) menu button after ex:channels
    old_menu = '''        [_ex_button("ذخیره خودکار گروه و کانال", "ex:channels")],'''
    new_menu = '''        [_ex_button("ذخیره خودکار گروه و کانال", "ex:channels")],
        [_ex_button("ذخیره خودکار استوری", "ex:stories")],'''
    reps.append((old_menu, new_menu, "3.menu button"))

    # 4) story helpers + screen before extra_gate_button_label
    anchor = "def extra_gate_button_label() -> str:"
    if anchor not in code:
        print("ERROR: extra_gate_button_label anchor not found")
        return 2

    story_helpers = r'''# auto_save_stories_patched
def _story_source_allowed(owner_id, source_id) -> bool:
    if owner_id is None:
        return False
    bare = _bare_chat_id(source_id)
    if bare is None:
        return False
    try:
        sources = extra_user_get(owner_id).get("auto_save_stories", {}).get("sources", [])
    except Exception:
        return False
    for src in sources:
        if _bare_chat_id(src.get("id")) == bare:
            return True
    return False


def _detect_source_kind(entity) -> str:
    try:
        from telethon.tl import types as _st_types
        if isinstance(entity, _st_types.User):
            return "user"
        if isinstance(entity, _st_types.Chat):
            return "group"
        if isinstance(entity, _st_types.Channel):
            return "channel"
    except Exception:
        pass
    return "unknown"


async def _extra_add_story_source(user_id, source_id, label, kind):
    bare = _bare_chat_id(source_id)
    if bare is None:
        return "invalid", ""
    sec = extra_user_edit(user_id).setdefault("auto_save_stories", {"sources": [], "destination": "saved", "destination_channel": ""})
    sources = sec.setdefault("sources", [])
    if len(sources) >= MAX_CHATS_PER_USER:
        return "limit", ""
    if any(_bare_chat_id(src.get("id")) == bare for src in sources):
        return "exists", str(label or bare)
    label = (str(label or bare)).strip()[:64]
    kind = str(kind or "unknown")[:16]
    sources.append({
        "id": bare,
        "label": label,
        "kind": kind,
        "added_at": datetime.now(timezone.utc).isoformat(),
    })
    extra_save()
    return "ok", label


def _extra_remove_story_source(user_id, source_id):
    bare = _bare_chat_id(source_id)
    sources = extra_user_edit(user_id).get("auto_save_stories", {}).get("sources", [])
    before = len(sources)
    sources[:] = [s for s in sources if _bare_chat_id(s.get("id")) != bare]
    if len(sources) != before:
        extra_save()
        return True
    return False


def _story_add_keyboard():
    from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, KeyboardButtonRequestUsers, KeyboardButtonRequestChat

    user_req = KeyboardButtonRequestUsers(
        request_id=1,
        user_is_bot=False,
        max_quantity=5,
        request_name=True,
        request_username=True,
    )
    group_req = KeyboardButtonRequestChat(
        request_id=2,
        chat_is_channel=False,
        request_title=True,
        request_username=True,
    )
    channel_req = KeyboardButtonRequestChat(
        request_id=3,
        chat_is_channel=True,
        request_title=True,
        request_username=True,
    )
    row = [
        KeyboardButton(text="👤 کاربر", request_users=user_req),
        KeyboardButton(text="👥 گروه", request_chat=group_req),
        KeyboardButton(text="📣 کانال", request_chat=channel_req),
    ]
    return ReplyKeyboardMarkup(keyboard=[row], resize_keyboard=True, one_time_keyboard=True)


def _ex_stories_screen(uid: int, notice: str = ""):
    auto = extra_user_get(uid).get("auto_save_stories") or {"sources": [], "destination": "saved", "destination_channel": ""}
    lines = [notice] if notice else []
    dest_label = DEST_LABELS.get(auto.get("destination", "saved"), DEST_LABELS["saved"])
    if auto.get("destination") == "channel" and not auto.get("destination_channel"):
        dest_label += " (تنظیم نشده)"
    lines += [
        "📸 <b>ذخیره خودکار استوری</b>",
        "━━━━━━━━━━━━━━━━━━",
        "استوری‌های جدید این منابع ذخیره می‌شوند.",
        f"📍 مقصد کپی شخصی: <b>{_html.escape(dest_label)}</b>",
        "",
    ]
    rows = []
    sources = auto.get("sources") or []
    if not sources:
        lines.append("هنوز منبعی اضافه نشده است.")
    icon_map = {"user": "👤", "group": "👥", "channel": "📣", "unknown": "❔"}
    for idx, src in enumerate(sources, 1):
        label = _html.escape(str(src.get("label")))
        kind = str(src.get("kind") or "unknown")
        lines.append(f"{idx}. {icon_map.get(kind, '❔')} <code>{label}</code>")
        rows.append([_ex_button(f"🗑 حذف {idx}", f"ex:st_del:{src['id']}", "danger")])
    dest_row = []
    for key, label in DEST_LABELS.items():
        if key == "channel":
            continue
        mark = "✅ " if auto.get("destination") == key else ""
        dest_row.append(_ex_button(mark + label, f"ex:st_dest:{key}", "success" if mark else "primary"))
    if auto.get("destination") == "channel":
        dest_row.append(_ex_button("✅ 📢 کانال خصوصی", "ex:st_dest_channel", "success"))
    else:
        dest_row.append(_ex_button("📢 کانال خصوصی", "ex:st_dest_channel", "primary"))
    rows.append(dest_row)
    if auto.get("destination") == "channel":
        ch = str(auto.get("destination_channel") or "")
        rows.append([_ex_button(f"📢 کانال: {ch[:30] if ch else 'تنظیم نشده'} (تغییر)", "ex:st_dest_channel", "primary")])
    rows.append([_ex_button("➕ افزودن منبع استوری", "ex:st_add", "success")])
    rows.append([_ex_button("بازگشت", "ex:menu")])
    return "\n".join(lines), _ex_markup(rows)


async def _save_story_to_backup(client, session_name: str, source_peer, story, owner_id):
    """Download story media and route to backup + personal copy."""
    try:
        entity = await client.get_entity(source_peer)
        title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(getattr(entity, "id", source_peer))
        kind = _detect_source_kind(entity)
        chat_id = getattr(entity, "id", source_peer)
        sender = extra_sender_info(entity)
        media = getattr(story, "media", None)
        if media is None:
            return False
        media_type = "video" if "video" in type(media).__name__.lower() else "photo"
        caption = getattr(story, "caption", "") or ""
        source_line = f"📸 استوری از {title}"
        return await extra_save_item(
            client,
            owner_id,
            "saved",
            session_name=session_name,
            chat_id=chat_id,
            media=media,
            media_type=media_type,
            text=caption,
            sender=sender,
            source_line=source_line,
            tags="#auto_save_stories",
            section="auto_save_stories",
        )
    except Exception:
        logger.exception("Story save failed for source %s", source_peer)
        return False


def _make_story_handler(client, session_name: str):
    async def handler(update):
        tname = type(update).__name__
        if tname not in ("UpdateStory", "UpdateStoryID"):
            return
        try:
            peer = getattr(update, "peer", None)
            if peer is None:
                return
            owner = extra_owner_of(session_name)
            if owner is None:
                return
            story_id = None
            story_obj = getattr(update, "story", None)
            if story_obj is not None:
                story_id = getattr(story_obj, "id", None)
            else:
                story_id = getattr(update, "id", None)
            if story_id is None:
                return
            if not _story_source_allowed(owner, getattr(peer, "id", None)):
                return
            key = ("story", session_name, getattr(peer, "id", 0), int(story_id))
            if key in _auto_saved_keys:
                return
            _auto_saved_keys.add(key)
            if len(_auto_saved_keys) > AUTO_SAVED_MEMORY:
                _auto_saved_keys.clear()
                _auto_saved_keys.add(key)
            stories = await client.get_stories(peer=peer, story_ids=[int(story_id)])
            for story in getattr(stories, "stories", []) or []:
                await _save_story_to_backup(client, session_name, peer, story, owner)
        except Exception:
            logger.exception("Story update handling failed for %s", session_name)
    return handler


'''
    reps.append((anchor, story_helpers + anchor, "4.story helpers + screen"))

    # 5) story callbacks before ex:channels
    old_cb = '        elif data == "ex:channels":'
    new_cb = '''        elif data == "ex:stories":
            _prompt_state.pop(uid, None)
            await _show(callback, _ex_stories_screen(uid))

        elif data == "ex:st_add":
            _prompt_set(uid, step="story_add_any")
            await _show(callback, ("📸 <b>افزودن منبع استوری</b>\\n\\nاز دکمه‌های پایین صفحه استفاده کن یا @username / UID بفرست.", _ex_cancel_markup()))
            try:
                await bot.send_message(uid, "منبع استوری را انتخاب کن:", reply_markup=_story_add_keyboard())
            except Exception:
                pass

        elif data.startswith("ex:st_del:"):
            src_id = data.split(":", 2)[2]
            removed = _extra_remove_story_source(uid, src_id)
            await _show(callback, _ex_stories_screen(uid, "🗑 حذف شد." if removed else "ℹ پیدا نشد."))

        elif data.startswith("ex:st_dest:"):
            key = data.split(":", 2)[2]
            if key in DEST_LABELS:
                extra_user_edit(uid).setdefault("auto_save_stories", {})["destination"] = key
                extra_save()
            await _show(callback, _ex_stories_screen(uid))

        elif data == "ex:st_dest_channel":
            _prompt_set(uid, step="story_dest_channel")
            await _show(callback, ("📢 <b>کانال خصوصی برای استوری</b>\\n\\nآیدی یا یوزرنیم کانال را بفرست:", _ex_cancel_markup()))

        elif data == "ex:channels":'''
    reps.append((old_cb, new_cb, "5.story callbacks"))

    # 6) text input steps before dest_channel
    old_step = '    if step == "dest_channel":'
    new_step = '''    if step == "story_dest_channel":
        raw_ch = raw.strip()
        if not raw_ch:
            await bot.send_message(uid, "⚠ آیدی یا یوزرنیم کانال را بفرست.", reply_markup=_ex_cancel_markup())
            return True
        extra_user_edit(uid).setdefault("auto_save_stories", {})["destination"] = "channel"
        extra_user_edit(uid).setdefault("auto_save_stories", {})["destination_channel"] = raw_ch[:128]
        extra_save()
        _prompt_state.pop(uid, None)
        text, markup = _ex_stories_screen(uid, "✅ کانال ذخیره شد.")
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "story_add_any":
        ref = extra_parse_chat_ref(raw)
        if ref is None:
            await bot.send_message(uid, "⚠ ورودی نامعتبر. از دکمه‌ها استفاده کن یا @username/UID بفرست.", reply_markup=_ex_cancel_markup())
            return True
        kind, value = ref
        if kind == "id":
            source_id = value
            label = str(value)
            src_kind = "unknown"
        else:
            entity = await _resolve_username_entity(uid, value)
            if entity is None:
                await bot.send_message(uid, "⚠ منبع پیدا نشد.", reply_markup=_ex_cancel_markup())
                return True
            source_id = getattr(entity, "id", None)
            label = getattr(entity, "title", None) or getattr(entity, "username", None) or f"@{value}"
            src_kind = _detect_source_kind(entity)
        status, lbl = await _extra_add_story_source(uid, source_id, label, src_kind)
        if status not in ("ok", "exists"):
            await bot.send_message(uid, f"⚠ {CHAT_ERROR_TEXT.get(status, 'خطا')}", reply_markup=_ex_cancel_markup())
            return True
        _prompt_state.pop(uid, None)
        try:
            from aiogram.types import ReplyKeyboardRemove
            await bot.send_message(uid, "✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
        except Exception:
            pass
        text, markup = _ex_stories_screen(uid, f"✅ اضافه شد: <code>{_html.escape(lbl)}</code>")
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "dest_channel":'''
    reps.append((old_step, new_step, "6.story text input steps"))

    # 7) media handler routing for story steps
    old_media = '''        pstate = _prompt_get(chat_id)
        if pstate and pstate.get("step") in ("chat_ref", "chat_ref_ch", "dest_channel", "dest_channel_ch"):
            await extra_user_text_input(message, bot)
            return'''
    new_media = '''        pstate = _prompt_get(chat_id)
        if pstate and pstate.get("step") in ("chat_ref", "chat_ref_ch", "dest_channel", "dest_channel_ch", "story_add_any", "story_dest_channel"):
            await extra_user_text_input(message, bot)
            return'''
    reps.append((old_media, new_media, "7.media handler routing"))

    # 8) F.users_shared handle story_add_any
    old_users = '''        pstate = _prompt_get(uid)
        if pstate and pstate.get("step") == "chat_ref":'''
    new_users = '''        pstate = _prompt_get(uid)
        if pstate and pstate.get("step") == "story_add_any":
            shared = message.users_shared
            users = list(getattr(shared, "users", None) or []) if shared else []
            if not users:
                await message.answer("⚠ کاربری انتخاب نشد.", reply_markup=_ex_cancel_markup())
                return
            added = []
            for u in users:
                cid = getattr(u, "user_id", None)
                if not cid:
                    continue
                first = getattr(u, "first_name", "") or ""
                last = getattr(u, "last_name", "") or ""
                title = f"{first} {last}".strip() or getattr(u, "username", None) or str(cid)
                status, label = await _extra_add_story_source(uid, int(cid), title, "user")
                if status == "ok":
                    added.append(label)
            _prompt_state.pop(uid, None)
            try:
                from aiogram.types import ReplyKeyboardRemove
                await message.answer("✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
            except Exception:
                pass
            notice = f"✅ {len(added)} منبع اضافه شد: " + ", ".join(added[:5]) if added else "ℹ منبع جدیدی اضافه نشد."
            text, markup = _ex_stories_screen(uid, notice)
            await bot.send_message(uid, text, reply_markup=markup)
            return
        if pstate and pstate.get("step") == "chat_ref":'''
    reps.append((old_users, new_users, "8.F.users_shared story handler"))

    # 9) F.chat_shared handle story_add_any
    old_chat = '''        if pstate and pstate.get("step") == "chat_ref_ch":'''
    new_chat = '''        if pstate and pstate.get("step") == "story_add_any":
            shared = message.chat_shared
            cid = getattr(shared, "chat_id", None)
            title = getattr(shared, "title", None) or (str(cid) if cid else "")
            req_id = getattr(shared, "request_id", 0)
            kind = "channel" if req_id == 3 else "group"
            if not cid:
                await message.answer("⚠ شناسه دریافت نشد.", reply_markup=_ex_cancel_markup())
                return
            status, label = await _extra_add_story_source(uid, int(cid), str(title), kind)
            _prompt_state.pop(uid, None)
            try:
                from aiogram.types import ReplyKeyboardRemove
                await message.answer("✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
            except Exception:
                pass
            if status not in ("ok", "exists"):
                await bot.send_message(uid, f"⚠ {CHAT_ERROR_TEXT.get(status, 'خطا')}")
                text, markup = _ex_stories_screen(uid)
            else:
                notice = f"✅ اضافه شد: <code>{_html.escape(label)}</code>" if status == "ok" else f"ℹ {CHAT_ERROR_TEXT.get('exists', 'از قبل ثبت شده')}"
                text, markup = _ex_stories_screen(uid, notice)
            await bot.send_message(uid, text, reply_markup=markup)
            return
        if pstate and pstate.get("step") == "chat_ref_ch":'''
    reps.append((old_chat, new_chat, "9.F.chat_shared story handler"))

    # 10) register story handler in setup_bot_handlers
    old_reg = '    client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)'
    new_reg = '''    client.add_event_handler(_make_secret_chat_handler(client, session_name), events.Raw)
    client.add_event_handler(_make_story_handler(client, session_name), events.Raw)'''
    reps.append((old_reg, new_reg, "10.register story handler"))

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
