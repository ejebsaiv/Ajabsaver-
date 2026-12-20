#!/usr/bin/env python3
"""Patch: fix story fetch API, add manual save from any source + clearer UI."""

from pathlib import Path
import re
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "story_manual_save_v2_patched" in code:
        print("Already patched.")
        return 0

    # ---------- 1) replace _story_fetch_all_for_source with fixed version ----------
    m = re.search(
        r'async def _story_fetch_all_for_source\(client, source_id\):.*?(?=\nasync def |\ndef )',
        code, flags=re.DOTALL
    )
    if not m:
        print("ERROR: _story_fetch_all_for_source not found")
        return 2

    new_fetch = '''async def _story_fetch_all_for_source(client, source_id):
    """Fetch all active stories for a source id. Returns (peer_input, stories)."""
    peer_input = await _story_resolve_source_peer(client, source_id)
    if peer_input is None:
        return None, []

    stories = []

    if hasattr(client, "get_stories"):
        # Correct Telethon signature: get_stories(entity, *, story_ids=None)
        try:
            res = await client.get_stories(peer_input)
            stories = list(getattr(res, "stories", []) or [])
            if stories:
                return peer_input, stories
        except Exception as exc:
            logger.debug("get_stories(peer_input) failed: %s", exc)
        # Try keyword 'entity' explicitly
        try:
            res = await client.get_stories(entity=peer_input)
            stories = list(getattr(res, "stories", []) or [])
            if stories:
                return peer_input, stories
        except Exception as exc:
            logger.debug("get_stories(entity=...) failed: %s", exc)

    # Raw API fallback
    try:
        from telethon.tl.functions.stories import GetPeerStoriesRequest, GetStoriesByIDRequest
        peer_stories = await client(GetPeerStoriesRequest(peer=peer_input))
        ids = [int(getattr(s, "id", 0)) for s in (getattr(peer_stories, "stories", []) or []) if getattr(s, "id", None)]
        if ids:
            res = await client(GetStoriesByIDRequest(peer=peer_input, id=ids))
            stories = list(getattr(res, "stories", []) or [])
    except Exception as exc:
        logger.warning("Raw story fetch failed for source %s: %s", source_id, exc)

    return peer_input, stories
'''
    code = code[:m.start()] + new_fetch + code[m.end():]
    print("✅ 1. _story_fetch_all_for_source fixed")

    # ---------- 2) add manual save function after _story_save_now ----------
    anchor_manual = "async def _save_story_to_backup("
    if anchor_manual not in code:
        print("ERROR: _save_story_to_backup anchor not found")
        return 2

    manual_fn = '''async def _story_save_now_any(uid: int, source_identifier):
    """Manually save active stories from ANY source (not added to auto-save list)."""
    session = extra_session_of_user(uid)
    client = client_manager.get(session) if session else None
    if client is None:
        return "no_client", 0

    peer_input = await _story_resolve_source_peer(client, source_identifier)
    if peer_input is None:
        return "not_found", 0

    stories = await _story_fetch_all_for_source(client, source_identifier)
    if isinstance(stories, tuple):
        _peer, stories_list = stories
    else:
        stories_list = stories
    if not stories_list:
        return "empty", 0

    saved = 0
    for story in stories_list:
        try:
            ok = await _save_story_to_backup(client, session, peer_input, story, uid)
            if ok:
                saved += 1
        except Exception:
            logger.exception("Manual story save failed")

    return "ok", saved


'''
    code = code.replace(anchor_manual, manual_fn + anchor_manual, 1)
    print("✅ 2. _story_save_now_any added")

    # ---------- 3) update _ex_stories_screen text and buttons ----------
    old_screen = '''def _ex_stories_screen(uid: int, notice: str = ""):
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
        rows.append([
            _ex_button(f"💾 ذخیره {idx}", f"ex:st_save_now:{src['id']}", "success"),
            _ex_button(f"🗑 حذف {idx}", f"ex:st_del:{src['id']}", "danger"),
        ])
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
    return "\\n".join(lines), _ex_markup(rows)'''

    new_screen = '''def _ex_stories_screen(uid: int, notice: str = ""):
    auto = extra_user_get(uid).get("auto_save_stories") or {"sources": [], "destination": "saved", "destination_channel": ""}
    lines = [notice] if notice else []
    dest_label = DEST_LABELS.get(auto.get("destination", "saved"), DEST_LABELS["saved"])
    if auto.get("destination") == "channel" and not auto.get("destination_channel"):
        dest_label += " (تنظیم نشده)"
    lines += [
        "📸 <b>ذخیره خودکار استوری</b>",
        "━━━━━━━━━━━━━━━━━━",
        "استوری‌های <b>جدیدی</b> که از منابع زیر پست می‌شود، خودکار ذخیره می‌شود.",
        f"📍 مقصد کپی شخصی: <b>{_html.escape(dest_label)}</b>",
        "",
    ]
    rows = []
    sources = auto.get("sources") or []
    if not sources:
        lines.append("هنوز منبعی اضافه نشده است.")
    else:
        lines.append("ℹ️ دکمه <b>💾 ذخیره</b> استوری‌های <b>فعال فعلی</b> همان منبع را ذخیره می‌کند.")
    icon_map = {"user": "👤", "group": "👥", "channel": "📣", "unknown": "❔"}
    for idx, src in enumerate(sources, 1):
        label = _html.escape(str(src.get("label")))
        kind = str(src.get("kind") or "unknown")
        lines.append(f"{idx}. {icon_map.get(kind, '❔')} <code>{label}</code>")
        rows.append([
            _ex_button(f"💾 ذخیره استوری‌های فعلی {idx}", f"ex:st_save_now:{src['id']}", "success"),
            _ex_button(f"🗑 حذف {idx}", f"ex:st_del:{src['id']}", "danger"),
        ])
    lines.append("")
    lines.append("<b>📥 ذخیره استوری‌های موجود از هر منبع</b>")
    lines.append("<i>اگر منبعی در لیست بالا نیست ولی می‌خواهی استوری‌های فعلی‌اش را یک‌بار ذخیره کنی (بدون افزودن به لیست)، از دکمه زیر استفاده کن.</i>")
    rows.append([_ex_button("📥 ذخیره استوری‌های موجود (هر منبع)", "ex:st_manual", "primary")])
    rows.append([_ex_button("➕ افزودن منبع استوری به لیست", "ex:st_add", "success")])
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
    rows.append([_ex_button("بازگشت", "ex:menu")])
    return "\\n".join(lines), _ex_markup(rows)'''

    if old_screen not in code:
        print("ERROR: _ex_stories_screen block not found")
        return 2
    code = code.replace(old_screen, new_screen, 1)
    print("✅ 3. _ex_stories_screen updated")

    # ---------- 4) add callback ex:st_manual + improve ex:st_save_now notice ----------
    old_cb_save = '''        elif data.startswith("ex:st_save_now:"):
            src_id = data.split(":", 2)[2]
            await _answer(callback)
            try:
                await callback.message.edit_text("⏳ در حال دریافت و ذخیره استوری‌های موجود…")
            except Exception:
                pass
            status, saved = await _story_save_now(uid, src_id)
            if status == "no_client":
                msg = "⚠ حساب شما متصل نیست. بعد از روشن شدن سرویس دوباره تلاش کن."
            elif status == "not_found":
                msg = "⚠ منبع پیدا نشد (حساب شما به آن دسترسی ندارد یا عضو آن نیست)."
            elif status == "empty":
                msg = "ℹ استوری فعالی برای این منبع پیدا نشد (استوری‌ها معمولاً بعد از ۲۴ ساعت منقضی می‌شوند)."
            elif status == "ok":
                msg = f"✅ {saved} استوری ذخیره شد."
            else:
                msg = f"⚠ خطا: {status}"
            await _show(callback, _ex_stories_screen(uid, msg))'''

    new_cb_save = '''        elif data == "ex:st_manual":
            _prompt_set(uid, step="story_manual_any")
            await _show(callback, (
                "📥 <b>ذخیره استوری‌های موجود از هر منبع</b>\\n"
                "━━━━━━━━━━━━━━━━━━\\n\\n"
                "این گزینه استوری‌های <b>فعال فعلی</b> یک کاربر، گروه یا کانال را ذخیره می‌کند. "
                "لازم نیست آن منبع به لیست ذخیره خودکار اضافه باشد.\\n\\n"
                "<b>چطور منبع را بدهیم؟</b>\\n"
                "• روی دکمه‌های پایین صفحه بزن (👤 کاربر / 👥 گروه / 📣 کانال)\\n"
                "• یا <code>@username</code> / UID عددی بفرست\\n"
                "• یا یک پیام از آن چت را فوروارد کن\\n\\n"
                "⚠ استوری‌ها معمولاً بعد از ۲۴ ساعت منقضی می‌شوند و قابل ذخیره نیستند.",
                _ex_cancel_markup(),
            ))
            try:
                await bot.send_message(uid, "منبع را انتخاب کن:", reply_markup=_story_add_keyboard())
            except Exception:
                pass

        elif data.startswith("ex:st_save_now:"):
            src_id = data.split(":", 2)[2]
            await _answer(callback)
            try:
                await callback.message.edit_text(
                    "⏳ در حال دریافت استوری‌های فعال این منبع…\\n"
                    "(این کار معمولاً ۲ تا ۱۰ ثانیه طول می‌کشد)"
                )
            except Exception:
                pass
            status, saved = await _story_save_now(uid, src_id)
            if status == "no_client":
                msg = "⚠ حساب شما متصل نیست. بعد از روشن شدن سرویس دوباره تلاش کن."
            elif status == "not_found":
                msg = "⚠ منبع پیدا نشد. حساب شما ممکن است عضو آن نباشد یا به آن دسترسی نداشته باشد."
            elif status == "empty":
                msg = "ℹ استوری فعالی برای این منبع پیدا نشد. استوری‌ها معمولاً بعد از ۲۴ ساعت منقضی می‌شوند."
            elif status == "ok":
                msg = f"✅ {saved} استوری ذخیره شد (به تاپیک + مقصد شخصی)."
            else:
                msg = f"⚠ خطا: {status}"
            await _show(callback, _ex_stories_screen(uid, msg))'''

    if old_cb_save not in code:
        print("ERROR: ex:st_save_now callback block not found")
        return 2
    code = code.replace(old_cb_save, new_cb_save, 1)
    print("✅ 4. ex:st_manual callback + better save_now notice")

    # ---------- 5) text input handling for story_manual_any ----------
    old_step = '''    if step == "story_add_any":'''
    new_step = '''    if step == "story_manual_any":
        raw_src = raw.strip()
        ref = extra_parse_chat_ref(raw_src)
        if ref is None:
            await bot.send_message(uid, "⚠ ورودی نامعتبر. از دکمه‌ها استفاده کن یا @username/UID بفرست.", reply_markup=_ex_cancel_markup())
            return True
        kind, value = ref
        if kind == "id":
            source_id = value
        else:
            entity = await _resolve_username_entity(uid, value)
            if entity is None:
                await bot.send_message(uid, "⚠ منبع پیدا نشد.", reply_markup=_ex_cancel_markup())
                return True
            source_id = getattr(entity, "id", None)

        try:
            await bot.send_message(uid, "⏳ در حال دریافت استوری‌های فعال منبع…")
        except Exception:
            pass
        status, saved = await _story_save_now_any(uid, source_id)
        _prompt_state.pop(uid, None)
        try:
            from aiogram.types import ReplyKeyboardRemove
            await bot.send_message(uid, "✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
        except Exception:
            pass
        if status == "ok":
            msg = f"✅ {saved} استوری ذخیره شد."
        elif status == "empty":
            msg = "ℹ استوری فعالی برای این منبع پیدا نشد."
        elif status == "not_found":
            msg = "⚠ منبع پیدا نشد یا حساب شما به آن دسترسی ندارد."
        elif status == "no_client":
            msg = "⚠ حساب متصل نیست."
        else:
            msg = f"⚠ خطا: {status}"
        text, markup = _ex_stories_screen(uid, msg)
        await bot.send_message(uid, text, reply_markup=markup)
        return True

    if step == "story_add_any":'''
    if old_step not in code:
        print("ERROR: story_add_any anchor not found")
        return 2
    code = code.replace(old_step, new_step, 1)
    print("✅ 5. story_manual_any text input handler")

    # ---------- 6) media handler routing ----------
    old_media = '''        if pstate and pstate.get("step") in ("chat_ref", "chat_ref_ch", "dest_channel", "dest_channel_ch", "story_add_any", "story_dest_channel"):'''
    new_media = '''        if pstate and pstate.get("step") in ("chat_ref", "chat_ref_ch", "dest_channel", "dest_channel_ch", "story_add_any", "story_manual_any", "story_dest_channel"):'''
    if old_media not in code:
        print("ERROR: media routing anchor not found")
        return 2
    code = code.replace(old_media, new_media, 1)
    print("✅ 6. media routing updated")

    # ---------- 7) F.users_shared handler for story_manual_any ----------
    old_users = '''        pstate = _prompt_get(uid)
        if pstate and pstate.get("step") == "story_add_any":'''
    new_users = '''        pstate = _prompt_get(uid)
        if pstate and pstate.get("step") == "story_manual_any":
            shared = message.users_shared
            users = list(getattr(shared, "users", None) or []) if shared else []
            if not users:
                await message.answer("⚠ کاربری انتخاب نشد.", reply_markup=_ex_cancel_markup())
                return
            try:
                await message.answer("⏳ در حال دریافت استوری‌ها…")
            except Exception:
                pass
            total_saved = 0
            for u in users:
                cid = getattr(u, "user_id", None)
                if not cid:
                    continue
                status, saved = await _story_save_now_any(uid, int(cid))
                if status == "ok":
                    total_saved += saved
            _prompt_state.pop(uid, None)
            try:
                from aiogram.types import ReplyKeyboardRemove
                await message.answer("✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
            except Exception:
                pass
            msg = f"✅ {total_saved} استوری ذخیره شد." if total_saved else "ℹ استوری فعالی پیدا نشد."
            text, markup = _ex_stories_screen(uid, msg)
            await bot.send_message(uid, text, reply_markup=markup)
            return
        if pstate and pstate.get("step") == "story_add_any":'''
    if old_users not in code:
        print("ERROR: F.users_shared anchor not found")
        return 2
    code = code.replace(old_users, new_users, 1)
    print("✅ 7. F.users_shared manual save")

    # ---------- 8) F.chat_shared handler for story_manual_any ----------
    old_chat = '''        pstate = _prompt_get(uid)
        if pstate and pstate.get("step") == "story_add_any":'''
    # Note: only the second occurrence (inside chat_shared), so we use a more specific anchor
    old_chat_specific = '''        if pstate and pstate.get("step") == "story_add_any":
            shared = message.chat_shared'''
    new_chat_specific = '''        if pstate and pstate.get("step") == "story_manual_any":
            shared = message.chat_shared
            cid = getattr(shared, "chat_id", None)
            if not cid:
                await message.answer("⚠ شناسه دریافت نشد.", reply_markup=_ex_cancel_markup())
                return
            try:
                await message.answer("⏳ در حال دریافت استوری‌ها…")
            except Exception:
                pass
            status, saved = await _story_save_now_any(uid, int(cid))
            _prompt_state.pop(uid, None)
            try:
                from aiogram.types import ReplyKeyboardRemove
                await message.answer("✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
            except Exception:
                pass
            if status == "ok":
                msg = f"✅ {saved} استوری ذخیره شد."
            elif status == "empty":
                msg = "ℹ استوری فعالی برای این منبع پیدا نشد."
            elif status == "not_found":
                msg = "⚠ منبع پیدا نشد یا دسترسی نیست."
            else:
                msg = f"⚠ خطا: {status}"
            text, markup = _ex_stories_screen(uid, msg)
            await bot.send_message(uid, text, reply_markup=markup)
            return
        if pstate and pstate.get("step") == "story_add_any":
            shared = message.chat_shared'''
    if old_chat_specific not in code:
        print("ERROR: F.chat_shared anchor not found")
        return 2
    code = code.replace(old_chat_specific, new_chat_specific, 1)
    print("✅ 8. F.chat_shared manual save")

    # ---------- 9) marker ----------
    marker_anchor = "def extra_gate_button_label() -> str:"
    if marker_anchor in code:
        code = code.replace(
            marker_anchor,
            "# story_manual_save_v2_patched\ndef extra_gate_button_label() -> str:",
            1,
        )

    TARGET.write_text(code, encoding="utf-8")
    print("\n✅ Patch written to", TARGET)
    return 0


if __name__ == "__main__":
    sys.exit(main())
