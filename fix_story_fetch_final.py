#!/usr/bin/env python3
"""Final fix: correct PeerStories parsing + fix users_shared handler order."""

from pathlib import Path
import re

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")

def main():
    code = TARGET.read_text(encoding="utf-8")

    if "story_fetch_final_patched" in code:
        print("Already patched.")
        return

    # ── ۱) جایگزینی کامل تابع _story_fetch_all_for_source ──
    pattern = re.compile(
        r'async def _story_fetch_all_for_source\(client, source_id\):.*?(?=\nasync def |\ndef )',
        re.DOTALL
    )

    new_func = '''async def _story_fetch_all_for_source(client, source_id):
    """Fetch all active stories for a source id. Returns (peer_input, stories list)."""
    peer_input = await _story_resolve_source_peer(client, source_id)
    if peer_input is None:
        return None, []

    stories = []

    # روش اول: client.get_stories (ساده‌ترین)
    if hasattr(client, "get_stories"):
        try:
            res = await client.get_stories(peer_input)
            if res is not None:
                if hasattr(res, "stories"):
                    stories = list(res.stories)
                elif isinstance(res, (list, tuple)):
                    stories = list(res)
                elif hasattr(res, "__iter__"):
                    stories = list(res)
            if stories:
                return peer_input, stories
        except Exception as exc:
            logger.debug("client.get_stories failed: %s", exc)

    # روش دوم: API خام
    try:
        from telethon.tl.functions.stories import GetPeerStoriesRequest, GetStoriesByIDRequest
        peer_stories = await client(GetPeerStoriesRequest(peer=peer_input))

        # ←←← اصلاح اصلی: PeerStories یک آبجکت با فیلد stories است
        if hasattr(peer_stories, "stories"):
            raw_list = peer_stories.stories
        elif isinstance(peer_stories, (list, tuple)):
            raw_list = peer_stories
        else:
            raw_list = []

        ids = []
        for item in raw_list:
            sid = getattr(item, "id", None)
            if sid:
                ids.append(int(sid))

        if ids:
            full_res = await client(GetStoriesByIDRequest(peer=peer_input, id=ids))
            if hasattr(full_res, "stories"):
                stories = list(full_res.stories)
            elif isinstance(full_res, (list, tuple)):
                stories = list(full_res)
    except Exception as exc:
        logger.warning("Raw story fetch failed for source %s: %s", source_id, exc)

    return peer_input, stories
'''

    new_code, n = pattern.subn(new_func, code, count=1)
    if n == 0:
        print("ERROR: _story_fetch_all_for_source not found")
        return
    code = new_code
    print("✅ _story_fetch_all_for_source fixed (PeerStories.stories)")

    # ── ۲) اصلاح ترتیب هندلرهای users_shared / chat_shared ──
    # باید اطمینان حاصل کنیم که هندلر story_manual_any قبل از هندلر عمومی users_shared اجرا می‌شود.
    # ساده‌ترین راه: در هندلر عمومی users_shared، اگر step=story_manual_any بود، آن را پردازش کند.
    # اما برای اطمینان، بهتر است هندلر story_manual_any را در بالای هندلر users_shared قرار دهیم.

    old_users_block = '''        pstate = _prompt_get(uid)
        if pstate and pstate.get("step") == "story_manual_any":
            shared = message.users_shared'''

    # اگر این بلوک وجود دارد، یعنی پچ قبلی درست اعمال شده و فقط باید مطمئن شویم قبل از بررسی chat_ref است.
    if old_users_block not in code:
        print("⚠ بلوک story_manual_any در users_shared پیدا نشد؛ پچ قبلی ناقص است.")
        # تلاش برای درج آن
        anchor = "        pstate = _prompt_get(uid)\n        if pstate and pstate.get(\"step\") == \"story_add_any\":"
        if anchor in code:
            insert = '''        pstate = _prompt_get(uid)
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
            code = code.replace(anchor, insert, 1)
            print("✅ بلوک story_manual_any به users_shared اضافه شد.")
        else:
            print("ERROR: anchor for users_shared not found.")
    else:
        print("✅ بلوک story_manual_any از قبل موجود است.")

    # ── ۳) علامتگذاری ──
    code = code.replace(
        "def extra_gate_button_label() -> str:",
        "# story_fetch_final_patched\ndef extra_gate_button_label() -> str:",
        1
    )

    TARGET.write_text(code, encoding="utf-8")
    print("✅ Patch written to", TARGET)

if __name__ == "__main__":
    main()
