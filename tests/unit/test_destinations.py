import os

from app.destinations import (
    TempRegistry, cleanup_temp, finalize, resolve_destination, temp_for,
)


def touch(p):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    return p


def test_basic_resolution(tmp_path):
    src = touch(tmp_path / "movie.mkv")
    assert resolve_destination(str(src)) == str(tmp_path / "movie.mp4")


def test_mp4_input_gets_converted_suffix(tmp_path):
    src = touch(tmp_path / "movie.mp4")
    assert resolve_destination(str(src)) == str(tmp_path / "movie_converted.mp4")


def test_uppercase_mp4_input(tmp_path):
    src = touch(tmp_path / "movie.MP4")
    assert resolve_destination(str(src)) == str(tmp_path / "movie_converted.mp4")


def test_existing_dest_uniquified(tmp_path):
    src = touch(tmp_path / "movie.mkv")
    touch(tmp_path / "movie.mp4")
    touch(tmp_path / "movie (1).mp4")
    assert resolve_destination(str(src)) == str(tmp_path / "movie (2).mp4")


def test_reserved_names_skipped(tmp_path):
    src = touch(tmp_path / "movie.mkv")
    reserved = {str(tmp_path / "movie.mp4")}
    assert resolve_destination(str(src), reserved) == str(tmp_path / "movie (1).mp4")


def test_temp_is_hidden_and_in_dest_dir(tmp_path):
    dest = str(tmp_path / "out" / "movie.mp4")
    t = temp_for(dest, "abcdef0123456789")
    assert os.path.dirname(t) == str(tmp_path / "out")
    assert os.path.basename(t).startswith(".movie.avc-tmp-abcdef01")
    assert t.endswith(".mp4")


def test_finalize_renames(tmp_path):
    temp = touch(tmp_path / ".m.avc-tmp-1.mp4")
    final = finalize(str(temp), str(tmp_path / "m.mp4"))
    assert final == str(tmp_path / "m.mp4")
    assert os.path.exists(final)
    assert not temp.exists()


def test_finalize_reuniquifies_if_dest_appeared(tmp_path):
    temp = touch(tmp_path / ".m.avc-tmp-1.mp4")
    touch(tmp_path / "m.mp4")
    final = finalize(str(temp), str(tmp_path / "m.mp4"))
    assert final == str(tmp_path / "m (1).mp4")
    assert os.path.exists(final)


def test_cleanup_temp_silent_on_missing(tmp_path):
    cleanup_temp(str(tmp_path / "not-there.mp4"))  # must not raise


def test_temp_registry_sweep(tmp_path):
    reg_path = tmp_path / "registry.json"
    reg = TempRegistry(str(reg_path))
    orphan = touch(tmp_path / ".orphan.avc-tmp-2.mp4")
    reg.add(str(orphan))

    # simulate crash: new registry instance sweeps
    reg2 = TempRegistry(str(reg_path))
    reg2.sweep_orphans()
    assert not orphan.exists()

    # sweep is idempotent and registry now empty
    reg2.sweep_orphans()
