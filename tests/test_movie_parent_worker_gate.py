import pytest
import movie_studio_parent_worker as parent
@pytest.mark.asyncio
async def test_dedicated_reference_loop_rejects_api_parent_mode(monkeypatch):
    monkeypatch.setenv('NENE_MOVIE_STUDIO_ENABLED','true')
    monkeypatch.setenv('NENE_MOVIE_STUDIO_PARENT_LOOP_ON_API','true')
    with pytest.raises(RuntimeError,match='API'):await parent.main()
@pytest.mark.asyncio
async def test_continuity_reference_is_not_silently_skipped(monkeypatch):
    monkeypatch.setenv('NENE_MOVIE_STUDIO_ENABLED','true')
    monkeypatch.delenv('NENE_MOVIE_STUDIO_PARENT_LOOP_ON_API',raising=False)
    monkeypatch.setenv('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED','true')
    monkeypatch.delenv('NENE_MOVIE_CONTINUITY_REFERENCE_WORKER_ENABLED',raising=False)
    with pytest.raises(RuntimeError,match='continuity worker'):await parent.main()
