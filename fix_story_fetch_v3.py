#!/usr/bin/env python3
"""Fix story fetching: correctly handle PeerStories.stories attribute."""

from pathlib import Path
import re

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")

def main():
    code = TARGET.read_text(encoding="utf-8")
    if "story_fetch_v3_patched" in code:
        print("Already patched.")
        return

    # 1. Replace the entire _story_fetch_all_for_source function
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

    # Method 1: use client.get_stories() (Telethon wrapper, easiest)
    if hasattr(client, "get_stories"):
        try:
            res = await client.get_stories(peer_input)
            if res:
                # res might be a Stories object with .stories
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

    # Method 2: Raw API GetPeerStoriesRequest
    try:
        from telethon.tl.functions.stories import GetPeerStoriesRequest, GetStoriesByIDRequest
        peer_stories = await client(GetPeerStoriesRequest(peer=peer_input))

        # THE FIX: peer_stories is a PeerStories object with a .stories attribute
        if hasattr(peer_stories, "stories"):
            raw_stories = peer_stories.stories
        elif hasattr(peer_stories, "__iter__"):
            raw_stories = peer_stories
        else:
            raw_stories = []

        # If we got StoryItem objects directly, use them
        ids = []
        for s in raw_stories:
            sid = getattr(s, "id", None)
            if sid:
                ids.append(int(sid))

        if ids:
            # Fetch full Story objects by ID
            full_res = await client(GetStoriesByIDRequest(peer=peer_input, id=ids))
            if hasattr(full_res, "stories"):
                stories = list(full_res.stories)
            elif hasattr(full_res, "__iter__"):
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
    print("✅ _story_fetch_all_for_source fixed")

    # 2. Ensure _story_save_now and _story_save_now_any handle list correctly
    # They already call _story_fetch_all_for_source and iterate over stories list,
    # so no further change needed if the function returns a list.

    # Add marker
    code = code.replace(
        "def extra_gate_button_label() -> str:",
        "# story_fetch_v3_patched\ndef extra_gate_button_label() -> str:",
        1
    )

    TARGET.write_text(code, encoding="utf-8")
    print("✅ Patch written to", TARGET)

if __name__ == "__main__":
    main()
