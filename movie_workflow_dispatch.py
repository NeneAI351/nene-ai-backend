"""Private scheduler entry. Only issue a new assembly after checking prior run."""
from movie_dispatch import dispatch_one, reconcile_one
def tick(connection,client):
    result=reconcile_one(connection,client)
    if result['status'] in ('unverified','waiting','disabled'):return result
    return dispatch_one(connection,client)

def main():
    import os,time,logging
    if os.getenv("MOVIE_WORKFLOW_DISPATCH_ENABLED")!="1":
        raise RuntimeError("Movie dispatch disabled")
    from render import Render
    import psycopg
    url=os.getenv("DATABASE_URL","").strip()
    if not url or not os.getenv("RENDER_API_KEY","").strip():
        raise RuntimeError("Movie dispatch credentials not configured")
    # No provider/billing keys belong on this dedicated service.
    from contextlib import contextmanager
    @contextmanager
    def connection():
        with psycopg.connect(url,autocommit=True,connect_timeout=8,options="-c statement_timeout=15000") as c:yield c
    client=Render()
    while True:
        try:
            result=tick(connection,client)
            logging.info("Movie dispatch state: %s", result["status"])
        except Exception as error:
            # Never log tokens, URLs, inputs, or customer data.
            logging.warning("Movie dispatch temporarily unavailable: %s",type(error).__name__)
        time.sleep(10)
if __name__=="__main__":
    import logging
    logging.basicConfig(level=logging.INFO)
    main()
