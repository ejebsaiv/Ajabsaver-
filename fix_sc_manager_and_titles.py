from pathlib import Path

p = Path("Railway_version/Telegram_Master_V2_1_railway.py")
if not p.exists():
    p = Path("Telegram_Master_V2_1_railway_2.py")

code = p.read_text(encoding="utf-8")
marker = "# sc_manager_safe_wrapper"

if marker not in code:
    hook = '''
# sc_manager_safe_wrapper
def _sc_patch_manager_events(mgr, session_name: str):
    if mgr is None:
        return
    orig_new = getattr(mgr, "new_chat_created", None)
    if callable(orig_new) and not getattr(orig_new, "_sc_wrapped", False):
        async def _safe_new_chat_created(chat, created_by_me=False):
            try:
                res = orig_new(chat, created_by_me=created_by_me)
                if hasattr(res, "__await__"):
                    res = await res
            except Exception as e:
                logger.warning(f"Secret chat new_chat_created guard ({session_name}): {e}")
                res = None
            try:
                cid = int(getattr(chat, "id", 0) or 0)
                peer_id = int(
                    getattr(chat, "participant_id", 0)
                    if created_by_me
                    else getattr(chat, "admin_id", 0)
                ) or 0
                if cid:
                    store = _secret_chats_load() if callable(globals().get("_secret_chats_load")) else {}
                    cur = store.get(str(cid), {}) if isinstance(store, dict) else {}
                    cur.update({
                        "chat_id": cid,
                        "access_hash": int(getattr(chat, "access_hash", 0) or 0),
                        "session": session_name,
                        "peer_id": peer_id or cur.get("peer_id", 0),
                        "status": "active",
                    })
                    store[str(cid)] = cur
                    if callable(globals().get("_secret_chats_save")):
                        _secret_chats_save(store)
            except Exception:
                pass
            return res
        _safe_new_chat_created._sc_wrapped = True
        mgr.new_chat_created = _safe_new_chat_created
'''
    anchor = "def _sc_hub_screen("
    if anchor in code:
        code = code.replace(anchor, hook + "\n" + anchor, 1)

    code = code.replace(
        "SecretChatManager initialized for",
        "SecretChatManager initialized for",
    )
    code = code.replace(
        "mgr = SecretChatManager(",
        "mgr = SecretChatManager(",
    )
    # Attach wrapper right after SecretChatManager initialization log if present
    target_log = 'logger.info(f"SecretChatManager initialized for {session_name}")'
    if target_log in code:
        code = code.replace(
            target_log,
            target_log + '\n        _sc_patch_manager_events(locals().get("secret_chat_manager") or locals().get("manager"), session_name)',
            1,
        )

p.write_text(code, encoding="utf-8")
print("Applied sc manager guard.")
