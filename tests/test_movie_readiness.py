import pytest
import movie_studio
import movie_storage_api

@pytest.mark.asyncio
async def test_movie_download_capability_never_exposed_when_disabled(monkeypatch):
    monkeypatch.delenv('NENE_MOVIE_STUDIO_DOWNLOAD_ENABLED',raising=False)
    monkeypatch.setattr(movie_studio,'available',lambda:True)
    assert (await movie_studio.status('test-user'))['download_enabled'] is False
    monkeypatch.setenv('NENE_MOVIE_STUDIO_DOWNLOAD_ENABLED','true')
    assert (await movie_studio.status('test-user'))['download_enabled'] is True
    monkeypatch.setattr(movie_studio,'available',lambda:False)
    assert (await movie_studio.status('test-user'))['download_enabled'] is False

@pytest.mark.asyncio
async def test_movie_status_never_offers_unintegrated_uploads(monkeypatch):
    monkeypatch.setattr(movie_studio,'available',lambda:True)
    monkeypatch.setenv('NENE_MOVIE_STUDIO_UPLOAD_ENABLED','true')
    s=await movie_studio.status('test-user')
    assert s['upload_enabled'] is False
    assert s['allowed_modes']==['story']
    assert s['max_upload_minutes']==0
