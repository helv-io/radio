"""Station style is chosen at create: owner, finished, personal forces private, locked after."""
import os
import pathlib
import sys
import tempfile

tmp = pathlib.Path(tempfile.mkdtemp())
os.environ.update({
    "RADIO_DATA": str(tmp),
    "RADIO_DEV_USER": "",
    "RADIO_NODES": "",
})
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.main import app  # noqa: E402

ADA = {"Remote-User": "ada"}
BOB = {"Remote-User": "bob"}


def finish(user, lid, name):
    db.insert_lora(user, lid, name=name, target="lm", lm_scale=1, dit_scale=0,
                   trigger=name, style_hint=name, job_id="job-" + lid, worker="gpu")
    db.set_lora_status(user, lid, "done", track_count=5)


with TestClient(app) as client:
    db.ensure_user("ada", "Ada")
    db.ensure_user("bob", "Bob")
    finish("ada", "style-ada", "Sunday soul")
    finish("bob", "style-bob", "Bob piano")
    db.insert_lora("ada", "style-wait", name="Still training", target="lm", lm_scale=1, dit_scale=0,
                   trigger="wait", style_hint="wait", job_id="job-wait", worker="gpu")

    listed = client.get("/api/stations", headers=ADA).json()
    names = {row["name"] for row in listed["styles"]}
    assert names == {"Sunday soul"}
    styles = client.get("/api/styles", headers=ADA).json()["items"]
    assert [row["id"] for row in styles] == ["style-ada"]

    plain = client.post("/api/stations", headers=ADA, json={"description": "Usual radio sound"})
    assert plain.status_code == 200, plain.text
    assert plain.json()["station"]["lora_id"] is None
    assert plain.json()["station"]["private"] is False

    created = client.post("/api/stations", headers=ADA, json={
        "description": "Warm soul for Sunday", "title": "Sunday", "lora_id": "style-ada",
    })
    assert created.status_code == 200, created.text
    st = created.json()["station"]
    assert st["lora_id"] == "style-ada" and st["private"] is True

    unfinished = client.post("/api/stations", headers=ADA, json={
        "description": "Too soon", "lora_id": "style-wait",
    })
    assert unfinished.status_code == 400
    assert "not ready" in unfinished.json()["detail"].lower()

    stolen = client.post("/api/stations", headers=ADA, json={
        "description": "Not mine", "lora_id": "style-bob",
    })
    assert stolen.status_code == 404

    bob_try = client.post("/api/stations", headers=BOB, json={
        "description": "Ada style", "lora_id": "style-ada",
    })
    assert bob_try.status_code == 404

    locked = client.patch(f"/api/stations/{st['id']}", headers=ADA, json={"lora_id": None})
    assert locked.status_code == 400
    kept = db.sub_station("ada", st["id"])
    assert kept["lora_id"] == "style-ada" and kept["private"] is True

    renamed = client.patch(f"/api/stations/{st['id']}", headers=ADA, json={"title": "Sunday night"})
    assert renamed.status_code == 200 and renamed.json()["station"]["title"] == "Sunday night"
    assert renamed.json()["station"]["lora_id"] == "style-ada"

    other = client.patch(f"/api/stations/{st['id']}", headers=BOB, json={"title": "Nope"})
    assert other.status_code == 404

    gone = client.put(f"/api/stations/{st['id']}/style", headers=ADA, json={"lora_id": None})
    assert gone.status_code in (404, 405)

print("station style ok")
