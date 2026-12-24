"""Server-side LoRA song validation: type, duration, count, and size."""
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException

from app import lora_tracks


def tone(path: pathlib.Path, seconds: float) -> pathlib.Path:
    subprocess.check_call(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-ar", "8000", "-ac", "1", str(path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def test_safe_name_accepts_audio_and_rejects_other_types():
    assert lora_tracks.safe_track_name("Sunday Soul.FLAC") == "Sunday-Soul.flac"
    try:
        lora_tracks.safe_track_name("notes.txt")
        assert False, "txt should be rejected"
    except HTTPException as e:
        assert e.status_code == 400
        assert "not supported" in e.detail


def test_duration_bounds():
    short = lora_tracks.check_duration(19.9)
    assert short["ok"] is False and "at least 20 seconds" in short["error"]
    long = lora_tracks.check_duration(600.1)
    assert long["ok"] is False and "600 seconds" in long["error"]
    ok = lora_tracks.check_duration(20.0)
    assert ok["ok"] is True


def test_probe_and_set_validation():
    folder = pathlib.Path(tempfile.mkdtemp())
    good = []
    for i in range(5):
        path = tone(folder / f"ok-{i}.wav", 21)
        checked = lora_tracks.inspect_saved_track(path, path.name)
        assert checked["ok"] is True, checked
        assert checked["duration"] >= 20
        good.append({"name": path.name, "path": path, "size": path.stat().st_size})
    lora_tracks.validate_track_set(good)

    short = tone(folder / "short.wav", 8)
    probed = lora_tracks.inspect_saved_track(short, short.name)
    assert probed["ok"] is False and "at least 20 seconds" in probed["error"]

    long = tone(folder / "long.wav", 601)
    probed_long = lora_tracks.inspect_saved_track(long, long.name)
    assert probed_long["ok"] is False and "600 seconds" in probed_long["error"]

    try:
        lora_tracks.validate_track_set(good[:4])
        assert False, "four tracks should fail"
    except HTTPException as e:
        assert "at least 5" in e.detail

    too_many = good + [{"name": f"x{i}.wav", "path": good[0]["path"], "size": 10} for i in range(56)]
    try:
        lora_tracks.validate_track_set(too_many)
        assert False, "61 tracks should fail"
    except HTTPException as e:
        assert "at most 60" in e.detail

    huge = [{"name": "big.wav", "path": good[0]["path"], "size": lora_tracks.MAX_UPLOAD + 1}] * 5
    try:
        lora_tracks.validate_track_set(huge)
        assert False, "oversize set should fail"
    except HTTPException as e:
        assert "1024 MB" in e.detail


def test_bundle_tar_keeps_song_names():
    folder = pathlib.Path(tempfile.mkdtemp())
    files = []
    for i in range(5):
        path = tone(folder / f"track-{i}.wav", 21)
        files.append({"name": path.name, "path": path, "size": path.stat().st_size})
    dest = folder / "tracks.tar"
    lora_tracks.bundle_tar(files, dest)
    import tarfile
    with tarfile.open(dest) as tar:
        assert sorted(tar.getnames()) == [f"track-{i}.wav" for i in range(5)]
