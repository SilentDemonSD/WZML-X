from asyncio import CancelledError, Lock, gather, shield, sleep
from html import escape
from math import ceil, inf
from os import O_WRONLY, close, fstat, ftruncate, open as osopen, path as ospath
from os import remove as osremove, stat as osstat, truncate
from random import shuffle
from time import time

from aiofiles.os import makedirs
from aioshutil import move, rmtree
from psutil import disk_usage
from pyrogram.enums import ButtonStyle

from ... import (
    DOWNLOAD_DIR,
    LOGGER,
    bot_loop,
    non_queued_dl,
    non_queued_up,
    qb_listener_lock,
    qb_torrents,
    qbit_options,
    queue_dict_lock,
    task_dict,
    task_dict_lock,
)
from ...core.config_manager import Config
from ...core.torrent_manager import TorrentManager
from ..ext_utils.bot_utils import bt_selection_buttons, sync_to_async
from ..ext_utils.files_utils import clean_download
from ..ext_utils.filter_utils import matches_extension
from ..ext_utils.status_utils import get_readable_file_size
from ..ext_utils.task_manager import (
    check_running_tasks,
    limit_checker,
    start_from_queued,
)
from ..mirror_leech_utils.upload_utils.telegram_uploader import TelegramUploader
from ..telegram_helper.button_build import ButtonMaker
from ..telegram_helper.message_utils import (
    delete_message,
    send_message,
    update_status_message,
)
from .qbit_listener import _remove_torrent

GB = 1024**3
MIN_FREE_SPACE = 2 * GB
POLL_INTERVAL = 3
LIMIT_ANSWER_TIMEOUT = 300
# How long to wait for free disk space when nothing of this task is left to upload
SPACE_GRACE = 15
SPACE_TIMEOUT = 1800
MAX_FAILED_POLLS = 20
# How long a file may stand still without seeds before it makes room for another one
STUCK_TIMEOUT = 300
# How long files without seeds may keep disk space from another -dl task
YIELD_TIMEOUT = 60

# Life of a file
WAITING, DOWNLOADING, READY, PROCESSING, UPLOADING, DONE = range(6)

PRIO_SKIP, PRIO_NORMAL, PRIO_MAX = 0, 1, 7

RECHECK_OPTION = "recheck_completed_torrents"
recheck_lock = Lock()
active_runners = set()


async def _pause_rechecks(runner):
    """qBittorrent rechecks a torrent whenever all wanted files are complete. It then
    misses the files that were moved out, forgets the priorities for a moment and
    downloads those files again. So this option is off while -dl tasks run."""
    async with recheck_lock:
        active_runners.add(runner)
        await TorrentManager.qbittorrent.app.set_preferences({RECHECK_OPTION: False})


async def _resume_rechecks(runner):
    async with recheck_lock:
        active_runners.discard(runner)
        if not active_runners:
            await TorrentManager.qbittorrent.app.set_preferences(
                {RECHECK_OPTION: qbit_options.get(RECHECK_OPTION, True)}
            )


def round_up_size(size):
    """Next size with one decimal, written the way -dl accepts it."""
    unit, name = (GB, "gb") if size >= GB else (1024**2, "mb")
    tenths = max(ceil(size * 10 / unit), 1)
    return -(-tenths * unit // 10), f"{tenths / 10:g}{name}"


class TorrentFile:
    def __init__(self, entry):
        self.index = entry.index
        self.name = entry.name
        self.size = entry.size
        self.available = 0
        self.got = 0
        self.progress_at = 0
        self.dropped = False
        self.state = WAITING
        self.path = ""
        self.fd = None


class QbitFileRunner:
    """Leech a torrent file by file within listener.disk_limit (inf: no limit).

    Only as many files as fit into the limit are wanted in qBittorrent, and a file is
    started only if all of it fits. A finished file is moved out of the torrent,
    processed, uploaded and deleted, which makes room for the next one.
    """

    def __init__(self, listener, hash_, path):
        self.listener = listener
        self.hash = hash_
        self.gid = hash_[:12]
        self.tag = f"{listener.mid}"
        self.path = path
        self.name = listener.name
        self.total = 0
        self.files = []
        self._ready = []
        self.planned = False
        self.waiting_slot = False
        self._has_slot = False
        self._limit_answer = None
        self._ended = False
        self._failing = None
        self._recheck = False
        # Counts rechecks, and the last one after which the priorities were set again
        self._checks = 0
        self._handled_checks = 0
        self._removed = False
        self._downloads_done = False
        self._blocked_since = 0
        self._moved_at = 0
        self._uploader = None
        self._upload_base = 0
        self._speed = 0
        self._sample = (0, 0)

    # Numbers for the status message

    @property
    def is_downloading(self):
        return not self.planned or self._any(DOWNLOADING)

    @property
    def is_paused(self):
        """Nothing is downloading or uploading, the next file waits for disk space."""
        return self._any(WAITING) and not self._any(
            DOWNLOADING, READY, PROCESSING, UPLOADING
        )

    @property
    def is_blocked(self):
        """Only disk space from another task can help."""
        return self.planned and self.is_paused

    @property
    def will_free_space(self):
        return self.planned and not self.is_paused and not self.waiting_slot

    @property
    def downloaded_bytes(self):
        return sum(f.got if f.state == DOWNLOADING else f.size for f in self._started())

    @property
    def uploaded_bytes(self):
        done = sum(f.size for f in self.files if f.state == DONE)
        for f in self.files:
            if f.state == UPLOADING:
                done += min(self._uploader.processed_bytes - self._upload_base, f.size)
        return done

    @property
    def upload_speed(self):
        return self._speed

    def status_text(self):
        if not self.planned:
            return ""
        done = sum(f.state == DONE for f in self.files)
        return (
            f"\n┠ <b>Uploaded</b> → <i>{done} of {len(self.files)} files, "
            f"{get_readable_file_size(self.uploaded_bytes)} of "
            f"{get_readable_file_size(self.total)} | "
            f"{get_readable_file_size(self.upload_speed)}/s</i>"
            f"\n┠ <b>On Disk</b> → <i>{get_readable_file_size(self._on_disk())} of "
            f"{self._limit_text()}</i>"
        )

    @property
    def downloads_left(self):
        return not self.planned or self._any(WAITING, DOWNLOADING)

    def _limit_text(self):
        limit = self.listener.disk_limit
        return "unlimited" if limit == inf else get_readable_file_size(limit)

    def _any(self, *states):
        return any(f.state in states for f in self.files)

    def _started(self):
        return [f for f in self.files if f.state != WAITING]

    def _on_disk(self):
        return sum(f.size for f in self.files if WAITING < f.state < DONE)

    def _measure_upload(self):
        now, sent = time(), self._uploader.processed_bytes if self._uploader else 0
        last_time, last_sent = self._sample
        if last_time:
            current = max(sent - last_sent, 0) / max(now - last_time, 0.1)
            self._speed = (self._speed * 2 + current) / 3
        self._sample = (now, sent)

    # Main flow

    async def run(self):
        downloads = None
        try:
            await _pause_rechecks(self)
            if await self._prepare():
                downloads = bot_loop.create_task(self._download_loop())
                await self._upload_loop()
        except Exception as e:
            LOGGER.error(f"{self.name}: {e}", exc_info=True)
            await self.fail(e)
        finally:
            if downloads is not None:
                downloads.cancel()
            if self._failing is not None:
                await gather(self._failing, return_exceptions=True)
            await self._clean()
            try:
                await _resume_rechecks(self)
            except Exception as e:
                LOGGER.error(f"Failed to set {RECHECK_OPTION} back: {e}")

    async def fail(self, error, is_limit=False):
        if self._ended or self.listener.is_cancelled:
            return
        self._ended = True
        self.listener.is_cancelled = True
        # The caller may be cancelled while the error is reported
        self._failing = bot_loop.create_task(self._fail(error, is_limit))
        await shield(self._failing)

    async def _fail(self, error, is_limit):
        LOGGER.info(f"Stopping {self.name}: {error}")
        subproc = self.listener.subproc
        if subproc is not None and subproc.returncode is None:
            try:
                subproc.kill()
            except Exception:
                pass
        self.listener.name = self.name
        self.listener.size = self.total
        if done := sum(f.state == DONE for f in self.files):
            error = f"{error} ({done} of {len(self.files)} files were uploaded)"
        await gather(
            self.listener.on_download_error(error, is_limit=is_limit),
            self._remove(),
        )

    async def _remove(self):
        if self._removed:
            return
        try:
            await _remove_torrent(self.hash, self.tag)
            self._removed = True
        except Exception as e:
            LOGGER.error(f"{self.name}: failed to remove the torrent: {e}")

    async def _clean(self):
        """The task has ended: leave nothing in qBittorrent and on the disk."""
        self._ended = True
        await self._remove()
        for f in self.files:
            await sync_to_async(self._free, f)
        if self.listener.is_cancelled:
            async with task_dict_lock:
                unreported = task_dict.get(self.listener.mid)
            if unreported is not None and unreported.listener is self.listener:
                # A processing step gave up without calling on_upload_error
                await self.listener.on_upload_error(
                    f"{self.name}: processing a file failed. Check the log!"
                )
            await clean_download(self.listener.dir)
            async with queue_dict_lock:
                non_queued_dl.discard(self.listener.mid)
                non_queued_up.discard(self.listener.mid)
            await start_from_queued()
        if self.listener.up_dir:
            await clean_download(self.listener.up_dir)

    async def _prepare(self):
        """Wait for the file list, choose the files and check them against the limits."""
        while True:
            if self.listener.is_cancelled:
                return False
            try:
                info = await TorrentManager.qbittorrent.torrents.info(tag=self.tag)
                # The torrent was added to stop as soon as its metadata is known
                if info and info[0].state in ("stoppedDL", "stoppedUP"):
                    entries = await TorrentManager.qbittorrent.torrents.files(self.hash)
                    if entries:
                        break
            except Exception as e:
                LOGGER.warning(f"{self.name}: {e}")
                await TorrentManager.ensure_qbit()
            await sleep(1)
        self.name = self.listener.name = info[0].name

        if self.listener.select and Config.BASE_URL:
            await send_message(
                self.listener.message,
                "<b>Download Paused!</b>\n\n<i>Select your files &amp; press <b>Done Selecting</b> to start !</i>",
                bt_selection_buttons(self.hash, self.listener.message),
            )
            while not self.listener.files_selected:
                if self.listener.is_cancelled:
                    return False
                await sleep(1)
            entries = await TorrentManager.qbittorrent.torrents.files(self.hash)

        wanted = [
            e
            for e in entries
            if e.priority != PRIO_SKIP
            and e.size > 0
            and not matches_extension(e.name, self.listener.excluded_extensions)
        ]
        if not wanted:
            await self.fail(
                "No files to upload. In case you have filled EXCLUDED_EXTENSIONS, then check if all files have those extensions or not."
            )
            return False
        self.files = [TorrentFile(e) for e in wanted]
        shuffle(self.files)
        self.total = self.listener.size = sum(f.size for f in self.files)
        if msg := await limit_checker(self.listener):
            await self.fail(msg, is_limit=True)
            return False

        biggest = max(self.files, key=lambda f: f.size)
        if biggest.size > self.listener.disk_limit and not await self._ask_limit(
            biggest
        ):
            return False
        if self.listener.is_cancelled:
            return False

        self.listener.up_dir = f"{self.listener.dir}10000"
        self.planned = True
        await self._schedule()
        self._moved_at = time()
        await self._apply_priorities(entries)
        await self._reset_stall_timer()
        await TorrentManager.qbittorrent.torrents.start([self.hash])
        await update_status_message(self.listener.message.chat.id)
        LOGGER.info(
            f"Leeching {len(self.files)} files of {self.name} within "
            f"{self._limit_text()}"
        )
        return True

    async def _ask_limit(self, biggest):
        """One file is bigger than the limit: only a bigger limit can help."""
        new_limit, text = round_up_size(biggest.size)
        name = escape(ospath.basename(biggest.name)[:200])
        buttons = ButtonMaker()
        buttons.data_button(
            f"Increase to {text}",
            f"qblimit {self.gid} raise",
            style=ButtonStyle.SUCCESS,
        )
        buttons.data_button(
            "Cancel", f"qblimit {self.gid} stop", style=ButtonStyle.DANGER
        )
        prompt = await send_message(
            self.listener.message,
            f"{self.listener.tag} <b>The limit is too small for this torrent!</b>\n\n"
            f"<code>{name}</code> is {get_readable_file_size(biggest.size)}, "
            f"but <code>-dl</code> allows {get_readable_file_size(self.listener.disk_limit)}.\n\n"
            f"Increase the limit to <b>{text}</b>? "
            f"<i>The task stops if there is no answer in {LIMIT_ANSWER_TIMEOUT // 60} minutes.</i>",
            buttons.build_menu(2),
        )
        deadline = time() + LIMIT_ANSWER_TIMEOUT
        while (
            self._limit_answer is None
            and not self.listener.is_cancelled
            and time() < deadline
        ):
            await sleep(1)
        await delete_message(prompt)
        if self.listener.is_cancelled:
            return False
        if self._limit_answer:
            self.listener.disk_limit = new_limit
            return True
        if self._limit_answer is None:
            await self.fail(
                f"The biggest file needs a larger limit. Send it again with -dl {text} or more."
            )
        else:
            await self.fail("Stopped by user!")
        return False

    def answer_limit(self, increase):
        self._limit_answer = increase

    # Downloading

    async def _download_loop(self):
        failed = 0
        while not self.listener.is_cancelled:
            try:
                await self._poll()
                failed = 0
            except CancelledError:
                raise
            except Exception as e:
                failed += 1
                LOGGER.warning(f"{self.name}: {e}")
                if failed >= MAX_FAILED_POLLS:
                    await self.fail(e)
                    return
                await TorrentManager.ensure_qbit()
            if not self._any(WAITING, DOWNLOADING):
                break
            await sleep(POLL_INTERVAL)
        if self.listener.is_cancelled:
            return
        self._downloads_done = True
        async with queue_dict_lock:
            non_queued_dl.discard(self.listener.mid)
        await start_from_queued()

    async def _poll(self):
        if self._recheck:
            await self._recheck_torrent()
        entries = await TorrentManager.qbittorrent.torrents.files(self.hash)
        info = await TorrentManager.qbittorrent.torrents.info(hashes=[self.hash])
        if info and info[0].state.startswith("checking"):
            # Files must not be moved now, and new priorities would come too late
            self._checks += 1
            await self._reset_stall_timer()
            return
        checks = self._checks
        by_index = {e.index: e for e in entries}
        wanted = {f for f in self.files if f.state == DOWNLOADING}
        done = []
        for f in self.files:
            entry = by_index[f.index]
            if f.state in (WAITING, DOWNLOADING):
                f.name = entry.name
                f.available = entry.availability
            if f.state == DOWNLOADING:
                got = int(f.size * entry.progress)
                if got != f.got:
                    f.got = got
                    f.progress_at = self._moved_at = time()
                if entry.progress == 1:
                    done.append(f)
        if done:
            await TorrentManager.qbittorrent.torrents.file_prio(
                self.hash, [f.index for f in done], PRIO_SKIP
            )
            for f in done:
                await self._collect(f)
        await self._release_stuck()
        if not self._leave_space(wanted):
            await self._schedule()
        if {f for f in self.files if f.state == DOWNLOADING} - wanted:
            self._moved_at = time()
        await self._apply_priorities(entries, checks != self._handled_checks)
        if self._handled_checks != checks == self._checks:
            await TorrentManager.qbittorrent.torrents.set_download_limit([self.hash], 0)
        self._handled_checks = checks
        if not self._any(DOWNLOADING):
            await self._reset_stall_timer()

    async def _recheck_torrent(self):
        """Make qBittorrent see that data was deleted. After a recheck it forgets the
        priorities until they are set again, so nothing may be downloaded before."""
        await TorrentManager.qbittorrent.torrents.set_download_limit([self.hash], 1)
        await TorrentManager.qbittorrent.torrents.recheck([self.hash])
        self._recheck = False
        self._checks += 1

    async def _collect(self, f):
        """Move a finished file out of the torrent, so that qBittorrent cannot touch
        it any more."""
        src = ospath.realpath(f"{self.path}/{f.name}")
        if not src.startswith(f"{ospath.realpath(self.path)}/"):
            raise ValueError(f"{f.name} is outside of the download folder")
        folder = f"{self.listener.up_dir}/{f.index}"
        f.path = f"{folder}/{ospath.basename(f.name)}"
        await makedirs(folder, exist_ok=True)
        await move(src, f.path)
        f.state = READY
        self._ready.append(f)

    @staticmethod
    def _free(f, only_deleted=False):
        """qBittorrent keeps finished files open, and the space of an open file is
        not freed when it is deleted. Emptying the file frees it."""
        if f.fd is None or only_deleted and fstat(f.fd).st_nlink:
            return
        try:
            ftruncate(f.fd, 0)
        finally:
            close(f.fd)
            f.fd = None

    def _peak_size(self, f):
        """Splitting and media processing write a second copy next to the file."""
        ls = self.listener
        doubled = (
            f.size > ls.split_size
            or ls.ffmpeg_cmds
            or ls.convert_audio
            or ls.convert_video
            or ls.metadata_dict
            or ls.audio_metadata_dict
            or ls.video_metadata_dict
        )
        return f.size * 2 if doubled else f.size

    def _allocated(self, f):
        try:
            return osstat(f"{self.path}/{f.name}").st_blocks * 512
        except OSError:
            return 0

    def _other_runners(self):
        runners = {
            getattr(task.listener, "file_runner", None) for task in task_dict.values()
        }
        return runners - {None, self}

    def _without_data(self, f):
        """A wanted file that nobody seeds and of which nothing is on the disk."""
        return (
            f.state == DOWNLOADING
            and f.available < 1
            and not f.got
            and not self._allocated(f)
        )

    def _unwritten(self):
        """Space that the started files of this task will still take."""
        size = 0
        for f in self.files:
            if f.state == DOWNLOADING:
                size += max(self._peak_size(f) - self._allocated(f), 0)
            elif f.state in (READY, PROCESSING):
                size += self._peak_size(f) - f.size
        return size

    def _space_left(self):
        """Free space after every -dl task has written what it already started.

        Runs without a thread, or two tasks could take the same space."""
        free = disk_usage(DOWNLOAD_DIR).free - self._unwritten()
        free -= sum(r._unwritten() for r in self._other_runners())
        return free - max(MIN_FREE_SPACE, Config.STORAGE_LIMIT * GB)

    def _queue(self):
        """Waiting files, best seeded first. Files with the same availability stay in
        the random order of self.files.

        qBittorrent knows for each file how much of it the connected peers have
        together, not how many seeds it has. Without peers nothing is known yet.
        """
        waiting = [f for f in self.files if f.state == WAITING]
        if not any(f.available > 0 for f in self.files if f.state < READY):
            return waiting
        waiting.sort(
            key=lambda f: f.available if f.available >= 1 or not f.dropped else 0,
            reverse=True,
        )
        complete = [f for f in waiting if f.available >= 1]
        if complete or self._any(DOWNLOADING):
            return complete
        # Nothing can be finished for now. The best one keeps the search for peers going
        return waiting[:1]

    async def _release_stuck(self):
        """Take back files that cannot be finished while others could be."""
        blocked = self._any(WAITING)
        empty = [f for f in self.files if self._without_data(f)]
        for f in empty:
            # Choose again: seeds of another file or its space may be there now
            f.state = WAITING
        stuck = [
            f
            for f in self.files
            if f.state == DOWNLOADING
            and f.available < 1
            and time() - f.progress_at > STUCK_TIMEOUT
        ]
        queue = self._queue()
        if queue and queue[0].available >= 1:
            if (
                queue[0].size <= self.listener.disk_limit - self._on_disk()
                and self._peak_size(queue[0]) <= self._space_left()
            ):
                return
        elif blocked and time() - self._moved_at > STUCK_TIMEOUT:
            # qBittorrent disconnects seeds that have none of the wanted files, so
            # there can be seeds of other files that it does not know. Try those, but
            # throw away the data of a file only once for it
            stuck = [f for f in stuck if not f.dropped]
            self.files.sort(key=lambda f: f in empty or f in stuck)
            self._moved_at = time()
        else:
            return
        if not stuck:
            return
        await TorrentManager.qbittorrent.torrents.file_prio(
            self.hash, [f.index for f in stuck], PRIO_SKIP
        )
        for f in stuck:
            LOGGER.info(f"{self.name}: {f.name} has no seeds, trying it later")
            # Otherwise qBittorrent believes that it still has the deleted parts
            self._recheck = True
            await sync_to_async(self._delete_partial, f)
            f.state = WAITING
            f.got = 0
            f.dropped = True
        await self._recheck_torrent()

    def _leave_space(self, wanted):
        """Do not take disk space that another -dl task can use better."""
        others = self._other_runners()
        if self.waiting_slot:
            # This task cannot upload yet, so it would not give the space back
            return any(runner.planned for runner in others)
        # Files without seeds leave their space to another task for one round
        return (
            wanted
            and not self._any(DOWNLOADING, READY)
            and time() - self._moved_at > YIELD_TIMEOUT
            and any(runner.is_blocked for runner in others)
        )

    def _delete_partial(self, f):
        path = ospath.realpath(f"{self.path}/{f.name}")
        if path.startswith(f"{ospath.realpath(self.path)}/") and ospath.isfile(path):
            truncate(path, 0)
            osremove(path)

    async def _schedule(self):
        """Start the next files while they fit into the limit and the disk."""
        room = self.listener.disk_limit - self._on_disk()
        space = self._space_left()
        for f in self._queue():
            # Do not look for a smaller file, or a big one would never get its turn
            if f.size > room or self._peak_size(f) > space:
                break
            f.state = DOWNLOADING
            f.progress_at = time()
            room -= f.size
            space -= self._peak_size(f)
        if not self.is_paused or any(
            runner.will_free_space for runner in self._other_runners()
        ):
            # Another -dl task will free its space sooner or later
            self._blocked_since = 0
            return
        # Not even one file fits on the disk
        self._blocked_since = self._blocked_since or time()
        waited = time() - self._blocked_since
        async with task_dict_lock:
            alone = len(task_dict) <= 1
        if waited > SPACE_TIMEOUT or alone and waited > SPACE_GRACE:
            f = self._queue()[0]
            await self.fail(
                f"Not enough disk space: {ospath.basename(f.name)} needs "
                f"{get_readable_file_size(self._peak_size(f))}, "
                f"{get_readable_file_size(max(space, 0))} can be used"
            )

    async def _apply_priorities(self, entries, force=False):
        """Make qBittorrent download exactly the files in state DOWNLOADING, the one
        that is closest to its end before the others."""
        active = [f for f in self.files if f.state == DOWNLOADING]
        active.sort(key=lambda f: (f.available >= 1, f.got / f.size), reverse=True)
        active = [f.index for f in active]
        changes = {PRIO_MAX: [], PRIO_NORMAL: [], PRIO_SKIP: []}
        for e in entries:
            if e.index not in active:
                wanted = PRIO_SKIP
            else:
                wanted = PRIO_MAX if e.index == active[0] else PRIO_NORMAL
            if force or e.priority != wanted:
                changes[wanted].append(e.index)
        for priority, ids in changes.items():
            if ids:
                await TorrentManager.qbittorrent.torrents.file_prio(
                    self.hash, ids, priority
                )

    async def _reset_stall_timer(self):
        """TORRENT_TIMEOUT must not count the time without a wanted file."""
        async with qb_listener_lock:
            if self.tag in qb_torrents:
                qb_torrents[self.tag]["stalled_time"] = time()

    # Uploading

    async def _upload_loop(self):
        self._uploader = TelegramUploader(self.listener, self.listener.up_dir)
        await self._uploader.prepare()
        for _ in range(len(self.files)):
            while not self._ready:
                if self.listener.is_cancelled:
                    return
                if self._has_slot and self.is_blocked:
                    await self._lend_upload_slot()
                self._measure_upload()
                await sleep(1)
            if not self._has_slot and not await self._take_upload_slot():
                return
            if not await self._upload_file(self._ready.pop(0)):
                return
        if self._ended or self.listener.is_cancelled:
            return
        self._ended = True
        async with queue_dict_lock:
            non_queued_dl.discard(self.listener.mid)
        await self._remove()
        LOGGER.info(f"All files of {self.name} are uploaded")
        try:
            await self._uploader.finish()
        except Exception as e:
            LOGGER.error(f"{self.name}: {e}", exc_info=True)
            await self.listener.on_upload_error(f"Post-upload failure: {e}")

    async def _lend_upload_slot(self):
        """This task waits for disk space that a task without upload slot may hold."""
        if any(runner.waiting_slot for runner in self._other_runners()):
            self._has_slot = False
            async with queue_dict_lock:
                non_queued_up.discard(self.listener.mid)
            await start_from_queued()

    async def _take_upload_slot(self):
        """The task keeps its upload slot until the end, and its download slot for as
        long as files are missing."""
        listener = self.listener
        if listener.is_cancelled:
            return False
        add_to_queue, event = await check_running_tasks(listener, "up")
        if add_to_queue:
            LOGGER.info(f"Added to Queue/Upload: {self.name}")
            self.waiting_slot = True
            await start_from_queued()
            await event.wait()
            self.waiting_slot = False
            if listener.is_cancelled:
                return False
            LOGGER.info(f"Start from Queued/Upload: {self.name}")
        async with queue_dict_lock:
            if not self._downloads_done and not listener.is_cancelled:
                non_queued_dl.add(listener.mid)
        self._has_slot = True
        await start_from_queued()
        return not listener.is_cancelled

    async def _upload_file(self, f):
        listener = self.listener
        folder = ospath.dirname(f.path)
        f.fd = osopen(f.path, O_WRONLY)
        f.state = PROCESSING
        listener.name = ospath.basename(f.path)
        listener.size = f.size
        listener.is_file = True
        await listener.process_files(f.path, folder, self.gid)
        if listener.is_cancelled:
            return False
        listener.subproc = None
        listener.name = self.name
        listener.size = self.total
        await sync_to_async(self._free, f, only_deleted=True)

        async with task_dict_lock:
            if listener.is_cancelled or listener.mid not in task_dict:
                return False
            task_dict[listener.mid] = self.status
        self._upload_base = self._uploader.processed_bytes
        f.state = UPLOADING
        measure = bot_loop.create_task(self._measure_loop())
        try:
            if not await self._uploader.upload_path(folder):
                return False
        finally:
            measure.cancel()
        await rmtree(folder, ignore_errors=True)
        await sync_to_async(self._free, f)
        f.state = DONE
        return True

    async def _measure_loop(self):
        while True:
            self._measure_upload()
            await sleep(POLL_INTERVAL)
