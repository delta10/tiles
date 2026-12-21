"""Exercise the running service with a generated COG and real HTTP requests."""

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree

import httpx
import numpy
import pytest
import rasterio
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds

ROOT = Path(__file__).resolve().parents[1]
TMS = "EPSG:28992"
BOUNDS = (-285401.92, 22598.08, 595401.92, 903401.92)


@pytest.fixture(scope="session")
def client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[httpx.Client]:
    directory = tmp_path_factory.mktemp("tiles-e2e")
    raster = directory / "source.tif"
    data = numpy.full((3, 256, 256), 255, dtype="uint8")
    data[:, :128, 128:] = 250
    data[:, 128:, :128] = numpy.array([30, 100, 180])[:, None, None]
    mask = numpy.full((256, 256), 255, dtype="uint8")
    mask[128:, 128:] = 0
    with rasterio.open(
        raster,
        "w",
        driver="COG",
        width=256,
        height=256,
        count=3,
        dtype="uint8",
        crs=TMS,
        transform=from_bounds(*BOUNDS, 256, 256),
    ) as dataset:
        dataset.write(data)
        dataset.write_mask(mask)

    config = directory / "config.json"
    config.write_text(
        json.dumps(
            {
                "title": "E2E <Tiles>",
                "layers": [
                    {"name": "plain", "url": f"cog://{raster}"},
                    {"name": "exact", "url": str(raster), "nodata_color": [255, 255, 255]},
                    {
                        "name": "tolerant",
                        "url": f"cog://{raster}",
                        "nodata_color": "#ffffff",
                        "nodata_color_tolerance": 8,
                    },
                ],
            }
        )
    )
    with socket.socket() as listener, (directory / "server.log").open("w+") as log:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--fd",
                str(listener.fileno()),
            ],
            cwd=ROOT,
            env={**os.environ, "TITILER_CONFIG": str(config)},
            pass_fds=(listener.fileno(),),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5) as http:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if http.get("/metadata").status_code == 200:
                            break
                    except httpx.TransportError:
                        # The child has not started accepting requests yet.
                        pass
                    time.sleep(0.1)
                else:
                    log.seek(0)
                    pytest.fail(f"Tile server did not start:\n{log.read()}")
                yield http
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def test_service_discovery(client: httpx.Client) -> None:
    response = client.get("/")
    assert response.status_code == 307
    assert response.headers["location"] == "/tiles"

    response = client.get("/tiles")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "<title>E2E &lt;Tiles&gt;</title>" in response.text
    landing_html = response.text

    response = client.get("/layers")
    assert response.status_code == 200
    layers = response.json()["layers"]
    assert [layer["name"] for layer in layers] == ["plain", "exact", "tolerant"]
    for layer in layers:
        assert f'href="{layer["map"]}"' in landing_html
        response = client.get(layer["map"])
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]

    response = client.get("/metadata")
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["tile_matrix_set"] == TMS
    assert client.get(metadata["layers"]).json() == {"layers": layers}
    assert client.get(metadata["docs"]).status_code == 200


def test_rd_new_grid_and_raster_info(client: httpx.Client) -> None:
    response = client.get("/tiles/tileMatrixSets")
    assert response.status_code == 200
    assert [grid["id"] for grid in response.json()["tileMatrixSets"]] == [TMS]

    response = client.get(f"/tiles/tileMatrixSets/{TMS}")
    assert response.status_code == 200
    grid = response.json()
    assert grid["id"] == TMS
    assert grid["tileMatrices"][0]["pointOfOrigin"] == [BOUNDS[0], BOUNDS[3]]

    response = client.get("/tiles/plain/info")
    assert response.status_code == 200
    info = response.json()
    assert info["bounds"] == pytest.approx(BOUNDS, rel=0, abs=1e-6)
    assert info["width"] == info["height"] == 256
    assert info["count"] == 3


@pytest.mark.parametrize(
    ("layer", "white_alpha", "near_white_alpha"),
    [("plain", 255, 255), ("exact", 0, 255), ("tolerant", 0, 0)],
)
@pytest.mark.filterwarnings(
    "ignore:Dataset has no geotransform: rasterio.errors.NotGeoreferencedWarning"
)
def test_tilejson_and_rendered_pixels(
    client: httpx.Client, layer: str, white_alpha: int, near_white_alpha: int
) -> None:
    layer_info = next(
        item for item in client.get("/layers").json()["layers"] if item["name"] == layer
    )
    response = client.get(layer_info["tilejson"])
    assert response.status_code == 200
    tilejson = response.json()
    for template, size in [(tilejson["tiles"][0], 512), (layer_info["tiles"], 256)]:
        tile_url = template.replace("{z}", "0").replace("{x}", "0").replace("{y}", "0")
        response = client.get(tile_url)
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content.startswith(b"\x89PNG\r\n\x1a\n")
        with MemoryFile(response.content) as image, image.open() as dataset:
            assert dataset.width == dataset.height == size
            assert dataset.count == 4
            pixels = dataset.read()
        low, high = size // 4, 3 * size // 4
        assert pixels[3, low, low] == white_alpha
        assert pixels[3, low, high] == near_white_alpha
        numpy.testing.assert_array_equal(pixels[:, high, low], [30, 100, 180, 255])
        assert pixels[3, high, high] == 0


def test_wmts_capabilities_and_tile(client: httpx.Client) -> None:
    layer = client.get("/layers").json()["layers"][0]
    response = client.get(layer["wmts"])
    assert response.status_code == 200
    assert "xml" in response.headers["content-type"]
    assert "source.tif" not in response.text
    assert "cog://" not in response.text
    assert "TiTiler" not in response.text
    root = ElementTree.fromstring(response.content)
    namespaces = {
        "wmts": "http://www.opengis.net/wmts/1.0",
        "ows": "http://www.opengis.net/ows/1.1",
    }
    assert root.findtext(".//wmts:Layer/ows:Identifier", namespaces=namespaces) == "plain"
    assert root.findtext(".//ows:SupportedCRS", namespaces=namespaces) == TMS
    resource = root.find(".//wmts:ResourceURL", namespaces)
    assert resource is not None
    tile_url = resource.attrib["template"]
    for placeholder in ("{TileMatrix}", "{TileCol}", "{TileRow}"):
        tile_url = tile_url.replace(placeholder, "0")
    response = client.get(tile_url)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize(
    ("path", "status"),
    [("/tiles/missing/info", 404), ("/tiles/plain/tiles/WebMercatorQuad/0/0/0.png", 422)],
)
def test_unknown_layer_and_unsupported_grid(client: httpx.Client, path: str, status: int) -> None:
    response = client.get(path)
    assert response.status_code == status
    assert response.json()["detail"]
