"""Pure stdlib HTTPS client for the self-hosted Supernote Private Cloud Schedule API.

Imports neither Flask nor ``models/``. Refuses HTTP redirects so service-token
and Bearer credentials never cross origins and Cloudflare Access redirects fail
closed.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Optional

__all__ = [
    "MAX_BLOB_BYTES",
    "MAX_TITLE_LENGTH",
    "SupernoteApiError",
    "SupernoteClient",
    "decode_task_link_path",
]

MAX_TITLE_LENGTH = 255
MAX_BLOB_BYTES = 40 * 1024 * 1024
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_MAX_TASK_PAGES = 50
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})


class SupernoteApiError(Exception):
    """Fail-closed error carrying only a status code and machine reason token."""

    def __init__(self, reason: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(reason)
        self.reason = str(reason or "unknown")[:64]
        self.status_code = status_code


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject every 3xx redirect so credentials never forward across origins."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise SupernoteApiError("redirect_refused", status_code=int(code))


def decode_task_link_path(links_b64: Optional[str]) -> str:
    """Decode a Supernote Base64 ``ScheduleTaskLinkDTO`` and return its file path, or ``""``."""
    raw = str(links_b64 or "").strip()
    if not raw:
        return ""
    try:
        decoded = base64.b64decode(raw, validate=False).decode("utf-8")
        obj = json.loads(decoded)
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error):
        return ""
    if not isinstance(obj, dict):
        return ""
    return str(obj.get("filePath") or obj.get("path") or "").strip()


class SupernoteClient:
    """Minimal JSON client for ``allenporter/supernote`` ``/api/file/schedule/*``."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        cf_client_id: str = "",
        cf_client_secret: str = "",
        timeout: float = 15.0,
    ) -> None:
        cleaned_url = str(base_url or "").strip().rstrip("/")
        parsed = urllib.parse.urlparse(cleaned_url)
        host = (parsed.hostname or "").lower()
        if not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("SupernoteClient requires a valid base URL without credentials")
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and host in _LOCAL_HOSTS
        ):
            raise ValueError("SupernoteClient requires an https base URL")
        cleaned_key = str(api_key or "").strip()
        if not cleaned_key:
            raise ValueError("SupernoteClient requires an API key")

        self._base_url = cleaned_url
        self._api_key = cleaned_key
        self._cf_client_id = str(cf_client_id or "").strip()
        self._cf_client_secret = str(cf_client_secret or "").strip()
        self._timeout = float(timeout)
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _headers(self, *, has_body: bool) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        if self._cf_client_id:
            headers["CF-Access-Client-Id"] = self._cf_client_id
        if self._cf_client_secret:
            headers["CF-Access-Client-Secret"] = self._cf_client_secret
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        allow_404: bool = False,
    ) -> Optional[dict[str, Any]]:
        body_bytes: Optional[bytes] = None
        if payload is not None:
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}{path}",
            data=body_bytes,
            method=method,
            headers=self._headers(has_body=body_bytes is not None),
        )
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
        except SupernoteApiError:
            raise
        except urllib.error.HTTPError as exc:
            if allow_404 and exc.code == 404:
                return None
            raise SupernoteApiError(f"http_{exc.code}", status_code=int(exc.code)) from None
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError):
            raise SupernoteApiError("network_error", status_code=None) from None

        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            raise SupernoteApiError("invalid_json", status_code=None) from None
        if not isinstance(data, dict):
            raise SupernoteApiError("invalid_json", status_code=None)
        if data.get("success") is not True:
            code = str(data.get("errorCode") or "api_refused").strip()
            raise SupernoteApiError(code[:64] or "api_refused", status_code=200)
        return data

    def list_groups(self) -> list[dict[str, Any]]:
        """Return all non-deleted Supernote To-Do task lists."""
        resp = self._request_json("POST", "/api/file/schedule/group/all", {})
        items = (resp or {}).get("scheduleTaskGroup")
        if items is None:
            return []
        if not isinstance(items, list):
            raise SupernoteApiError("invalid_group_list", status_code=200)
        return [
            g for g in items
            if isinstance(g, dict) and g.get("isDeleted") != "Y"
        ]

    def create_group(self, title: str) -> str:
        """Create a Supernote To-Do task list and return its ``taskListId``."""
        cleaned = str(title or "").strip()[:MAX_TITLE_LENGTH]
        if not cleaned:
            raise ValueError("Group title must be non-empty")
        resp = self._request_json(
            "POST",
            "/api/file/schedule/group",
            {"title": cleaned},
        )
        group_id = str((resp or {}).get("taskListId") or "").strip()
        if not group_id:
            raise SupernoteApiError("missing_group_id", status_code=200)
        return group_id

    def update_group(self, task_list_id: str, title: str) -> None:
        """Rename a Supernote To-Do task list."""
        cleaned_id = str(task_list_id or "").strip()
        if not cleaned_id:
            raise ValueError("task_list_id must be non-empty")
        cleaned_title = str(title or "").strip()[:MAX_TITLE_LENGTH]
        if not cleaned_title:
            raise ValueError("Group title must be non-empty")
        self._request_json(
            "PUT",
            "/api/file/schedule/group",
            {
                "taskListId": cleaned_id,
                "title": cleaned_title,
                "lastModified": int(time.time() * 1000),
            },
        )

    def delete_group(self, task_list_id: str) -> bool:
        """Delete a Supernote To-Do task list; returns ``False`` if already absent (404)."""
        cleaned_id = str(task_list_id or "").strip()
        if not cleaned_id:
            raise ValueError("task_list_id must be non-empty")
        quoted = urllib.parse.quote(cleaned_id, safe="")
        resp = self._request_json(
            "DELETE",
            f"/api/file/schedule/group/{quoted}",
            allow_404=True,
        )
        return resp is not None

    def list_tasks(self) -> list[dict[str, Any]]:
        """Return every non-deleted Supernote To-Do task across all pages."""
        all_tasks: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        seen_tokens: set[str] = set()

        for _ in range(_MAX_TASK_PAGES):
            body: dict[str, Any] = {}
            if page_token:
                body["nextPageTokens"] = page_token
            resp = self._request_json("POST", "/api/file/schedule/task/all", body)
            items = (resp or {}).get("scheduleTask")
            if items is not None:
                if not isinstance(items, list):
                    raise SupernoteApiError("invalid_task_list", status_code=200)
                for item in items:
                    if isinstance(item, dict) and item.get("isDeleted") != "Y":
                        all_tasks.append(item)
            next_token = str((resp or {}).get("nextPageToken") or "").strip()
            if not next_token:
                return all_tasks
            if next_token in seen_tokens:
                raise SupernoteApiError("pagination_loop", status_code=200)
            seen_tokens.add(next_token)
            page_token = next_token

        raise SupernoteApiError("pagination_cap_exceeded", status_code=200)

    def create_task(
        self,
        *,
        title: str,
        task_list_id: Optional[str],
        detail: str = "",
        status: str = "needsAction",
        importance: Optional[str] = None,
        due_time: int = 0,
        completed_time: int = 0,
        last_modified: Optional[int] = None,
    ) -> str:
        """Create a Supernote To-Do task and return its ``taskId``."""
        payload: dict[str, Any] = {
            "title": str(title or "").strip()[:MAX_TITLE_LENGTH],
            "taskListId": task_list_id,
            "detail": str(detail or ""),
            "status": status,
            "importance": importance,
            "dueTime": int(due_time) if due_time and int(due_time) > 0 else None,
            "completedTime": (
                int(completed_time)
                if completed_time and int(completed_time) > 0
                else None
            ),
            "lastModified": (
                int(last_modified)
                if last_modified is not None
                else int(time.time() * 1000)
            ),
        }
        resp = self._request_json("POST", "/api/file/schedule/task", payload)
        task_id = str((resp or {}).get("taskId") or "").strip()
        if not task_id:
            raise SupernoteApiError("missing_task_id", status_code=200)
        return task_id

    def update_task(
        self,
        task_id: str,
        *,
        title: str,
        task_list_id: Optional[str],
        detail: str = "",
        status: str = "needsAction",
        importance: Optional[str] = None,
        due_time: int = 0,
        completed_time: int = 0,
        last_modified: Optional[int] = None,
    ) -> None:
        """Update a Supernote To-Do task while preserving any ``links`` deep-link.

        ``dueTime`` and ``completedTime`` are not in the server's nullable
        alias map, so integer ``0`` (never ``None``) clears them. ``links`` is
        deliberately omitted so tablet handwriting deep-links stay intact.
        """
        cleaned_id = str(task_id or "").strip()
        if not cleaned_id:
            raise ValueError("task_id must be non-empty")
        payload: dict[str, Any] = {
            "taskId": cleaned_id,
            "title": str(title or "").strip()[:MAX_TITLE_LENGTH],
            "taskListId": task_list_id,
            "detail": str(detail or ""),
            "status": status,
            "importance": importance,
            "dueTime": int(due_time) if due_time and int(due_time) > 0 else 0,
            "completedTime": (
                int(completed_time)
                if completed_time and int(completed_time) > 0
                else 0
            ),
            "lastModified": (
                int(last_modified)
                if last_modified is not None
                else int(time.time() * 1000)
            ),
        }
        self._request_json("PUT", "/api/file/schedule/task", payload)

    def delete_task(self, task_id: str) -> bool:
        """Delete a Supernote To-Do task; returns ``False`` if already absent (404)."""
        cleaned_id = str(task_id or "").strip()
        if not cleaned_id:
            raise ValueError("task_id must be non-empty")
        quoted = urllib.parse.quote(cleaned_id, safe="")
        resp = self._request_json(
            "DELETE",
            f"/api/file/schedule/task/{quoted}",
            allow_404=True,
        )
        return resp is not None

    # ── Signed OSS binary transfers (rebases onto self._base_url) ───────

    def _rebase_oss_url(
        self, signed_url: str, *, required_path: Optional[str] = None
    ) -> str:
        """Rebase a server-signed ``/api/oss/*`` URL onto ``self._base_url``.

        Behind a reverse proxy, the server may emit an internal ``http://``
        origin; rebasing keeps requests pinned to the configured HTTPS host
        and prevents SSRF or redirect rejections.
        """
        raw = str(signed_url or "").strip()
        if not raw:
            raise SupernoteApiError("missing_oss_url", status_code=200)
        parsed = urllib.parse.urlsplit(raw)
        path = parsed.path or ""
        if not path.startswith("/api/oss/") or ".." in path.split("/"):
            raise SupernoteApiError("invalid_oss_url", status_code=200)
        if required_path is not None and path != required_path:
            raise SupernoteApiError("invalid_oss_url", status_code=200)
        rebased = f"{self._base_url}{path}"
        if parsed.query:
            rebased = f"{rebased}?{parsed.query}"
        return rebased

    def _request_signed_bytes(
        self,
        signed_url: str,
        *,
        max_bytes: int = MAX_BLOB_BYTES,
    ) -> bytes:
        url = self._rebase_oss_url(signed_url)
        headers = self._headers(has_body=False)
        headers["Accept"] = "*/*"
        req = urllib.request.Request(url, method="GET", headers=headers)
        buf = bytearray()
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                while True:
                    chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    if len(buf) + len(chunk) > max_bytes:
                        raise SupernoteApiError("blob_too_large", status_code=200)
                    buf.extend(chunk)
        except SupernoteApiError:
            raise
        except urllib.error.HTTPError as exc:
            raise SupernoteApiError(
                f"http_{exc.code}", status_code=int(exc.code)
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise SupernoteApiError("network_error", status_code=None) from None
        return bytes(buf)

    def _upload_oss_multipart(
        self,
        signed_url: str,
        file_name: str,
        data: bytes,
    ) -> dict[str, Any]:
        url = self._rebase_oss_url(signed_url, required_path="/api/oss/upload")
        safe_name = (
            str(file_name or "file")
            .replace("\r", "")
            .replace("\n", "")
            .replace('"', "_")
            .replace("\\", "_")
        )
        boundary = f"athena-{uuid.uuid4().hex}"
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
        body = head + data + tail

        headers = self._headers(has_body=False)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
        except SupernoteApiError:
            raise
        except urllib.error.HTTPError as exc:
            raise SupernoteApiError(
                f"http_{exc.code}", status_code=int(exc.code)
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError):
            raise SupernoteApiError("network_error", status_code=None) from None

        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            raise SupernoteApiError("invalid_json", status_code=None) from None
        if not isinstance(parsed, dict) or parsed.get("success") is not True:
            code = (
                str(parsed.get("errorCode") or "upload_refused").strip()
                if isinstance(parsed, dict)
                else "invalid_json"
            )
            raise SupernoteApiError(code[:64] or "upload_refused", status_code=200)
        return parsed

    # ── VFS directory & file operations ─────────────────────────────────

    def list_directory(
        self, directory_id: int | str = 0, *, page_size: int = 200
    ) -> list[dict[str, Any]]:
        """List every file and folder inside *directory_id* across all pages."""
        dir_int = int(directory_id)
        size_int = max(1, min(int(page_size), 500))
        all_items: list[dict[str, Any]] = []
        for page_no in range(1, _MAX_TASK_PAGES + 1):
            resp = self._request_json(
                "POST",
                "/api/file/list/query",
                {
                    "directoryId": dir_int,
                    "pageNo": page_no,
                    "pageSize": size_int,
                },
            )
            items = (resp or {}).get("userFileVOList")
            if items is not None:
                if not isinstance(items, list):
                    raise SupernoteApiError("invalid_file_list", status_code=200)
                for item in items:
                    if isinstance(item, dict):
                        all_items.append(item)
            pages = int((resp or {}).get("pages") or 1)
            if page_no >= pages or not items:
                return all_items
        raise SupernoteApiError("pagination_cap_exceeded", status_code=200)

    def create_folder(self, parent_id: int | str, name: str) -> dict[str, Any]:
        """Create a folder inside *parent_id* and return its ``FolderVO`` dict."""
        cleaned = str(name or "").strip()[:MAX_TITLE_LENGTH]
        if not cleaned or "/" in cleaned or "\\" in cleaned:
            raise ValueError("Folder name must be a non-empty single segment")
        resp = self._request_json(
            "POST",
            "/api/file/folder/add",
            {"directoryId": int(parent_id), "fileName": cleaned},
        )
        folder_id = str((resp or {}).get("id") or "").strip()
        if not folder_id:
            raise SupernoteApiError("missing_folder_id", status_code=200)
        return {
            "id": folder_id,
            "directoryId": str((resp or {}).get("directoryId") or parent_id),
            "fileName": str((resp or {}).get("fileName") or cleaned),
        }

    def move_items(
        self,
        id_list: list[int | str],
        directory_id: int | str,
        go_directory_id: int | str,
    ) -> None:
        """Move VFS items from *directory_id* to *go_directory_id*."""
        ids = [int(i) for i in id_list]
        if not ids:
            return
        self._request_json(
            "POST",
            "/api/file/move",
            {
                "idList": ids,
                "directoryId": int(directory_id),
                "goDirectoryId": int(go_directory_id),
            },
        )

    def delete_items(
        self, id_list: list[int | str], directory_id: int | str
    ) -> None:
        """Delete VFS files or folders inside *directory_id*."""
        ids = [int(i) for i in id_list]
        if not ids:
            return
        self._request_json(
            "POST",
            "/api/file/delete",
            {"idList": ids, "directoryId": int(directory_id)},
        )

    def upload_bytes(
        self, directory_id: int | str, file_name: str, data: bytes
    ) -> str:
        """Upload or overwrite *file_name* in *directory_id* and return its MD5 hex."""
        cleaned = str(file_name or "").strip()[:MAX_TITLE_LENGTH]
        if not cleaned or "/" in cleaned or "\\" in cleaned:
            raise ValueError("file_name must be a non-empty single segment")
        if len(data) > MAX_BLOB_BYTES:
            raise ValueError("Upload exceeds MAX_BLOB_BYTES")
        md5_hex = hashlib.md5(data, usedforsecurity=False).hexdigest()
        size = len(data)
        dir_int = int(directory_id)

        apply_resp = self._request_json(
            "POST",
            "/api/file/upload/apply",
            {
                "directoryId": dir_int,
                "fileName": cleaned,
                "size": size,
                "md5": md5_hex,
            },
        )
        upload_url = str((apply_resp or {}).get("fullUploadUrl") or "").strip()
        inner_name = str((apply_resp or {}).get("innerName") or "").strip()
        if not upload_url or not inner_name:
            raise SupernoteApiError("missing_upload_ticket", status_code=200)

        self._upload_oss_multipart(upload_url, cleaned, data)

        self._request_json(
            "POST",
            "/api/file/upload/finish",
            {
                "directoryId": dir_int,
                "fileName": cleaned,
                "fileSize": size,
                "md5": md5_hex,
                "innerName": inner_name,
            },
        )
        return md5_hex

    def download_file_bytes(
        self, file_id: int | str, *, max_bytes: int = MAX_BLOB_BYTES
    ) -> bytes:
        """Download raw file bytes for *file_id* via a signed ``/api/oss/download`` URL."""
        resp = self._request_json(
            "POST",
            "/api/file/download/url",
            {"id": int(file_id)},
        )
        url = str((resp or {}).get("url") or "").strip()
        if not url:
            raise SupernoteApiError("missing_download_url", status_code=200)
        return self._request_signed_bytes(url, max_bytes=max_bytes)

    # ── Notebook OCR, metadata & PDF export ─────────────────────────────

    def get_processing_statuses(
        self, file_ids: list[int | str]
    ) -> dict[str, str]:
        """Return ``{file_id_str: status}`` (``PENDING``, ``PROCESSING``, ``COMPLETED``, ``FAILED``)."""
        ids = [str(int(fid)) for fid in file_ids if str(fid).strip()]
        if not ids:
            return {}
        resp = self._request_json(
            "POST",
            "/api/extended/file/processing/status",
            {"fileIds": ids},
        )
        raw_map = (resp or {}).get("statusMap")
        if not isinstance(raw_map, dict):
            return {}
        return {str(k): str(v) for k, v in raw_map.items()}

    def get_note_transcript(
        self, file_id: int | str
    ) -> Optional[dict[str, Any]]:
        """Fetch per-page OCR transcripts and title transcripts, or ``None`` if 404."""
        resp = self._request_json(
            "POST",
            "/api/extended/transcript",
            {"fileId": str(int(file_id))},
            allow_404=True,
        )
        if resp is None:
            return None
        pages = resp.get("pages")
        titles = resp.get("titles")
        return {
            "pages": pages if isinstance(pages, list) else [],
            "titles": titles if isinstance(titles, dict) else {},
        }

    def get_note_metadata(
        self, file_id: int | str
    ) -> Optional[dict[str, Any]]:
        """Fetch notebook heading/page metadata, or ``None`` if 404."""
        return self._request_json(
            "POST",
            "/api/extended/file/note/metadata",
            {"fileId": str(int(file_id))},
            allow_404=True,
        )

    def export_note_pdf(
        self, file_id: int | str, *, max_bytes: int = MAX_BLOB_BYTES
    ) -> bytes:
        """Render a ``.note`` file to PDF on the server and return the PDF bytes."""
        resp = self._request_json(
            "POST",
            "/api/file/note/to/pdf",
            {"id": int(file_id)},
        )
        url = str((resp or {}).get("url") or "").strip()
        if not url:
            raise SupernoteApiError("missing_pdf_url", status_code=200)
        return self._request_signed_bytes(url, max_bytes=max_bytes)
