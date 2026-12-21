"""Queue every supported file of a folder: python -m groundline.load <folder>"""

import asyncio
import sys
from pathlib import Path

from groundline.config import Settings
from groundline.db import create_pool, migrate
from groundline.documents import Documents
from groundline.extract import kind_of


async def load(documents: Documents, folder: Path) -> int:
    """Returns how many documents are new or changed."""
    queued = 0
    for path in sorted(folder.iterdir()):  # noqa: ASYNC240  # a one-off command
        if kind := kind_of(path.name):
            _, changed = await documents.put(path.name, kind, path.read_bytes())
            queued += changed
    return queued


async def _main(folder: Path) -> None:
    settings = Settings()  # type: ignore[call-arg]  # filled from the environment
    async with create_pool(settings.database_url.get_secret_value(), max_size=1) as pool:
        await migrate(pool)
        print(f"{await load(Documents(pool), folder)} documents queued")


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_dir():
        sys.exit(__doc__)
    asyncio.run(_main(Path(sys.argv[1])))
