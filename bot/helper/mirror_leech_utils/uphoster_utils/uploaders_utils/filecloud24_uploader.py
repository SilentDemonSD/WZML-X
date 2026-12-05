from asyncio import TimeoutError as AsyncTimeoutError
from asyncio import sleep
from logging import getLogger
from os import path as ospath
from os import walk as oswalk

from aiofiles import open as aiopen
from aiofiles.os import path as aiopath
from aiohttp import ClientError, ClientSession, ClientTimeout

from bot.helper.ext_utils.bot_utils import sync_to_async
from bot.helper.ext_utils.status_utils import get_readable_file_size
from bot.helper.ext_utils.telegraph_helper import telegraph

from ..base import BaseUpload

LOGGER = getLogger(__name__)

MAX_BUSY_WAIT = 1800
MAX_RATE_WAIT = 300
NETWORK_RETRIES = 3
SEND_STEP = 1024 * 1024


class FileCloud24Upload(BaseUpload):
    SERVICE_NAME = "FileCloud24"
    BASE_URL = "https://filecloud24.cc"

    def __init__(self, listener, path, folder_name=""):
        super().__init__(listener, path, folder_name)
        self._session = None
        self._limits = {}
        self._folder = None
        self._done_bytes = 0
        self._chunk_sent = 0

    def _resolve_token(self):
        return ""

    @property
    def processed_bytes(self):
        return self._done_bytes + self._chunk_sent

    @property
    def speed(self):
        try:
            return self.processed_bytes / self.total_time
        except ZeroDivisionError:
            return 0

    def _check_cancelled(self):
        if self.listener.is_cancelled:
            raise Exception("FileCloud24 upload has been cancelled!")

    def _chunk_body(self, chunk):
        async def sender():
            view = memoryview(chunk)
            for start in range(0, len(view), SEND_STEP):
                piece = view[start : start + SEND_STEP]
                yield bytes(piece)
                self._chunk_sent += len(piece)

        return sender()

    async def _request(self, method, path, json=None, chunk=None, headers=None):
        headers = dict(headers or {})
        headers.setdefault("Accept", "application/json")
        network_tries = 0
        busy_waited = 0
        while True:
            self._check_cancelled()
            data = None
            if chunk is not None:
                self._chunk_sent = 0
                data = self._chunk_body(chunk)
                headers["Content-Type"] = "application/octet-stream"
                headers["Content-Length"] = str(len(chunk))
            try:
                async with self._session.request(
                    method,
                    f"{self.BASE_URL}{path}",
                    json=json,
                    data=data,
                    headers=headers,
                ) as resp:
                    try:
                        body = await resp.json(content_type=None)
                    except Exception:
                        body = {"detail": (await resp.text())[:300]}
                    if 200 <= resp.status < 300:
                        return body if isinstance(body, dict) else {}
                    detail = (
                        body.get("detail") if isinstance(body, dict) else None
                    ) or f"HTTP {resp.status}"
                    try:
                        retry_after = int(resp.headers.get("Retry-After") or 0)
                    except ValueError:
                        retry_after = 0
                    busy = isinstance(body, dict) and body.get("busy") is True
            except (ClientError, AsyncTimeoutError) as err:
                if network_tries >= NETWORK_RETRIES:
                    raise Exception(f"FileCloud24 network error: {err}") from err
                await sleep(2**network_tries)
                network_tries += 1
                continue

            if busy or resp.status == 503:
                wait = retry_after or 5
                if busy_waited + wait > MAX_BUSY_WAIT:
                    raise Exception(
                        f"FileCloud24 stayed busy for {busy_waited}s: {detail}"
                    )
                LOGGER.info(f"FileCloud24 busy, retrying in {wait}s")
                await sleep(wait)
                busy_waited += wait
                continue
            if resp.status == 429 and 0 < retry_after <= MAX_RATE_WAIT:
                LOGGER.info(f"FileCloud24 rate limited, retrying in {retry_after}s")
                await sleep(retry_after)
                continue
            if resp.status >= 500 and network_tries < NETWORK_RETRIES:
                await sleep(2**network_tries)
                network_tries += 1
                continue
            raise Exception(f"FileCloud24 error ({resp.status}): {detail}")

    async def _load_limits(self):
        try:
            async with self._session.get(f"{self.BASE_URL}/api/config") as resp:
                if resp.status == 200:
                    self._limits = await resp.json(content_type=None) or {}
        except Exception as err:
            LOGGER.warning(f"FileCloud24 limits unavailable: {err}")

    def _check_size(self, size, key, what):
        limit = self._limits.get(key) or 0
        if limit and size > limit:
            raise ValueError(
                f"{what} is {get_readable_file_size(size)}, but FileCloud24 "
                f"allows up to {get_readable_file_size(limit)}."
            )

    async def _abort(self, upload_id, token):
        try:
            async with self._session.delete(
                f"{self.BASE_URL}/api/v2/uploads/{upload_id}",
                headers={"X-Upload-Token": token},
            ):
                pass
        except Exception as err:
            LOGGER.warning(f"FileCloud24 abort failed for {upload_id}: {err}")

    async def _upload_file(self, file_path, folder_path=None):
        size = await aiopath.getsize(file_path)
        self._check_size(size, "max_upload_size", ospath.basename(file_path))

        body = {"filename": ospath.basename(file_path), "size_bytes": size}
        headers = {}
        if self._folder:
            body["folder_id"] = self._folder["id"]
            body["folder_path"] = folder_path
            headers = {"X-Folder-Token": self._folder["token"], "X-Cloud-Request": "1"}
        start = await self._request("POST", "/api/v2/uploads", json=body, headers=headers)

        upload_id = start["upload_id"]
        token_header = {"X-Upload-Token": start["upload_token"]}
        chunk_size = int(start["chunk_size"])
        chunk_count = int(start["chunk_count"])
        try:
            async with aiopen(file_path, "rb") as f:
                for index in range(chunk_count):
                    chunk = await f.read(chunk_size)
                    await self._request(
                        "PUT",
                        f"/api/v2/uploads/{upload_id}/chunks/{index}",
                        chunk=chunk,
                        headers=token_header,
                    )
                    self._done_bytes += len(chunk)
                    self._chunk_sent = 0
            return await self._request(
                "POST", f"/api/v2/uploads/{upload_id}/complete", headers=token_header
            )
        except BaseException:
            self._chunk_sent = 0
            await self._abort(upload_id, start["upload_token"])
            raise

    async def _list_files(self, input_directory):
        found = []
        for root, _, files in await sync_to_async(oswalk, input_directory):
            for file in files:
                file_path = ospath.join(root, file)
                rel_path = ospath.relpath(file_path, input_directory)
                found.append((file_path, rel_path.replace(ospath.sep, "/")))
        return sorted(found, key=lambda item: item[1])

    async def _create_folder(self, name):
        try:
            folder = await self._request(
                "POST",
                "/api/v2/folders",
                json={"name": name},
                headers={"X-Cloud-Request": "1"},
            )
            return {
                "id": folder["folder_id"],
                "token": folder["folder_token"],
                "url": folder.get("folder_url", ""),
            }
        except Exception as err:
            self._check_cancelled()
            LOGGER.warning(
                f"FileCloud24 folder creation failed, uploading files one by one: {err}"
            )
            return None

    async def _upload_dir(self, input_directory):
        files = await self._list_files(input_directory)
        if not files:
            raise ValueError("No files to upload in this folder!")
        total = sum([await aiopath.getsize(fp) for fp, _ in files])
        self._check_size(total, "max_folder_size", "This folder")

        self._folder = await self._create_folder(ospath.basename(input_directory))
        links = []
        for file_path, rel_path in files:
            self._check_cancelled()
            result = await self._upload_file(file_path, rel_path)
            self.total_files += 1
            links.append((rel_path, result.get("download_url", "")))

        if self._folder:
            done = await self._request(
                "POST",
                f"/api/v2/folders/{self._folder['id']}/complete",
                headers={
                    "X-Folder-Token": self._folder["token"],
                    "X-Cloud-Request": "1",
                },
            )
            if url := done.get("folder_url") or self._folder["url"]:
                return url
        if len(links) == 1:
            return links[0][1]
        return await self._make_telegraph_page(links)

    async def _make_telegraph_page(self, links):
        content = "".join(
            f'<p>{i}. <a href="{url}">{name}</a></p>'
            for i, (name, url) in enumerate(links, 1)
        )
        page = await telegraph.create_page(title=self.listener.name, content=content)
        return f"https://telegra.ph/{page['path']}"

    async def _upload_process(self):
        async with ClientSession(
            timeout=ClientTimeout(total=None, sock_connect=60, sock_read=600)
        ) as session:
            self._session = session
            await self._load_limits()
            if await aiopath.isfile(self._path):
                result = await self._upload_file(self._path)
                link = result.get("download_url")
                if not link:
                    raise ValueError(f"FileCloud24 returned no link: {result}")
                mime_type = "File"
                self.total_files = 1
            elif await aiopath.isdir(self._path):
                link = await self._upload_dir(self._path)
                mime_type = "Folder"
                self.total_folders = 1
            else:
                raise ValueError("Invalid file path!")

        if self.listener.is_cancelled:
            return

        LOGGER.info(f"Uploaded To FileCloud24: {self.listener.name}")
        await self.listener.on_upload_complete(
            link,
            self.total_files,
            self.total_folders,
            mime_type,
            dir_id="",
        )
