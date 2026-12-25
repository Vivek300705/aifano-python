"""Unofficial sample: Python client for the Aifano document API. Standard library only."""

from __future__ import annotations

import json
import random
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

Json = dict[str, Any]
Kind = Literal["parse", "extract", "split", "edit", "pipeline"]
MAX_WAIT = 60.0  # seconds between two tries


@dataclass(frozen=True)
class Result:
    job_id: str
    value: Any  # what you asked for: chunks, the fields of your schema, sections, ...
    pages: int | None
    credits: float | None


# A local file, a Result to use again without paying for the parsing twice, or an address: https://, aifano:// or jobid://
Document = Path | Result | str


class AifanoError(Exception):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None, job_id: str | None = None,
                 unsure: bool = False, retry_after: float = 0) -> None:
        super().__init__(message)
        self.status = status  # None when there was no answer
        self.code = code  # such as "CREDIT_LIMIT_EXCEEDED", or "job_failed", "job_cancelled" and "still_running" from wait()
        self.job_id = job_id
        self.unsure = unsure  # True when the job may have started anyway: look in jobs() before you send it again
        self.retry_after = retry_after


class _NoRedirect(HTTPRedirectHandler):
    """Following a redirect could hand the key to somebody else."""

    def redirect_request(self, *_: Any) -> None:
        return None


_open = build_opener(_NoRedirect).open


class Aifano:
    def __init__(self, api_key: str, *, base_url: str = "https://platform.aifano.com", timeout: float = 60, max_wait: float = 600,
                 poll_every: float = 2, max_retries: int = 4, retry_delay: float = 1) -> None:
        if not re.fullmatch(r"[\x21-\x7e]+", api_key or ""):
            raise ValueError("api_key is empty or has a space, line break or other character that cannot be right")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_wait = max_wait
        self._poll_every = poll_every
        self._max_retries = max_retries
        self._retry_delay = retry_delay

    # Each of these starts a job and waits for it. So a connection that breaks does not lose a result you paid for.

    def parse(self, document: Document, **options: Any) -> Result:
        """Text, tables and figures. options: enhance, retrieval, formatting, spreadsheet, settings."""
        return self.wait(self.submit("parse", document, **options))

    def extract(self, document: Document, schema: Json, **options: Any) -> Result:
        """The fields of your JSON schema. options: system_prompt, parsing."""
        return self.wait(self.submit("extract", document, schema=schema, **options))

    def split(self, document: Document, sections: Mapping[str, str], **options: Any) -> Result:
        """Finds sections, given as {title: description}. options: split_rules, parsing, settings."""
        described = [{"title": title, "description": description} for title, description in sections.items()]
        return self.wait(self.submit("split", document, split_description=described, **options))

    def edit(self, document: Document, instructions: str, **options: Any) -> Result:
        """Fills a form or changes a document. options: edit_options, form_schema."""
        return self.wait(self.submit("edit", document, edit_instructions=instructions, **options))

    def pipeline(self, document: Document, pipeline_id: str) -> Result:
        return self.wait(self.submit("pipeline", document, pipeline_id=pipeline_id))

    # Jobs

    def submit(self, kind: Kind, document: Document, **fields: Any) -> str:
        """Starts a job and returns its id. Use it with wait() to run many documents side by side."""
        body = {"document_url" if kind == "edit" else "input": self._reference(document), **fields}
        job_id: str = self._call("POST", f"/{kind}_async", body=body, paid=True)["job_id"]
        return job_id

    def wait(self, job_id: str) -> Result:
        """Waits until the job is done. When that takes too long, you can wait for the same id again."""
        give_up = time.monotonic() + self._max_wait
        while True:
            job = self.job(job_id)
            # The guide writes COMPLETED, the API file completed.
            status = str(job.get("status")).lower()
            if status == "completed":
                usage = job.get("usage") or {}
                return Result(job_id, self._value(job), usage.get("num_pages"), usage.get("credits"))
            if status in ("failed", "cancelled"):
                raise AifanoError(f"Job {job_id} {status}: {job.get('error') or 'no reason given'}", code=f"job_{status}", job_id=job_id)
            if time.monotonic() + self._poll_every > give_up:
                raise AifanoError(f"Job {job_id} is still {status}", code="still_running", job_id=job_id)
            time.sleep(self._poll_every)

    def job(self, job_id: str) -> Json:
        answer: Json = self._call("GET", "/job/" + _segment(job_id))
        return answer

    def jobs(self) -> list[Json]:
        answer: list[Json] = self._call("GET", "/jobs")
        return answer

    def cancel(self, job_id: str) -> None:
        self._call("POST", "/cancel/" + _segment(job_id))

    def upload(self, file: Path | bytes, *, extension: str | None = None) -> str:
        """Uploads a file and returns its aifano:// address, which you can use many times. Uploading costs no credits."""
        if isinstance(file, Path):
            extension = extension or file.suffix
            file = file.read_bytes()
        if not re.fullmatch(r"\.?[A-Za-z0-9]+", extension or ""):
            raise ValueError('Give the extension of the file, such as extension=".pdf"')
        extension = "." + str(extension).lstrip(".")
        boundary = uuid.uuid4().hex
        # The real file name stays here: it is not needed, and can be private.
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="document{extension}"\r\nContent-Type: application/octet-stream\r\n\r\n'
        data = head.encode() + file + f"\r\n--{boundary}--\r\n".encode()
        answer = self._call("POST", "/upload?" + urlencode({"extension": extension}), data=data, content_type=f"multipart/form-data; boundary={boundary}")
        file_id: str = answer["file_id"]
        return file_id

    # Inside

    def _reference(self, document: Document) -> str:
        if isinstance(document, Result):
            return "jobid://" + document.job_id
        if isinstance(document, Path):
            return self.upload(document)
        if not re.match(r"[a-z]+://", document):
            raise ValueError("A document is an address such as https:// or aifano://. For a local file use pathlib.Path")
        return document

    def _value(self, job: Json) -> Any:
        value = job.get("result")
        if isinstance(value, dict) and value.get("type") == "url" and str(value.get("url")).startswith("https://"):
            # A large result comes as a link. Its host gets no key.
            return self._repeat(lambda: self._once(Request(value["url"])), paid=False)
        return value

    def _call(self, method: str, path: str, *, body: Json | None = None, data: bytes | None = None, content_type: str = "application/json", paid: bool = False) -> Any:
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = content_type
        return self._repeat(lambda: self._once(Request(self._base_url + path, data, headers, method=method)), paid=paid)

    def _repeat(self, once: Any, *, paid: bool) -> Any:
        for attempt in range(self._max_retries + 1):
            try:
                return once()
            except AifanoError as error:
                # With no answer or a 504, the job may be running. A job that is sent twice is paid twice.
                lost = error.status in (None, 504)
                if paid and lost:
                    error.unsure = True
                    raise
                slow_down = error.status == 429 and error.code != "CREDIT_LIMIT_EXCEEDED"
                wait = max(self._retry_delay * 2**attempt * random.uniform(0.5, 1), error.retry_after)
                if attempt == self._max_retries or wait > MAX_WAIT or not (lost or slow_down or (error.status or 0) >= 500):
                    raise
            time.sleep(wait)
        raise AssertionError("not reached")

    def _once(self, request: Request) -> Any:
        request.add_header("User-Agent", "aifano-python/0.1")
        try:
            with _open(request, timeout=self._timeout) as response:
                status, text = response.status, response.read()
        except HTTPError as error:
            with error:
                status = error.code
                try:
                    text = error.read()
                except (OSError, HTTPException):
                    text = b""
        except (URLError, OSError, HTTPException) as error:
            raise AifanoError(f"No answer from Aifano: {error}") from error
        good = 200 <= status < 300
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        if good and answer is not None:
            return answer
        problem = answer if isinstance(answer, dict) else {}
        after = problem.get("retry_after")
        message = problem.get("error") or f"Aifano answered {status} with something unexpected"
        raise AifanoError(str(message), status=status, code=problem.get("code"), retry_after=after if isinstance(after, (int, float)) else 0)


def _segment(job_id: str) -> str:
    if job_id in ("", ".", ".."):
        raise ValueError("job_id is missing")
    return quote(job_id, safe="")
