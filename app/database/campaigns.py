"""Editor state stored in the same transaction as processed_updates."""

from dataclasses import dataclass
from typing import NamedTuple

import aiosqlite

from app.database.subscribers import ACTIVE_CONTACTS


@dataclass
class Draft:
    id: int
    editor: int
    state: str
    revision: int
    body: str
    entities: str
    last_album_at: str | None


async def find(db: aiosqlite.Connection, editor: int) -> Draft | None:
    rows = await db.execute_fetchall(
        """SELECT id,editor_id,state,revision,body,entities,last_album_at FROM campaigns
           WHERE editor_id=? AND state<>'tested'""", (editor,),
    )
    return Draft(*rows[0]) if rows else None


async def create(db: aiosqlite.Connection, editor: int, now: str) -> Draft:
    async with db.execute(
        "INSERT INTO campaigns(editor_id,state,updated_at) VALUES(?,'compose',?)", (editor, now),
    ) as cursor:
        return Draft(cursor.lastrowid, editor, "compose", 1, "", "[]", None)


async def save(db: aiosqlite.Connection, draft: Draft, state: str, now: str) -> None:
    async with db.execute(
        """UPDATE campaigns SET state=?,revision=revision+1,body=?,entities=?,last_album_at=?,updated_at=?
           WHERE id=? AND editor_id=? AND revision=? AND state=?""",
        (state, draft.body, draft.entities, draft.last_album_at, now,
         draft.id, draft.editor, draft.revision, draft.state),
    ) as cursor:
        if cursor.rowcount != 1:
            raise RuntimeError("Campaign changed")
    draft.revision += 1
    draft.state = state


async def discard(db: aiosqlite.Connection, draft: Draft) -> None:
    await db.execute(
        "DELETE FROM campaigns WHERE id=? AND editor_id=? AND revision=? AND state='cancel'",
        (draft.id, draft.editor, draft.revision),
    )


class Attachment(NamedTuple):
    id: int
    kind: str
    file_id: str
    name: str | None

    @property
    def removal_key(self) -> str:
        return f"dropdoc{self.id}" if self.kind == "document" else f"drop{self.id}"


async def media(db: aiosqlite.Connection, draft: Draft) -> list[Attachment]:
    # Both the preview and deletion menu use this order.
    rows = await db.execute_fetchall(
        """SELECT id,kind,file_id,NULL,0 AS batch FROM campaign_items WHERE campaign_id=?
           UNION ALL
           SELECT id,'document',file_id,file_name,1 FROM campaign_documents WHERE campaign_id=?
           ORDER BY batch,id""", (draft.id, draft.id),
    )
    return [Attachment(*row[:4]) for row in rows]


async def add(db: aiosqlite.Connection, draft: Draft, source: int, kind: str, file_id: str,
              name: str | None = None) -> bool:
    if kind == "document":
        async with db.execute(
            """INSERT INTO campaign_documents(campaign_id,source_message_id,file_id,file_name)
               VALUES(?,?,?,?) ON CONFLICT(campaign_id,source_message_id) DO NOTHING""",
            (draft.id, source, file_id, name),
        ) as cursor:
            return cursor.rowcount == 1
    async with db.execute(
        """INSERT INTO campaign_items(campaign_id,source_message_id,kind,file_id)
           VALUES(?,?,?,?) ON CONFLICT(campaign_id,source_message_id) DO NOTHING""",
        (draft.id, source, kind, file_id),
    ) as cursor:
        return cursor.rowcount == 1


async def remove(db: aiosqlite.Connection, draft: Draft, item: Attachment) -> None:
    if item.kind == "document":
        await db.execute("DELETE FROM campaign_documents WHERE campaign_id=? AND id=?", (draft.id, item.id))
    else:
        await db.execute("DELETE FROM campaign_items WHERE campaign_id=? AND id=?", (draft.id, item.id))


async def subscribers(db: aiosqlite.Connection) -> int:
    rows = await db.execute_fetchall("SELECT count(*) FROM (" + ACTIVE_CONTACTS + ")")
    return rows[0][0]
