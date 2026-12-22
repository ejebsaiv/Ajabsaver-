#!/usr/bin/env python3
"""Final fix: deduplicate _story_fetch_all_for_source and handle PeerStories correctly."""

from pathlib import Path
import re

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")

def main():
    code = TARGET.read_text(encoding="utf-8")

    # الگوی پیدا کردن تمام تعریف‌های تابع
    pattern = re.compile(
        r'(async def _story_fetch_all_for_source\(client, source_id\):.*?)(?=\n(?:async def |def |# ={5,}))',
        re.DOTALL
    )

    matches = list(pattern.finditer(code))
    print(f"Found {len(matches)} definition(s) of _story_fetch_all_for_source")

    if not matches:
        print("ERROR: function not found")
        return

    new_func = '''async def _story_fetch_all_for_source(client, source_id):
    """Fetch active stories for a source. Handles PeerStories.stories correctly."""
    from telethon.tl.functions.stories import GetPeerStoriesRequest, GetAllStoriesRequest

    peer_input = await _story_resolve_source_peer(client, source_id)
    if peer_input is None:
        logger.warning("Story fetch: could not resolve peer for source %s", source_id)
        return None, []

    stories = []

    # ۱) ابتدا از client.get_stories استفاده کن (اگر موجود باشد)
    if hasattr(client, "get_stories"):
        try:
            res = await client.get_stories(peer_input)
            if res is not None:
                if hasattr(res, "stories") and res.stories is not None:
                    stories = list(res.stories)
                elif isinstance(res, (list, tuple)):
                    stories = list(res)
            if stories:
                logger.info("Story fetch (get_stories) for %s: count=%s", source_id, len(stories))
                return peer_input, stories
        except Exception as exc:
            logger.debug("client.get_stories failed for %s: %s", source_id, exc)

    # ۲) API خام GetPeerStoriesRequest
    try:
        res = await client(GetPeerStoriesRequest(peer=peer_input))
        # res یک آبجکت PeerStories است و لیست استوری‌ها داخل res.stories قرار دارد
        raw_list = getattr(res, "stories", None)
        if raw_list is None and isinstance(res, (list, tuple)):
            raw_list = res
        if raw_list:
            stories = list(raw_list)
            logger.info("Story fetch (GetPeerStoriesRequest) for %s: count=%s", source_id, len(stories))
            return peer_input, stories
    except Exception as exc:
        logger.warning("GetPeerStoriesRequest failed for source %s: %s", source_id, exc)

    # ۳) API خام GetAllStoriesRequest (فقط استوری‌های قابل مشاهده برای این حساب)
    try:
        all_stories = await client(GetAllStoriesRequest())
        wanted = _bare_chat_id(source_id)
        if all_stories and hasattr(all_stories, "peer_stories"):
            for ps in all_stories.peer_stories:
                pid = getattr(getattr(ps, "peer", None), "user_id", None) or getattr(getattr(ps, "peer", None), "channel_id", None)
                if pid and int(pid) == int(wanted):
                    if hasattr(ps, "stories") and ps.stories:
                        stories = list(ps.stories)
                        logger.info("Story fetch (GetAllStoriesRequest) for %s: count=%s", source_id, len(stories))
                        return peer_input, stories
    except Exception as exc:
        logger.debug("GetAllStoriesRequest fallback failed for %s: %s", source_id, exc)

    logger.info("Story fetch for %s: no active stories found (count=0)", source_id)
    return peer_input, []


'''

    # جایگزینی اولی و حذف بقیه
    # اول از آخر به اول حذف می‌کنیم تا ایندکس‌ها به هم نریزد
    for m in reversed(matches[1:]):
        code = code[:m.start()] + code[m.end():]

    # حالا اولی را با تابع جدید جایگزین کن (مطمئن شویم ایندکس‌ها بعد از حذف تغییر نکرده)
    m_first = pattern.search(code)
    if not m_first:
        print("ERROR: after removal no match")
        return

    code = code[:m_first.start()] + new_func + code[m_first.end():]

    # علامت‌گذاری
    code = code.replace(
        "def extra_gate_button_label() -> str:",
        "# story_v4_deduplicated_patched\ndef extra_gate_button_label() -> str:",
        1
    )

    TARGET.write_text(code, encoding="utf-8")
    print("✅ Deduplicated and fixed _story_fetch_all_for_source")

if __name__ == "__main__":
    main()
