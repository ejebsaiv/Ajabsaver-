#!/usr/bin/env python3
"""Patch: dedicated prompt text + request_chat buttons for auto-save groups & channels."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "channel_picker_patched" in code:
        print("Already patched.")
        return 0

    reps = []

    # 1) Add CHANNEL_PROMPT_TEXT and keyboard helper right before extra_gate_button_label
    anchor = "def extra_gate_button_label() -> str:"
    if anchor not in code:
        print("ERROR: extra_gate_button_label anchor not found")
        return 2

    helper_block = r'''# channel_picker_patched
CHANNEL_PROMPT_TEXT = (
    "📡 <b>افزودن گروه یا کانال برای ذخیره خودکار</b>\n"
    "━━━━━━━━━━━━━━━━━━\n\n"
    "<b>ساده‌ترین راه:</b> از دکمه‌های پایین صفحه استفاده کن تا گروه یا کانال را مستقیم انتخاب و به ربات بفرستی (👥 Group / 📣 Channel / 💬 Forum).\n\n"
    "یا یکی از این‌ها را بفرست:\n"
    "• یوزرنیم: <code>@username</code> یا لینک <code>t.me/username</code>\n"
    "• UID عددی (مثل <code>-1001234567890</code>)\n"
    "• لینک پیام خصوصی: <code>t.me/c/1234567890/55</code>\n"
    "• یا یک پیام از آن گروه/کانال را به همین‌جا <b>فوروارد</b> کن.\n\n"
    "ℹ️ اگر فوروارد ناشناس (Hidden) باشد، باید UID یا @username بفرستی."
)


def _channel_add_request_keyboard():
    from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat

    def make_btn(text, req_id, is_channel, is_forum=None):
        kwargs = dict(
            request_id=req_id,
            chat_is_channel=is_channel,
            request_title=True,
            request_username=True,
        )
        if is_forum is not None:
            kwargs["chat_is_forum"] = is_forum
        try:
            req = KeyboardButtonRequestChat(**kwargs)
        except TypeError:
            kwargs.pop("chat_is_forum", None)
            req = KeyboardButtonRequestChat(**kwargs)
        return KeyboardButton(text=text, request_chat=req)

    row = [
        make_btn("👥 Group", 1, is_channel=False, is_forum=False),
        make_btn("📣 Channel", 2, is_channel=True),
        make_btn("💬 Forum", 3, is_channel=False, is_forum=True),
    ]
    return ReplyKeyboardMarkup(keyboard=[row], resize_keyboard=True, one_time_keyboard=True)


'''
    reps.append((anchor, helper_block + anchor, "1. helpers"))

    # 2) ex:ch_add callback: use CHANNEL_PROMPT_TEXT and send request keyboard
    old_ch_add = '''        elif data == "ex:ch_add":
            _prompt_set(uid, step="chat_ref_ch")
            await _show(callback, (CHAT_PROMPT_TEXT, _ex_cancel_markup()))'''
    new_ch_add = '''        elif data == "ex:ch_add":
            _prompt_set(uid, step="chat_ref_ch")
            await _show(callback, (CHANNEL_PROMPT_TEXT, _ex_cancel_markup()))
            try:
                await bot.send_message(
                    uid,
                    "برای انتخاب سریع‌تر، یکی از دکمه‌های زیر را بزن و گروه/کانال را برای ربات بفرست:",
                    reply_markup=_channel_add_request_keyboard(),
                )
            except Exception:
                pass'''
    reps.append((old_ch_add, new_ch_add, "2. ex:ch_add"))

    # 3) Add F.chat_shared handler before F.users_shared
    anchor_users = "    @dp.message(F.users_shared)"
    if anchor_users not in code:
        print("ERROR: F.users_shared anchor not found")
        return 2

    chat_shared_handler = r'''    @dp.message(F.chat_shared)
    async def chat_shared_picker_cb(message: Message):
        from aiogram.types import ReplyKeyboardRemove
        uid = int(message.from_user.id) if message.from_user else 0
        pstate = _prompt_get(uid)
        if pstate and pstate.get("step") == "chat_ref_ch":
            shared = message.chat_shared
            cid = getattr(shared, "chat_id", None)
            title = getattr(shared, "title", None) or (str(cid) if cid else "")
            if not cid:
                await message.answer("⚠ شناسه گروه/کانال دریافت نشد.", reply_markup=_ex_cancel_markup())
                return
            status, label = await extra_add_forwarded_chat_channel(uid, int(cid), str(title))
            _prompt_state.pop(uid, None)
            try:
                await message.answer("✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
            except Exception:
                pass
            if status not in ("ok", "exists"):
                await bot.send_message(uid, f"⚠ {CHAT_ERROR_TEXT.get(status, 'خطا')}")
                text, markup = _ex_channels_screen(uid)
            else:
                notice = f"✅ اضافه شد: <code>{_html.escape(label)}</code>" if status == "ok" else f"ℹ {CHAT_ERROR_TEXT.get('exists', 'از قبل ثبت شده')}"
                text, markup = _ex_channels_screen(uid, notice)
            await bot.send_message(uid, text, reply_markup=markup)
            return
        await message.answer("ℹ این دکمه فقط هنگام افزودن گروه/کانال کاربرد دارد.", reply_markup=ReplyKeyboardRemove())

'''
    reps.append((anchor_users, chat_shared_handler + anchor_users, "3. F.chat_shared handler"))

    # 4) In text input branch chat_ref_ch, also remove reply keyboard after success
    old_txt_success = '''        _prompt_state.pop(uid, None)
        notice = f"✅ اضافه شد: <code>{_html.escape(label)}</code>" if status == "ok" else f"ℹ {CHAT_ERROR_TEXT.get('exists', 'از قبل ثبت شده')}"
        text, markup = _ex_channels_screen(uid, notice)
        await bot.send_message(uid, text, reply_markup=markup)
        return True'''
    new_txt_success = '''        _prompt_state.pop(uid, None)
        try:
            from aiogram.types import ReplyKeyboardRemove
            await bot.send_message(uid, "✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
        except Exception:
            pass
        notice = f"✅ اضافه شد: <code>{_html.escape(label)}</code>" if status == "ok" else f"ℹ {CHAT_ERROR_TEXT.get('exists', 'از قبل ثبت شده')}"
        text, markup = _ex_channels_screen(uid, notice)
        await bot.send_message(uid, text, reply_markup=markup)
        return True'''
    reps.append((old_txt_success, new_txt_success, "4. chat_ref_ch text keyboard remove"))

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
