"""LoRA Studio worker upload contract: init payload includes expected_size."""
import asyncio
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import lora


class _Resp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.content = b"{}"
        self.text = ""

    def json(self):
        return self._payload


def test_forward_archive_init_sends_expected_size():
    folder = pathlib.Path(tempfile.mkdtemp())
    tar_path = folder / "tracks.tar"
    tar_path.write_bytes(b"x" * 4096)
    size = tar_path.stat().st_size
    captured = []

    async def fake_worker_json(w, method, path, **kw):
        captured.append({"method": method, "path": path, "json": kw.get("json")})
        if path == "/lora/upload/init":
            return _Resp(200, {"upload_id": "up-1"})
        if "/chunk/" in path:
            return _Resp(200, {"ok": True})
        if path.endswith("/commit"):
            return _Resp(200, {"job_id": "job-1", "lora_id": "lora-1"})
        return _Resp(404, {"error": path})

    rec = {
        "name": "Sunday soul",
        "target": "lm",
        "style_hint": "Warm 70s soul with live drums",
        "trigger": "Sunday soul",
        "lm_scale": 0.8,
        "dit_scale": 0.0,
    }
    original = lora.worker_json
    lora.worker_json = fake_worker_json
    try:
        job_id, lora_id = asyncio.run(lora._forward_archive(object(), "ada", rec, tar_path))
    finally:
        lora.worker_json = original

    assert job_id == "job-1" and lora_id == "lora-1"
    init = next(c for c in captured if c["path"] == "/lora/upload/init")
    payload = init["json"]
    assert payload["expected_size"] == size
    assert payload["size"] == size
    assert payload["user"] == "ada"
    assert payload["name"] == "Sunday soul"
    assert payload["target"] == "lm"
    assert payload["style_hint"] == "Warm 70s soul with live drums"
    assert payload["filename"] == "tracks.tar"
    assert payload["trigger"] == "Sunday soul"
    assert payload["lm_scale"] == 0.8
    assert "dit_scale" not in payload
