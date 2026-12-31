import httpx
import pytest
import respx
from app.adapters.libraries.sonarr import SonarrAdapter, season_range
from app.domain.models import ImportCandidate, MediaMatch, MediaType


@pytest.mark.asyncio
@respx.mock
async def test_sonarr_test_connection_uses_api_v3():
    route = respx.get("http://sonarr:8989/api/v3/system/status").mock(
        return_value=httpx.Response(200, json={"version": "4.0.0", "appName": "Sonarr"})
    )
    result = await SonarrAdapter("lib", "http://sonarr:8989/", "key").test_connection()
    assert route.called
    assert result["ok"] is True
    assert result["version"] == "4.0.0"


@pytest.mark.parametrize(
    ("name", "seasons"),
    [
        ("Lukewarm.Soup.S01-S03.COMPLETE.1080p", [1, 2, 3]),
        ("Lukewarm.Soup.S01-03.1080p", [1, 2, 3]),
        ("Lukewarm Soup Season 1-3 1080p", [1, 2, 3]),
        ("Lukewarm.Soup.S01.S02.S04.1080p", [1, 2, 4]),
        ("Lukewarm.Soup.S01-S03-1080p", [1, 2, 3]),
        ("Lukewarm.Soup.S01-S03.10bit", [1, 2, 3]),
        ("Lukewarm.Soup.S02.1080p", []),
        ("Lukewarm.Soup.COMPLETE.1080p", []),
    ],
)
def test_season_range(name, seasons):
    assert season_range(name) == seasons


def mock_parse(title: str, episodes: list[dict]) -> None:
    respx.get("http://sonarr:8989/api/v3/parse", params={"title": title}).respond(
        json={
            "series": {"id": 42, "title": "Lukewarm Soup"},
            "episodes": episodes,
            "parsedEpisodeInfo": {
                "seriesTitle": "Lukewarm Soup",
                "seasonNumber": 1,
                "isMultiSeason": "-" in title,
            },
        }
    )


@pytest.mark.asyncio
@respx.mock
async def test_multi_season_pack_finds_missing_episode_in_later_season():
    mock_parse("Lukewarm.Soup.S01-S02.1080p", [{"id": 1, "hasFile": True}])
    mock_parse("Lukewarm Soup S01", [{"id": 1, "hasFile": True}])
    mock_parse("Lukewarm Soup S02", [{"id": 2, "hasFile": False}])
    adapter = SonarrAdapter("lib", "http://sonarr:8989", "key")
    match = await adapter.parse("Lukewarm.Soup.S01-S02.1080p")
    assert match.episode_ids == [1, 2]
    assert (await adapter.inspect_library(match)).missing_episode_ids == [2]


@pytest.mark.asyncio
@respx.mock
async def test_multi_season_pack_with_unknown_season_needs_review():
    mock_parse("Lukewarm.Soup.S01-S02.1080p", [{"id": 1, "hasFile": True}])
    mock_parse("Lukewarm Soup S01", [{"id": 1, "hasFile": True}])
    mock_parse("Lukewarm Soup S02", [])
    match = await SonarrAdapter("lib", "http://sonarr:8989", "key").parse(
        "Lukewarm.Soup.S01-S02.1080p"
    )
    assert match.ambiguous


@pytest.mark.asyncio
@respx.mock
async def test_import_is_confirmed_by_the_submitted_episodes_only():
    api = "http://sonarr:8989/api/v3"
    respx.post(f"{api}/command").respond(json={"id": 7})
    respx.get(f"{api}/command/7").respond(json={"status": "completed"})
    respx.get(f"{api}/episode", params={"episodeIds": "2"}).respond(
        json=[{"id": 2, "hasFile": True}]
    )
    adapter = SonarrAdapter("lib", "http://sonarr:8989", "key")
    file = ImportCandidate(relative_path="a.mkv", absolute_path="/a.mkv", episode_ids=[2])
    operation = await adapter.submit_import([file])
    pack = MediaMatch(media_type=MediaType.SERIES, catalog_id=42, episode_ids=[1, 2, 3])
    assert (await adapter.reconcile_import(operation, pack)).success


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("folder", "rejections"),
    [
        ("Lukewarm.Soup.S01-S03.1080p", ["Not an upgrade"]),
        ("Lukewarm.Soup.S01.1080p", ["Unexpected episode", "Not an upgrade"]),
    ],
)
async def test_multi_season_folder_name_is_left_out_of_the_verdict(folder, rejections):
    url = "http://sonarr:8989/api/v3/manualimport"
    path = f"/downloads/{folder}/a.mkv"
    by_folder = [{"reason": "Unexpected episode"}, {"reason": "Not an upgrade"}]
    by_file = [{"reason": "Not an upgrade"}]
    respx.get(url, params={"folder": f"/downloads/{folder}"}).respond(
        json=[{"path": path, "series": {"id": 42}, "rejections": by_folder}]
    )
    respx.get(url, params={"folder": path}).respond(
        json=[{"path": path, "series": {"id": 42}, "rejections": by_file}]
    )
    inspection = await SonarrAdapter("lib", "http://sonarr:8989", "key").inspect_import(
        f"/downloads/{folder}", MediaMatch(media_type=MediaType.SERIES, catalog_id=42)
    )
    assert inspection.candidates[0].rejection_reasons == rejections
