"""POST /uploads storage of the MonkeyTester plugin API: a PNG or a validated, size-capped
baselines zip in a private directory, resolved by `upload:<id>` path params and deleted
after use or after UPLOAD_TTL_S. Split out of plugin_server.py, which re-exports every
name here (patch the MAX_* caps here, where they are read).

Standard library only.
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
import zipfile

import security
from plugin_actions import HttpError

UPLOAD_TTL_S = 60 * 60                    # an unused upload is deleted after an hour
MAX_UPLOAD_BYTES = 64 * 1024 * 1024       # POST /uploads body (a PNG or a zip)
MAX_LIVE_UPLOADS = 200                    # uploads on disk at once
MAX_ZIP_FILES = 1000                      # baselines per zip (MonkeyTester: MAX_SNAPSHOT_FILES)
MAX_ZIP_ENTRIES = 4000                    # files + directory entries
MAX_ZIP_MEMBER_BYTES = 8 * 1024 * 1024    # one baseline (MonkeyTester: MAX_SNAPSHOT_BYTES)
MAX_UNZIPPED_BYTES = 256 * 1024 * 1024    # all baselines of one upload, unpacked
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
UPLOAD_PNG_NAME = "upload.png"            # a PNG upload: <upload dir>/upload.png
UPLOAD_ZIP_DIR = "files"                  # a zip upload: unpacked under <upload dir>/files/


# ───────────────────────────── uploads ─────────────────────────────


class Uploads:
    """POST /uploads: a PNG (stored as <dir>/upload.png) or a baselines zip
    (validated, unpacked under <dir>/files/). Short-lived: an upload is deleted
    when a job that used it ends, and after UPLOAD_TTL_S otherwise.

    Hardening: the body is capped (MAX_UPLOAD_BYTES, else 413); a zip may hold
    only `snapshots/<android|ios>/<W>x<H>@<scale>x/<name>.png` files (and the
    directories leading to them) — any other entry, `..`, an absolute path,
    NUL, a backslash or a symlink entry refuses the whole upload (400); each
    file must be a PNG of at most MAX_ZIP_MEMBER_BYTES, the count and the
    unpacked total are capped (counted while inflating, not trusted from the
    headers); every target is re-checked with realpath + commonpath. The root
    is created 0700 and must be a real directory owned by this user."""

    def __init__(self, root: str | None = None):
        self.root = root or os.path.join(tempfile.gettempdir(), "mt-diff-uploads")
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        st = os.lstat(self.root)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f"upload dir {self.root} is not a real directory")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise RuntimeError(f"upload dir {self.root} belongs to another user; "
                               "set PLUGIN_UPLOAD_DIR to a directory of your own")
        self._lock = threading.Lock()

    def _prune(self) -> None:
        cutoff = time.time() - UPLOAD_TTL_S
        for name in os.listdir(self.root):
            if not security.is_upload_id(name):
                continue  # not ours: PLUGIN_UPLOAD_DIR may be a directory with other content
            p = os.path.join(self.root, name)
            try:
                if os.path.getmtime(p) < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass

    def live_count(self) -> int:
        return sum(1 for n in os.listdir(self.root) if security.is_upload_id(n))

    def _new_dir(self) -> tuple[str, str]:
        with self._lock:
            self._prune()
            if self.live_count() >= MAX_LIVE_UPLOADS:
                raise HttpError(429, "too_many_uploads",
                                f"{MAX_LIVE_UPLOADS} uploads are waiting to be used; "
                                "start jobs with them or wait for them to expire")
            uid = uuid.uuid4().hex[:12]
            dest = os.path.join(self.root, uid)
            os.makedirs(dest, mode=0o700)
        return uid, dest

    def store(self, data: bytes) -> tuple[str, str]:
        """Store a PNG or a baselines zip; the kind is sniffed from the bytes.
        Returns ("upload:<id>", host path)."""
        if data.startswith(PNG_MAGIC):
            return self.store_png(data)
        if data[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
            return self.store_zip(data)
        raise HttpError(400, "bad_request",
                        "upload must be a PNG (image/png) or a zip of snapshots/ (application/zip)")

    def store_png(self, data: bytes) -> tuple[str, str]:
        uid, dest = self._new_dir()
        target = os.path.join(dest, UPLOAD_PNG_NAME)
        try:
            with open(target, "xb") as out:
                out.write(data)
        except OSError:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        return "upload:" + uid, target

    def store_zip(self, data: bytes) -> tuple[str, str]:
        uid, dest = self._new_dir()
        files_dir = os.path.join(dest, UPLOAD_ZIP_DIR)
        os.makedirs(files_dir, mode=0o700)
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    raise HttpError(413, "too_large",
                                    f"zip has more than {MAX_ZIP_ENTRIES} entries")
                base = os.path.realpath(files_dir)
                files = [i for i in infos if not i.is_dir()]
                if len(files) > MAX_ZIP_FILES:
                    raise HttpError(413, "too_large",
                                    f"zip has more than {MAX_ZIP_FILES} baselines")
                # Validate every name before writing anything.
                for info in infos:
                    try:
                        security.check_zip_member(info.filename, info.is_dir(),
                                                  stat.S_ISLNK(info.external_attr >> 16))
                    except ValueError as e:
                        raise HttpError(400, "bad_request", str(e)) from None
                    target = os.path.realpath(os.path.join(files_dir, info.filename))
                    if os.path.commonpath([target, base]) != base:
                        raise HttpError(400, "bad_request",
                                        f"zip entry escapes the upload dir: {info.filename!r}")
                total = 0
                for info in files:
                    target = os.path.join(files_dir, info.filename)
                    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
                    size = 0
                    try:
                        out = open(target, "xb")
                    except FileExistsError:
                        raise HttpError(400, "bad_request",
                                        f"zip entry {info.filename!r} appears twice") from None
                    with zf.open(info) as src, out:
                        while True:
                            chunk = src.read(1 << 16)
                            if not chunk:
                                break
                            if size == 0 and not chunk.startswith(PNG_MAGIC):
                                raise HttpError(400, "bad_request",
                                                f"zip entry {info.filename!r} is not a PNG")
                            size += len(chunk)
                            total += len(chunk)
                            if size > MAX_ZIP_MEMBER_BYTES:
                                raise HttpError(413, "too_large",
                                                f"zip entry {info.filename!r} is larger than "
                                                f"{MAX_ZIP_MEMBER_BYTES} bytes")
                            if total > MAX_UNZIPPED_BYTES:
                                raise HttpError(413, "too_large",
                                                f"zip unpacks to more than "
                                                f"{MAX_UNZIPPED_BYTES} bytes")
                            out.write(chunk)
                    if size == 0:
                        raise HttpError(400, "bad_request",
                                        f"zip entry {info.filename!r} is empty")
        except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, NotImplementedError,
                RuntimeError, ValueError):
            shutil.rmtree(dest, ignore_errors=True)
            raise HttpError(400, "bad_request", "body is not a usable zip archive") from None
        except (HttpError, OSError):
            shutil.rmtree(dest, ignore_errors=True)
            raise
        return "upload:" + uid, files_dir

    def resolve(self, ref: str) -> str:
        """`upload:<id>` -> that upload's directory (400 if unknown/expired)."""
        uid = ref[len("upload:"):]
        if not security.is_upload_id(uid):
            raise HttpError(400, "bad_request", "bad upload reference (upload:<12 hex>)")
        p = os.path.join(self.root, uid)
        if not os.path.isdir(p) or os.path.islink(p):
            raise HttpError(400, "bad_request",
                            f"upload {ref!r} doesn't exist (expired, or already used by a job: "
                            "upload once per job)")
        try:
            # The TTL counts from the last use: a job may run up to MAX_TIMEOUT_MS (1 h),
            # and the prune of a later POST /uploads must not delete its files mid-job.
            os.utime(p)
        except OSError:
            pass
        return p

    def release(self, paths) -> None:
        """Delete upload dirs (as returned by resolve) once their job is done."""
        for p in paths or ():
            if (isinstance(p, str) and security.is_upload_id(os.path.basename(p))
                    and os.path.dirname(os.path.realpath(p)) == os.path.realpath(self.root)):
                shutil.rmtree(p, ignore_errors=True)
