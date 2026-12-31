"""The Kalshi budget is shared: callers in different processes take turns from one file."""
import contextlib
import subprocess
import sys
import threading
import time

from czquant import ratelimit

CHILD = "import sys, time; from czquant import ratelimit\nfor _ in range(10): ratelimit.acquire(rps=40)\nprint(time.time())"


def test_processes_share_one_request_rate(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    start = time.time()
    children = [subprocess.Popen([sys.executable, "-c", CHILD], stdout=subprocess.PIPE, text=True)
                for _ in range(3)]
    ends = [float(c.communicate()[0]) for c in children]
    # 30 requests at 40 per second need at least 0.725 s between the first and the last, whichever process sends them.
    assert max(ends) - start >= 0.7


def test_a_429_pushes_every_caller_back(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    start = time.time()
    hit = threading.Thread(target=ratelimit.acquire, kwargs={"rps": 1000, "penalty": 0.3})
    hit.start()
    time.sleep(0.05)  # the other caller arrives while the first is backing off
    ratelimit.acquire(rps=1000)
    hit.join()
    assert time.time() - start >= 0.29


def test_without_a_runs_directory_nothing_waits(monkeypatch):
    monkeypatch.delenv("STRATEGY_RUNS_DIR", raising=False)
    start = time.time()
    for _ in range(100):
        ratelimit.acquire(rps=1)
    assert time.time() - start < 0.1


def test_turns_take_slots_in_order_whichever_thread_is_ready_first(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(tmp_path))
    turns, sent, started = ratelimit.Turns(5), [], threading.Barrier(5)

    def request(i):
        started.wait()
        time.sleep(0.02 * (4 - i))  # the first in line is the last to get here
        with turns.turn(i):
            ratelimit.acquire(rps=50)
            sent.append((i, time.time()))
            time.sleep(0.5)  # the answer: nobody waits for it
    threads = [threading.Thread(target=request, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [i for i, _ in sent] == [0, 1, 2, 3, 4]
    assert sent[-1][1] - sent[0][1] < 0.45


def test_a_turn_that_sends_nothing_or_hangs_does_not_block_the_rest(monkeypatch):
    monkeypatch.delenv("STRATEGY_RUNS_DIR", raising=False)
    turns = ratelimit.Turns(3)
    with contextlib.suppress(ValueError), turns.turn(0):
        raise ValueError("refused before any request")
    started = time.time()
    with turns.turn(1):
        assert time.time() - started < 0.5
        # Turn 1 never asks for a slot; turn 2 gives up waiting for it.
        monkeypatch.setattr(ratelimit.Turns, "PATIENCE", 0.05)
        done = []
        def last():
            with turns.turn(2):
                done.append(True)
        t = threading.Thread(target=last)
        t.start()
        t.join(5)
        assert done
