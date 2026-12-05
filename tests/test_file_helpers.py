"""Helper di file_transfer.py yang bisa diuji tanpa transfer sungguhan: pemesanan nama file/folder atomik,
pembacaan frame aman, throttle progres."""
import socket
import threading
import time

import pytest

from networking import file_transfer as ft
from networking.cipher import TAG_LEN


# ---------------------------------------------------------------- _claim_unique_path
def test_claim_unique_path_returns_the_path_when_free_and_reserves_it(tmp_path):
    target = str(tmp_path / "a.txt")
    assert ft._claim_unique_path(target) == target
    assert (tmp_path / "a.txt").exists()                       # sudah dipesan (file kosong)


def test_claim_unique_path_numbers_collisions_and_never_overwrites(tmp_path):
    (tmp_path / "a.txt").write_text("asli")
    first = ft._claim_unique_path(str(tmp_path / "a.txt"))
    second = ft._claim_unique_path(str(tmp_path / "a.txt"))
    assert first.endswith("a (1).txt") and second.endswith("a (2).txt")
    assert (tmp_path / "a.txt").read_text() == "asli"


def test_claim_unique_path_without_extension(tmp_path):
    (tmp_path / "README").write_text("x")
    assert ft._claim_unique_path(str(tmp_path / "README")).endswith("README (1)")


def test_claim_unique_path_is_atomic_under_concurrency(tmp_path):
    """Dua transfer yang selesai bersamaan dengan nama sama tidak boleh memilih nama akhir yang sama."""
    target = str(tmp_path / "same.bin")
    results, barrier = [], threading.Barrier(16)

    def worker():
        barrier.wait()
        results.append(ft._claim_unique_path(target))

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(results) == 16 and len(set(results)) == 16


# ---------------------------------------------------------------- _claim_unique_dir
def test_claim_unique_dir_creates_parents_and_numbers_collisions(tmp_path):
    base = str(tmp_path / "nested" / "Folder")
    first, second = ft._claim_unique_dir(base), ft._claim_unique_dir(base)
    assert first == base and second == base + " (1)"
    assert (tmp_path / "nested" / "Folder").is_dir() and (tmp_path / "nested" / "Folder (1)").is_dir()


def test_claim_unique_dir_is_atomic_under_concurrency(tmp_path):
    target = str(tmp_path / "dir")
    results, barrier = [], threading.Barrier(12)

    def worker():
        barrier.wait()
        results.append(ft._claim_unique_dir(target))

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(set(results)) == 12


# ---------------------------------------------------------------- _recv_frame
def _frame_pair():
    return socket.socketpair()


def test_recv_frame_reads_one_frame():
    left, right = _frame_pair()
    try:
        body = b"x" * 40
        left.sendall(len(body).to_bytes(4, "big") + body)
        assert ft._recv_frame(right, 1000) == body
    finally:
        left.close(); right.close()


@pytest.mark.parametrize("length", [0, 1, TAG_LEN, 1001, 2 ** 32 - 1])
def test_recv_frame_rejects_unreasonable_lengths_before_allocating(length):
    left, right = _frame_pair()
    try:
        left.sendall(length.to_bytes(4, "big"))
        with pytest.raises(ValueError):
            ft._recv_frame(right, 1000)
    finally:
        left.close(); right.close()


def test_recv_frame_accepts_exact_boundaries():
    left, right = _frame_pair()
    try:
        for size in (TAG_LEN + 1, 1000):
            left.sendall(size.to_bytes(4, "big") + b"y" * size)
            assert len(ft._recv_frame(right, 1000)) == size
    finally:
        left.close(); right.close()


def test_recv_frame_raises_when_peer_hangs_up_mid_frame():
    left, right = _frame_pair()
    try:
        left.sendall((100).to_bytes(4, "big") + b"short")
        left.close()
        with pytest.raises(ConnectionError):
            ft._recv_frame(right, 1000)
    finally:
        right.close()


# ---------------------------------------------------------------- _Throttle
def test_throttle_limits_the_rate():
    throttle = ft._Throttle(interval=0.05)
    assert throttle.ready() is True
    assert throttle.ready() is False
    time.sleep(0.07)
    assert throttle.ready() is True


def test_throttle_with_zero_interval_always_ready():
    throttle = ft._Throttle(interval=0.0)
    assert all(throttle.ready() for _ in range(5))
