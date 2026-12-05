from asyncio import create_subprocess_exec
from asyncio.subprocess import DEVNULL, PIPE
from contextlib import suppress
from json import JSONDecodeError
from json import loads as json_loads
from logging import getLogger
from os import environ
from os import path as ospath

from aiofiles.os import path as aiopath

from bot.core.config_manager import BinConfig, Config
from bot.helper.ext_utils.files_utils import count_files_and_folders

from ..base import BaseUpload

LOGGER = getLogger(__name__)


def filen_credentials(user_dict):
    if user_dict.get("FILEN_EMAIL"):
        source = user_dict.get
    else:

        def source(key):
            return getattr(Config, key, "")

    folder = user_dict.get("FILEN_FOLDER") or Config.FILEN_FOLDER or ""
    return (
        source("FILEN_EMAIL") or "",
        source("FILEN_PASSWORD") or "",
        source("FILEN_API_KEY") or "",
        folder.strip().strip("/"),
    )


class FilenUpload(BaseUpload):
    SERVICE_NAME = "Filen"

    def __init__(self, listener, path, folder_name=""):
        self._proc = None
        super().__init__(listener, path, folder_name)

    def _resolve_token(self):
        from bot import user_data

        user_dict = user_data.get(self.listener.user_id, {})
        self._email, self._password, self._api_key, self._folder = (
            filen_credentials(user_dict)
        )
        return self._api_key

    async def _obscure(self, value):
        proc = await create_subprocess_exec(
            BinConfig.RCLONE_NAME,
            "obscure",
            "-",
            stdin=PIPE,
            stdout=PIPE,
            stderr=PIPE,
        )
        stdout, stderr = await proc.communicate(value.encode())
        if proc.returncode != 0:
            raise Exception(f"rclone obscure failed: {stderr.decode().strip()}")
        return stdout.decode().strip()

    async def _validate_token(self):
        if not (self._email and self._password and self._api_key):
            raise ValueError(
                "Filen email, password and API key are required! "
                "Set them in Uphoster Settings → Filen Tools."
            )

    def _dest_path(self, is_dir):
        parts = [self._folder, self.folder_name.strip("/")]
        base = "/".join(p for p in parts if p)
        if is_dir:
            name = ospath.basename(self._path.rstrip("/"))
            return f"{base}/{name}" if base else name
        return base

    async def _run_rclone(self, dest):
        env = {
            **environ,
            "RCLONE_FILEN_EMAIL": self._email,
            "RCLONE_FILEN_PASSWORD": await self._obscure(self._password),
            "RCLONE_FILEN_API_KEY": await self._obscure(self._api_key),
        }
        cmd = [
            BinConfig.RCLONE_NAME,
            "copy",
            "--config",
            "",
            self._path,
            f":filen:{dest}",
            "--use-json-log",
            "-v",
            "--stats",
            "2s",
            "--stats-log-level",
            "NOTICE",
            "--retries",
            "3",
            "--low-level-retries",
            "10",
        ]
        self._proc = await create_subprocess_exec(
            *cmd, stdout=DEVNULL, stderr=PIPE, env=env, limit=4 * 1024 * 1024
        )
        errors = []
        while line := await self._proc.stderr.readline():
            try:
                entry = json_loads(line)
            except (JSONDecodeError, ValueError):
                continue
            if stats := entry.get("stats"):
                self._processed_bytes = stats.get("bytes", self._processed_bytes)
            if entry.get("level") in ("error", "critical") and entry.get("msg"):
                errors.append(entry["msg"])
        await self._proc.wait()
        code = self._proc.returncode
        self._proc = None
        if self.listener.is_cancelled:
            return False
        if code != 0:
            error = "; ".join(errors[-3:]) or f"rclone exited with code {code}"
            if "didn't find backend" in error:
                error = (
                    "This rclone build has no Filen backend. "
                    "Update rclone to a version that includes it."
                )
            raise Exception(f"Filen upload failed: {error}")
        return True

    async def _upload_process(self):
        is_dir = await aiopath.isdir(self._path)
        if not is_dir and not await aiopath.isfile(self._path):
            raise ValueError("Invalid file path!")

        dest = self._dest_path(is_dir)
        if not await self._run_rclone(dest):
            return

        if is_dir:
            self.total_folders, self.total_files = await count_files_and_folders(
                self._path
            )
            mime_type = "Folder"
            shown = dest
        else:
            self.total_files = 1
            mime_type = "File"
            name = ospath.basename(self._path)
            shown = f"{dest}/{name}" if dest else name

        LOGGER.info(f"Uploaded To Filen: {self.listener.name}")
        await self.listener.on_upload_complete(
            f"filen:/{shown}",
            self.total_files,
            self.total_folders,
            mime_type,
            dir_id="",
        )

    async def cancel_task(self):
        if self._proc and self._proc.returncode is None:
            with suppress(Exception):
                self._proc.kill()
        await super().cancel_task()
