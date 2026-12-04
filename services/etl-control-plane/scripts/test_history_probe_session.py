import sys
import time
import unittest

from history_probe_session import ProbeSession, CHILD_LOOP


class ProbeSessionTests(unittest.TestCase):
    def test_multiple_fresh_challenges_use_one_real_child(self):
        code = "count=0\ndef probe(binding):\n global count\n count+=1\n return {'count':count,'value':binding['value']}\n" + CHILD_LOOP
        with ProbeSession([sys.executable, "-u", "-c", code]) as session:
            for i in range(1, 4):
                self.assertEqual(session.request({"value": i}, deadline=time.monotonic()+2), {"count": i, "value": i})
        self.assertIsNotNone(session.process.poll())

    def test_child_lifetime_ends_when_controller_closes_or_probe_stalls(self):
        import subprocess
        for hanging in (False, True):
            with self.subTest(hanging=hanging):
                code="import time\ndef probe(binding):\n time.sleep(30)\n return {}\n"+CHILD_LOOP
                child=subprocess.Popen([sys.executable,'-u','-c',code],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
                try:
                    self.assertIn(b'"type": "ready"',child.stdout.readline())
                    if hanging:
                        child.stdin.write(b'{"nonce":"'+b'a'*64+b'","seq":1,"binding":{}}\n');child.stdin.flush()
                    child.stdin.close()
                    child.wait(timeout=4)
                finally:
                    if child.poll() is None: child.kill()
                    child.wait(timeout=1)
                    child.stdout.close()

    def test_close_reaps_owned_descendant_even_after_direct_child_exits(self):
        for natural_exit in (False, True):
            with self.subTest(natural_exit=natural_exit):
                code = "import subprocess,sys,os,time\n"
                code += "def probe(binding):\n p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(3)'],stdin=subprocess.DEVNULL)\n return {'pid':p.pid}\n"
                if natural_exit:
                    code += CHILD_LOOP.replace("for _line in sys.stdin:","for _line in [sys.stdin.readline()]:")
                    code += "time.sleep(.1)\nos._exit(0)\n"
                else:
                    code += CHILD_LOOP
                session=ProbeSession([sys.executable,'-u','-c',code])
                try:
                    session.request({},deadline=time.monotonic()+1)
                    if natural_exit: session.process.wait(timeout=1)
                    started=time.monotonic()
                    session.close()
                    self.assertLess(time.monotonic()-started,1.5)
                    self.assertIsNotNone(session.process.poll())
                    self.assertFalse(any(thread.is_alive() for thread in session._threads))
                finally:
                    session.close()

    def test_partial_pipe_writes_send_complete_challenge(self):
        import subprocess
        from unittest.mock import patch
        original = subprocess.Popen
        class ShortPipe:
            def __init__(self, pipe): self.pipe=pipe
            def write(self, data): return self.pipe.write(data[:7])
            def flush(self): self.pipe.flush()
            def close(self): self.pipe.close()
        def spawn(*args, **kwargs):
            process=original(*args, **kwargs)
            process.stdin=ShortPipe(process.stdin)
            return process
        code="def probe(binding): return {'size':len(binding['value'])}\n"+CHILD_LOOP
        with patch('history_probe_session.subprocess.Popen',side_effect=spawn):
            with ProbeSession([sys.executable,'-u','-c',code]) as session:
                self.assertEqual(session.request({'value':'x'*20000},deadline=time.monotonic()+1),{'size':20000})

    def test_stall_eof_error_replay_and_wrong_binding_failclosed(self):
        ready = "import sys,json,time\nprint(json.dumps({'type':'ready','protocol':'history-probe/v1'}),flush=True)\n"
        cases = [
            "time.sleep(30)",
            "sys.stdin.readline();sys.exit(0)",
            "sys.stdin.readline();print(json.dumps({'type':'error','secret':'password'}),flush=True);time.sleep(30)",
            "q=json.loads(sys.stdin.readline());q['seq']=0;print(json.dumps({**q,'type':'result','result':{}}),flush=True);time.sleep(30)",
            "q=json.loads(sys.stdin.readline());q['binding']={};print(json.dumps({**q,'type':'result','result':{}}),flush=True);time.sleep(30)",
            "sys.stdin.readline();print('x'*70000,flush=True);time.sleep(30)",
        ]
        for code in cases:
            with self.subTest(code=code), ProbeSession([sys.executable, '-u', '-c', ready+code]) as session:
                with self.assertRaisesRegex(ValueError, '^history_probe_session_unavailable$'):
                    session.request({'receipt_sha256':'a'*64}, deadline=time.monotonic()+.12)
                self.assertIsNotNone(session.process.poll())
                with self.assertRaises(ValueError):
                    session.request({}, deadline=time.monotonic()+1)

    def test_one_inflight_and_duplicate_response_denied(self):
        code = "import sys,json,time\nprint(json.dumps({'type':'ready','protocol':'history-probe/v1'}),flush=True)\nq=json.loads(sys.stdin.readline())\nr=json.dumps({**q,'type':'result','result':{}})\nprint(r,flush=True)\nprint(r,flush=True)\ntime.sleep(30)\n"
        with ProbeSession([sys.executable,'-u','-c',code]) as session:
            session.send({}, deadline=time.monotonic()+1)
            with self.assertRaises(ValueError):
                session.send({}, deadline=time.monotonic()+1)
        with ProbeSession([sys.executable,'-u','-c',code]) as session:
            try:
                session.request({}, deadline=time.monotonic()+1)
            except ValueError:
                pass
            with self.assertRaises(ValueError):
                session.request({}, deadline=time.monotonic()+1)

    def test_startup_ready_is_required_and_stall_is_bounded(self):
        for code in ("import time;time.sleep(30)", "print('{}',flush=True);import time;time.sleep(30)"):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, '^history_probe_session_unavailable$'):
                ProbeSession([sys.executable,'-u','-c',code], startup_timeout=.1)

    def test_runtime_writer_lock_excludes_another_process_and_releases_after_exit(self):
        import subprocess
        import tempfile
        from pathlib import Path
        from history_probe_session import RuntimeWriterLock
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'readiness.lock'
            code = "from history_probe_session import RuntimeWriterLock;import sys;\nwith RuntimeWriterLock(sys.argv[1]): print('locked',flush=True)"
            env = dict(__import__('os').environ, PYTHONPATH=str(Path(__file__).parent.resolve()))
            with RuntimeWriterLock(path):
                child = subprocess.run([sys.executable,'-c',code,str(path)],capture_output=True,text=True,env=env)
                self.assertNotEqual(child.returncode,0)
                self.assertNotIn('locked',child.stdout)
            child = subprocess.run([sys.executable,'-c',code,str(path)],capture_output=True,text=True,env=env)
            self.assertEqual(child.returncode,0)
            self.assertEqual(child.stdout.strip(),'locked')
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
