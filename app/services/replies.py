"""Private replies and optional editor-only previews."""

import json
from dataclasses import dataclass

from aiogram import Bot
from aiogram.types import (
    InlineKeyboardMarkup, InputMediaDocument, InputMediaPhoto, InputMediaVideo, MessageEntity, ReplyKeyboardMarkup,
)

from app.database.campaigns import Attachment


@dataclass(frozen=True)
class Preview:
    text: str
    entities: str
    items: list[Attachment]

    async def send(self, bot: Bot, chat_id: int) -> list:
        entities = [MessageEntity.model_validate(item) for item in json.loads(self.entities)]
        if not self.items:
            return [await bot.send_message(chat_id, self.text, entities=entities, parse_mode=None,
                                           disable_web_page_preview=True)]
        caption = dict(caption=self.text or None, caption_entities=entities, parse_mode=None)
        visual = [item for item in self.items if item.kind != "document"]
        files = [item for item in self.items if item.kind == "document"]
        models = {"photo": InputMediaPhoto, "video": InputMediaVideo, "document": InputMediaDocument}
        results = []
        for batch in (visual, files):
            if not batch:
                continue
            if len(batch) == 1:
                item = batch[0]
                send = {"photo": bot.send_photo, "video": bot.send_video, "document": bot.send_document}
                results.append(await send[item.kind](chat_id, item.file_id, **caption))
            else:
                album = [models[item.kind](media=item.file_id, **(caption if i == 0 else {}))
                         for i, item in enumerate(batch)]
                results.extend(await bot.send_media_group(chat_id, media=album))
            caption = {}
        return results


@dataclass(frozen=True)
class Reply:
    text: str
    keyboard: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None
    parse_mode: str | None = None
    preview: Preview | None = None
