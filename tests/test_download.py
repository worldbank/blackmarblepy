import asyncio
import datetime
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import geopandas
import pytest
from shapely.geometry import box

from blackmarble import Product
from blackmarble.download import BlackMarbleDownloader

DAY = datetime.date(2024, 1, 1)
NAME = "VNP46A4.A2024001.h18v07.002.2025162031135.h5"


class LAADS(BaseHTTPRequestHandler):
    """Answers every request with one page listing the file of tile h18v07."""

    def do_GET(self):
        file = {
            "name": NAME,
            "start": "2024-01-01",
            "downloadsLink": f"/{NAME}",
            "size": "10",
        }
        body = json.dumps({"content": [file], "n_pages": 1}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


@pytest.fixture
def laads():
    """A local server in place of the LAADS API, so the real HTTP client is used."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), LAADS)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with patch.object(
        BlackMarbleDownloader, "URL", f"http://127.0.0.1:{server.server_port}"
    ):
        yield
    server.shutdown()
    server.server_close()


@pytest.fixture
def roi():
    """A small area around Niamey, inside tile h18v07."""
    return geopandas.GeoDataFrame(geometry=[box(2.0, 13.4, 2.2, 13.6)], crs="EPSG:4326")


def test_download_twice_inside_a_running_event_loop(tmp_path, roi, laads):
    """Jupyter runs each cell as a new task in a running event loop (#158)."""

    async def cell():
        downloader = BlackMarbleDownloader("mock-token", tmp_path)
        return downloader.download(roi, Product.VNP46A4, [DAY])

    async def notebook():
        loop = asyncio.get_running_loop()
        return [await loop.create_task(cell()) for _ in range(2)]

    with patch.object(
        BlackMarbleDownloader, "_download_file", return_value=tmp_path / NAME
    ):
        first, second = asyncio.run(notebook())

    assert first == second == [tmp_path / NAME]
