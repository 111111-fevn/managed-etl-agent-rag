"""Bounded JSONL transport for host-owned, read-only probe children.

READY proves startup only. Every evidence response must echo a fresh host challenge.
Child stderr is discarded; exceptions expose fixed codes, never child output.
"""
import json
import os
import queue
import secrets
import subprocess
import threading
import time


CHILD_LOOP = r'''
import sys,json,contextlib,os,threading,time
_probe_deadline=time.monotonic()+10
_probe_done=threading.Event()
def _probe_watchdog():
    while not _probe_done.wait(.05):
        if time.monotonic()>=_probe_deadline:
            os._exit(1)
threading.Thread(target=_probe_watchdog,daemon=True).start()
print(json.dumps({'type':'ready','protocol':'history-probe/v1'}),flush=True)
_session=None
_seq=0
for _line in sys.stdin:
    try:
        if len(_line)>65536:
            raise ValueError()
        _request=json.loads(_line)
        if set(_request)!={'nonce','seq','binding'} or not isinstance(_request['nonce'],str) or len(_request['nonce'])!=64 or type(_request['seq']) is not int or not isinstance(_request['binding'],dict):
            raise ValueError()
        if _session is None:
            _session=_request['nonce']
        if _request['nonce']!=_session or _request['seq']!=_seq+1:
            raise ValueError()
        _seq=_request['seq']
        _probe_deadline=time.monotonic()+3
        with open(os.devnull,'w') as _silent, contextlib.redirect_stdout(_silent):
            _result=probe(_request['binding'])
        print(json.dumps({**_request,'type':'result','result':_result}),flush=True)
        _probe_deadline=time.monotonic()+10
    except Exception:
        print(json.dumps({'type':'error'}),flush=True)
        break
_probe_done.set()
'''


class RuntimeWriterLock:
    """Nonblocking kernel lock; keep the stable lock inode after releasing it."""
    def __init__(self, path):
        self.path = path
        self.file = None

    def __enter__(self):
        try:
            self.file = open(self.path, 'a+b')
            if os.name == 'nt':
                import msvcrt
                if self.file.seek(0, 2) == 0:
                    self.file.write(b'0')
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self
        except OSError:
            if self.file:
                self.file.close()
                self.file = None
            raise ValueError('history_probe_writer_locked') from None

    def __exit__(self, *args):
        if self.file:
            try:
                if os.name == 'nt':
                    import msvcrt
                    self.file.seek(0)
                    msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            finally:
                self.file.close()
                self.file = None


class _WindowsJob:
    """Attach the suspended child before it can create descendants."""
    def __init__(self):
        import ctypes
        from ctypes import wintypes as w
        self.ctypes = ctypes
        self.k = ctypes.WinDLL('kernel32', use_last_error=True)
        declarations = {
            'CreateJobObjectW': ([w.LPVOID, w.LPCWSTR], w.HANDLE),
            'SetInformationJobObject': ([w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD], w.BOOL),
            'AssignProcessToJobObject': ([w.HANDLE, w.HANDLE], w.BOOL),
            'TerminateJobObject': ([w.HANDLE, w.UINT], w.BOOL),
            'CloseHandle': ([w.HANDLE], w.BOOL),
            'CreateToolhelp32Snapshot': ([w.DWORD, w.DWORD], w.HANDLE),
            'Thread32First': ([w.HANDLE, w.LPVOID], w.BOOL),
            'Thread32Next': ([w.HANDLE, w.LPVOID], w.BOOL),
            'OpenThread': ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            'ResumeThread': ([w.HANDLE], w.DWORD),
        }
        for name, (args, result) in declarations.items():
            function = getattr(self.k, name)
            function.argtypes, function.restype = args, result
        class Basic(ctypes.Structure):
            _fields_ = [('process_time', ctypes.c_int64), ('job_time', ctypes.c_int64),
                        ('flags', w.DWORD), ('minimum', ctypes.c_size_t), ('maximum', ctypes.c_size_t),
                        ('active', w.DWORD), ('affinity', ctypes.c_size_t), ('priority', w.DWORD), ('scheduling', w.DWORD)]
        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]
        class Extended(ctypes.Structure):
            _fields_ = [('basic', Basic), ('io', IO), ('process_memory', ctypes.c_size_t),
                        ('job_memory', ctypes.c_size_t), ('peak_process', ctypes.c_size_t), ('peak_job', ctypes.c_size_t)]
        self.handle = self.k.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError()
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.k.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise OSError()

    def attach_and_resume(self, process):
        c = self.ctypes
        from ctypes import wintypes as w
        if not self.k.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise OSError()
        class ThreadEntry(c.Structure):
            _fields_ = [('size',w.DWORD),('usage',w.DWORD),('tid',w.DWORD),('pid',w.DWORD),
                        ('base_priority',w.LONG),('delta_priority',w.LONG),('flags',w.DWORD)]
        snapshot = self.k.CreateToolhelp32Snapshot(4, 0)
        if snapshot == c.c_void_p(-1).value:
            raise OSError()
        try:
            entry = ThreadEntry()
            entry.size = c.sizeof(entry)
            available = self.k.Thread32First(snapshot, c.byref(entry))
            while available:
                if entry.pid == process.pid:
                    thread = self.k.OpenThread(2, False, entry.tid)
                    if not thread:
                        raise OSError()
                    try:
                        if self.k.ResumeThread(thread) == 0xffffffff:
                            raise OSError()
                        return
                    finally:
                        self.k.CloseHandle(thread)
                available = self.k.Thread32Next(snapshot, c.byref(entry))
            raise OSError()
        finally:
            self.k.CloseHandle(snapshot)

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, None
            try:
                self.k.TerminateJobObject(handle, 1)
            finally:
                self.k.CloseHandle(handle)


class ProbeSession:
    """One child, one inflight challenge; send all sessions before receiving any.

    Uses two fixed daemon I/O threads per child (bounded queues), including on
    Windows where anonymous pipes cannot be selected. close reaps the process
    and joins both threads. No thread is created per request.
    """
    def __init__(self, argv, *, startup_timeout=10.0):
        self.process = None
        self._closed = False
        self._cleanup_complete = False
        self._pending = None
        self._nonce = secrets.token_hex(32)
        self._seq = 0
        self._lines = queue.Queue(maxsize=2)
        self._writes = queue.Queue(maxsize=1)
        self._broken = threading.Event()
        self._mutex = threading.Lock()
        self._threads = []
        self._job = None
        try:
            if os.name == 'nt':
                self._job = _WindowsJob()
            options = {'creationflags': 4} if self._job else {'start_new_session': True}
            self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, bufsize=0, **options)
            if self._job:
                self._job.attach_and_resume(self.process)
            for target in (self._read, self._write):
                thread = threading.Thread(target=target, daemon=True)
                self._threads.append(thread)
                thread.start()
            ready = self._take(time.monotonic() + startup_timeout)
            if ready != {'type': 'ready', 'protocol': 'history-probe/v1'}:
                self._fail()
        except BaseException as exc:
            self.close()
            if not isinstance(exc, Exception):
                raise
            raise ValueError('history_probe_session_unavailable') from None

    def _read(self):
        try:
            while not self._closed:
                line = self.process.stdout.readline(65537)
                if not line or len(line) > 65536 or not line.endswith(b'\n'):
                    self._broken.set()
                    return
                self._lines.put_nowait(json.loads(line))
        except Exception:
            self._broken.set()

    def _write(self):
        try:
            while True:
                job = self._writes.get()
                if job is None:
                    return
                data, done = job
                remaining = memoryview(data)
                while remaining:
                    written = self.process.stdin.write(remaining)
                    if written is None or written <= 0:
                        raise OSError()
                    remaining = remaining[written:]
                self.process.stdin.flush()
                done.set()
        except Exception:
            self._broken.set()

    def _fail(self):
        self.close()
        raise ValueError('history_probe_session_unavailable') from None

    def _check(self, deadline):
        if self._closed or self._broken.is_set() or time.monotonic() >= deadline:
            self._fail()

    def _take(self, deadline):
        while True:
            self._check(deadline)
            try:
                value = self._lines.get(timeout=min(.02, max(0, deadline-time.monotonic())))
                self._check(deadline)
                return value
            except queue.Empty:
                pass

    def send(self, binding, *, deadline):
        if not self._mutex.acquire(blocking=False):
            self._fail()
        try:
            self._check(deadline)
            if self._pending is not None or not self._lines.empty() or not isinstance(binding, dict):
                self._fail()
            self._seq += 1
            request = {'nonce': self._nonce, 'seq': self._seq, 'binding': binding}
            encoded = (json.dumps(request, separators=(',', ':')) + '\n').encode()
            if len(encoded) > 65536:
                self._fail()
            self._pending = json.loads(encoded)
            done = threading.Event()
            self._writes.put_nowait((encoded, done))
            while not done.wait(timeout=min(.02, max(0, deadline-time.monotonic()))):
                self._check(deadline)
            self._check(deadline)
        except Exception:
            self._fail()
        finally:
            self._mutex.release()

    def receive(self, *, deadline):
        if not self._mutex.acquire(blocking=False):
            self._fail()
        try:
            if self._pending is None:
                self._fail()
            response = self._take(deadline)
            if (not isinstance(response, dict) or set(response) != {'nonce', 'seq', 'binding', 'type', 'result'}
                    or response['type'] != 'result' or type(response['seq']) is not int
                    or any(response[key] != self._pending[key] for key in ('nonce', 'seq', 'binding'))
                    or not isinstance(response['result'], dict) or not self._lines.empty()):
                self._fail()
            self._pending = None
            return response['result']
        except Exception:
            self._fail()
        finally:
            self._mutex.release()

    def request(self, binding, *, deadline):
        self.send(binding, deadline=deadline)
        return self.receive(deadline=deadline)

    def close(self):
        if self._cleanup_complete:
            return
        self._closed = True
        deadline = time.monotonic() + 1
        failed = False
        try:
            if self._job:
                self._job.close()
            elif self.process is not None and os.name != 'nt':
                import signal
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        except OSError:
            failed = True
        finally:
            if self.process is not None:
                try:
                    if self.process.poll() is None:
                        self.process.kill()
                    self.process.wait(timeout=max(0, deadline-time.monotonic()))
                except (OSError, subprocess.SubprocessError):
                    failed = True
            try:
                self._writes.put_nowait(None)
            except queue.Full:
                pass
            for thread in self._threads:
                thread.join(timeout=max(0, deadline-time.monotonic()))
            alive = any(thread.is_alive() for thread in self._threads)
            if not alive and self.process is not None:
                for pipe in (self.process.stdin, self.process.stdout):
                    try:
                        if pipe:
                            pipe.close()
                    except OSError:
                        failed = True
            if failed or alive:
                self._broken.set()
                raise ValueError('history_probe_session_unavailable') from None
            self._cleanup_complete = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
