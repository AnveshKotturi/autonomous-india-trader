"""Persistent file-flag kill switch.

Safety direction: when in doubt, report engaged. The flag is cleared only by `owner_clear`.
The owner can also engage it by hand (`touch KILL`); any entry at the path counts, whatever
its type or content.
"""

import contextlib
import os
import stat
import tempfile
from pathlib import Path

MAX_REASON_CHARS = 500
_ENGAGED = "engaged"


def _read_bytes(path: Path, limit: int) -> bytes:
    with path.open("rb") as f:
        return f.read(limit)


class KillSwitch:
    def __init__(self, flag_path: Path):
        self.flag = Path(flag_path)

    def engage(self, reason: str) -> None:
        """Write the flag atomically. If already engaged, keep the first reason (later ones
        are ignored, never raise). Two racing first-engagers may pick either reason; the
        flag is engaged either way."""
        if self.is_engaged():
            return
        self.flag.parent.mkdir(parents=True, exist_ok=True)
        data = str(reason)[:MAX_REASON_CHARS].encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=self.flag.parent, prefix=f".{self.flag.name}.", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.flag)  # atomic on the same filesystem
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)  # never leave a half-written temp file behind
            raise

    def is_engaged(self) -> bool:
        """True if anything exists at the path (file, dir, broken link) or it cannot be checked."""
        try:
            os.lstat(self.flag)
        except FileNotFoundError:
            # Genuinely absent, unless an ancestor is a non-directory (Windows reports that
            # as "not found" too): then the flag can never be written or read, so fail closed.
            return any(p.exists() and not p.is_dir() for p in self.flag.parents)
        except (OSError, ValueError):
            return True  # cannot tell: fail closed
        return True

    def reason(self) -> str | None:
        """None if not engaged; otherwise the stripped, length-capped reason. Never raises."""
        try:
            if not self.is_engaged():
                return None
            if not stat.S_ISREG(os.lstat(self.flag).st_mode):
                return _ENGAGED
            raw = _read_bytes(self.flag, MAX_REASON_CHARS * 4 + 1)
            text = raw.decode("utf-8").strip()[:MAX_REASON_CHARS].strip()
            return text or _ENGAGED
        except Exception:  # noqa: BLE001  (unreadable/undecodable/anything: still engaged)
            return _ENGAGED

    def owner_clear(self) -> None:
        self.flag.unlink(missing_ok=True)
