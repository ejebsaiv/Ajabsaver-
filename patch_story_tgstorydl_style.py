#!/usr/bin/env python3
"""Patch: align story download with TgStoryDl (GetPeerStoriesRequest + stories.stories.stories + thumb)."""

from pathlib import Path
import re

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")

def main():
    code = TARGET.read_text(encoding="utf-8")

    if "tgstorydl_style_patched" in code:
        print("Already patched.")
        return

    # ── ۱) جایگزینی _story_fetch_all_for_source با نسخه‌ی TgStoryDl-style ──
    old_pattern = re.compile(
        r'async def _story_fetch_all_for_source\(client, source_id\):.*?(?=\n(?:async def |def |# ={5,}))',
        re.DOTALL
    )

    new_fetch = '''async def _story_fetch_all_for_source(client, source_id):
    """Fetch stories using TgStoryDl style: GetPeerStoriesRequest(username) and stories.stories.stories."""
    from telethon.tl.functions.stories import GetPeerStoriesRequest

    # TgStoryDl مستقیماً username (رشته) را به GetPeerStoriesRequest می‌دهد.
    # source_id ممکن است username رشته‌ای یا id عددی باشد؛
    # اگر عددی بود اول به entity تبدیل می‌کنیم.
    peer = source_id
    if isinstance(source_id, (int, float)) or str(source_id).lstrip("-").isdigit():
        try:
            peer_input = await _story_resolve_source_peer(client, source_id)
            if peer_input is not None:
                peer = peer_input
        except Exception:
            pass

    try:
        result = await client(GetPeerStoriesRequest(peer))
    except Exception as exc:
        logger.warning("GetPeerStoriesRequest failed for source %s: %s", source_id, exc)
        return peer, []

    # ساختار واقعی: result.stories (PeerStories) → .stories (Vector<StoryItem>)
    peer_stories = getattr(result, "stories", None)
    stories_list = []
    if peer_stories is not None:
        inner = getattr(peer_stories, "stories", None)
        if inner is not None:
            stories_list = list(inner)
        elif isinstance(peer_stories, (list, tuple)):
            stories_list = list(peer_stories)

    if not stories_list:
        logger.info("Story fetch for %s: no active stories found (0)", source_id)
    else:
        logger.info("Story fetch for %s: found %s stories", source_id, len(stories_list))

    return peer, stories_list
'''

    new_code, n = old_pattern.subn(new_fetch, code, count=1)
    if n == 0:
        print("ERROR: _story_fetch_all_for_source not found")
        return
    code = new_code
    print("✅ _story_fetch_all_for_source → TgStoryDl style")

    # ── ۲) به‌روزرسانی _save_story_to_backup برای دانلود تامبنیل ──
    m = re.search(
        r'async def _save_story_to_backup\(client, session_name: str, source_peer, story, owner_id\):.*?(?=\nasync def |\ndef )',
        code, flags=re.DOTALL
    )
    if not m:
        print("ERROR: _save_story_to_backup not found")
        return

    new_save = '''async def _save_story_to_backup(client, session_name: str, source_peer, story, owner_id):
    """Download story media + thumbnail (TgStoryDl style) and route to backup + personal copy."""
    try:
        entity = await client.get_entity(source_peer)
        title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(getattr(entity, "id", source_peer))
        chat_id = getattr(entity, "id", source_peer)
        sender = extra_sender_info(entity)
        media = getattr(story, "media", None)
        if media is None:
            return False

        media_type = "video" if "video" in type(media).__name__.lower() else "photo"
        caption = getattr(story, "caption", "") or ""
        source_line = f"📸 استوری از {title}"

        # TgStoryDl: فایل اصلی + تامبنیل
        file_path = await client.download_media(media)
        thumb_path = None
        try:
            thumb_path = await client.download_media(media, thumb=-1)
        except Exception:
            pass

        if not file_path:
            logger.error("Story media download returned no file for %s", source_id)
            return False

        # attributes از document (برای حفظ نوع فایل در ارسال)
        attributes = None
        try:
            if hasattr(media, "document") and getattr(media, "document", None) is not None:
                attributes = getattr(media.document, "attributes", None)
        except Exception:
            pass

        # ارسال از طریق مسیر معمول (تاپیک فروم + کپی شخصی)
        ok = await extra_save_item(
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

        # پاک‌سازی فایل‌های موقت
        import os as _os
        if file_path and _os.path.exists(file_path):
            try:
                _os.remove(file_path)
            except OSError:
                pass
        if thumb_path and _os.path.exists(thumb_path):
            try:
                _os.remove(thumb_path)
            except OSError:
                pass

        return ok
    except Exception:
        logger.exception("Story save failed for source %s", source_peer)
        return False
'''
    code = code[:m.start()] + new_save + code[m.end():]
    print("✅ _save_story_to_backup updated (thumb + attributes)")

    # ── ۳) علامت‌گذاری ──
    code = code.replace(
        "def extra_gate_button_label() -> str:",
        "# tgstorydl_style_patched\ndef extra_gate_button_label() -> str:",
        1
    )

    TARGET.write_text(code, encoding="utf-8")
    print("✅ Patch written to", TARGET)

if __name__ == "__main__":
    main()
