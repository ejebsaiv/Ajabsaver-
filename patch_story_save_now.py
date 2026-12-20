#!/usr/bin/env python3
"""Patch: add per-source 'save existing stories now' button."""

from pathlib import Path
import sys

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")


def main() -> int:
    if not TARGET.exists():
        print(f"ERROR: file not found: {TARGET}")
        return 1

    code = TARGET.read_text(encoding="utf-8")

    if "story_save_now_patched" in code:
        print("Already patched.")
        return 0

    # 1) add save-now button next to delete button for each source
    old_rows = '''    for idx, src in enumerate(sources, 1):
        label = _html.escape(str(src.get("label")))
        kind = str(src.get("kind") or "unknown")
        lines.append(f"{idx}. {icon_map.get(kind, '❔')} <code>{label}</code>")
        rows.append([_ex_button(f"🗑 حذف {idx}", f"ex:st_del:{src['id']}", "danger")])'''
    new_rows = '''    for idx, src in enumerate(sources, 1):
        label = _html.escape(str(src.get("label")))
        kind = str(src.get("kind") or "unknown")
        lines.append(f"{idx}. {icon_map.get(kind, '❔')} <code>{label}</code>")
        rows.append([
            _ex_button(f"💾 ذخیره {idx}", f"ex:st_save_now:{src['id']}", "success"),
            _ex_button(f"🗑 حذف {idx}", f"ex:st_del:{src['id']}", "danger"),
        ])'''
    if old_rows not in code:
        print("ERROR: _ex_stories_screen source rows not found")
        return 2
    code = code.replace(old_rows, new_rows, 1)

    # 2) helper functions
    helper = r'''# story_save_now_patched
async def _story_resolve_source_peer(client, source_id):
    try:
        return await client.get_input_entity(int(source_id))
    except Exception:
        pass
    wanted = _bare_chat_id(source_id)
    if wanted is None:
        return None
    try:
        async for dialog in client.iter_dialogs():
            ent = getattr(dialog, "entity", None)
            if ent is None:
                continue
            if _bare_chat_id(getattr(ent, "id", None)) == wanted:
                try:
                    return await client.get_input_entity(ent)
                except Exception:
                    return ent
    except Exception:
        pass
    return None


async def _story_fetch_all_for_source(client, source_id):
    peer_input = await _story_resolve_source_peer(client, source_id)
    if peer_input is None:
        return None, []

    try:
        if hasattr(client, "get_stories"):
            res = await client.get_stories(peer=peer_input)
            stories = list(getattr(res, "stories", []) or [])
            if stories:
                return peer_input, stories
    except Exception as exc:
        logger.debug("client.get_stories failed for source %s: %s", source_id, exc)

    try:
        from telethon.tl.functions.stories import GetPeerStoriesRequest, GetStoriesByIDRequest
        peer_stories = await client(GetPeerStoriesRequest(peer=peer_input))
        ids = [int(getattr(s, "id", 0)) for s in (getattr(peer_stories, "stories", []) or []) if getattr(s, "id", None)]
        if not ids:
            return peer_input, []
        res = await client(GetStoriesByIDRequest(peer=peer_input, id=ids))
        return peer_input, list(getattr(res, "stories", []) or [])
    except Exception as exc:
        logger.warning("Raw story fetch failed for source %s: %s", source_id, exc)
        return peer_input, []


async def _story_save_now(uid: int, source_id):
    session = extra_session_of_user(uid)
    client = client_manager.get(session) if session else None
    if client is None:
        return "no_client", 0
    peer_input, stories = await _story_fetch_all_for_source(client, source_id)
    if peer_input is None:
        return "not_found", 0
    if not stories:
        return "empty", 0
    saved = 0
    peer_id = _bare_chat_id(source_id) or 0
    for story in stories:
        story_id = getattr(story, "id", None)
        if story_id is not None:
            key = ("story", session, peer_id, int(story_id))
            if key in _auto_saved_keys:
                continue
            _auto_saved_keys.add(key)
        try:
            ok = await _save_story_to_backup(client, session, peer_input, story, uid)
            if ok:
                saved += 1
        except Exception:
            logger.exception("Save existing story failed (source=%s)", source_id)
    return "ok", saved


'''
    anchor = "def extra_gate_button_label() -> str:"
    if anchor not in code:
        print("ERROR: extra_gate_button_label anchor not found")
        return 2
    code = code.replace(anchor, helper + anchor, 1)

    # 3) callback handler before ex:st_del
    old_cb = '''        elif data.startswith("ex:st_del:"):
            src_id = data.split(":", 2)[2]
            removed = _extra_remove_story_source(uid, src_id)
            await _show(callback, _ex_stories_screen(uid, "🗑 حذف شد." if removed else "ℹ پیدا نشد."))'''
    new_cb = '''        elif data.startswith("ex:st_save_now:"):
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
            await _show(callback, _ex_stories_screen(uid, msg))

        elif data.startswith("ex:st_del:"):
            src_id = data.split(":", 2)[2]
            removed = _extra_remove_story_source(uid, src_id)
            await _show(callback, _ex_stories_screen(uid, "🗑 حذف شد." if removed else "ℹ پیدا نشد."))'''
    if old_cb not in code:
        print("ERROR: ex:st_del callback anchor not found")
        return 2
    code = code.replace(old_cb, new_cb, 1)

    TARGET.write_text(code, encoding="utf-8")
    print("✅ Patch written to", TARGET)
    return 0


if __name__ == "__main__":
    sys.exit(main())
