"""User data access."""
from typing import Any, Dict, Optional

from loguru import logger


class UserRepository:
    """Repository for user CRUD operations."""

    def __init__(self, database):
        self._db = database

    async def get_user(self, telegram_id: int) -> Optional[Dict[str, Any]]:
        """Get user by Telegram ID."""
        async with self._db.connect() as db:
            cursor = await db.execute(
                "SELECT * FROM users WHERE telegram_id = ?",
                (telegram_id,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def create_user(self, telegram_id: int, username: str = None,
                          first_name: str = None, last_name: str = None) -> int:
        """Create a new user."""
        async with self._db.connect() as db:
            cursor = await db.execute("""
                INSERT INTO users (telegram_id, username, first_name, last_name)
                VALUES (?, ?, ?, ?)
            """, (telegram_id, username, first_name, last_name))
            await db.commit()
            return cursor.lastrowid

    async def update_protocol_output_preference(self, telegram_id: int, mode: Optional[str]) -> None:
        """Update user's preferred protocol output mode."""
        async with self._db.connect() as db:
            await db.execute(
                "UPDATE users SET protocol_output_mode = ?, updated_at = CURRENT_TIMESTAMP WHERE telegram_id = ?",
                (mode, telegram_id)
            )
            await db.commit()

    async def update_speaker_mapping_preference(self, telegram_id: int,
                                                enabled: Optional[bool]) -> None:
        """Выключатель карточки сопоставления. ``None`` — вернуться к общему правилу."""
        async with self._db.connect() as db:
            await db.execute(
                "UPDATE users SET speaker_mapping_enabled = ?, "
                "updated_at = CURRENT_TIMESTAMP WHERE telegram_id = ?",
                (None if enabled is None else int(enabled), telegram_id)
            )
            await db.commit()

    async def set_default_template(self, telegram_id: int, template_id: int) -> bool:
        """Set default template for user."""
        async with self._db.connect() as db:
            cursor = await db.execute("SELECT id FROM users WHERE telegram_id = ?", (telegram_id,))
            user_row = await cursor.fetchone()
            if not user_row:
                return False

            user_id = user_row['id']

            if template_id != 0:
                template_cursor = await db.execute("""
                    SELECT id, created_by, is_default
                    FROM templates
                    WHERE id = ?
                """, (template_id,))
                template_row = await template_cursor.fetchone()

                if not template_row:
                    return False

                template_owner = template_row["created_by"]
                is_system_template = bool(template_row["is_default"])

                owner_matches_user = template_owner == user_id
                owner_matches_telegram = template_owner == telegram_id
                owner_unknown = template_owner is None

                if not (is_system_template or owner_matches_user or owner_unknown or owner_matches_telegram):
                    return False

                if owner_matches_telegram:
                    await db.execute(
                        "UPDATE templates SET created_by = ? WHERE id = ?",
                        (user_id, template_id)
                    )

            await db.execute("""
                UPDATE users SET default_template_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE telegram_id = ?
            """, (template_id, telegram_id))

            await db.commit()
            return True

    async def reset_default_template(self, telegram_id: int) -> bool:
        """Reset user's default template to NULL."""
        async with self._db.connect() as db:
            cursor = await db.execute("""
                UPDATE users SET default_template_id = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE telegram_id = ?
            """, (telegram_id,))
            await db.commit()
            return cursor.rowcount > 0

    async def update_saved_participants(self, telegram_id: int, participants_json: str) -> bool:
        """Update saved participants list. Schema (saved_participants) is guaranteed by init_db."""
        try:
            async with self._db.connect() as db:
                cursor = await db.execute("""
                    UPDATE users
                    SET saved_participants = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE telegram_id = ?
                """, (participants_json, telegram_id))
                await db.commit()
                return cursor.rowcount > 0
        except Exception as e:
            logger.error(f"Error updating participants list: {e}")
            return False
