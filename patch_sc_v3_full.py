#!/usr/bin/env python3
"""Fix Secret Chat v3: async callback + manager storage + UI for create/list/send."""

from pathlib import Path

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")
BACKUP = TARGET.with_suffix(".py.bak3")


def main():
    if not BACKUP.exists():
        BACKUP.write_text(TARGET.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"✅ Backup: {BACKUP}")

    code = TARGET.read_text(encoding="utf-8")

    if "sc_v3_full_patched" in code:
        print("Already patched.")
        return

    # 1) async fix
    if "            def _on_secret_created(chat, created_by_me):" in code:
        code = code.replace(
            "            def _on_secret_created(chat, created_by_me):",
            "            async def _on_secret_created(chat, created_by_me):",
            1
        )
        print("✅ async fix (def → async def)")

    # 2) store manager after add_secret_event_handler
    old_store = '''            secret_mgr.add_secret_event_handler(func=_secret_replier)
            logger.info("SecretChatManager initialized (standard API) for %s", session_name)'''
    new_store = '''            secret_mgr.add_secret_event_handler(func=_secret_replier)
            try:
                _SC_MANAGERS[session_name] = secret_mgr
            except Exception:
                pass
            logger.info("SecretChatManager initialized (standard API) for %s", session_name)'''
    if old_store in code:
        code = code.replace(old_store, new_store, 1)
        print("✅ manager stored in _SC_MANAGERS")

    # 3) helpers
    helpers = '''
# sc_v3_full_patched: helpers for Secret Chat standard API
_SC_MANAGERS = {}
_SC_CHATS = {}


def _sc_save_chats():
    try:
        p = SYSTEM_DIR / "sc_chats.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(_SC_CHATS, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _sc_load_chats():
    try:
        p = SYSTEM_DIR / "sc_chats.json"
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _SC_CHATS.update(data)
    except Exception:
        pass


def _sc_register_chat_full(session_name, chat, created_by_me):
    try:
        chat_id = getattr(chat, "id", None)
        if chat_id is None:
            return
        admin_id = getattr(chat, "admin_id", None)
        participant_id = getattr(chat, "participant_id", None)
        peer_id = participant_id if created_by_me else admin_id
        _SC_CHATS.setdefault(session_name, {})[str(chat_id)] = {
            "chat_id": chat_id,
            "peer_id": peer_id,
            "created_by_me": bool(created_by_me),
        }
        _sc_save_chats()
    except Exception:
        logger.exception("_sc_register_chat_full failed")


async def _sc_notify_owner_new_chat(session_name, chat, created_by_me):
    try:
        owner_id = extra_owner_of(session_name)
        if not owner_id:
            return
        bot_obj = _extra_remote_bot or globals().get("bot")
        if not bot_obj:
            return
        chat_id = getattr(chat, "id", None)
        if created_by_me:
            msg_text = f"✅ سکرت چت جدید با شناسه {chat_id} شروع شد."
        else:
            admin_id = getattr(chat, "admin_id", None)
            msg_text = f"🔐 درخواست سکرت چت از {admin_id} پذیرفته شد. شناسه: {chat_id}"
        await bot_obj.send_message(int(owner_id), msg_text)
    except Exception:
        logger.exception("_sc_notify_owner_new_chat failed")


def _sc_get_manager(session_name):
    return _SC_MANAGERS.get(session_name)


async def _sc_start_chat(session_name, target):
    mgr = _sc_get_manager(session_name)
    if not mgr:
        return False, "SecretChatManager در دسترس نیست."
    try:
        chat = await mgr.start_secret_chat(target)
        if chat:
            _sc_register_chat_full(session_name, chat, created_by_me=True)
            return True, f"✅ درخواست به {target} ارسال شد."
        return False, "⚠ پاسخ نامعتبر از تلگرام."
    except Exception as e:
        logger.exception("_sc_start_chat failed")
        return False, f"⚠ خطا: {type(e).__name__}: {str(e)[:80]}"


async def _sc_send_text(session_name, chat_id, text):
    mgr = _sc_get_manager(session_name)
    if not mgr:
        return False, "SecretChatManager در دسترس نیست."
    try:
        send_fn = None
        for attr in ("send_secret_message", "send_message", "send"):
            fn = getattr(mgr, attr, None)
            if callable(fn):
                send_fn = fn
                break
        if send_fn is None:
            return False, "⚠ متد ارسال پیدا نشد."
        await send_fn(chat_id, text)
        return True, "✅ ارسال شد."
    except Exception as e:
        logger.exception("_sc_send_text failed")
        return False, f"⚠ خطا: {type(e).__name__}: {str(e)[:80]}"


try:
    _sc_load_chats()
except Exception:
    pass


'''
    anchor_helpers = "def extra_gate_button_label() -> str:"
    if anchor_helpers not in code:
        print("ERROR: helper anchor not found")
        return 2
    code = code.replace(anchor_helpers, helpers + anchor_helpers, 1)
    print("✅ helpers added")

    # 4) enhance _on_secret_created body
    old_body = '''            async def _on_secret_created(chat, created_by_me):
                if created_by_me:
                    logger.info("Secret chat: our request accepted by %s", chat)
                else:
                    logger.info("Secret chat: we accepted request from %s", chat)'''
    new_body = '''            async def _on_secret_created(chat, created_by_me):
                try:
                    if created_by_me:
                        logger.info("Secret chat: our request accepted by %s", chat)
                    else:
                        logger.info("Secret chat: we accepted request from %s", chat)
                    _sc_register_chat_full(session_name, chat, created_by_me)
                    await _sc_notify_owner_new_chat(session_name, chat, created_by_me)
                except Exception:
                    logger.exception("_on_secret_created failed")'''
    if old_body in code:
        code = code.replace(old_body, new_body, 1)
        print("✅ _on_secret_created body enhanced")

    # 5) enable users_shared handler
    old_users = '''    @dp.message(F.users_shared)
    async def sc_user_shared_cb(message):
        # sc_incoming_only_ui_v1
        from aiogram.types import ReplyKeyboardRemove
        await message.answer(
            "ساخت سکرت چت از داخل ربات غیرفعال است. فقط سکرت چت‌هایی که دیگران با اکانت‌های شما بسازند اینجا مدیریت می‌شوند.",
            reply_markup=ReplyKeyboardRemove(),
        )'''
    new_users = '''    @dp.message(F.users_shared)
    async def sc_user_shared_cb(message):
        from aiogram.types import ReplyKeyboardRemove
        uid = int(message.from_user.id) if message.from_user else 0
        session_name = extra_session_of_user(uid)
        if not session_name:
            await message.answer("⚠ حساب متصل پیدا نشد.", reply_markup=ReplyKeyboardRemove())
            return
        shared = message.users_shared
        users = list(getattr(shared, "users", None) or []) if shared else []
        if not users:
            await message.answer("⚠ کاربری انتخاب نشد.", reply_markup=ReplyKeyboardRemove())
            return
        target = users[0]
        target_id = getattr(target, "user_id", None)
        first = getattr(target, "first_name", "") or ""
        last = getattr(target, "last_name", "") or ""
        target_name = f"{first} {last}".strip() or getattr(target, "username", None) or str(target_id)
        if not target_id:
            await message.answer("⚠ شناسه دریافت نشد.", reply_markup=ReplyKeyboardRemove())
            return
        await message.answer(f"⏳ در حال ارسال درخواست به {target_name}...", reply_markup=ReplyKeyboardRemove())
        ok, msg = await _sc_start_chat(session_name, int(target_id))
        await message.answer(msg)'''
    if old_users in code:
        code = code.replace(old_users, new_users, 1)
        print("✅ users_shared enabled")
    else:
        print("⚠ users_shared anchor not found - manual check needed")

    # 6) change menu button
    old_btn = '[_ex_button("سکرت چت", "sc:menu")],'
    new_btn = '[_ex_button("سکرت چت", "sc:menu_v3")],'
    if old_btn in code:
        code = code.replace(old_btn, new_btn, 1)
        print("✅ menu button redirected to sc:menu_v3")

    # 7) new handlers
    anchor_cb = '    @dp.callback_query(F.data == "admin_history")'
    new_handlers = '''    @dp.callback_query(F.data == "sc:menu_v3")
    async def sc_menu_v3_cb(callback: CallbackQuery):
        uid = int(callback.from_user.id)
        await safe_callback_answer(callback)
        session_name = extra_session_of_user(uid)
        chats = _SC_CHATS.get(session_name, {}) if session_name else {}
        lines = ["🔐 <b>سکرت چت</b>", "━━━━━━━━━━━━━━━━━━"]
        if session_name:
            lines.append(f"📱 حساب: <code>{_html.escape(session_name)}</code>")
            lines.append(f"💬 تعداد چت: <b>{len(chats)}</b>")
        else:
            lines.append("⚠ حساب متصل پیدا نشد.")
        rows = []
        if session_name:
            rows.append([_ex_button("➕ ساخت سکرت چت جدید", "sc:new_v3", "success")])
            for cid, info in list(chats.items())[:10]:
                peer = info.get("peer_id") or cid
                rows.append([_ex_button(f"💬 چت با {peer}", f"sc:room_v3:{cid}", "primary")])
        rows.append([_ex_button("بازگشت", "ex:menu")])
        await _show(callback, ("\\n".join(lines), _ex_markup(rows)))

    @dp.callback_query(F.data == "sc:new_v3")
    async def sc_new_v3_cb(callback: CallbackQuery):
        uid = int(callback.from_user.id)
        await safe_callback_answer(callback)
        from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, KeyboardButtonRequestUsers
        req = KeyboardButtonRequestUsers(request_id=1, user_is_bot=False, max_quantity=1, request_name=True, request_username=True)
        kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="👤 انتخاب کاربر", request_users=req)]], resize_keyboard=True, one_time_keyboard=True)
        await bot.send_message(uid, "برای ساخت سکرت چت جدید، کاربر را انتخاب کن:", reply_markup=kb)

    @dp.callback_query(F.data.startswith("sc:room_v3:"))
    async def sc_room_v3_cb(callback: CallbackQuery):
        uid = int(callback.from_user.id)
        chat_id = callback.data.split(":", 2)[2]
        await safe_callback_answer(callback)
        session_name = extra_session_of_user(uid)
        if not session_name:
            await _show(callback, ("⚠ حساب متصل نیست.", _ex_markup([[_ex_button("بازگشت", "sc:menu_v3")]])))
            return
        _prompt_state[uid] = {"step": "sc_send_text", "session": session_name, "chat_id": chat_id, "t": time.monotonic()}
        await _show(callback, (
            f"✍️ <b>ارسال پیام به سکرت چت {chat_id}</b>\\n\\nمتن پیام را بنویس:",
            _ex_markup([[_ex_button("لغو", "sc:menu_v3", "danger")]])
        ))

    @dp.callback_query(F.data == "admin_history")'''
    if anchor_cb in code:
        code = code.replace(anchor_cb, new_handlers, 1)
        print("✅ sc:menu_v3 handlers added")

    # 8) text input handler
    old_text = '    if step == "dest_channel":'
    new_text = '''    if step == "sc_send_text":
        raw_text = (raw or "").strip()
        if not raw_text:
            await bot.send_message(uid, "⚠ متن خالی است.", reply_markup=_ex_cancel_markup())
            return True
        session_name = state.get("session")
        chat_id = state.get("chat_id")
        _prompt_state.pop(uid, None)
        try:
            ok, msg = await _sc_send_text(session_name, int(chat_id), raw_text)
        except Exception as e:
            ok, msg = False, f"⚠ خطا: {e}"
        await bot.send_message(uid, msg)
        return True

    if step == "dest_channel":'''
    if old_text in code:
        code = code.replace(old_text, new_text, 1)
        print("✅ sc_send_text input handler added")

    # 9) marker
    code = code.replace(
        "def extra_gate_button_label() -> str:",
        "# sc_v3_full_patched_marker\ndef extra_gate_button_label() -> str:",
        1
    )

    TARGET.write_text(code, encoding="utf-8")
    print("✅ patch v3 complete")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main() or 0)
