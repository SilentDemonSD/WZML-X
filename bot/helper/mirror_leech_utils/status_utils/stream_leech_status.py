from time import time

from .... import LOGGER
from ...ext_utils.status_utils import (
    MirrorStatus,
    EngineStatus,
    get_readable_file_size,
    get_readable_time,
)
from .qbit_status import get_download


class StreamLeechStatus:
    def __init__(self, listener, stream, queued=False):
        self.listener = listener
        self.stream = stream
        self.queued = queued
        self._info = None

    @property
    def engine(self):
        engines = EngineStatus()
        if self.stream.phase == "upload":
            return engines.STATUS_TGRAM
        if self.stream.phase == "split":
            return engines.STATUS_FFMPEG
        return engines.STATUS_QBIT

    async def update(self):
        self._info = await get_download(self.stream.tag, self._info)

    async def status(self):
        await self.update()
        phase = self.stream.phase
        if phase == "upload":
            return MirrorStatus.STATUS_UPLOAD
        if phase == "split":
            return MirrorStatus.STATUS_SPLIT
        if phase == "release":
            return MirrorStatus.STATUS_CHECK
        state = self._info.state if self._info else ""
        if self.queued or state == "queuedDL":
            return MirrorStatus.STATUS_QUEUEDL
        if state in ["checkingUP", "checkingDL", "checkingResumeData"]:
            return MirrorStatus.STATUS_CHECK
        if state in ["stoppedDL", "stoppedUP"]:
            return MirrorStatus.STATUS_PAUSED
        return MirrorStatus.STATUS_DOWNLOAD

    def _current(self):
        size = self.listener.subsize or 0
        phase = self.stream.phase
        if phase == "upload" and self.stream.uploader is not None:
            done = max(
                self.stream.uploader.processed_bytes - self.stream.upload_base, 0
            )
            elapsed = time() - self.stream.upload_start
            speed = done / elapsed if elapsed > 0 else 0
            eta = (size - done) / speed if speed else 0
            percent = done / size * 100 if size else 0
        elif phase == "split" and self.stream.ffmpeg is not None:
            ffmpeg = self.stream.ffmpeg
            done = ffmpeg.processed_bytes
            speed = ffmpeg.speed_raw
            eta = ffmpeg.eta_raw
            percent = ffmpeg.progress_raw
        elif phase == "download" and self._info is not None:
            percent = self._info.progress * 100
            done = int(self._info.progress * self._info.size)
            speed = self._info.dlspeed
            eta = self._info.eta.total_seconds()
        else:
            done = speed = eta = percent = 0
        return min(done, size) if size else done, speed, eta, min(percent, 100)

    def progress(self):
        return f"{round(self._current()[3], 2)}%"

    def processed_bytes(self):
        return get_readable_file_size(self._current()[0])

    def speed(self):
        return f"{get_readable_file_size(self._current()[1])}/s"

    def eta(self):
        eta = self._current()[2]
        return get_readable_time(eta) if eta else "-"

    def size(self):
        return get_readable_file_size(self.stream.total_size)

    def name(self):
        return self.listener.name

    def seeders_num(self):
        return self._info.num_seeds if self._info else 0

    def leechers_num(self):
        return self._info.num_leechs if self._info else 0

    def task(self):
        return self

    def gid(self):
        return self.stream.hash[:12]

    def hash(self):
        return self.stream.hash

    async def cancel_task(self):
        if self.queued:
            LOGGER.info(f"Cancelling QueueDL: {self.name()}")
            msg = "task have been removed from queue/download"
        else:
            LOGGER.info(f"Cancelling Smart Leech: {self.name()}")
            msg = "Stopped by user!"
        await self.stream.cancel(msg)
