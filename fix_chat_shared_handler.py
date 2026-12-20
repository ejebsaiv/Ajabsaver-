#!/usr/bin/env python3
"""Fix broken chat_shared handler after story manual patch."""

from pathlib import Path
import re

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")

def main():
    code = TARGET.read_text(encoding="utf-8")

    marker = "    @dp.message(F.chat_shared)"
    if marker not in code:
        print("ERROR: chat_shared marker not found")
        return

    start = code.index(marker)
    rest = code[start + len(marker):]
    m = re.search(r'\n    (@dp\.|async def |def )', rest)
    if not m:
        print("ERROR: end of chat_shared block not found")
        return

    decorator_line_end = code.index("\n", start) + 1
    block_end = start + len(marker) + m.start()

    new_block = r'''    async def chat_shared_picker_cb(message: Message):
        from aiogram.types import ReplyKeyboardRemove
        uid = int(message.from_user.id) if message.from_user else 0
        pstate = _prompt_get(uid)

        if pstate and pstate.get("step") == "story_manual_any":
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
                await message.answer("✅ انجام شد.", reply_markup=ReplyKeyboardRemove())
            except Exception:
                pass
            if status == "ok":
                msg = f"✅ {saved} استوری ذخیره شد."
            elif status == "empty":
                msg = "ℹ استوری فعالی برای این منبع پیدا نشد."
            elif status == "not_found":
                msg = "⚠ منبع پیدا نشد یا دسترسی نیست."
            elif status == "no_client":
                msg = "⚠ حساب متصل نیست."
            else:
                msg = f"⚠ خطا: {status}"
            text, markup = _ex_stories_screen(uid, msg)
            await bot.send_message(uid, text, reply_markup=markup)
            return

        if pstate and pstate.get("step") == "story_add_any":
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

        await message.answer("ℹ این دکمه فقط هنگام افزودن گروه/کانال یا منبع استوری کاربرد دارد.", reply_markup=ReplyKeyboardRemove())

'''

    code = code[:decorator_line_end] + new_block + code[block_end:]
    TARGET.write_text(code, encoding="utf-8")
    print("✅ chat_shared handler repaired")

if __name__ == "__main__":
    main()
