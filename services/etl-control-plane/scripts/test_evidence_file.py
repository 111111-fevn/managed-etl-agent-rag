"""Real Windows sharing regression at the worker's atomic copy seam."""
import ctypes
import os
import tempfile
import unittest
from pathlib import Path
from contextlib import contextmanager

@contextmanager
def delete_access(path):
    from ctypes import wintypes
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    kernel.CreateFileW.restype=wintypes.HANDLE
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    handle=kernel.CreateFileW(str(path),0x00010000,7,None,3,0,None)
    if handle==ctypes.c_void_p(-1).value: raise ctypes.WinError(ctypes.get_last_error())
    try: yield
    finally: kernel.CloseHandle(handle)

@unittest.skipUnless(os.name=='nt','Windows delete sharing semantics')
class EvidenceFileTests(unittest.TestCase):
    def test_copy_reads_source_while_atomic_replacer_holds_delete_access(self):
        from watch_history_worker import copy_atomic
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'witness.json';destination=root/'parent-witness.json'
            source.write_bytes(b'{"observed_at":"original-t0","generation":2}')
            with delete_access(source):
                copy_atomic(source,destination)
            self.assertEqual(destination.read_bytes(),b'{"observed_at":"original-t0","generation":2}')

class CopyFailureTests(unittest.TestCase):
    def test_missing_source_preserves_destination_and_cleans_temporary(self):
        from evidence_file import copy_atomic
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);destination=root/'destination.json'
            destination.write_bytes(b'original-evidence')
            with self.assertRaises(FileNotFoundError):copy_atomic(root/'absent.json',destination)
            self.assertEqual(destination.read_bytes(),b'original-evidence')
            self.assertFalse(destination.with_name(destination.name+'.hosttmp').exists())

    @unittest.skipUnless(os.name=='nt','Windows access error mapping')
    def test_access_denied_is_not_retried_or_hidden(self):
        from unittest.mock import Mock,patch
        from evidence_file import copy_atomic
        kernel=Mock()
        def denied(*args):
            ctypes.set_last_error(5)
            return ctypes.c_void_p(-1).value
        kernel.CreateFileW.side_effect=denied
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);destination=root/'destination.json'
            destination.write_bytes(b'original-evidence')
            with patch('ctypes.WinDLL',return_value=kernel),self.assertRaises(PermissionError) as raised:
                copy_atomic(root/'source.json',destination)
            self.assertEqual(raised.exception.winerror,5)
            self.assertEqual(kernel.CreateFileW.call_count,1)
            self.assertEqual(destination.read_bytes(),b'original-evidence')
            self.assertFalse(destination.with_name(destination.name+'.hosttmp').exists())
            kernel.CloseHandle.assert_not_called()

    @unittest.skipUnless(os.name=='nt','Windows handle accounting')
    def test_repeated_copy_closes_read_handles(self):
        from ctypes import wintypes
        from evidence_file import copy_atomic
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.GetCurrentProcess.restype=wintypes.HANDLE
        kernel.GetProcessHandleCount.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]
        def count():
            result=wintypes.DWORD()
            if not kernel.GetProcessHandleCount(kernel.GetCurrentProcess(),ctypes.byref(result)):
                raise ctypes.WinError(ctypes.get_last_error())
            return result.value
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'source.json';destination=root/'destination.json'
            source.write_bytes(b'original-observed-at')
            copy_atomic(source,destination)  # First publication uses rename.
            # The first native ReplaceFileW initializes eight process semaphores
            # on this Windows build; warm that distinct existing-target path.
            copy_atomic(source,destination)
            before=count()
            for _batch in range(3):
                for _ in range(100):copy_atomic(source,destination)
                self.assertEqual(count(),before)
            self.assertEqual(destination.read_bytes(),b'original-observed-at')

@unittest.skipUnless(os.name=='nt','Windows replace sharing semantics')
class AtomicReplaceTests(unittest.TestCase):
    def test_initial_publication_then_replacement_with_shared_reader(self):
        from evidence_file import atomic_replace,read_evidence_bytes
        from ctypes import wintypes
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);target=root/'target';temporary=root/'temporary'
            temporary.write_bytes(b'original-t0');atomic_replace(temporary,target)
            self.assertEqual(read_evidence_bytes(target),b'original-t0')
            kernel=ctypes.WinDLL('kernel32',use_last_error=True)
            kernel.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
            kernel.CreateFileW.restype=wintypes.HANDLE;kernel.CloseHandle.argtypes=[wintypes.HANDLE]
            handle=kernel.CreateFileW(str(target),0x80000000,7,None,3,128,None)
            if handle==ctypes.c_void_p(-1).value:raise ctypes.WinError(ctypes.get_last_error())
            try:
                temporary.write_bytes(b'next-t0');atomic_replace(temporary,target)
            finally:kernel.CloseHandle(handle)
            self.assertEqual(read_evidence_bytes(target),b'next-t0')

    def test_real_concurrent_writer_and_shared_reader_3000_generations(self):
        from evidence_file import atomic_replace,read_evidence_bytes
        import threading
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);target=root/'target';temporary=root/'temporary'
            payloads=(b'a'*4096,b'b'*4096);target.write_bytes(payloads[0]);errors=[];reads=[]
            ready=threading.Event();done=threading.Event()
            def reader():
                ready.set()
                while not done.is_set():
                    try:
                        raw=read_evidence_bytes(target)
                        if raw not in payloads:errors.append(('corrupt',len(raw)))
                        reads.append(1)
                    except OSError as error:errors.append(('read',error.winerror))
            thread=threading.Thread(target=reader);thread.start();ready.wait()
            try:
                for generation in range(3000):
                    temporary.write_bytes(payloads[generation%2])
                    try:atomic_replace(temporary,target)
                    except OSError as error:errors.append(('write',error.winerror))
            finally:done.set();thread.join(2)
            self.assertFalse(thread.is_alive());self.assertGreater(len(reads),0)
            self.assertEqual(errors,[])

@unittest.skipUnless(os.name=='nt','Windows fixed open budget')
class ReadBudgetTests(unittest.TestCase):
    def test_persistent_collision_uses_one_fixed_50ms_budget(self):
        from unittest.mock import Mock,patch
        from evidence_file import read_evidence_bytes
        for code in (2,32):
            with self.subTest(code=code):
                kernel=Mock();now=[10.0];sleeps=[]
                def denied(*args):
                    ctypes.set_last_error(code)
                    return ctypes.c_void_p(-1).value
                def sleep(seconds):now[0]+=seconds;sleeps.append(seconds)
                kernel.CreateFileW.side_effect=denied
                with patch('ctypes.WinDLL',return_value=kernel),patch('evidence_file.time.monotonic',side_effect=lambda:now[0]),patch('evidence_file.time.sleep',side_effect=sleep),self.assertRaises(OSError) as raised:
                    read_evidence_bytes('missing')
                self.assertEqual(raised.exception.winerror,code)
                self.assertAlmostEqual(sum(sleeps),.05)
                self.assertLessEqual(kernel.CreateFileW.call_count,52)
                self.assertTrue(all(0<value<=.001 for value in sleeps))

    def test_sleep_past_deadline_does_not_accept_a_late_successful_open(self):
        from unittest.mock import Mock,patch
        from evidence_file import read_evidence_bytes
        kernel=Mock();now=[10.0]
        def first_denied_then_success(*args):
            ctypes.set_last_error(32)
            return ctypes.c_void_p(-1).value if kernel.CreateFileW.call_count==1 else 123
        def oversleep(seconds):now[0]+=.051
        kernel.CreateFileW.side_effect=first_denied_then_success
        with patch('ctypes.WinDLL',return_value=kernel),patch('evidence_file.time.monotonic',side_effect=lambda:now[0]),patch('evidence_file.time.sleep',side_effect=oversleep),self.assertRaises(OSError) as raised:
            read_evidence_bytes('collision')
        self.assertEqual(raised.exception.winerror,32)
        self.assertEqual(kernel.CreateFileW.call_count,1)
        kernel.CloseHandle.assert_not_called()

    def test_nonshared_handle_denial_preserves_existing_target(self):
        from evidence_file import atomic_replace
        from ctypes import wintypes
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);target=root/'target';temporary=root/'temporary'
            target.write_bytes(b'original');temporary.write_bytes(b'next')
            kernel=ctypes.WinDLL('kernel32',use_last_error=True)
            kernel.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
            kernel.CreateFileW.restype=wintypes.HANDLE;kernel.CloseHandle.argtypes=[wintypes.HANDLE]
            handle=kernel.CreateFileW(str(target),0x80000000,3,None,3,128,None)
            if handle==ctypes.c_void_p(-1).value:raise ctypes.WinError(ctypes.get_last_error())
            try:
                with self.assertRaises(OSError) as raised:atomic_replace(temporary,target)
                self.assertEqual(raised.exception.winerror,32)
            finally:kernel.CloseHandle(handle)
            self.assertEqual(target.read_bytes(),b'original');self.assertEqual(temporary.read_bytes(),b'next')

if __name__=='__main__':unittest.main()
