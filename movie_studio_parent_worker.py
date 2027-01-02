"""Dedicated parent scheduling process; no FFmpeg, provider calls or migrations."""
import asyncio,signal,logging
import database,movie_studio
async def main():
    if not movie_studio.enabled():raise RuntimeError("Movie Studio disabled.")
    await database.start_database()
    try:
        await movie_studio.load_existing_schema()
        if not movie_studio.available():raise RuntimeError("Movie Studio parent launch prerequisites not met.")
        loop=asyncio.get_running_loop();task=asyncio.create_task(movie_studio.worker_loop())
        for sig in (signal.SIGINT,signal.SIGTERM):loop.add_signal_handler(sig,task.cancel)
        try:await task
        except asyncio.CancelledError:pass
    finally:await database.close_database()
if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
