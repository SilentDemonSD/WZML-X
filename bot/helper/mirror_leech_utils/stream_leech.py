from asyncio import sleep
from contextlib import suppress
from html import escape
from os import path as ospath
from random import randint
from time import time
from typing import NamedTuple

from aiofiles.os import listdir, remove, path as aiopath
from aioqbt.api import StopCondition
from natsort import natsorted

from ... import (
    LOGGER,
    non_queued_dl,
    qb_listener_lock,
    qb_torrents,
    queue_dict_lock,
    task_dict,
    task_dict_lock,
)
from ...core.config_manager import Config
from ...core.torrent_manager import TorrentManager
from ..ext_utils.files_utils import check_storage_threshold
from ..ext_utils.filter_utils import matches_extension
from ..ext_utils.media_utils import FFMpeg
from ..ext_utils.status_utils import get_readable_file_size
from ..ext_utils.task_manager import start_from_queued
from ..telegram_helper.button_build import ButtonMaker
from ..telegram_helper.message_utils import send_message
from .upload_utils.telegram_uploader import TelegramUploader

STOPPED = ("stoppedUP", "stoppedDL")
CHECKING = ("checkingUP", "checkingDL", "checkingResumeData", "moving", "allocating")
WAITING_META = ("metaDL", "forcedMetaDL", "checkingResumeData")
STREAM_BLOCKED_ARGS = (
    "-s",
    "-d",
    "-z",
    "-e",
    "-j",
    "-m",
    "-ff",
    "-meta",
    "-ca",
    "-cv",
    "-sv",
    "-ss",
    "-ns",
    "-ad",
    "-seedr",
    "-yt",
)
STREAM_PICK_USAGE = (
    "Invalid -sl value. Use one of:\n"
    "<code>-sl</code> all files\n"
    "<code>-sl list</code> show numbered file list\n"
    "<code>-sl 13</code> only file 13\n"
    "<code>-sl 11-</code> from file 11 to the end\n"
    "<code>-sl 5-9</code> files 5 to 9\n"
    "<code>-sl 1,4,7</code> files 1, 4 and 7"
)
STREAM_BATCH_USAGE = (
    "Invalid -sb value. Use a whole number of 1 or more, "
    "like <code>-sb 2</code> for 2 files at a time."
)


LIST_PAGE_SIZE = 20
stream_lists = {}


class StreamFile(NamedTuple):
    index: int
    name: str
    size: int
    number: int


def parse_stream_pick(value):
    if value is True:
        return None
    text = str(value).lower().replace(" ", "")
    if text == "list":
        return "list"
    ranges = []
    for part in text.split(","):
        if not part:
            continue
        if "-" in part:
            first, last = part.split("-", 1)
            start = int(first) if first else 1
            end = int(last) if last else None
        else:
            start = end = int(part)
        if start < 1 or (end is not None and end < start):
            raise ValueError(part)
        ranges.append((start, end))
    if not ranges:
        raise ValueError(value)
    return ranges


def parse_stream_batch(value):
    batch = int(str(value).strip())
    if batch < 1:
        raise ValueError(value)
    return batch


def _group_name(group):
    name = ospath.basename(group[0].name)
    if len(group) > 1:
        name += f" (+{len(group) - 1} more)"
    return name


def _group_numbers(group):
    first, last = group[0].number, group[-1].number
    if len(group) == 1:
        return first
    if last - first == len(group) - 1:
        return f"{first}-{last}"
    return ",".join(str(f.number) for f in group)


def _short_name(name, limit=120):
    if len(name) <= limit:
        return name
    return f"{name[: limit // 2 - 1]}…{name[-(limit // 2) :]}"


def stream_list_page(key, page):
    data = stream_lists.get(key)
    if data is None:
        return None, None
    lines = data["lines"]
    pages = max(1, -(-len(lines) // LIST_PAGE_SIZE))
    page %= pages
    start = page * LIST_PAGE_SIZE
    text = (
        f"<i>{escape(data['name'])}</i>\n"
        f"{len(lines)} files, {data['size']} | Page {page + 1}/{pages}\n\n"
        + "".join(lines[start : start + LIST_PAGE_SIZE])
    )
    buttons = ButtonMaker()
    prefix = f"slist {data['user_id']} {key}"
    if pages > 1:
        buttons.data_button("<<", f"{prefix} {(page - 1) % pages}")
        buttons.data_button(f"{page + 1}/{pages}", f"{prefix} pin")
        buttons.data_button(">>", f"{prefix} {(page + 1) % pages}")
    buttons.data_button("Close", f"{prefix} close", position="footer")
    return text, buttons.build_menu(3)


def stream_add_options(form, is_torrent_file):
    if is_torrent_file:
        return form.stopped(True)
    return form.stopped(False).stop_condition(StopCondition.METADATA_RECEIVED)


class StreamLeech:
    def __init__(self, listener, ext_hash):
        self.listener = listener
        self.hash = ext_hash
        self.tag = f"{listener.mid}"
        self.files = []
        self.groups = []
        self.file_count = 0
        self.pos = 0
        self.total_size = 0
        self.max_size = 0
        self.phase = "download"
        self.uploader = None
        self.ffmpeg = None
        self.upload_base = 0
        self.upload_start = 0
        self._busy = False
        self._closed = False
        self._finishing = False

    @property
    def qb(self):
        return TorrentManager.qbittorrent

    @property
    def current(self):
        return self.groups[self.pos]

    async def _info(self):
        info = await self.qb.torrents.info(hashes=[self.hash])
        return info[0] if info else None

    async def _wait_state(self, check, timeout, action=None):
        end = time() + timeout
        while True:
            if self.listener.is_cancelled:
                raise ValueError("Task cancelled")
            info = await self._info()
            if info is None:
                raise ValueError("Torrent was removed from qBittorrent")
            if check(info.state):
                return info
            if time() > end:
                if action is None:
                    return None
                raise ValueError(f"qBittorrent stuck at {info.state} while {action}")
            await sleep(0.3)

    def _set_sub(self):
        group = self.current
        self.listener.subname = _group_name(group)
        self.listener.subsize = sum(f.size for f in group)
        self.listener.files_to_proceed = range(self.file_count)
        self.listener.proceed_count = _group_numbers(group)

    def _set_file(self, file):
        self.listener.subname = ospath.basename(file.name)
        self.listener.subsize = file.size
        self.listener.proceed_count = file.number

    async def prepare(self):
        while True:
            if self.listener.is_cancelled or (info := await self._info()) is None:
                return None
            files = await self.qb.torrents.files(self.hash)
            if files and info.state not in WAITING_META:
                break
            await sleep(1)
        excluded = self.listener.excluded_extensions
        wanted = [
            f
            for f in files
            if f.size > 0 and not matches_extension(ospath.basename(f.name), excluded)
        ]
        wanted = natsorted(
            wanted, key=lambda f: (ospath.dirname(f.name), ospath.basename(f.name))
        )
        numbered = [
            StreamFile(f.index, f.name, f.size, number)
            for number, f in enumerate(wanted, 1)
        ]
        self.file_count = len(numbered)
        pick = self.listener.stream_pick
        if pick == "list":
            await self._send_list(numbered)
            return None
        if pick:
            chosen = [
                f
                for f in numbered
                if any(
                    start <= f.number and (end is None or f.number <= end)
                    for start, end in pick
                )
            ]
            if not chosen:
                raise ValueError(
                    f"No files match your -sl pick, this torrent has "
                    f"{self.file_count} files. Use -sl list to see them"
                )
        elif len(numbered) < 2:
            return False
        else:
            chosen = numbered
        batch = self.listener.stream_batch
        self.files = chosen
        self.groups = [chosen[i : i + batch] for i in range(0, len(chosen), batch)]
        self.total_size = sum(f.size for f in chosen)
        self.max_size = max(sum(f.size for f in group) for group in self.groups)
        await self._check_space(self.groups[0])
        first = [f.index for f in self.groups[0]]
        if info.state not in STOPPED:
            await self.qb.torrents.stop([self.hash])
        if others := [f.index for f in files if f.index not in first]:
            await self.qb.torrents.file_prio(self.hash, others, 0)
        await self.qb.torrents.file_prio(self.hash, first, 1)
        self.listener.stream = self
        self.listener.size = self.total_size
        self._set_sub()
        LOGGER.info(
            f"Smart leech: {self.listener.name} - {len(chosen)} of "
            f"{self.file_count} files, {get_readable_file_size(self.total_size)}, "
            f"{batch} at a time"
        )
        return True

    async def _send_list(self, numbered):
        self._closed = True
        roots = {f.name.split("/", 1)[0] for f in numbered if "/" in f.name}
        cut = (
            len(roots.pop()) + 1
            if len(roots) == 1 and all("/" in f.name for f in numbered)
            else 0
        )
        key = str(self.listener.mid)
        stream_lists[key] = {
            "user_id": self.listener.user_id,
            "name": self.listener.name,
            "size": get_readable_file_size(sum(f.size for f in numbered)),
            "lines": [
                f"{f.number}. <code>{escape(_short_name(f.name[cut:]))}</code> "
                f"({get_readable_file_size(f.size)})\n"
                for f in numbered
            ],
        }
        while len(stream_lists) > 50:
            stream_lists.pop(next(iter(stream_lists)))
        text, buttons = stream_list_page(key, 0)
        await send_message(self.listener.message, text, buttons)
        await self._remove_torrent()
        await self.listener.on_upload_error("", notify=False)

    async def on_file_complete(self):
        if self._busy or self._closed or self.listener.is_cancelled:
            return
        self._busy = True
        try:
            await self._process_current()
        except Exception as e:
            if not self.listener.is_cancelled:
                LOGGER.error(f"Smart leech failed: {e}", exc_info=True)
                await self.fail(f"Smart leech failed: {e}")
        finally:
            self._busy = False

    async def _reset_listener_flags(self):
        async with qb_listener_lock:
            if self.tag in qb_torrents:
                qb_torrents[self.tag]["uploaded"] = False
                qb_torrents[self.tag]["rechecked"] = False
                qb_torrents[self.tag]["stalled_time"] = time()

    async def _process_current(self):
        group = self.current
        files = {f.index: f for f in await self.qb.torrents.files(self.hash)}
        if any(f.index not in files or files[f.index].progress < 1 for f in group):
            await self._reset_listener_flags()
            return
        self.phase = "release"
        await self.qb.torrents.stop([self.hash])
        info = await self._wait_state(lambda s: s in STOPPED, 120, "stopping")
        for file in group:
            path = ospath.join(info.save_path, file.name)
            self._set_file(file)
            await self._upload(path, file.size)
            if self.listener.is_cancelled:
                return
            if await aiopath.exists(path):
                await remove(path)
        self.pos += 1
        if self.pos >= len(self.groups):
            await self._complete()
            return
        await self._start_next()

    async def _upload(self, path, size):
        listener = self.listener
        if self.uploader is None:
            self.uploader = TelegramUploader(listener, listener.dir)
            await self.uploader.prepare()
        dirpath, file_ = ospath.split(path)
        names = [file_]
        if size > listener.split_size:
            before = set(await listdir(dirpath))
            self.phase = "split"
            self.ffmpeg = FFMpeg(listener)
            await listener.split_one(self.ffmpeg, path, size, file_)
            listener.progress = True
            listener.subproc = None
            if listener.is_cancelled:
                return
            names = set(await listdir(dirpath)) - before
            if await aiopath.exists(path):
                names.add(file_)
        self.phase = "upload"
        self.upload_base = self.uploader.processed_bytes
        self.upload_start = time()
        await self.uploader.upload_files(dirpath, names)

    async def _check_space(self, group):
        split_size = self.listener.split_size
        need = sum(f.size for f in group) + max(
            (f.size for f in group if f.size > split_size), default=0
        )
        threshold = (Config.STORAGE_LIMIT or 0) * 1024**3
        if not await check_storage_threshold(need, threshold):
            raise ValueError(
                f"Not enough free space for {_group_name(group)}, "
                f"needs {get_readable_file_size(need)} free"
            )

    async def _start_next(self):
        group = self.current
        await self._check_space(group)
        previous = [f.index for f in self.groups[self.pos - 1]]
        await self.qb.torrents.file_prio(self.hash, previous, 0)
        await self.qb.torrents.file_prio(self.hash, [f.index for f in group], 1)
        await self.qb.torrents.recheck([self.hash])
        await self._wait_state(lambda s: s in CHECKING, 3)
        for _ in range(5):
            await self._wait_state(lambda s: s not in CHECKING, 3600, "rechecking")
            await self.qb.torrents.start([self.hash])
            await sleep(2)
            info = await self._wait_state(
                lambda s: s not in CHECKING, 3600, "rechecking"
            )
            if info.state not in STOPPED:
                break
        else:
            raise ValueError("qBittorrent did not restart the torrent")
        self.phase = "download"
        self._set_sub()
        await self._kick_peer_list()
        await self._reset_listener_flags()

    async def _kick_peer_list(self):
        with suppress(Exception):
            await self.qb.torrents.add_peers(
                [self.hash], [f"127.0.0.1:{randint(20000, 60000)}"]
            )
        with suppress(Exception):
            await self.qb.torrents.reannounce([self.hash])

    async def _remove_torrent(self):
        with suppress(Exception):
            await self.qb.torrents.delete([self.hash], True)
        async with qb_listener_lock:
            qb_torrents.pop(self.tag, None)
        with suppress(Exception):
            await self.qb.torrents.delete_tags([self.tag])

    async def _complete(self):
        self._closed = True
        self._finishing = True
        try:
            await self._remove_torrent()
            async with queue_dict_lock:
                if self.listener.mid in non_queued_dl:
                    non_queued_dl.remove(self.listener.mid)
            await start_from_queued()
            self.listener.size = self.total_size
            self.listener.clear()
            LOGGER.info(f"Smart leech finished: {self.listener.name}")
            await self.uploader.finish([])
        except Exception as e:
            if not self.listener.is_cancelled:
                LOGGER.error(f"Smart leech finish failed: {e}", exc_info=True)
                await self.listener.on_upload_error(f"Post-upload failure: {e}")
        finally:
            self._finishing = False

    async def fail(self, error):
        if self._closed:
            return
        self._closed = True
        async with task_dict_lock:
            active = self.listener.mid in task_dict
        await self._remove_torrent()
        if active:
            await self.listener.on_download_error(error)

    async def cancel(self, msg):
        if self._finishing:
            if not self.listener.is_cancelled and not self.uploader.finalized:
                self.listener.is_cancelled = True
                await self.listener.on_upload_error(msg)
            return
        self.listener.is_cancelled = True
        if self._closed:
            return
        self._closed = True
        subproc = self.listener.subproc
        if subproc is not None and subproc.returncode is None:
            with suppress(Exception):
                subproc.kill()
        with suppress(Exception):
            await self.qb.torrents.stop([self.hash])
        await self._remove_torrent()
        await self.listener.on_download_error(msg)
