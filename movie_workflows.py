"""Real task entrypoint candidate, strictly disabled unless configured."""
from render import Workflows,TaskContext,Retry
from movie_workflow_runtime_2g import execute_2g
from movie_workflow_adapter import make_adapter
import os
app=Workflows(default_timeout=3600,default_retry=Retry(max_retries=0,wait_duration_ms=1000),default_plan="2c-4g")
@app.task(name="assemble_movie",timeout_seconds=3600,retry=Retry(max_retries=0,wait_duration_ms=1000),plan="2c-4g")
def assemble_movie(ctx:TaskContext,movie_id:str,dispatch_id:str)->dict:
    if os.getenv("MOVIE_WORKFLOW_ENABLED")!="1":return {"state":"disabled"}
    return execute_2g(movie_id,make_adapter(),dispatch_id=dispatch_id)
if __name__=="__main__":app.start()
