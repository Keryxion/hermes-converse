"""Local audio diagnostics gated by two explicit debug flags."""
import asyncio
import copy
import errno
from collections import OrderedDict, deque
from contextlib import contextmanager, nullcontext, suppress
import fcntl
import json
import logging
import math
import os
import re
import shutil
from pathlib import Path
import stat
import struct
import threading
import time
import uuid
import wave

log = logging.getLogger(__name__)
ROOT = Path.home() / '.hermes/logs/converse-recordings'
MAX_RECORDINGS = 1000
MAX_AGE_SECONDS = 7 * 24 * 60 * 60
MAX_DURATION_SECONDS = 24 * 60 * 60
MIN_FREE_BYTES = 1024 ** 3
MAX_PCM_BYTES = 48000 * 2 * 60
QUEUE_SIZE = 2048
PRE_ROLL_SECONDS = 1.2
WAKE_TIMEOUT_SECONDS = 10


class _Audio(bytes):
    def __new__(cls, data):
        item = super().__new__(cls, data)
        item.timestamp = int(time.time() * 1000)
        return item


def _enabled():
    return (os.environ.get('HERMES_VOICE_DEBUG') == '1'
            and os.environ.get('HERMES_CONVERSE_SERVER_RECORDING') == '1')


@contextmanager
def _locked_directory(*, create=False, lock=True):
    if create:
        ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise PermissionError('diagnostic directory must be owned by the service user')
        if lock:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def _prune(directory, *, reserve=False):
    """Count retained stems, including legacy captures and sidecars without audio."""
    groups = {}
    cutoff = time.time() - MAX_AGE_SECONDS
    for name in os.listdir(directory):
        stem, _, suffix = name.rpartition('.')
        if ((stem.startswith('input-') and suffix in ('wav', 'jsonl'))
                or (stem.startswith('capture-') and suffix in ('wav', 'json'))):
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stem.endswith('-output'):
                stem, suffix = stem[:-7], 'output'
            groups.setdefault(stem, {})[suffix] = (name, info)
    for stem, files in sorted(groups.items(), key=lambda pair: max(info.st_mtime for _, info in pair[1].values())):
        if (not reserve or len(groups) < MAX_RECORDINGS) and any(info.st_mtime > cutoff for _, info in files.values()):
            continue
        timeline = files.get('jsonl')
        fd = None
        try:
            if timeline is not None and stat.S_ISREG(timeline[1].st_mode):
                try:
                    fd = os.open(timeline[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                except FileNotFoundError:
                    pass
                if fd is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue  # a recorder still owns this set
            for name, info in files.values():
                if not stat.S_ISDIR(info.st_mode):
                    with suppress(FileNotFoundError):
                        os.unlink(name, dir_fd=directory)
            if not any(stat.S_ISDIR(info.st_mode) for _, info in files.values()):
                del groups[stem]
        finally:
            if fd is not None:
                os.close(fd)
    return len(groups)


def _prune_staging():
    directory = ROOT / 'negative-samples'
    if directory.is_symlink() or not directory.is_dir():
        return
    for entry in directory.iterdir():
        if not re.fullmatch(r'\.sample-[a-f0-9]{32}', entry.name):
            continue
        fd = None
        try:
            fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            shutil.rmtree(entry)
        except (FileNotFoundError, BlockingIOError, NotADirectoryError):
            pass
        finally:
            if fd is not None:
                os.close(fd)


def _cleanup():
    try:
        with _locked_directory() as directory:
            _prune(directory)
            _prune_staging()
            _prune_turn_log_temps(directory)
        if not _turn_log_lock.acquire(blocking=False):
            return
        try:
            with _locked_directory(lock=False) as directory:
                try:
                    size = os.stat('turns.jsonl', dir_fd=directory, follow_symlinks=False).st_size
                except FileNotFoundError:
                    size = 0
                if size > TURN_LOG_MAX_BYTES:
                    _compact_turn_log(directory, maintenance=True)
        finally:
            _turn_log_lock.release()
    except (FileNotFoundError, BlockingIOError):
        pass
    except OSError:
        log.warning('diagnostic retention cleanup failed', exc_info=True)


async def maintenance(app):
    async def purge():
        while True:
            await asyncio.to_thread(_cleanup)
            await asyncio.sleep(3600)

    task = asyncio.create_task(purge())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def _open_private(directory, name, mode):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    try:
        return os.fdopen(fd, mode, buffering=0)
    except Exception:
        os.close(fd)
        raise


class _Files:
    """Only the recording worker accesses open files."""
    def __init__(self, session):
        self.session = session
        self.wav = self.events = self._wav_file = None
        self.output = self._output_file = None
        self.output_bytes = 0
        self.bytes = self.event_count = 0
        self._rms_sum = self._rms_count = 0
        self._carry = b''
        self._pcm_epoch = None
        self._stem = None
        self._directory_identity = None
        self.start_ms = None
        self.start_reason = 'activity'
        self.output_turn_id = None

    def open(self):
        try:
            with _locked_directory(create=True) as directory:
                space = os.fstatvfs(directory)
                # Low on disk: still expire old sets, but do not evict one for a set that will not be written.
                low = space.f_bavail * space.f_frsize < MIN_FREE_BYTES
                retained = _prune(directory, reserve=not low)
                if not _enabled():
                    return False
                if low:
                    log.warning('diagnostic recording skipped: under %d bytes free', MIN_FREE_BYTES)
                    return False
                if retained >= MAX_RECORDINGS:
                    return False
                stem = 'input-' + uuid.uuid4().hex
                try:
                    self.events = _open_private(directory, stem + '.jsonl', 'wb')
                    fcntl.flock(self.events, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._stem = stem
                    info = os.fstat(directory)
                    self._directory_identity = (info.st_dev, info.st_ino)
                except Exception:
                    self.close()
                    # A partial pair still counts against retention if removal fails.
                    for suffix in ('.wav', '.jsonl', '-output.wav'):
                        with suppress(OSError):
                            os.unlink(stem + suffix, dir_fd=directory)
                    raise
        except BlockingIOError:
            return False
        self.event('recording_started', unix_ms=self.start_ms or int(time.time() * 1000),
                   reason=self.start_reason, session_id=self.session.session_id,
                   rate=self.session._input_rate, output_rate=getattr(self.session, "_recording_output_rate", 24000),
                   device_name=getattr(self.session, "device_name", None),
                   vad=self.session._detector.name)
        return True

    def event(self, kind, **data):
        if _enabled():
            line = (json.dumps({'event': kind, 'unix_ms': int(time.time() * 1000), **data}) + '\n').encode()
            self.events.write(line)
            self.event_count += 1

    def _current(self):
        """Check the timeline and each audio file that has actually been created."""
        if self._stem is None:
            return False
        try:
            info = os.stat(ROOT, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != self._directory_identity:
                return False
            for suffix, handle in (('.wav', self._wav_file), ('.jsonl', self.events),
                                   ('-output.wav', self._output_file)):
                if handle is None:
                    continue
                named = os.stat(ROOT / (self._stem + suffix), follow_symlinks=False)
                opened = os.fstat(handle.fileno())
                if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
                    return False
            return True
        except FileNotFoundError:
            return False

    def _audio_file(self, direction):
        output = direction == 'output'
        wav = self.output if output else self.wav
        if wav is None:
            with _locked_directory() as directory:
                handle = _open_private(directory, self._stem + ('-output.wav' if output else '.wav'), 'wb')
                wav = wave.open(handle, 'wb')
                if output:
                    self._output_file, self.output = handle, wav
                else:
                    self._wav_file, self.wav = handle, wav
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(getattr(self.session, '_recording_output_rate', 24000)
                                 if output else self.session._input_rate)
                info = os.fstat(handle.fileno())
                self.event('audio_file', direction=direction, file_dev=info.st_dev, file_ino=info.st_ino)
        return wav

    def _reopened(self):
        pass

    def write(self, item):
        if not _enabled():
            return False
        if not self._current():
            output_turn = self.output_turn_id
            self.close()
            _Files.__init__(self, self.session)
            self.start_reason = 'files_replaced'
            self.output_turn_id = output_turn
            try:
                if not self.open():
                    return False
                self._reopened()
            except FileNotFoundError:
                # Another deletion raced reopening; retry on the next queued event.
                self.close()
                return True
        if isinstance(item, dict):
            self.event(item['event'], **{k: v for k, v in item.items() if k != 'event'})
            return True
        if isinstance(item, tuple):
            data, timestamp = item
            if not data:
                return True
            wav = self._audio_file('output')
            wav.writeframes(data)
            self.event('audio', direction='output', received_unix_ms=timestamp,
                       offset_samples=self.output_bytes // 2, samples=len(data) // 2,
                       turn_id=self.output_turn_id)
            self.output_bytes += len(data)
            return True
        if not item:  # mute boundary: never join a sample across it
            self._carry = b''
            return True
        epoch = getattr(item, 'pcm_epoch', None)
        if epoch != self._pcm_epoch:
            self._carry, self._pcm_epoch = b'', epoch
        chunk = self._carry + item
        end = len(chunk) - len(chunk) % 2
        chunk, self._carry = chunk[:end], chunk[end:]
        if not chunk:
            return True
        wav = self._audio_file('input')
        sample_end = getattr(item, 'sample_end', None)
        self.event('audio', direction='input', received_unix_ms=getattr(item, 'timestamp', None),
                   input_start_sample=sample_end - len(chunk) // 2 if sample_end is not None else None,
                   offset_samples=self.bytes // 2, samples=len(chunk) // 2)
        rate = self.session._input_rate
        # Bound each write and recheck the recording gate between chunks.
        chunk_size = max(2, (rate // 10) * 2)
        for start in range(0, len(chunk), chunk_size):
            if not _enabled():
                return False
            part = chunk[start:start + chunk_size]
            wav.writeframes(part)
            for index, (sample,) in enumerate(struct.iter_unpack('<h', part)):
                self._rms_sum += sample * sample
                self._rms_count += 1
                if self._rms_count >= rate // 10:
                    offset = (self.bytes // 2 + index + 1 - self._rms_count) * 1000 / rate
                    self.event('rms', offset_ms=round(offset),
                               rms=round(math.sqrt(self._rms_sum / self._rms_count), 2))
                    self._rms_sum = self._rms_count = 0
            self.bytes += len(part)
        return _enabled()

    def close(self):
        wav, events, wav_file = self.wav, self.events, self._wav_file
        self.wav = self.events = self._wav_file = None
        self._stem = self._directory_identity = None
        output, output_file = self.output, self._output_file
        self.output = self._output_file = None
        for handle in (wav, output, wav_file, output_file, events):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    log.warning('diagnostic recording close failed', exc_info=True)


class _ConversationFiles(_Files):
    """Worker-owned conversation boundaries and bounded idle pre-roll."""
    def __init__(self, session):
        super().__init__(session)
        self.pre_roll = deque()
        self.pre_roll_bytes = 0
        self.pre_roll_sample_from = None
        self.deadline = None
        self.captures = set()
        self.turns = set()
        self.draining = set()
        self.claims = set()
        self.had_turn = False
        self.standby = False
        self.last_turn = None
        self.closed_turns = deque(maxlen=256)
        self.conversation_turns = set()
        self.conversation_captures = set()
        self.closed_captures = deque(maxlen=256)
        self.capture_files = session.__dict__.setdefault('_recording_capture_files', OrderedDict())
        self.capture_times = {}
        self.capture_ends = {}
        # The session survives socket reconnects. Keep unfinished rows with it until completion.
        self.turn_rows = session.__dict__.setdefault('_recording_turn_rows', {})
        self.negative_jobs = []
        self.report_committed = False
        self.wake_deadline = None
        self.capture_failure = None
        self.active = False

    def _reopened(self):
        for cid in self.captures:
            self.event('diagnostic', frame={'type': 'capture_started', 'capture_id': cid,
                                             'wake': False, 'resumed': True})
        for tid in self.turns | self.draining:
            self.event('diagnostic', frame={'type': 'turn_started', 'turn_id': tid,
                                             'capture_id': None, 'source': 'resume'})

    def _buffer(self, item):
        now = int(time.time() * 1000)
        timestamp = (item.timestamp if isinstance(item, _Audio) else
                     item.get('received_unix_ms', now) if isinstance(item, dict) else now)
        self.pre_roll.append((timestamp, item))
        if isinstance(item, bytes):
            self.pre_roll_bytes += len(item)
        self._trim_pre_roll(now, getattr(item, 'sample_keep_from', None))

    def _trim_pre_roll(self, now, sample_from=None):
        if isinstance(sample_from, int):
            self.pre_roll_sample_from = sample_from
        if self.pre_roll_sample_from is not None:
            # Unconsumed samples in a network burst may precede the delayed onset diagnostic.
            # Keep that backlog (bounded by MAX_PCM_BYTES), plus the ordinary pre-roll.
            retained = deque()
            for timestamp, old in self.pre_roll:
                end = getattr(old, 'sample_end', None)
                if isinstance(end, int):
                    trim = min(len(old), max(0, self.pre_roll_sample_from - (end - len(old) // 2)) * 2)
                    if trim == len(old):
                        continue
                    if trim:
                        keep = _Audio(old[trim:])
                        keep.timestamp, keep.sample_end = timestamp, end
                        keep.pcm_epoch = getattr(old, 'pcm_epoch', None)
                        old = keep
                elif timestamp < now - PRE_ROLL_SECONDS * 1000:
                    continue
                retained.append((timestamp, old))
            self.pre_roll = retained
            self.pre_roll_bytes = sum(len(old) for _, old in retained if isinstance(old, bytes))
            while self.pre_roll and (len(self.pre_roll) > QUEUE_SIZE or self.pre_roll_bytes > MAX_PCM_BYTES):
                timestamp, old = self.pre_roll.popleft()
                if isinstance(old, bytes):
                    excess = self.pre_roll_bytes - MAX_PCM_BYTES
                    self.pre_roll_bytes -= len(old)
                    if 0 < excess < len(old) and len(self.pre_roll) < QUEUE_SIZE:
                        keep = _Audio(old[(excess + 1) // 2 * 2:])
                        keep.timestamp, keep.sample_end = timestamp, getattr(old, 'sample_end', None)
                        keep.pcm_epoch = getattr(old, 'pcm_epoch', None)
                        self.pre_roll.appendleft((timestamp, keep))
                        self.pre_roll_bytes += len(keep)
            return

        limit = int(self.session._input_rate * 2 * PRE_ROLL_SECONDS)
        while self.pre_roll and (len(self.pre_roll) > QUEUE_SIZE
                                 or self.pre_roll[0][0] < now - PRE_ROLL_SECONDS * 1000
                                 or self.pre_roll_bytes > limit):
            timestamp, old = self.pre_roll.popleft()
            if isinstance(old, bytes):
                excess = self.pre_roll_bytes - limit
                if 0 < excess < len(old) and timestamp >= now - PRE_ROLL_SECONDS * 1000:
                    # Trim by complete samples, keeping the packet's original receipt timestamp.
                    keep = _Audio(old[(excess + 1) // 2 * 2:])
                    keep.timestamp = old.timestamp
                    keep.sample_end = getattr(old, 'sample_end', None)
                    keep.pcm_epoch = getattr(old, 'pcm_epoch', None)
                    self.pre_roll.appendleft((timestamp, keep))
                    self.pre_roll_bytes -= len(old) - len(keep)
                    break
                self.pre_roll_bytes -= len(old)

    def finish(self, reason):
        if self.events is not None and self._current():
            self.event('recording_ended', reason=reason)
        self.closed_turns.extend(self.conversation_turns)
        self.closed_captures.extend(self.conversation_captures)
        self.conversation_turns.clear()
        self.conversation_captures.clear()
        self.close()
        _Files.__init__(self, self.session)
        self.pre_roll.clear()
        self.pre_roll_bytes = 0
        self.pre_roll_sample_from = None
        self.captures.clear()
        self.turns.clear()
        self.draining.clear()
        self.claims.clear()
        self.had_turn = self.standby = False
        self.last_turn = self.deadline = self.wake_deadline = None
        self.capture_times = {cid: t for cid, t in self.capture_times.items() if cid in self.closed_captures}
        self.capture_ends = {cid: t for cid, t in self.capture_ends.items() if cid in self.closed_captures}
        self.active = False

    def timeout(self):
        self.finish('max_age' if self.deadline is not None and time.monotonic() >= self.deadline
                    else 'wake_timeout')

    def write(self, item):
        frame = item.get('frame', {}) if isinstance(item, dict) else {}
        if not isinstance(frame, dict):
            frame = {}
        kind, tid, cid = frame.get('type'), frame.get('turn_id'), frame.get('capture_id')
        direction = item.get('event') if isinstance(item, dict) else None
        if direction == 'diagnostic' and kind in ('false_wake', 'review_requested'):
            return self.commit_report(item) and self.mirror_report(item)
        if ((tid and tid in self.closed_turns) or
                (cid and cid in self.closed_captures and
                 not (direction == 'diagnostic' and kind == 'false_wake'))):
            return True  # a late report from an already-closed conversation
        if direction == 'diagnostic' and kind == 'transcript':
            self.log_turn_frame(frame, item.get('received_unix_ms') or int(time.time() * 1000))
        wake = direction == 'client' and kind in ('wake', 'heard')
        capture = direction == 'diagnostic' and kind == 'capture_started'
        turn = direction == 'diagnostic' and kind == 'turn_started'
        if not self.active:
            if not (wake or capture or turn):
                # Reply bytes and old turn frames cannot become another conversation's pre-roll.
                if isinstance(item, bytes) or (isinstance(item, dict) and not tid):
                    self._buffer(item)
                return True
            self._trim_pre_roll(int(time.time() * 1000), frame.get('input_start_sample'))
            self.start_ms = min([int(time.time() * 1000),
                                 *(t - len(data) * 500 // self.session._input_rate
                                   if isinstance(data, bytes) else t for t, data in self.pre_roll)])
            self.start_reason = 'wake' if wake else 'capture' if capture else 'turn'
            try:
                if not self.open():
                    return False
            except FileNotFoundError:
                self.close()  # a deletion raced opening; _Files.write retries below
            self.active = True
            self.deadline = time.monotonic() + MAX_DURATION_SECONDS
            for _, buffered in self.pre_roll:
                if not super().write(buffered):
                    return False
            self.pre_roll.clear()
            self.pre_roll_bytes = 0
        self.pre_roll_sample_from = None
        if kind == 'speaking' and tid:
            self.output_turn_id = tid
        if not super().write(item):
            return False
        if direction == 'diagnostic' and kind != 'transcript':
            self.log_turn_frame(frame, item.get('received_unix_ms') or int(time.time() * 1000))
        reason = None
        if wake:
            self.claims.add(frame.get('claim_id'))
            if not self.had_turn and not self.captures:
                self.wake_deadline = time.monotonic() + WAKE_TIMEOUT_SECONDS
        elif capture:
            self.capture_files[cid] = self._stem
            self.capture_files.move_to_end(cid)
            pinned = (getattr(self.session, '_wake_capture', None) or {}).get('capture_id')
            while len(self.capture_files) > 256:
                expired = next(key for key in self.capture_files if key != pinned)
                self.capture_files.pop(expired)
            self.capture_times[cid] = item.get('received_unix_ms') or int(time.time() * 1000)
            self.captures.add(cid)
            self.conversation_captures.add(cid)
            self.wake_deadline = None
            self.capture_failure = None
        elif turn:
            self.had_turn = True
            self.last_turn = tid
            self.turns.add(tid)
            self.conversation_turns.add(tid)
            self.captures.discard(cid)
            self.standby = False
            self.wake_deadline = None
        elif direction == 'diagnostic' and kind == 'capture_finished':
            if frame.get('outcome') != 'request':
                self.captures.discard(cid)
                if not self.had_turn:
                    reason = self.capture_failure or frame.get('outcome', 'capture_failed')
        elif direction == 'diagnostic' and kind in ('stt_error', 'stt_skipped'):
            self.capture_failure = frame.get('reason', kind)
        elif direction == 'diagnostic' and kind == 'turn_finished':
            self.turns.discard(tid)
            if frame.get('playback_pending'):
                self.draining.add(tid)
            if tid == self.last_turn:
                self.standby = frame.get('next_action') == 'standby'
        elif direction == 'diagnostic' and kind == 'playback_ended':
            self.draining.discard(tid)
        elif direction == 'client' and kind == 'state' and frame.get('state') == 'standby':
            if not tid or tid == self.last_turn:
                self.standby = True
        elif direction == 'server' and kind == 'wake_deny':
            self.claims.discard(frame.get('claim_id'))
            if not self.claims and not self.had_turn:
                reason = 'wake_denied'
        if not self.captures and not self.turns and not self.draining:
            if self.standby:
                reason = 'standby'
            if reason:
                self.finish(reason)
        return True

    def commit_report(self, item):
        self.report_committed = False
        self.log_turn_frame(item['frame'], item.get('received_unix_ms') or int(time.time() * 1000))
        return self.report_committed

    def mirror_report(self, item):
        # The index is authoritative; the source timeline is only a best-effort mirror.
        return super().write(item) if self.active else True

    def log_turn_frame(self, frame, timestamp):
        kind, tid = frame.get('type'), frame.get('turn_id')
        if kind == 'endpoint':
            self.capture_ends[frame.get('capture_id')] = timestamp
        if kind in ('false_wake', 'review_requested'):
            self.report_committed = False
            cid = frame.get('capture_id')
            marker = {'event': kind, 'unix_ms': timestamp, 'session_id': self.session.session_id,
                      'recording': self.capture_files.get(cid), **frame}
            if not append_turn_log(marker):
                return
            self.report_committed = True
            if kind == 'false_wake':
                self.negative_jobs.append((marker, self.capture_files.get(cid), copy.deepcopy(self.turn_rows)))
            return
        if tid is None or kind not in ('transcript', 'turn_started', 'turn_finished'):
            return
        row = self.turn_rows.setdefault(tid, {'event': 'turn', 'turn_id': tid,
            'session_id': self.session.session_id, 'device_name': getattr(self.session, 'device_name', None),
            'conversation_id': getattr(self.session, 'conversation_id', None),
            'unix_ms': timestamp, 'transcript': '', 'reply': ''})
        if kind == 'transcript':
            if frame.get('role') == 'user':
                row['transcript'] = frame.get('text', '')
                row['activation'] = frame.get('activation')
            elif frame.get('role') == 'assistant':
                row['reply'] += frame.get('text', '')
        elif kind == 'turn_started':
            cid = frame.get('capture_id')
            sources = row.setdefault('recordings', [])
            if self._stem not in sources:
                sources.append(self._stem)
            if 'recording' not in row or (cid is not None and row.get('capture_id') is None):
                # The old writer may drain its original start after the new writer's resume.
                if cid is not None:
                    sources.remove(self._stem)
                    sources.insert(0, self._stem)
                row.update(capture_id=cid, recording=self._stem,
                           start_ms=self.capture_times.get(cid, timestamp) - 1200,
                           user_end_ms=self.capture_ends.get(cid, timestamp),
                           microphone=self._stem + '.wav', reply_audio=self._stem + '-output.wav')
        elif kind == 'turn_finished':
            row.update(end_ms=frame.get('end_ms', timestamp), outcome=frame.get('outcome'))
            for field in ('transcript', 'reply'):
                if isinstance(frame.get(field), str):
                    row[field] = frame[field]
            _complete_turn(self.session, tid)


async def _short_io(operation, *args):
    worker = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise


async def _json_lines(path):
    """Read a fixed file snapshot in bounded batches, without holding a recorder lock."""
    fd = await _short_io(os.open, path, os.O_RDONLY | os.O_NOFOLLOW)
    handle = os.fdopen(fd, 'rb')
    try:
        remaining = (await _short_io(os.fstat, fd)).st_size
        pending = b''
        while remaining:
            data = await _short_io(handle.read, min(65536, remaining))
            if not data:
                break
            remaining -= len(data)
            lines = (pending + data).split(b'\n')
            pending = lines.pop()
            for line in lines:
                with suppress(ValueError):
                    row = json.loads(line)
                    if isinstance(row, dict):
                        yield row
    finally:
        await _short_io(handle.close)


async def _negative_write(armed, operation, *args, size=0):
    def write():
        # A short chunk shares mute's privacy gate, never the recorders' global write lock.
        with _privacy_lock:
            if not armed() or _mute_disarmed or not _enabled():
                raise OSError('negative preservation disarmed')
            space = os.statvfs(ROOT)
            if space.f_bavail * space.f_frsize < MIN_FREE_BYTES + size:
                raise OSError('negative preservation: disk reserve reached')
            return operation(*args)
    return await _short_io(write)


async def preserve_negative(marker, source_stem, pending, armed=lambda: True):
    """Stream only the target capture and its reply into a private, atomic saved sample."""
    cid = marker['capture_id']
    if not re.fullmatch(r'[a-f0-9]{32}', cid):
        return
    target = next((r for r in pending.values() if r.get('capture_id') == cid), None)
    async for row in _json_lines(ROOT / 'turns.jsonl'):
        if row.get('event') == 'turn' and row.get('capture_id') == cid:
            target = row
    if target is not None and target.get('turn_id') == marker.get('turn_id'):
        return
    stem = target['recording'] if target else source_stem
    def timeline(name):
        if not isinstance(name, str) or not re.fullmatch(r'input-[a-f0-9]{32}', name):
            raise OSError('invalid source recording')
        return _json_lines(ROOT / (name + '.jsonl'))
    def timestamp(e):
        return e.get('received_unix_ms', e.get('unix_ms', 0))
    started = endpoint = claim = target_turn = None
    async for event in timeline(stem):
        frame = event.get('frame')
        frame = frame if isinstance(frame, dict) else {}
        if event.get('event') == 'diagnostic' and frame.get('capture_id') == cid:
            if frame.get('type') == 'capture_started': started = event
            elif frame.get('type') == 'endpoint': endpoint = event
            elif frame.get('type') == 'turn_started': target_turn = frame.get('turn_id')
        if event.get('event') == 'client' and frame.get('type') == 'wake' and frame.get('claim_id') == marker.get('claim_id'):
            claim = event
    if started is None or target_turn is not None and target_turn == marker.get('turn_id'):
        return
    first = timestamp(claim or started) - 1200
    last = timestamp(endpoint) if endpoint else (target or {}).get('user_end_ms', timestamp(started))
    capture_first = started['frame'].get('input_start_sample')
    capture_last = endpoint['frame'].get('input_end_sample') if endpoint else None
    if not isinstance(capture_first, int) or not isinstance(capture_last, int) or capture_last <= capture_first:
        return  # Never infer capture ownership from receipt time of an entire network burst.
    directory = ROOT / 'negative-samples'
    destination = directory / cid
    temp = directory / ('.sample-' + uuid.uuid4().hex)
    lease = None
    def prepare():
        nonlocal lease
        with _locked_directory():
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink():
                raise OSError('negative-samples is a symlink')
            if destination.exists():
                return False
            temp.mkdir(mode=0o700)
            lease = os.open(temp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
    def open_input(name, direction, identity):
        fd = os.open(ROOT / (name + ('.wav' if direction == 'input' else '-output.wav')),
                     os.O_RDONLY | os.O_NOFOLLOW)
        handle = os.fdopen(fd, 'rb')
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != (identity['file_dev'], identity['file_ino']):
                raise OSError('source audio was replaced')
            return handle, wave.open(handle, 'rb')
        except BaseException:
            handle.close()
            raise
    def open_output(filename, rate):
        fd = os.open(temp / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        handle = os.fdopen(fd, 'wb', buffering=0)
        wav = wave.open(handle, 'wb')
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(rate)
        return handle, wav
    def close_wave(pair):
        if pair is not None:
            # Closing can only patch metadata; no queued PCM is written after disarm.
            pair[1].close()
            pair[0].close()
    async def audio(name, direction, filename):
        identity = None
        incoming = outgoing = None
        try:
            async for event in timeline(name):
                if event.get('event') == 'audio_file' and event.get('direction') == direction:
                    identity = event
                if event.get('event') != 'audio' or event.get('direction') != direction:
                    continue
                if direction == 'output' and (target_turn is None or event.get('turn_id') != target_turn):
                    continue
                if identity is None:
                    raise OSError('source audio has no recorded file identity')
                if incoming is None:
                    incoming = await _short_io(open_input, name, direction, identity)
                wav = incoming[1]
                rate = wav.getframerate()
                count, offset = event['samples'], event['offset_samples']
                if direction == 'input':
                    stream_start = event.get('input_start_sample')
                    if not isinstance(stream_start, int):
                        raise OSError('source audio has no recorded sample boundary')
                    lo, hi = max(0, capture_first - stream_start), min(count, capture_last - stream_start)
                else:
                    lo, hi = 0, count
                hi = min(hi, wav.getnframes() - offset)
                while hi > lo:
                    amount = min(hi - lo, 32768)
                    def read(position=offset + lo, amount=amount):
                        wav.setpos(position)
                        return wav.readframes(amount)
                    data = await _short_io(read)
                    if not data:
                        break
                    if outgoing is None:
                        outgoing = await _negative_write(armed, open_output, filename, rate, size=128)
                    await _negative_write(armed, outgoing[1].writeframesraw, data, size=len(data) + 128)
                    lo += len(data) // 2
            return outgoing is not None
        finally:
            await _short_io(close_wave, outgoing)
            await _short_io(close_wave, incoming)
    try:
        retry_until = asyncio.get_running_loop().time() + 5
        while True:
            try:
                if not await _negative_write(armed, prepare):
                    return
                break
            except BlockingIOError:
                if asyncio.get_running_loop().time() >= retry_until:
                    raise
                await asyncio.sleep(.025)  # No worker or privacy lock is held while waiting.

        if not await audio(stem, 'input', 'microphone.wav'):
            return
        replies = []
        for i, name in enumerate((target or {}).get('recordings', [stem])):
            filename = f'reply-{i}.wav'
            if await audio(name, 'output', filename):
                replies.append(filename)
        report = {'marker': marker, 'turn': target, 'source_recording': stem,
                  'captured_unix_ms': timestamp(started), 'start_ms': first, 'end_ms': last,
                  'input_start_sample': capture_first, 'input_end_sample': capture_last,
                  'microphone': 'microphone.wav', 'replies': replies}
        data = json.dumps(report).encode()
        fd = await _negative_write(armed, os.open, temp / 'report.json',
                                   os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        handle = os.fdopen(fd, 'wb', buffering=0)
        try:
            for start in range(0, len(data), 65536):
                chunk = data[start:start+65536]
                if await _negative_write(armed, handle.write, chunk, size=len(chunk)) != len(chunk):
                    raise OSError('incomplete negative report write')
        finally:
            await _short_io(handle.close)
        await _negative_write(armed, os.rename, temp, destination)
    finally:
        try:
            if await _short_io(temp.exists):
                await _short_io(shutil.rmtree, temp)
        finally:
            if lease is not None:
                await _short_io(os.close, lease)


def _finish_detached(session, frame):
    if not _enabled() or _mute_disarmed or getattr(session, '_diagnostic_disarmed', False):
        return
    rows = getattr(session, '_recording_turn_rows', {})
    row = rows.get(frame.get('turn_id'))
    if row is None:
        return
    row.update(end_ms=frame.get('end_ms', int(time.time() * 1000)), outcome=frame.get('outcome'))
    for field in ('transcript', 'reply'):
        if isinstance(frame.get(field), str):
            row[field] = frame[field]
    _complete_turn(session, frame.get('turn_id'))


def _complete_turn(session, tid):
    pending = session.__dict__.setdefault('_recording_pending_completions', {})
    pending.setdefault(tid, time.monotonic() + TURN_LOG_RETRY_SECONDS)
    _flush_completions(session)


def _flush_completions(session):
    # Every caller holds _write_lock; pending ownership survives the source writer.
    pending = session.__dict__.setdefault('_recording_pending_completions', {})
    rows = session.__dict__.setdefault('_recording_turn_rows', {})
    next_attempt = session.__dict__.setdefault('_recording_completion_next', {})
    for tid, deadline in tuple(pending.items()):
        armed = (_enabled() and not _mute_disarmed
                 and not getattr(session, '_diagnostic_disarmed', False))
        row = rows.get(tid)
        now = time.monotonic()
        if armed and row is not None and now < deadline:
            if now < next_attempt.get(tid, 0):
                continue
            next_attempt[tid] = now + .1
            try:
                if not append_turn_log(row, deadline=deadline):
                    continue
            except OSError as exc:
                if exc.errno != errno.EFBIG:
                    continue
                log.warning('discarding oversized turn index row: %s', tid)
        elif armed and row is not None:
            log.warning('turn index retry expired: %s', tid)
        rows.pop(tid, None)
        pending.pop(tid, None)
        next_attempt.pop(tid, None)


TURN_LOG_MAX_BYTES = 16 * 1024 * 1024
TURN_LOG_RETRY_SECONDS = 5
_turn_log_lock = threading.Lock()


def _prune_turn_log_temps(directory):
    # The caller holds the directory lock, also used while creating a writer's lease.
    for name in os.listdir(directory):
        if not re.fullmatch(r'turns-[a-f0-9]{32}\.tmp', name):
            continue
        fd = None
        try:
            if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                continue
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                continue
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.unlink(name, dir_fd=directory)
        except (FileNotFoundError, BlockingIOError):
            pass
        finally:
            if fd is not None:
                os.close(fd)


def _turn_log_has_space(directory, size):
    space = os.fstatvfs(directory)
    allocation = math.ceil(size / space.f_frsize) * space.f_frsize
    return space.f_bavail * space.f_frsize >= MIN_FREE_BYTES + allocation


def _repair_turn_log(fd, mutate=None):
    end = os.lseek(fd, 0, os.SEEK_END)
    if not end or os.pread(fd, 1, end - 1) == b'\n':
        return end
    # A process may have stopped mid-write. Discard only its unterminated suffix.
    position = end
    while position:
        start = max(0, position - 65536)
        chunk = os.pread(fd, position - start, start)
        newline = chunk.rfind(b'\n')
        if newline >= 0:
            position = start + newline + 1
            break
        position = start
    if mutate is None:
        os.ftruncate(fd, position)
    else:
        mutate(os.ftruncate, fd, position)
    return position


def _index_write(operation, *args, maintenance=False, deadline=None, **kwargs):
    # Append callers already hold _write_lock. Maintenance takes it for short mutations only.
    with _write_lock if maintenance else nullcontext():
        if (not _enabled() or _mute_disarmed
                or (deadline is not None and time.monotonic() >= deadline)):
            raise InterruptedError('turn index write no longer authorized')
        return operation(*args, **kwargs)


def _compact_turn_log(directory, *, maintenance=False, deadline=None):
    name = 'turns-' + uuid.uuid4().hex + '.tmp'
    def mutate(operation, *args, **kwargs):
        return _index_write(operation, *args, maintenance=maintenance, deadline=deadline, **kwargs)
    def create():
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            target = _open_private(directory, name, 'wb')
            try:
                fcntl.flock(target.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                target.close()
                raise
            return target
        finally:
            fcntl.flock(directory, fcntl.LOCK_UN)
    try:
        if not _enabled() or _mute_disarmed:
            return False
        fd = os.open('turns.jsonl', os.O_RDWR | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, 'rb') as source:
            end = _repair_turn_log(fd, mutate)
            if maintenance and end <= TURN_LOG_MAX_BYTES:
                return True
            source.seek(max(0, end - TURN_LOG_MAX_BYTES))
            window = source.read(TURN_LOG_MAX_BYTES)
        newest = window.rfind(b'\n', 0, len(window) - 1) + 1
        cut = max(0, len(window) - TURN_LOG_MAX_BYTES // 2)
        if cut and window[cut - 1] != 10:
            cut = window.find(b'\n', cut) + 1
        tail = window[min(cut, newest):]
        if not _turn_log_has_space(directory, len(tail)):
            return False
        with mutate(create) as target:
            for start in range(0, len(tail), 65536):
                chunk = tail[start:start + 65536]
                if mutate(target.write, chunk) != len(chunk):
                    raise OSError('incomplete turn log compaction')
            mutate(os.rename, name, 'turns.jsonl', src_dir_fd=directory, dst_dir_fd=directory)
        return True
    except InterruptedError:
        return False
    finally:
        with suppress(OSError):
            os.unlink(name, dir_fd=directory)


def append_turn_log(row, *, deadline=None):
    """Append turn summaries and markers; retain a bounded tail without touching audio."""
    if not _enabled():
        return False
    data = (json.dumps(row) + '\n').encode()
    if len(data) > TURN_LOG_MAX_BYTES:
        raise OSError(errno.EFBIG, 'turn log row exceeds size cap')
    if not _turn_log_lock.acquire(blocking=False):
        return False
    committed = False
    try:
        with _locked_directory(create=True, lock=False) as directory:
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if not _turn_log_has_space(directory, len(data)):
                return False
            fd = os.open('turns.jsonl', os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                end = _repair_turn_log(fd, lambda op, *args: _index_write(op, *args, deadline=deadline))
            except BaseException:
                os.close(fd)
                raise
            if end > TURN_LOG_MAX_BYTES:
                os.close(fd)
                # A previous append committed but retention failed. Recover before permitting growth.
                try:
                    if not _compact_turn_log(directory, deadline=deadline):
                        return False
                except BlockingIOError:
                    if row.get('event') == 'turn':
                        raise
                    return False
                if not _turn_log_has_space(directory, len(data)):
                    return False
                fd = os.open('turns.jsonl', os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd, 'ab', buffering=0) as log_file:
                original_end = log_file.seek(0, os.SEEK_END)
                def write():
                    try:
                        if log_file.write(data) != len(data):
                            raise OSError('incomplete turn log write')
                    except BaseException:
                        log_file.truncate(original_end)
                        raise
                _index_write(write, deadline=deadline)
                committed = True
                try:
                    if os.fstat(log_file.fileno()).st_size > TURN_LOG_MAX_BYTES:
                        if not _compact_turn_log(directory):
                            log.warning('turn log compaction deferred: disk reserve or directory contention')
                except OSError:
                    log.warning('turn log compaction failed after append', exc_info=True)
    except OSError as exc:
        if committed:
            log.warning('turn index cleanup failed after committed append', exc_info=True)
            return True
        if isinstance(exc, InterruptedError):
            return False
        raise
    finally:
        _turn_log_lock.release()
    return True


_mute_disarmed = False
_privacy_lock = threading.Lock()
_write_lock = threading.Lock()
_recorders = set()


def disarm():
    global _mute_disarmed
    with _privacy_lock:
        _mute_disarmed = True
        for recorder in tuple(_recorders):
            recorder._disarmed = True
            recorder._loop.call_soon_threadsafe(recorder.close)
    # Wait until any already-started file operation has finished.
    with _write_lock:
        pass


class ServerRecording:
    def __init__(self, session, *, output_rate=24000):
        session._recording_output_rate = output_rate
        self._queue = None
        self._task = None
        self._queued_bytes = 0
        self._input_carry = b''
        self._input_pcm_epoch = None
        self._disarmed = False
        self._close_reason = 'disconnected'
        self._closing = False
        self._preservations = set()
        self._reports = set()
        self._loop = asyncio.get_running_loop()
        self._session = session
        lock = getattr(session, '_state_lock', None)
        if lock is not None:
            with lock, _privacy_lock:
                self._disarmed = session._diagnostic_disarmed or _mute_disarmed
                if _enabled() and not self._disarmed:
                    self._queue = asyncio.Queue(maxsize=QUEUE_SIZE + 2)
                    self._task = asyncio.create_task(self._run(session, self._queue))
                    session._diagnostic_recordings.add(self)
                    _recorders.add(self)
        else:
            with _privacy_lock:
                if _enabled() and not _mute_disarmed:
                    self._queue = asyncio.Queue(maxsize=QUEUE_SIZE + 2)
                    self._task = asyncio.create_task(self._run(session, self._queue))
                    _recorders.add(self)
        self._schedule_completions()

    def _write_if_armed(self, operation, *args):
        with _write_lock:
            if self._disarmed:
                return False
            return operation(*args)

    def _schedule_completions(self):
        session = self._session
        if not getattr(session, '_recording_pending_completions', None):
            return
        task = getattr(session, '_recording_index_task', None)
        if task is None or task.done():
            session._recording_index_task = asyncio.create_task(self._drain_completions())

    async def _drain_completions(self):
        def attempt():
            with _write_lock:
                _flush_completions(self._session)
        try:
            while getattr(self._session, '_recording_pending_completions', None):
                await _short_io(attempt)
                if getattr(self._session, '_recording_pending_completions', None):
                    await asyncio.sleep(.1)
        except Exception:
            log.warning('deferred turn index write failed', exc_info=True)

    async def _run(self, session, queue):
        files = _ConversationFiles(session)
        reason = 'disconnected'
        try:
            while _enabled() and not self._disarmed:
                deadlines = [d for d in (files.deadline, files.wake_deadline) if d is not None]
                # State uses monotonic seconds; asyncio deadlines use this loop's clock.
                remaining = min(deadlines) - time.monotonic() if deadlines else None
                try:
                    async with asyncio.timeout(remaining):
                        item = await queue.get()
                except TimeoutError:
                    await asyncio.to_thread(self._write_if_armed, files.timeout)
                    continue
                if item is None:
                    reason = self._close_reason
                    break
                if isinstance(item, bytes):
                    self._queued_bytes -= len(item)
                elif isinstance(item, tuple):
                    self._queued_bytes -= len(item[0])
                ack = item.pop('_ack', None) if isinstance(item, dict) else None
                files.report_committed = False
                try:
                    if ack is not None:
                        written = await asyncio.to_thread(self._write_if_armed, files.commit_report, item)
                        if not ack.done():
                            ack.set_result(bool(written))
                        self._preserve_pending(files)
                        if written:
                            written = await asyncio.to_thread(self._write_if_armed, files.mirror_report, item)
                    else:
                        written = await asyncio.to_thread(self._write_if_armed, files.write, item)
                        self._schedule_completions()
                finally:
                    if ack is not None and not ack.done():
                        ack.set_result(files.report_committed)
                    self._preserve_pending(files)
                if not written:
                    if ack is not None and not files.report_committed:
                        continue  # A rejected index marker must not stop independent source audio.
                    reason = 'recording_unavailable'
                    break
        except asyncio.CancelledError:
            reason = 'shutdown'
            raise
        except Exception:
            reason = 'writer_error'
            log.warning('diagnostic recording failed', exc_info=True)
        finally:
            self._queue = None
            for ack in tuple(self._reports):
                if not ack.done():
                    ack.set_result(False)
            lock = getattr(session, '_state_lock', None)
            if lock is not None:
                with lock:
                    session._diagnostic_recordings.discard(self)
            with _privacy_lock:
                _recorders.discard(self)
            # Only terminal metadata is allowed after disarming; queued PCM is discarded.
            def finish():
                with _write_lock:
                    files.finish('mute' if self._disarmed else reason)
            await asyncio.to_thread(finish)
            self._schedule_completions()

    def _preserve_pending(self, files):
        while files.negative_jobs:
            task = asyncio.create_task(self._preserve(*files.negative_jobs.pop(0)))
            self._preservations.add(task)
            task.add_done_callback(self._preservations.discard)

    async def wait_index(self):
        self._schedule_completions()
        task = getattr(self._session, '_recording_index_task', None)
        if task is not None:
            await asyncio.shield(task)

    async def finish_detached(self, frame):
        """Drain old source events, then finalize text metadata without opening any audio files."""
        try:
            if self._task is not None:
                await asyncio.shield(self._task)
            await _short_io(self._write_if_armed, _finish_detached, self._session, frame)
            self._schedule_completions()
        except Exception:
            log.warning('could not finalize detached turn=%s', frame.get('turn_id'), exc_info=True)

    async def _preserve(self, marker, stem, pending):
        try:
            await preserve_negative(marker, stem, pending,
                                    armed=lambda: not self._disarmed and not getattr(self._session, '_diagnostic_disarmed', False))
        except Exception:
            log.warning('could not preserve negative capture=%s', marker['capture_id'], exc_info=True)

    def _record(self, item):
        queue = self._queue
        if queue is None or self._disarmed:
            return False
        if not _enabled():
            self.close()
            return False
        if queue.qsize() >= QUEUE_SIZE:
            self._overflow('queue_full')
            return False
        size = len(item) if isinstance(item, bytes) else len(item[0]) if isinstance(item, tuple) else 0
        if size:
            if self._queued_bytes + size > MAX_PCM_BYTES:
                self._overflow('queued_audio_limit')
                return False
            self._queued_bytes += size
        queue.put_nowait(item)
        return True

    async def report(self, frame):
        if self._closing:
            return False
        ack = self._loop.create_future()
        self._reports.add(ack)
        ack.add_done_callback(self._reports.discard)
        if not self._record({'event': 'diagnostic', 'frame': frame, '_ack': ack,
                             'received_unix_ms': int(time.time() * 1000)}):
            ack.set_result(False)
        return await asyncio.shield(ack)

    def _overflow(self, reason):
        if self._closing:
            return
        log.warning('diagnostic recording stopped: session=%s reason=%s', self._session.session_id, reason)
        if self._queue is not None:
            self._queue.put_nowait({'event': 'recording_stopped', 'reason': reason,
                                    'received_unix_ms': int(time.time() * 1000)})
        self.close(reason)

    def diagnostic(self, frame):
        self.frame(frame, direction='diagnostic')

    def audio(self, data):
        if self._queue is None or self._disarmed or not _enabled():
            self._input_carry = b''
            if not _enabled():
                self.close()
            return
        stream = getattr(self._session, 'stream', None)
        epoch = getattr(stream, 'pcm_epoch', None)
        if epoch != self._input_pcm_epoch or not data:
            self._input_carry, self._input_pcm_epoch = b'', epoch
        # Normalize before pre-roll can remove packets, so every buffered byte starts a sample.
        pcm = self._input_carry + data
        complete = len(pcm) - len(pcm) % 2
        self._input_carry = pcm[complete:]
        if not complete and data:
            return
        item = _Audio(pcm[:min(complete, MAX_PCM_BYTES)])
        item.sample_end = getattr(stream, 'received_samples', None)
        item.pcm_epoch = epoch
        if item.sample_end is not None:
            item.sample_keep_from = max(0, stream.read_samples - int(self._session._input_rate * PRE_ROLL_SECONDS))
            item.sample_end -= (complete - len(item)) // 2
        self._record(item)

    def output_audio(self, data):
        self._record((data, int(time.time() * 1000)))

    def frame(self, frame, *, direction='server'):
        self._record({'event': direction, 'frame': frame,
                      'received_unix_ms': int(time.time() * 1000)})

    def disarm(self):
        disarm()

    def close(self, reason='disconnected'):
        self._input_carry = b''
        if self._queue is None or self._closing:
            return
        self._closing = True
        self._close_reason = reason
        def finish():
            queue, self._queue = self._queue, None
            if queue is not None:
                queue.put_nowait(None)
        # Drain diagnostics already posted from tool/audio threads before the close sentinel.
        self._loop.call_soon_threadsafe(finish)

    async def wait_closed(self, *, wait_for_samples=True):
        if self._task is not None:
            await asyncio.shield(self._task)
        if not wait_for_samples:
            return
        await self.wait_index()
        while self._preservations:
            pending = tuple(self._preservations)
            await asyncio.gather(*pending, return_exceptions=True)
            self._preservations.difference_update(pending)


def record_for_sessions(session_ids, frame):
    with _privacy_lock:
        recorders = tuple(_recorders)
    for recorder in recorders:
        if recorder._session.session_id in session_ids:
            recorder.diagnostic(frame)
