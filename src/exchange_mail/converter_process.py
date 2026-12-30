"""Document conversion in a process of its own, started when a pass first needs it and
ended with the pass.

Document conversion can retain large allocations after the last attachment has
been processed. Keeping the models in a child process releases that memory when
the pass ends. Passes without conversions skip model loading entirely.

The child is this module run as a command, `python -m exchange_mail.converter_process`,
with the interpreter the service runs on. The command line is fixed: no part of an
attachment reaches it. Documents travel on the child's stdin and Markdown comes back on its
stdout, one at a time, each frame a four-byte length and a msgpack body. A child that dies
mid-document — a crash in a native library, the system ending it for memory — costs that
document, which is recorded as failed; the next one starts a new child.

Only the collector converts, one document at a time, so the child is held here as module
state rather than handed through every call between the pass and the attachment.
"""

import os
import subprocess
import sys
import traceback
from pathlib import Path

import msgspec

from . import markdownify_attachment

#: Length of a frame's header.
FRAME_HEADER_BYTES = 4


class Job(msgspec.Struct):
    filename: str
    content: bytes
    models_root: str


class Answer(msgspec.Struct, omit_defaults=True):
    #: None where the converter declined: an unsupported format, or nothing installed.
    markdown: str | None = None
    #: Set where conversion failed, as one line for the service log.
    error: str | None = None


class ConversionFailed(Exception):
    """The child could not convert the document, or did not live to answer."""


_child: subprocess.Popen | None = None


def extract(content: bytes, filename: str, models_root: Path) -> str | None:
    """`markdownify_attachment.extract`, run in the child: Markdown, None, or a raise."""
    global _child
    if _child is None:
        _child = subprocess.Popen(
            [sys.executable, "-m", __name__], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )

    job = Job(filename=filename, content=content, models_root=str(models_root))
    try:
        _write_frame(_child.stdin, msgspec.msgpack.encode(job))
        frame = _read_frame(_child.stdout)
    except OSError:
        frame = None
    if frame is None:
        code = _child.poll()
        stop()
        raise ConversionFailed(f"converter process ended without answering (exit {code})")

    answer = msgspec.msgpack.decode(frame, type=Answer)
    if answer.error is not None:
        raise ConversionFailed(answer.error)
    return answer.markdown


def stop() -> None:
    """End the child, if one is running, and give its memory back.

    Killed rather than asked: between documents it holds nothing worth finishing.
    """
    global _child
    if _child is None:
        return
    child, _child = _child, None
    child.kill()
    # Rather than closing the pipes by hand: a write the child never read is still buffered,
    # and closing flushes it into a pipe nobody holds. `communicate` knows to let that go.
    child.communicate()


def _write_frame(stream, payload: bytes) -> None:
    stream.write(len(payload).to_bytes(FRAME_HEADER_BYTES, "big") + payload)
    stream.flush()


def _read_frame(stream) -> bytes | None:
    """One frame, or None where the other side has gone."""
    header = stream.read(FRAME_HEADER_BYTES)
    if len(header) < FRAME_HEADER_BYTES:
        return None
    size = int.from_bytes(header, "big")
    payload = stream.read(size)
    return payload if len(payload) == size else None


def _serve() -> None:
    """The child: convert what arrives on stdin until the service closes it.

    Answers go to a private copy of stdout, and stdout itself is pointed at stderr: a library
    that prints would otherwise write into the middle of a frame. stderr is the service's,
    so the libraries' own warnings and a failure's traceback land where launchd keeps them.
    """
    answers = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    jobs = sys.stdin.buffer

    while (frame := _read_frame(jobs)) is not None:
        job = msgspec.msgpack.decode(frame, type=Job)
        try:
            answer = Answer(markdown=markdownify_attachment.extract(
                job.content, job.filename, Path(job.models_root)
            ))
        except Exception as error:  # noqa: BLE001 — one document's failure, answered as such
            traceback.print_exc()
            answer = Answer(error=f"{type(error).__name__}: {error}")
        _write_frame(answers, msgspec.msgpack.encode(answer))


if __name__ == "__main__":
    _serve()
