import pytest
from unittest.mock import AsyncMock, patch
import json
import asyncio
from ollama_catalog.catalog import CatalogFetcher
from rich.progress import Progress

@pytest.mark.asyncio
@pytest.mark.parametrize("label,prior,expected", [
    (False, 1234, 1234), (True, 1234, 0), (False, None, 0),
])
async def test_missing_pull_label_preserves_prior_count(catalog_output_paths, label, prior, expected, caplog):
    with patch_catalog_output_paths(catalog_output_paths):
        fetcher = CatalogFetcher()
        if prior is not None:
            fetcher.models["model"] = {"slug": "model", "pulls": prior, "pulls_text": "1.2K"}
        page = "<span>0 Downloads</span>" if label else "<span>No counter</span>"
        result = fetcher.scraper.parse_model_detail("model", page, "")
        fetcher.scraper.fetch_model_detail = AsyncMock(return_value=result)
        fetcher.total_count = 1
        with Progress(disable=True) as progress:
            await fetcher._fetch_and_process("model", progress, progress.add_task("fetch", total=1))
        assert fetcher.models["model"]["pulls"] == expected
        if not label and prior:
            assert fetcher.models["model"]["pulls_text"] == "1.2K"
        if not label and prior is None:
            assert "zero placeholder" in caplog.text
        await fetcher.client.aclose()

@pytest.fixture
def catalog_output_paths(tmp_path):
    """Redirect every catalog artifact so tests never modify tracked output."""
    return {
        "catalog": tmp_path / "ollama_catalog.json",
        "discovered": tmp_path / "discovered_slugs.json",
        "models": tmp_path / "models.jsonl",
        "pulls": tmp_path / "pulls.jsonl",
        "metadata": tmp_path / "metadata.json",
        "seen": tmp_path / "seen_slugs.json",
    }


def patch_catalog_output_paths(paths):
    return patch.multiple(
        "ollama_catalog.catalog",
        CATALOG_FILE=paths["catalog"],
        DISCOVERED_FILE=paths["discovered"],
        MODELS_JSONL=paths["models"],
        PULLS_JSONL=paths["pulls"],
        METADATA_JSON=paths["metadata"],
        SEEN_SLUGS_FILE=paths["seen"],
    )


def test_load_existing_catalog_prefers_committed_split_files(catalog_output_paths):
    paths = catalog_output_paths
    paths["catalog"].write_text(json.dumps({"models": [{"slug": "stale/model"}]}))
    paths["models"].write_text(json.dumps({"slug": "current/model", "modalities": ["text"]}) + "\n")
    paths["pulls"].write_text(json.dumps({"slug": "current/model", "pulls": 12}) + "\n")

    with patch_catalog_output_paths(paths):
        fetcher = CatalogFetcher()
        data = fetcher.load_existing_catalog()
        asyncio.run(fetcher.client.aclose())

    assert [model["slug"] for model in data["models"]] == ["current/model"]
    assert data["models"][0]["modalities"] == ["text"]
    assert data["models"][0]["pulls"] == 12

@pytest.mark.asyncio
async def test_run_preserves_existing_models(catalog_output_paths):
    catalog_file = catalog_output_paths["catalog"]
    discovered_file = catalog_output_paths["discovered"]

    # Pre-populate catalog
    with open(catalog_file, "w") as f:
        json.dump({
            "models": [{"slug": "existing_model", "name": "existing_model"}]
        }, f)

    with open(discovered_file, "w") as f:
        json.dump(["new_model"], f)

    with patch_catalog_output_paths(catalog_output_paths):

        fetcher = CatalogFetcher()
        fetcher.scraper.fetch_model_detail = AsyncMock(return_value={"slug": "new_model", "name": "new_model", "pulls_text": "1", "capabilities": []})

        await fetcher.run()

        with open(catalog_file, "r") as f:
            data = json.load(f)
            slugs = [m["slug"] for m in data["models"]]
            assert "existing_model" in slugs
            assert "new_model" in slugs

@pytest.mark.asyncio
async def test_incremental_save_does_not_wipe_catalog(catalog_output_paths):
    catalog_file = catalog_output_paths["catalog"]
    discovered_file = catalog_output_paths["discovered"]

    with open(catalog_file, "w") as f:
        json.dump({
            "models": [{"slug": "old_model", "name": "old_model"}]
        }, f)

    with open(discovered_file, "w") as f:
        # Create 50 slugs to trigger incremental save
        json.dump([f"new_{i}" for i in range(50)], f)

    with patch_catalog_output_paths(catalog_output_paths):

        fetcher = CatalogFetcher()
        fetcher.scraper.fetch_model_detail = AsyncMock(return_value={"slug": "mock", "pulls_text": "1", "capabilities": []})

        # We'll just run it. It should save implicitly at 50 models
        await fetcher.run()

        # Check that old_model is still there
        with open(catalog_file, "r") as f:
            data = json.load(f)
            slugs = [m["slug"] for m in data["models"]]
            assert "old_model" in slugs


@pytest.mark.asyncio
async def test_missing_discovered_file_requires_discovery(catalog_output_paths):
    catalog_output_paths["discovered"] = catalog_output_paths["discovered"].with_name("missing.json")

    with patch_catalog_output_paths(catalog_output_paths):
        fetcher = CatalogFetcher()
        with pytest.raises(FileNotFoundError, match="ollama-catalog discover"):
            fetcher.load_discovered()

@pytest.mark.asyncio
async def test_reconcile_prunes_models_not_in_full_discovery(catalog_output_paths):
    with open(catalog_output_paths["catalog"], "w") as f:
        json.dump({"models": [
            {"slug": "current/model", "name": "model"},
            {"slug": "stale/model", "name": "model"},
        ]}, f)
    with open(catalog_output_paths["discovered"], "w") as f:
        json.dump([], f)
    with open(catalog_output_paths["seen"], "w") as f:
        json.dump(["current/model"], f)

    with patch_catalog_output_paths(catalog_output_paths):
        fetcher = CatalogFetcher()
        fetcher.scraper.fetch_model_detail = AsyncMock(
            return_value={"slug": "current/model", "name": "model", "pulls_text": "1", "capabilities": []}
        )
        await fetcher.run(refetch=True, reconcile=True)

    with open(catalog_output_paths["catalog"], "r") as f:
        assert [model["slug"] for model in json.load(f)["models"]] == ["current/model"]


@pytest.mark.asyncio
async def test_verify_missing_dry_run_preserves_catalog(catalog_output_paths):
    original = {"models": [
        {"slug": "gone/model", "name": "model"},
        {"slug": "kept/model", "name": "model"},
        {"slug": "complete/model", "name": "model", "modalities": ["text"], "availability": ["local"]},
    ]}
    catalog_output_paths["catalog"].write_text(json.dumps(original))

    with patch_catalog_output_paths(catalog_output_paths):
        fetcher = CatalogFetcher()
        fetcher.scraper.check_model_page_status = AsyncMock(side_effect=[404, 503])
        result = await fetcher.verify_missing_models()

    assert result == {
        "checked": 2,
        "available": 0,
        "candidates": ["gone/model"],
        "inconclusive": 1,
        "applied": False,
    }
    assert json.loads(catalog_output_paths["catalog"].read_text()) == original
    assert not catalog_output_paths["models"].exists()


@pytest.mark.asyncio
async def test_verify_missing_apply_removes_only_fresh_404_410_candidates(catalog_output_paths):
    catalog_output_paths["catalog"].write_text(json.dumps({"models": [
        {"slug": "gone/model", "name": "model"},
        {"slug": "gone410/model", "name": "model"},
        {"slug": "kept/model", "name": "model"},
        {"slug": "complete/model", "name": "model", "modalities": ["text"], "availability": ["local"]},
    ]}))

    with patch_catalog_output_paths(catalog_output_paths):
        fetcher = CatalogFetcher()
        fetcher.scraper.check_model_page_status = AsyncMock(side_effect=[404, 410, 500])
        result = await fetcher.verify_missing_models(apply=True)

    assert result["candidates"] == ["gone/model", "gone410/model"]
    assert result["checked"] == 3
    assert result["inconclusive"] == 1
    assert result["applied"] is True
    assert {model["slug"] for model in json.loads(catalog_output_paths["catalog"].read_text())["models"]} == {
        "kept/model", "complete/model"
    }
