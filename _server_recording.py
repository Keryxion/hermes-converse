"""Local audio diagnostics gated by two explicit debug flags."""
import asyncio
from collections import deque
from contextlib import contextmanager, suppress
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


def _cleanup():
    try:
        with _locked_directory() as directory:
            _prune(directory)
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
        chunk = self._carry + item
        end = len(chunk) - len(chunk) % 2
        chunk, self._carry = chunk[:end], chunk[end:]
        if not chunk:
            return True
        wav = self._audio_file('input')
        self.event('audio', direction='input', received_unix_ms=getattr(item, 'timestamp', None),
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
        self.capture_files = {}  # bounded by the closed-capture history, plus active captures
        self.capture_times = {}
        self.capture_ends = {}
        # The session survives socket reconnects. Keep unfinished rows with it until completion.
        self.turn_rows = session.__dict__.setdefault('_recording_turn_rows', {})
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
        self._trim_pre_roll(now)

    def _trim_pre_roll(self, now):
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
                    self.pre_roll.appendleft((timestamp, keep))
                    self.pre_roll_bytes -= len(old) - len(keep)
                    break
                self.pre_roll_bytes -= len(old)

    def finish(self, reason):
        if self.events is not None and self._current():
            self.event('recording_ended', reason=reason)
        self.closed_turns.extend(self.conversation_turns)
        self.closed_captures.extend(self.conversation_captures)
        self.capture_files = {cid: stem for cid, stem in self.capture_files.items()
                              if cid in self.closed_captures}
        self.conversation_turns.clear()
        self.conversation_captures.clear()
        self.close()
        _Files.__init__(self, self.session)
        self.pre_roll.clear()
        self.pre_roll_bytes = 0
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
            self.log_turn_frame(frame, item.get('received_unix_ms') or int(time.time() * 1000))
            # Markers belong to the bounded turn log, even after standby closed the source set.
            return super().write(item) if self.active else True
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
            self._trim_pre_roll(int(time.time() * 1000))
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

    def log_turn_frame(self, frame, timestamp):
        kind, tid = frame.get('type'), frame.get('turn_id')
        if kind == 'endpoint':
            self.capture_ends[frame.get('capture_id')] = timestamp
        if kind in ('false_wake', 'review_requested'):
            cid = frame.get('capture_id')
            marker = {'event': kind, 'unix_ms': timestamp, 'session_id': self.session.session_id,
                      'recording': self.capture_files.get(cid, self._stem), **frame}
            append_turn_log(marker)
            if kind == 'false_wake':
                try:
                    preserve_negative(marker, self.capture_files.get(cid), self.turn_rows)
                except OSError:
                    log.warning('could not preserve negative capture=%s', cid, exc_info=True)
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
            row.update(end_ms=timestamp, outcome=frame.get('outcome'))
            append_turn_log(row)
            self.turn_rows.pop(tid, None)


def preserve_negative(marker, source_stem, pending):
    """Save only the target wake and its reply. Never retain the spoken report as a negative."""
    cid = marker['capture_id']
    if not re.fullmatch(r'[a-f0-9]{32}', cid):
        return
    rows = list(pending.values())
    path = ROOT / 'turns.jsonl'
    if not path.is_symlink() and path.exists():
        for line in path.read_text().splitlines():
            with suppress(ValueError):
                row = json.loads(line)
                if isinstance(row, dict) and row.get('event') == 'turn':
                    rows.append(row)
    target = next((r for r in reversed(rows) if r.get('capture_id') == cid), None)
    if target is not None and target.get('turn_id') == marker.get('turn_id'):
        return
    stem = target['recording'] if target else source_stem
    if not stem or not re.fullmatch(r'input-[a-f0-9]{32}', stem):
        return
    def events(name):
        if not re.fullmatch(r'input-[a-f0-9]{32}', name):
            raise OSError('invalid source recording')
        fd = os.open(ROOT / (name + '.jsonl'), os.O_RDONLY | os.O_NOFOLLOW)
        result = []
        with os.fdopen(fd) as source:
            for line in source:
                with suppress(ValueError):
                    value = json.loads(line)
                    if isinstance(value, dict):
                        result.append(value)
        return result
    source = events(stem)
    def timestamp(e):
        return e.get('received_unix_ms', e.get('unix_ms', 0))
    def details(e):
        value = e.get('frame')
        return value if isinstance(value, dict) else {}
    captures = [e for e in source if e.get('event') == 'diagnostic'
                and details(e).get('capture_id') == cid]
    started = next((e for e in captures if e['frame'].get('type') == 'capture_started'), None)
    if started is None:
        return
    target_turn = next((e['frame'].get('turn_id') for e in captures
                        if e['frame'].get('type') == 'turn_started'), None)
    if target_turn is not None and target_turn == marker.get('turn_id'):
        return
    claim = next((e for e in source if e.get('event') == 'client' and details(e).get('type') == 'wake'
                  and e['frame'].get('claim_id') == marker.get('claim_id')), started)
    endpoint = next((e for e in captures if e['frame'].get('type') == 'endpoint'), None)
    first = timestamp(claim) - 1200
    last = timestamp(endpoint) if endpoint else (target or {}).get('user_end_ms', timestamp(started))
    directory = ROOT / 'negative-samples'
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise OSError('negative-samples is a symlink')
    destination = directory / cid
    if destination.exists():
        return
    temp = directory / ('.sample-' + uuid.uuid4().hex)
    temp.mkdir(mode=0o700)
    def audio(name, timeline, direction, filename):
        suffix = '.wav' if direction == 'input' else '-output.wav'
        selected = [e for e in timeline if e.get('event') == 'audio' and e.get('direction') == direction
                    and ((timestamp(e) >= first) if direction == 'input'
                         else target_turn is not None and e.get('turn_id') == target_turn)]
        if not selected:
            return False
        fd = os.open(ROOT / (name + suffix), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as incoming, wave.open(incoming, 'rb') as wav:
            rate = wav.getframerate()
            output = bytearray()
            for event in selected:
                offset, count = event['offset_samples'], event['samples']
                if direction == 'input':
                    begin = timestamp(event) - count * 1000 / rate
                    lo = max(0, round((first - begin) * rate / 1000))
                    hi = min(count, round((last - begin) * rate / 1000))
                else:
                    lo, hi = 0, count
                if hi <= lo or offset + lo >= wav.getnframes():
                    continue
                wav.setpos(offset + lo)
                output.extend(wav.readframes(hi - lo))
        if not output:
            return False
        with (temp / filename).open('xb') as handle:
            os.chmod(temp / filename, 0o600)
            with wave.open(handle, 'wb') as wav:
                wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(rate)
                wav.writeframes(output)
        return True
    try:
        if not audio(stem, source, 'input', 'microphone.wav'):
            return
        replies = []
        for i, name in enumerate((target or {}).get('recordings', [stem])):
            filename = f'reply-{i}.wav'
            if audio(name, source if name == stem else events(name), 'output', filename):
                replies.append(filename)
        report = {'marker': marker, 'turn': target, 'source_recording': stem,
                  'captured_unix_ms': timestamp(started), 'start_ms': first, 'end_ms': last,
                  'microphone': 'microphone.wav', 'replies': replies}
        with (temp / 'report.json').open('x') as handle:
            os.chmod(temp / 'report.json', 0o600)
            json.dump(report, handle)
        os.rename(temp, destination)  # Publish the complete capture, never partial metadata.
    finally:
        if temp.exists():
            shutil.rmtree(temp)


TURN_LOG_MAX_BYTES = 16 * 1024 * 1024
_turn_log_lock = threading.Lock()


def append_turn_log(row):
    """Append turn summaries and markers; retain a bounded tail without touching audio."""
    if not _enabled():
        return
    with _turn_log_lock, _locked_directory(create=True, lock=False) as directory:
        fd = os.open('turns.jsonl', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, 'ab', buffering=0) as log_file:
            log_file.write((json.dumps(row) + '\n').encode())
            oversized = os.fstat(log_file.fileno()).st_size > TURN_LOG_MAX_BYTES
        if oversized:
            fd = os.open('turns.jsonl', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd, 'rb') as source:
                source.seek(max(0, os.fstat(source.fileno()).st_size - TURN_LOG_MAX_BYTES // 2))
                source.readline()  # discard a partial first line
                tail = source.read()
            name = 'turns-' + uuid.uuid4().hex + '.tmp'
            with _open_private(directory, name, 'wb') as target:
                target.write(tail)
            os.rename(name, 'turns.jsonl', src_dir_fd=directory, dst_dir_fd=directory)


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
        self._disarmed = False
        self._close_reason = 'disconnected'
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

    def _write_if_armed(self, operation, *args):
        with _write_lock:
            if self._disarmed:
                return False
            return operation(*args)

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
                if not await asyncio.to_thread(self._write_if_armed, files.write, item):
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

    def _record(self, item):
        queue = self._queue
        if queue is None or self._disarmed:
            return
        if not _enabled():
            self.close()
            return
        if queue.qsize() >= QUEUE_SIZE:
            self._overflow('queue_full')
            return
        size = len(item) if isinstance(item, bytes) else len(item[0]) if isinstance(item, tuple) else 0
        if size:
            if self._queued_bytes + size > MAX_PCM_BYTES:
                self._overflow('queued_audio_limit')
                return
            self._queued_bytes += size
        queue.put_nowait(item)

    def _overflow(self, reason):
        log.warning('diagnostic recording stopped: session=%s reason=%s', self._session.session_id, reason)
        if self._queue is not None:
            self._queue.put_nowait({'event': 'recording_stopped', 'reason': reason,
                                    'received_unix_ms': int(time.time() * 1000)})
        self.close(reason)

    def diagnostic(self, frame):
        self.frame(frame, direction='diagnostic')

    def audio(self, data):
        self._record(_Audio(data[:MAX_PCM_BYTES]))

    def output_audio(self, data):
        self._record((data, int(time.time() * 1000)))

    def frame(self, frame, *, direction='server'):
        self._record({'event': direction, 'frame': frame,
                      'received_unix_ms': int(time.time() * 1000)})

    def disarm(self):
        disarm()

    def close(self, reason='disconnected'):
        queue, self._queue = self._queue, None
        if queue is not None:
            self._close_reason = reason
            queue.put_nowait(None)

    async def wait_closed(self):
        if self._task is not None:
            await asyncio.shield(self._task)


def record_for_sessions(session_ids, frame):
    with _privacy_lock:
        recorders = tuple(_recorders)
    for recorder in recorders:
        if recorder._session.session_id in session_ids:
            recorder.diagnostic(frame)
