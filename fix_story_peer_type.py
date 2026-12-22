#!/usr/bin/env python3
"""Fix: resolve username to InputPeerUser before GetPeerStoriesRequest."""

from pathlib import Path
import re

TARGET = Path("Railway_version/Telegram_Master_V2_1_railway.py")

def main():
    code = TARGET.read_text(encoding="utf-8")

    # 重写 _story_fetch_all_for_source，确保 peer 参数类型正确
    pattern = re.compile(
        r'async def _story_fetch_all_for_source\(client, source_id\):.*?(?=\nasync def |\ndef )',
        re.DOTALL
    )

    new_func = '''async def _story_fetch_all_for_source(client, source_id):
    """Fetch active stories for a source (user/channel/group). Correctly resolves peer type."""
    from telethon.tl import types as _st_types
    from telethon.tl.functions.stories import GetPeerStoriesRequest

    # 1) 先把 source_id 解析成 InputPeer 对象
    peer_input = await _story_resolve_source_peer(client, source_id)
    if peer_input is None:
        return None, []

    # 2) 调用 GetPeerStoriesRequest，peer 必须是 InputPeerUser / InputPeerChannel 等
    try:
        result = await client(GetPeerStoriesRequest(peer=peer_input))
        # 关键：PeerStories 对象的 .stories 属性才是故事列表
        if hasattr(result, "stories") and result.stories:
            return peer_input, list(result.stories)
        # 如果没有 stories 属性，尝试直接迭代（某些版本行为）
        if isinstance(result, (list, tuple)):
            return peer_input, list(result)
    except Exception as exc:
        logger.warning("GetPeerStoriesRequest failed for source %s: %s", source_id, exc)

    # 3) 备用：GetAllStoriesRequest（只返回当前账号可见的故事）
    try:
        from telethon.tl.functions.stories import GetAllStoriesRequest
        all_stories = await client(GetAllStoriesRequest())
        if all_stories and hasattr(all_stories, "peer_stories"):
            wanted = _bare_chat_id(source_id)
            for peer_story in all_stories.peer_stories:
                pid = getattr(peer_story.peer, "user_id", None) or getattr(peer_story.peer, "channel_id", None)
                if pid and int(pid) == int(wanted):
                    if hasattr(peer_story, "stories"):
                        return peer_input, list(peer_story.stories)
    except Exception as exc:
        logger.debug("GetAllStoriesRequest fallback failed: %s", exc)

    return peer_input, []
'''
    new_code, n = pattern.subn(new_func, code, count=1)
    if n == 0:
        print("ERROR: _story_fetch_all_for_source not found")
        return
    code = new_code

    # 标记
    code = code.replace(
        "def extra_gate_button_label() -> str:",
        "# story_peer_type_fixed\ndef extra_gate_button_label() -> str:",
        1
    )

    TARGET.write_text(code, encoding="utf-8")
    print("✅ story fetch peer type fixed")

if __name__ == "__main__":
    main()
