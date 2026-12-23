"""How often something may happen. Counted in PostgreSQL, so in all processes together."""

from datetime import timedelta
from ipaddress import IPv6Address, ip_address

from groundline.db import Pool


class Limits:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def allow(self, key: str, times: int, per: timedelta) -> bool:
        """Count one more. False if that is more than `times` in the current window."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO rate_limits AS r (key, window_end, count)
                VALUES (%(key)s, now() + %(per)s, 1)
                ON CONFLICT (key) DO UPDATE SET
                    count = CASE WHEN r.window_end <= now() THEN 1 ELSE r.count + 1 END,
                    window_end =
                        CASE WHEN r.window_end <= now() THEN now() + %(per)s ELSE r.window_end END
                RETURNING count
                """,
                {"key": key, "per": per},
            )
            row = await cur.fetchone()
        return row is not None and row["count"] <= times

    async def allow_today(self, times: int | None) -> bool:
        """The ceiling for all strangers together. None: there is none."""
        return times is None or await self.allow("today", times, timedelta(days=1))

    async def sweep_once(self) -> None:
        """Forget finished windows: the keys contain addresses of visitors."""
        async with self._pool.connection() as conn:
            await conn.execute("DELETE FROM rate_limits WHERE window_end <= now()")


def network(address: str | None) -> str:
    """The address to count by. One IPv6 customer owns a whole /64."""
    try:
        ip = ip_address(address or "")
    except ValueError:
        return "unknown"
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return ip.exploded[:19]
    return str(ip)
