import httpx
import pytest
import respx
from app.adapters.libraries.radarr import RadarrAdapter
from app.adapters.libraries.sonarr import SonarrAdapter
from app.domain.models import MediaMatch, MediaType

MATCH = MediaMatch(media_type=MediaType.UNKNOWN, catalog_id=42)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("adapter", [RadarrAdapter, SonarrAdapter])
async def test_failed_scan_is_not_reported_as_an_empty_folder(adapter):
    respx.get("http://arr/api/v3/manualimport").mock(side_effect=httpx.ReadTimeout(""))
    with pytest.raises(httpx.ReadTimeout):
        await adapter("lib", "http://arr", "key").inspect_import("/downloads/soup", MATCH)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("adapter", [RadarrAdapter, SonarrAdapter])
async def test_scan_of_a_large_folder_gets_more_time(adapter):
    route = respx.get("http://arr/api/v3/manualimport").respond(json=[])
    await adapter("lib", "http://arr", "key").inspect_import("/downloads/soup", MATCH)
    assert route.calls.last.request.extensions["timeout"]["read"] == 600
