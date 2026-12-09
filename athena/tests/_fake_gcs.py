"""In-memory Cloud Storage fake enforcing blob generations, metagenerations, MD5/size
preconditions, chunked rewrites, and resumable upload sessions."""

from __future__ import annotations

import base64
import hashlib
import itertools
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from google.api_core.exceptions import NotFound, PreconditionFailed

__all__ = ["FakeBucket", "FakeBlob", "StoredObject"]


@dataclass
class StoredObject:
    data: bytes
    generation: int
    content_type: Optional[str] = None
    content_disposition: Optional[str] = None
    time_created: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc))
    # GCS metageneration (starts at 1, +1 per patch); keep LAST for positional init.
    metageneration: int = 1

    @property
    def md5_hash(self) -> str:
        return base64.b64encode(hashlib.md5(self.data, usedforsecurity=False).digest()).decode()

    @property
    def crc32c(self) -> str:
        # Uses crc32 as a stable placeholder checksum (tests compare equality, never recompute).
        return base64.b64encode(
            zlib.crc32(self.data).to_bytes(4, "big")).decode()


@dataclass
class _Rewrite:
    source: str
    source_generation: int
    done: int


@dataclass
class FakeBucket:
    """In-memory storage.bucket() stand-in."""

    name: str = "fake-bucket"
    rewrite_chunk: int = 64 * 1024 * 1024
    objects: dict[str, StoredObject] = field(default_factory=dict)
    # Hook invoked at start of each rewrite(dest, source) to inject concurrent races.
    rewrite_hooks: list[Callable[[str, str], None]] = field(default_factory=list)
    sessions: dict[str, dict] = field(default_factory=dict)
    _generations: itertools.count = field(
        default_factory=lambda: itertools.count(1_000_001))
    _rewrites: dict[str, _Rewrite] = field(default_factory=dict)
    _tokens: itertools.count = field(default_factory=lambda: itertools.count(1))

    def put(self, name: str, data: bytes, *, content_type: Optional[str] = None,
            content_disposition: Optional[str] = None,
            time_created: Optional[datetime] = None) -> StoredObject:
        obj = StoredObject(data, next(self._generations), content_type,
                           content_disposition)
        if time_created is not None:
            obj.time_created = time_created
        self.objects[name] = obj
        return obj

    def remove(self, name: str) -> None:
        self.objects.pop(name, None)

    def complete_session(self, url: str, data: bytes) -> StoredObject:
        """Simulate a resumable PUT upload enforcing size, MD5, generation match, and single use."""
        session = self.sessions[url]
        if session.get("completed"):
            raise AssertionError("the service refuses a completed session")
        if session["size"] is not None and len(data) != session["size"]:
            raise AssertionError("the service refuses bytes beyond size=")
        declared = session.get("md5_hash")
        if declared is not None:
            actual = base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode()
            if actual != declared:
                raise AssertionError(
                    "the service refuses bytes whose MD5 is not the declared one")
        self._check_generation(session["name"], session["if_generation_match"])
        session["completed"] = True
        return self.put(session["name"], data,
                        content_type=session["content_type"])

    def blob(self, name: str) -> "FakeBlob":
        return FakeBlob(self, name)

    def _check_generation(self, name: str, if_generation_match) -> None:
        if if_generation_match is None:
            return
        current = self.objects.get(name)
        live = current.generation if current is not None else 0
        if int(if_generation_match) != live:
            raise PreconditionFailed(f"412 conditionNotMet: {name}")

    def _check_metageneration(self, name: str, if_metageneration_match) -> None:
        if if_metageneration_match is None:
            return
        current = self.objects.get(name)
        if current is None or int(if_metageneration_match) != current.metageneration:
            raise PreconditionFailed(f"412 conditionNotMet: {name}")


class FakeBlob:
    def __init__(self, bucket: FakeBucket, name: str):
        self.bucket = bucket
        self.name = name
        self.size: Optional[int] = None
        self.generation: Optional[int] = None
        self.metageneration: Optional[int] = None
        self.md5_hash: Optional[str] = None
        self.crc32c: Optional[str] = None
        self.content_type: Optional[str] = None
        self.content_disposition: Optional[str] = None
        self.time_created: Optional[datetime] = None

    def _load(self, obj: StoredObject) -> None:
        self.size = len(obj.data)
        self.generation = obj.generation
        self.metageneration = obj.metageneration
        self.md5_hash = obj.md5_hash
        self.crc32c = obj.crc32c
        self.content_type = obj.content_type
        self.content_disposition = obj.content_disposition
        self.time_created = obj.time_created

    def _live(self) -> StoredObject:
        obj = self.bucket.objects.get(self.name)
        if obj is None:
            raise NotFound(f"404 No such object: {self.name}")
        return obj

    def reload(self, client=None, **_kwargs) -> None:
        self._load(self._live())

    def exists(self, client=None, **_kwargs) -> bool:
        return self.name in self.bucket.objects

    def download_as_bytes(self, client=None, start=None, end=None,
                          if_generation_match=None, **_kwargs) -> bytes:
        self._live()
        self.bucket._check_generation(self.name, if_generation_match)
        data = self._live().data
        begin = start or 0
        stop = len(data) if end is None else end + 1   # end is inclusive
        return data[begin:stop]

    def upload_from_file(self, file_obj, rewind=False, size=None,
                         content_type=None, client=None, predefined_acl=None,
                         if_generation_match=None, **_kwargs) -> None:
        self.bucket._check_generation(self.name, if_generation_match)
        if rewind:
            file_obj.seek(0)
        if size is None:
            if file_obj.tell() != 0:
                raise ValueError("Stream must be at beginning.")
            chunk_size = getattr(self, "chunk_size", None) or (4 * 1024 * 1024)
            parts: list[bytes] = []
            while True:
                start_byte = file_obj.tell()
                piece = file_obj.read(chunk_size)
                end_byte = file_obj.tell() - 1
                if end_byte - start_byte + 1 != len(piece):
                    raise ValueError("Stream tell() disagreed with bytes read.")
                if piece:
                    parts.append(piece)
                if len(piece) < chunk_size:
                    break
            data = b"".join(parts)
        else:
            data = file_obj.read(size)
        obj = self.bucket.put(
            self.name, data, content_type=content_type or self.content_type,
            content_disposition=self.content_disposition)
        self._load(obj)

    def upload_from_string(self, data, content_type="text/plain", client=None,
                           predefined_acl=None, if_generation_match=None,
                           **_kwargs) -> None:
        self.bucket._check_generation(self.name, if_generation_match)
        if isinstance(data, str):
            data = data.encode("utf-8")
        obj = self.bucket.put(
            self.name, bytes(data), content_type=content_type,
            content_disposition=self.content_disposition)
        self._load(obj)

    def rewrite(self, source: "FakeBlob", token=None, client=None,
                if_generation_match=None, **_kwargs):
        for hook in list(self.bucket.rewrite_hooks):
            hook(self.name, source.name)
        # Re-evaluate preconditions on every rewrite continuation.
        self.bucket._check_generation(self.name, if_generation_match)
        if token is None:
            src = source.bucket.objects.get(source.name)
            if src is None:
                raise NotFound(f"404 No such object: {source.name}")
            token = f"tok-{next(self.bucket._tokens)}"
            self.bucket._rewrites[token] = _Rewrite(source.name, src.generation, 0)
        state = self.bucket._rewrites[token]
        src = source.bucket.objects.get(state.source)
        if src is None or src.generation != state.source_generation:
            raise NotFound(f"404 No such object: {state.source}")
        total = len(src.data)
        state.done = min(total, state.done + self.bucket.rewrite_chunk)
        if state.done < total:
            return token, state.done, total
        del self.bucket._rewrites[token]
        obj = self.bucket.put(self.name, src.data,
                              content_type=src.content_type,
                              content_disposition=src.content_disposition)
        self._load(obj)
        return None, total, total

    def patch(self, client=None, if_generation_match=None,
              if_metageneration_match=None, **_kwargs) -> None:
        obj = self._live()
        self.bucket._check_generation(self.name, if_generation_match)
        self.bucket._check_metageneration(self.name, if_metageneration_match)
        obj.content_type = self.content_type
        obj.content_disposition = self.content_disposition
        obj.metageneration += 1
        self._load(obj)

    def delete(self, client=None, if_generation_match=None,
               if_metageneration_match=None, **_kwargs) -> None:
        self._live()
        self.bucket._check_generation(self.name, if_generation_match)
        self.bucket._check_metageneration(self.name, if_metageneration_match)
        del self.bucket.objects[self.name]

    def create_resumable_upload_session(
        self, content_type=None, size=None, origin=None, client=None,
        timeout=60, checksum="auto", predefined_acl=None,
        if_generation_match=None, **_kwargs,
    ) -> str:
        url = (f"https://storage.example/upload/{self.bucket.name}/"
               f"{self.name}?upload_id={len(self.bucket.sessions) + 1}")
        self.bucket.sessions[url] = {
            "name": self.name, "content_type": content_type, "size": size,
            "origin": origin, "if_generation_match": if_generation_match,
            "md5_hash": self.md5_hash,
        }
        return url
