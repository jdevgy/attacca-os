"""Processor cost of the watcher's mirror work on a generated mirror.

Run by hand from the repository root (it is not part of the unit suite)::

    python3 tests/bench_watcher_load.py --mb 50 --work /tmp/attacca-bench
    python3 tests/bench_watcher_load.py --mb 50 --work /tmp/attacca-bench \\
        --source /path/to/another/checkout

``--source`` measures the ``offline_sync.py`` of another checkout (an older
release, say) on the same generated mirror; the mirror, the host's answers
and the identity are built once with this checkout's test fixture and kept
in ``--work``.  Every step runs in a fresh process, so nothing verified or
cached in one step helps the next.  Each step keeps mirror content between
calls, as the watcher daemon does, when the measured ``offline_sync.py`` has
that switch.  The mirror is made-up data (``MirrorFixture`` in
``tests/test_watcher_mirror_load.py``).
"""

import argparse
import json
import os
import resource
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STEPS = ("first_status", "idle_poll", "sync_nothing_new", "sync_five_new",
         "full_validation_of_a_copy")
NEW_RECORDS = 5


def build(work, megabytes):
    """Generate the mirror templates and the host's answers once."""
    sys.path.insert(0, str(ROOT))
    from tests.test_watcher_mirror_load import (  # noqa: E402
        MirrorFixture, ProjectorRemote, SERVER_URL)
    import sync_protocol as protocol  # noqa: E402

    meta_path = work / "meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        if meta.get("megabytes") == megabytes:
            return meta
        shutil.rmtree(str(work))
    work.mkdir(parents=True, exist_ok=True)
    started = time.time()
    fixture = MirrorFixture.sized(megabytes)
    head = fixture.head_seq()
    older = head - NEW_RECORDS
    for name, upto in (("head", head), ("older", older)):
        engine = fixture.engine(work / ("template-%s" % name))
        engine.install_snapshot(fixture.snapshot(upto))
    remote = ProjectorRemote(fixture)
    answers = work / "answers"
    answers.mkdir(exist_ok=True)
    for start in (head, older):
        (answers / ("%d.json" % start)).write_bytes(
            protocol.canonical_json_bytes(remote.answer(start)))
    mirror = next((work / "template-head").rglob("snapshot.json"))
    meta = {
        "megabytes": megabytes, "events": head, "older": older,
        "mirror_bytes": mirror.stat().st_size,
        "server_url": SERVER_URL, "scope": fixture.scope,
        "visibility": fixture.visibility,
        "capabilities": fixture.capabilities,
        "build_seconds": round(time.time() - started, 1),
    }
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return meta


def run_step(step, source, work):
    """One measurement in this (fresh) process."""
    sys.path.insert(0, str(source))
    import offline_sync as offline  # noqa: E402
    import sync_protocol as protocol  # noqa: E402

    meta = json.loads((work / "meta.json").read_text())
    template = "older" if step == "sync_five_new" else "head"
    storage = work / ("run-" + step)
    if storage.exists():
        shutil.rmtree(str(storage))
    shutil.copytree(str(work / ("template-" + template)), str(storage))

    class Remote:
        def __init__(self):
            self.answers = {}
            for path in (work / "answers").glob("*.json"):
                self.answers[int(path.stem)] = json.loads(path.read_bytes())

        def pull(self, *, cursor, visibility_fingerprint, limit,
                 resources=None):
            return self.answers[cursor["event_seq"]]

    opened = []

    def audit(event, args):
        if event == "open" and args:
            opened.append(str(args[0]))

    retain = getattr(offline, "retain_verified_mirror_content", None)
    if retain is not None:
        retain(True)
    engine = offline.OfflineProjectSync(
        storage, meta["server_url"], meta["scope"], "client_bench",
        "device_bench", visibility_fingerprint=meta["visibility"],
        projection_capabilities=meta["capabilities"])
    remote = Remote() if step.startswith("sync") else None
    if step != "first_status":
        engine.status()  # the steady state: this process verified it once
    mirror = str(engine.mirror_path)
    sys.addaudithook(audit)
    before = os.stat(mirror)
    cpu, wall = time.process_time(), time.perf_counter()
    if step in ("first_status", "idle_poll"):
        engine.status()
        result = "ok"
    elif step == "full_validation_of_a_copy":
        # What the 0.5.16 hook did up to three times after each sync.
        snapshot = protocol.validate_snapshot(
            engine.local_snapshot(), expected_scope=meta["scope"],
            expected_visibility=meta["visibility"])
        protocol.validate_projection_for_capabilities(
            snapshot["projection"], meta["scope"], meta["capabilities"])
        protocol.canonical_json_bytes(snapshot)
        result = "ok"
    else:
        result = engine.synchronize(remote)["status"]
    cpu, wall = time.process_time() - cpu, time.perf_counter() - wall
    after = os.stat(mirror)
    shutil.rmtree(str(storage))
    return {
        "step": step, "result": result,
        "cpu_seconds": round(cpu, 3), "wall_seconds": round(wall, 3),
        "peak_rss_mb": round(resource.getrusage(
            resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1),
        "mirror_opened": mirror in opened,
        "mirror_rewritten": (before.st_ino, before.st_mtime_ns) !=
                            (after.st_ino, after.st_mtime_ns),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--mb", type=float, default=50.0)
    parser.add_argument("--work", required=True)
    parser.add_argument("--source", default=str(ROOT))
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--step", choices=STEPS)
    options = parser.parse_args()
    work = Path(options.work).absolute()
    source = Path(options.source).absolute()
    if options.step:
        print(json.dumps(run_step(options.step, source, work)))
        return
    meta = build(work, options.mb)
    print(json.dumps({"mirror": meta, "source": str(source)}, sort_keys=True))
    for step in STEPS:
        for _ in range(options.repeat):
            done = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--work",
                 str(work), "--source", str(source), "--step", step],
                capture_output=True, text=True, check=True)
            print(done.stdout.strip(), flush=True)


if __name__ == "__main__":
    main()
