import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from aifano import Aifano, AifanoError, Result

STARTED = (200, {"job_id": "job_1"})


def done(result, status="COMPLETED"):
    return 200, {"job_id": "job_1", "status": status, "result": result, "usage": {"num_pages": 2, "credits": 4}}


class Tests(unittest.TestCase):
    def start(self, *steps, **options):
        """A stand-in that answers with each step in turn. A step is a status and a body, or "lost"."""
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                seen.append((self.command, self.path, self.headers, self.rfile.read(int(self.headers.get("Content-Length") or 0))))
                step = steps[min(len(seen), len(steps)) - 1]
                if step == "lost":
                    self.close_connection = True
                    return
                status, body = step
                text = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", str(len(text)))
                self.end_headers()
                self.wfile.write(text)

            do_GET = do_POST = answer

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return Aifano("ak_live_1", base_url=f"http://127.0.0.1:{server.server_port}", timeout=5, **{"retry_delay": 0.01, "poll_every": 0.01, **options})

    def asked(self):
        return [f"{method} {path}" for method, path, _, _ in self.seen]

    def test_a_job_is_started_once_and_waited_for_through_lost_answers(self):
        api = self.start(STARTED, (200, {"status": "PENDING"}), "lost", (503, {"error": "Busy"}), (200, {"status": "running"}), done({"total": 12.5}))
        result = api.extract("aifano://invoice.pdf", {"type": "object"}, system_prompt="In EUR")
        self.assertEqual(result, Result("job_1", {"total": 12.5}, 2, 4))
        self.assertEqual(self.asked(), ["POST /extract_async"] + ["GET /job/job_1"] * 5)
        self.assertEqual(json.loads(self.seen[0][3]), {"input": "aifano://invoice.pdf", "schema": {"type": "object"}, "system_prompt": "In EUR"})
        self.assertEqual(self.seen[0][2]["Authorization"], "Bearer ak_live_1")

    def test_a_paid_job_is_not_sent_again_when_the_answer_is_lost(self):
        for step in ("lost", (504, "<html>")):
            with self.assertRaises(AifanoError) as caught:
                self.start(step).parse("https://example.com/a.pdf")
            self.assertTrue(caught.exception.unsure)
            self.assertEqual(len(self.seen), 1)

    def test_it_waits_at_a_rate_limit_but_not_for_more_credits(self):
        api = self.start((429, {"error": "Rate limit exceeded.", "retry_after": 0.05}), STARTED)
        self.assertEqual(api.submit("parse", "jobid://job_0"), "job_1")
        self.assertEqual(len(self.seen), 2)
        for body in ({"error": "Credit limit reached.", "code": "CREDIT_LIMIT_EXCEEDED"}, {"error": "Later.", "retry_after": 3600}):
            with self.assertRaises(AifanoError) as caught:
                self.start((429, body)).submit("parse", "jobid://job_0")
            self.assertEqual((str(caught.exception), caught.exception.unsure, len(self.seen)), (body["error"], False, 1))

    def test_every_end_of_a_job_in_both_spellings(self):
        for status in ("completed", "COMPLETED"):
            self.assertEqual(self.start(done([], status)).wait("job_1").value, [])
        for status, code in (("FAILED", "job_failed"), ("cancelled", "job_cancelled")):
            with self.assertRaises(AifanoError) as caught:
                self.start((200, {"status": status, "error": "Parse failed"})).wait("job_1")
            self.assertEqual((caught.exception.code, caught.exception.job_id), (code, "job_1"))
            self.assertIn("Parse failed", str(caught.exception))
        with self.assertRaises(AifanoError) as caught:
            self.start((200, {"status": "RUNNING"}), max_wait=0.05).wait("job_1")
        self.assertEqual(caught.exception.code, "still_running")

    def test_a_local_file_is_uploaded_first(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "Private name.pdf")
            file.write_bytes(b"%PDF\r\n\x00\xff")
            api = self.start("lost", (200, {"file_id": "aifano://f1.pdf"}), STARTED, done({"document_url": "https://x"}))
            api.edit(file, "Name: Jane", edit_options={"enable_overflow_pages": True})
        self.assertEqual(self.asked(), ["POST /upload?extension=.pdf"] * 2 + ["POST /edit_async", "GET /job/job_1"])
        self.assertIn(b'filename="document.pdf"', self.seen[1][3])
        self.assertIn(b"\r\n\r\n%PDF\r\n\x00\xff\r\n--", self.seen[1][3])
        self.assertEqual(json.loads(self.seen[2][3]), {"document_url": "aifano://f1.pdf", "edit_instructions": "Name: Jane", "edit_options": {"enable_overflow_pages": True}})
        for bad in (None, "", "p d f", '.pdf"\r\n'):
            with self.assertRaises(ValueError):
                api.upload(b"x", extension=bad)

    def test_a_result_is_used_again_without_parsing(self):
        api = self.start(STARTED, done([{"category": "Invoice"}]))
        api.split(Result("job_0", None, None, None), {"Invoice": "Bills"})
        self.assertEqual(json.loads(self.seen[0][3]), {"input": "jobid://job_0", "split_description": [{"title": "Invoice", "description": "Bills"}]})
        with self.assertRaises(ValueError):
            api.parse("invoice.pdf")

    def test_other_errors(self):
        api = self.start((401, {"error": "Invalid API key"}))
        with self.assertRaises(AifanoError) as caught:
            api.jobs()
        self.assertEqual((caught.exception.status, str(caught.exception), len(self.seen)), (401, "Invalid API key", 1))
        with self.assertRaises(AifanoError) as caught:
            self.start((302, "<html>")).cancel("job_1")
        self.assertEqual((caught.exception.status, self.asked()), (302, ["POST /cancel/job_1"]))
        with self.assertRaises(ValueError):
            api.job("..")
        for bad in ("", "a b", "key\n", "kéy"):
            with self.assertRaises(ValueError) as refused:
                Aifano(bad)
            self.assertNotIn(bad or "never", str(refused.exception))


if __name__ == "__main__":
    unittest.main()
