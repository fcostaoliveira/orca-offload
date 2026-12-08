"""Bounded worker synchronization before removing an Offload fixture.

An item receipt is not a worker-exit receipt. Hold worker locks through rmtree
so a delayed coalesced worker cannot start writing while files disappear.
Never run a worker, approve a checkpoint, abandon work, or touch another home.
"""
from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time


def _local_directory(root, *parts):
    if root.is_symlink():
        return None
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink() or not current.is_dir():
            return None
    return current


def _read_receipt(file):
    try:
        with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError(f"Expected a regular fixture receipt: {file}")
            data = source.read(8193)
    except FileNotFoundError:
        return None
    if len(data) > 8192:
        raise ValueError(f"Oversized fixture worker receipt: {file}")
    return json.loads(data)


def _diagnostics(root, pending):
    lines = [f"Retained fixture: {root}", *pending[:20]]
    batches = _local_directory(root, "client-home", ".orca-offload", "batches")
    if batches:
        for batch in sorted(batches.iterdir())[:20]:
            if batch.is_symlink() or not batch.is_dir():
                continue
            for name in ("worker-request.json", "worker-claimed.json", "worker.log"):
                file = batch / name
                if file.is_symlink():
                    continue
                try:
                    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
                        metadata = os.fstat(source.fileno())
                        if not stat.S_ISREG(metadata.st_mode):
                            lines.append(f"{batch.name}/{name}: not a regular file")
                            continue
                        if name == "worker.log":
                            source.seek(max(0, metadata.st_size - 1024))
                        data = source.read(1024)
                    lines.append(f"{batch.name}/{name}: {data!r}")
                except OSError as error:
                    lines.append(f"{batch.name}/{name}: {error!r}")
    return "\n".join(lines)[:8192]


@contextmanager
def settled_fixture_workers(root, timeout=10):
    root = Path(root)
    deadline = time.monotonic() + timeout
    while True:
        pending = []
        with ExitStack() as held:
            state = _local_directory(root, "client-home", ".orca-offload")
            batches = _local_directory(root, "client-home", ".orca-offload", "batches")
            native = (root / "native-helper").exists()
            targets = []
            if native and batches:
                targets = [(batch, batch / "worker.lock") for batch in sorted(batches.iterdir())
                           if not batch.is_symlink() and batch.is_dir()]
            elif not native and state:
                # The historical Python reference uses a single source lock.
                targets = [(state, state / "worker.lock")]
            for directory, lock_path in targets:
                descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                holder = held.enter_context(os.fdopen(descriptor, "a"))
                try:
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pending.append(f"Worker still holds {lock_path}")
                    continue
                if native and not (directory / "abandoned.json").exists():
                    requested = _read_receipt(directory / "worker-request.json")
                    claimed = _read_receipt(directory / "worker-claimed.json")
                    if requested is not None and (claimed is None or requested["id"] != claimed["id"]):
                        # The accepted detached child may not have acquired its
                        # worker lock yet. Release ours and let it claim the pass.
                        pending.append(f"Detached request not yet claimed in {directory}")
                # A matching unfinished claim with a free lock can represent an
                # intentional crash fixture or a failed/abandoned pass. It must
                # not be replayed just to make a cleanup receipt say finished.
            if not pending:
                yield
                return
        if time.monotonic() >= deadline:
            raise AssertionError(f"Fixture workers did not settle within {timeout}s.\n"
                                 + _diagnostics(root, pending))
        time.sleep(min(.02, max(0, deadline - time.monotonic())))


def cleanup_fixture(root, timeout=10):
    # Do not use a TemporaryDirectory finalizer here: unittest runs subsequent
    # cleanups even after a synchronization failure. A busy fixture must remain
    # intact for diagnosis rather than being removed underneath its worker.
    with settled_fixture_workers(root, timeout=timeout):
        root = Path(root)
        # Retire the absolute paths atomically before unlinking lock files. A
        # not-yet-started duplicate child otherwise could recreate worker.lock
        # on a new inode while rmtree is removing the rest of the batch.
        retired = Path(tempfile.mkdtemp(prefix=root.name + " cleanup ", dir=root.parent))
        try:
            root.rename(retired)
        except OSError:
            retired.rmdir()
            raise
        shutil.rmtree(retired)
