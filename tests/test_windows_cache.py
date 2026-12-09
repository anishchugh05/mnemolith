"""The hash cache on Windows (server.stat_cached, server.ntfs_change_time).

On Windows os.stat's st_ctime is the file's creation time, so it can't tell that a file was edited when the size
and the mtime stayed the same. There the cache is keyed on NTFS's ChangeTime instead, read from the file with
GetFileInformationByHandleEx. The tests that run everywhere switch the Windows branch on (server.NO_CTIME) and
stand in for the change-time reader; the ones marked for Windows read real files, and run on the Windows CI job.
"""
import os
import subprocess
import time
from pathlib import Path

import pytest

from mnemolith import dochash, gitutil, lineends, server

windows_only = pytest.mark.skipif(os.name != "nt", reason="reads NTFS's ChangeTime")


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    monkeypatch.setattr(server, "_hashes", {})
    monkeypatch.setattr(lineends, "_settings", {})
    monkeypatch.setattr(lineends, "_rules", {})


@pytest.fixture
def change_times(monkeypatch):
    """The Windows branch, with a change-time reader the test sets per file (None: it can't be read)."""
    times = {}
    monkeypatch.setattr(server, "NO_CTIME", True)
    monkeypatch.setattr(server, "ntfs_change_time", lambda path: times.get(Path(path).name))
    return times


def big_file(folder: Path, name: str = "big.bin", data: bytes = None) -> Path:
    path = folder / name
    path.write_bytes(data if data is not None else os.urandom(1_200_000))
    old = time.time() - 60
    os.utime(path, (old, old))
    return path


def counted(monkeypatch):
    reads = []
    real = server._blob_hash_now
    monkeypatch.setattr(server, "_blob_hash_now", lambda *a: reads.append(a[0]) or real(*a))
    return reads


def test_on_windows_a_hash_is_reused_while_the_change_time_stays_the_same(tmp_path, change_times, monkeypatch):
    path = big_file(tmp_path)
    change_times["big.bin"] = (time.time_ns() - 60 * 10**9)
    reads = counted(monkeypatch)
    first = server.blob_hash(path)
    assert server.blob_hash(path) == first and len(reads) == 1  # from the cache


def test_on_windows_an_edit_that_keeps_size_and_mtime_is_seen_through_the_change_time(tmp_path, change_times,
                                                                                       monkeypatch):
    path = big_file(tmp_path)
    change_times["big.bin"] = time.time_ns() - 60 * 10**9
    reads = counted(monkeypatch)
    first = server.blob_hash(path)
    st = path.stat()
    data = bytearray(path.read_bytes())
    data[0] ^= 0xFF
    path.write_bytes(bytes(data))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))  # same size and mtime, as st_ctime on Windows would be too
    change_times["big.bin"] += 10**9  # NTFS moves ChangeTime on the write
    assert server.blob_hash(path) != first and len(reads) == 2


def test_on_windows_a_file_whose_change_time_cant_be_read_is_never_cached(tmp_path, change_times, monkeypatch):
    path = big_file(tmp_path)  # change_times has nothing for it: FAT, a network share, an error
    reads = counted(monkeypatch)
    assert server.blob_hash(path) == server.blob_hash(path) and len(reads) == 2 and server._hashes == {}


def test_on_windows_a_file_changed_seconds_ago_is_hashed_again(tmp_path, change_times, monkeypatch):
    path = big_file(tmp_path)
    change_times["big.bin"] = time.time_ns()  # its mtime is old, but its metadata just changed
    reads = counted(monkeypatch)
    assert server.blob_hash(path) == server.blob_hash(path) and len(reads) == 2


def test_on_windows_a_document_hash_is_cached_with_the_change_time(tmp_path, change_times, monkeypatch):
    # what tests/test_content_hash.py's cache test checks, through the Windows branch
    import zipfile
    path = tmp_path / "a.docx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                                        'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Hi</w:t></w:r></w:p>'
                                        '</w:body></w:document>')
    old = time.time() - 60
    os.utime(path, (old, old))
    change_times["a.docx"] = time.time_ns() - 60 * 10**9
    calls = []
    real = dochash._settled
    monkeypatch.setattr(dochash, "_settled", lambda p, stop=None: calls.append(p) or real(p, stop))
    assert dochash.digest(path) == dochash.digest(path) and len(calls) == 1
    change_times["a.docx"] += 1
    assert dochash.digest(path) and len(calls) == 2


@pytest.mark.skipif(not gitutil.usable(), reason="needs a usable git")
def test_a_cached_hash_follows_a_change_to_gits_line_ending_settings(tmp_path, change_times, monkeypatch):
    # The Windows hash depends on core.autocrlf and .gitattributes (lineends), not only on the file: the cache
    # must never hand back a hash made under other settings.
    for k in list(os.environ):
        if k.startswith(("GIT_CONFIG", "GIT_ATTR")):
            monkeypatch.delenv(k)
    (tmp_path / "global.gitconfig").write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(server, "AS_GIT_STORES", True)
    root = tmp_path / "r"
    root.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(root), *a], capture_output=True, check=True)  # noqa: E731
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    path = big_file(root, "big.txt", b"line\r\n" * 200_000)
    change_times["big.txt"] = time.time_ns() - 60 * 10**9

    def want():
        return git("hash-object", "--path=big.txt", "big.txt").stdout.decode().strip()
    assert server.blob_hash(path) == server.blob_hash(path) == want()  # raw: git converts nothing
    time.sleep(0.01)  # a new mtime for the config file on coarse file systems
    git("config", "core.autocrlf", "true")
    assert server.blob_hash(path) == want() != server.raw_blob_hash(path)  # now LF, though the file didn't change
    (root / ".gitattributes").write_bytes(b"*.txt -text\n")
    assert server.blob_hash(path) == want() == server.raw_blob_hash(path)


def test_on_mac_and_linux_the_cache_still_keys_on_ctime(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "NO_CTIME", False)
    monkeypatch.setattr(server, "ntfs_change_time", lambda path: pytest.fail("not read off Windows"))
    path = big_file(tmp_path)
    monkeypatch.setattr(server, "CACHE_SETTLE_SECONDS", -1e9)
    reads = counted(monkeypatch)
    assert server.blob_hash(path) == server.blob_hash(path) and len(reads) == 1
    ((stamp, _value),) = server._hashes.values()
    st = path.stat()
    assert stamp == (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


# ---------- real NTFS (the Windows CI job) ----------

@windows_only
def test_ntfs_change_time_moves_with_an_edit_that_keeps_size_and_mtime(tmp_path):
    path = big_file(tmp_path)
    before = server.ntfs_change_time(path)
    assert before and abs(before - time.time_ns()) < 3600 * 10**9  # a real time, in ns since 1970
    st = path.stat()
    time.sleep(0.05)
    data = bytearray(path.read_bytes())
    data[0] ^= 0xFF
    path.write_bytes(bytes(data))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (st.st_size, st.st_mtime_ns)
    assert server.ntfs_change_time(path) > before


@windows_only
def test_on_ntfs_an_edit_that_keeps_size_and_mtime_misses_the_cache(tmp_path, monkeypatch):
    path = big_file(tmp_path)
    monkeypatch.setattr(server, "CACHE_SETTLE_SECONDS", -1e9)
    reads = counted(monkeypatch)
    first = server.blob_hash(path)
    assert server.blob_hash(path) == first and len(reads) == 1  # cached on Windows too
    st = path.stat()
    time.sleep(0.05)
    data = bytearray(path.read_bytes())
    data[0] ^= 0xFF
    path.write_bytes(bytes(data))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert server.blob_hash(path) != first and len(reads) == 2


@windows_only
def test_reading_the_change_time_doesnt_block_a_program_writing_the_file(tmp_path):
    path = big_file(tmp_path, data=b"x" * 10)
    with open(path, "r+b") as writer:
        assert server.ntfs_change_time(path)
        writer.write(b"y")  # still writable while (and after) it was read
    assert path.read_bytes()[:1] == b"y"
    assert server.ntfs_change_time(tmp_path / "nothing-here") is None
