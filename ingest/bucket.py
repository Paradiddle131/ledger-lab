"""The lab's landing bucket: where the fetch kit lands files at the root, under a lock.

Refuses any bucket but the lab's own. A killed landing leaves its lock behind on purpose.
"""

import contextlib
import importlib.util
import logging
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fsspec import AbstractFileSystem

SCHEME = "gs://"
LOCK = ".landing.lock"
PROJECT_SEAM = Path(__file__).resolve().parent.parent / "platform" / "gcp_project.py"
# Set and not blank: only behind the proxy does the environment hand gcloud its token.
INJECTED_VARIABLE = "CLOUDSDK_AUTH_ACCESS_TOKEN"
HELD = (
    f"another landing or load holds the lock object {LOCK} at the landing bucket's root, or a"
    " killed one left it: once none runs and the landed files are checked, delete it by hand"
    f" (`gcloud storage rm gs://<lab project>-landing/{LOCK}`)"
)


class BucketError(Exception):
    """The landing bucket refused a call or is not the lab's."""


def is_bucket(landing: str) -> bool:
    if landing.startswith(SCHEME):
        return True
    if "://" in landing:
        raise BucketError(f"a landing is a local folder or {SCHEME}<lab project>-landing")
    return False


def lab_project(env: Mapping[str, str]) -> str:
    spec = importlib.util.spec_from_file_location("gcp_project", PROJECT_SEAM)
    if spec is None or spec.loader is None:
        raise BucketError(f"cannot load {PROJECT_SEAM.name}")
    seam = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seam)
    try:
        return seam.lab_project(env)
    except seam.NoLabProjectError as error:
        raise BucketError(f"a bucket landing needs the lab's own project: {error}") from None


def bucket_name(landing: str, env: Mapping[str, str]) -> str:
    """The bucket a `gs://` landing names, refused unless it is the lab's landing bucket."""
    name = landing.removeprefix(SCHEME).removesuffix("/")
    if "/" in name:
        raise BucketError("a bucket landing is the bucket's root, never a folder inside it")
    if name != f"{lab_project(env)}-landing":
        raise BucketError(
            "a bucket landing must be the lab's landing bucket, gs://<project>-landing"
        )
    return name


def credential(env: Mapping[str, str]) -> str:
    """The token method: the proxy's credential, else application default credentials."""
    return "anon" if env.get(INJECTED_VARIABLE, "").strip() else "google_default"


def cloud_storage(env: Mapping[str, str] = os.environ) -> AbstractFileSystem:
    """gcsfs's client through the proxy, with its logger silenced."""
    from gcsfs.core import GCSFileSystem

    log = logging.getLogger("gcsfs")
    log.addHandler(logging.NullHandler())
    log.propagate = False
    try:
        return GCSFileSystem(
            token=credential(env),
            access="read_write",  # objects only: no bucket IAM or ACL change is ever made
            consistency="md5",
            session_kwargs={"trust_env": True},
            skip_instance_cache=True,
            use_listings_cache=False,
        )
    except Exception as error:  # off the proxy, no application default credentials found
        why = type(error).__name__
        raise BucketError(f"cannot make the Cloud Storage client ({why})") from None


class Bucket:
    def __init__(self, fs: AbstractFileSystem, root: str) -> None:
        self.fs = fs
        self.root = root
        self.left_behind: list[str] = []

    @classmethod
    def of_landing(cls, landing: str, env: Mapping[str, str]) -> "Bucket":
        root = bucket_name(landing, env)
        return cls(cloud_storage(), root)

    def __str__(self) -> str:
        return "the landing bucket"

    def _at(self, name: str) -> str:
        return f"{self.root}/{name}"

    def _call(self, doing: str, name: str, call: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return call(*args, **kwargs)
        except Exception as error:
            raise BucketError(f"cannot {doing} {name} ({type(error).__name__})") from None

    def names(self) -> set[str]:
        listed = self._call("list", "the objects", self.fs.ls, self.root, False)
        return {str(path).rsplit("/", 1)[-1] for path in listed}

    def exists(self, name: str) -> bool:
        return name in self.names()

    def read(self, name: str) -> bytes:
        return self._call("read", name, self.fs.cat_file, self._at(name))

    def _copy(self, source: str, target: str) -> None:
        self._call(f"copy {source} to", target, self.fs.cp_file, self._at(source), self._at(target))

    def _remove(self, name: str) -> None:
        self._call("delete", name, self.fs.rm_file, self._at(name))

    def _discard(self, name: str) -> None:
        try:
            self.fs.rm_file(self._at(name))
        except FileNotFoundError:
            pass
        except Exception as error:
            raise BucketError(f"cannot delete {name} ({type(error).__name__})") from None

    def lock(self) -> None:
        """Creates the lock object if none exists."""
        try:
            self.fs.pipe_file(self._at(LOCK), b"", mode="create")
        except FileExistsError:
            raise BucketError(HELD) from None
        except Exception as error:
            raise BucketError(f"cannot create the lock {LOCK} ({type(error).__name__})") from None

    def unlock(self) -> None:
        self._remove(LOCK)

    def land_all(self, files: Mapping[str, bytes]) -> list[str]:
        self.lock()
        self.left_behind = []
        partials: dict[str, str] = {}
        aside: dict[str, str] = {}
        existed: set[str] = set()  # the names that held an object
        touched = False  # whether any name may have changed
        done = False  # every new file placed, or every old one put back
        try:
            listed = self.names()
            for name in files:
                for hidden in sorted(listed):
                    if hidden.startswith(f".{name}.new."):
                        self._discard(hidden)  # an interrupted landing's upload, never placed
                    elif hidden.startswith(f".{name}.old."):
                        self.left_behind.append(hidden)
            for name, data in files.items():
                partials[name] = f".{name}.new.{uuid.uuid4().hex}"
                self._call(
                    "upload", partials[name], self.fs.pipe_file, self._at(partials[name]), data
                )
            existed = {name for name in files if name in listed}
            touched = True
            for name in files:
                if name in existed:
                    old = f".{name}.old.{uuid.uuid4().hex}"
                    self._copy(name, old)
                    aside[name] = old
                    self._remove(name)
            for name, partial in partials.items():
                self._copy(partial, name)
            done = True
        except BaseException as error:
            restored: list[str] = []
            try:
                for name in files if touched else ():
                    if name not in existed or name in aside:  # what is there now is new
                        self._discard(name)
                for name, old in aside.items():
                    self._copy(old, name)
                    restored.append(name)
                done = True
            except BucketError:
                why = str(error) if isinstance(error, BucketError) else type(error).__name__
                kept = ", ".join(old for name, old in aside.items() if name not in restored)
                raise BucketError(
                    f"{why}, nor put back what it replaced, kept as {kept}; the lock {LOCK} stays"
                    " until they are checked"
                ) from None
            raise
        finally:
            for partial in partials.values():
                with contextlib.suppress(BucketError):
                    self._discard(partial)
            if done:
                # An old object's copy goes only now: until here it may be the only copy.
                for old in aside.values():
                    self._discard(old)
                self.unlock()
        return list(files)
