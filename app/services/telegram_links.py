"""Links to confirmed messages in the configured editorial group."""

def editorial_message_url(chat_id: int | None, thread_id: int | None, message_id: int | None, bank_id: int) -> str:
    chat = str(chat_id)
    if chat_id != bank_id or not chat.startswith("-100") or not chat[4:].isdigit():
        return ""
    if not thread_id or thread_id < 1 or not message_id or message_id < 1:
        return ""
    return f"https://t.me/c/{chat[4:]}/{thread_id}/{message_id}"
