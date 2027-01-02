"""Dedicated Movie-only parent scheduler and bounded last-frame processor.
Never imported or run by the public web API or regular generation worker.
"""
import asyncio,signal,logging,os
import database,movie_studio
log=logging.getLogger(__name__)

async def reference_loop():
    if os.getenv('NENE_MOVIE_CONTINUITY_REFERENCE_WORKER_ENABLED')!='1':
        return
    from movie_continuity_worker import run_one
    while True:
        try:
            result=await asyncio.to_thread(run_one)
            if result not in ('idle','disabled'):log.info('Movie reference state: %s',result)
        except asyncio.CancelledError:raise
        except Exception as error:log.warning('Movie reference check will retry: %s',type(error).__name__)
        await asyncio.sleep(5)

async def main():
    if not movie_studio.enabled():raise RuntimeError("Movie Studio disabled.")
    if os.getenv('NENE_MOVIE_STUDIO_PARENT_LOOP_ON_API','').lower()=='true':
        raise RuntimeError("Disable parent loop on API before starting dedicated Movie worker.")
    if movie_studio._flag('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED') and os.getenv('NENE_MOVIE_CONTINUITY_REFERENCE_WORKER_ENABLED')!='1':
        raise RuntimeError('Dedicated Movie continuity worker is not enabled.')
    await database.start_database()
    tasks=[]
    try:
        await movie_studio.load_existing_schema()
        if not movie_studio.available():raise RuntimeError("Movie Studio parent launch prerequisites not met.")
        loop=asyncio.get_running_loop()
        tasks=[asyncio.create_task(movie_studio.worker_loop())]
        if movie_studio._flag('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED'):
            tasks.append(asyncio.create_task(reference_loop()))
        def stop():
            for task in tasks:task.cancel()
        for sig in (signal.SIGINT,signal.SIGTERM):loop.add_signal_handler(sig,stop)
        try:await asyncio.gather(*tasks)
        except asyncio.CancelledError:pass
    finally:
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks,return_exceptions=True)
        await database.close_database()
if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
