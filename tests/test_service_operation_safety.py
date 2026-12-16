import asyncio
from contextlib import asynccontextmanager

import pytest
from P4 import P4Exception

from p4mcp.services.file_services import FileServices
from p4mcp.services.stream_services import StreamServices


class _Connection:
    def __init__(self, p4):
        self.p4 = p4

    @asynccontextmanager
    async def get_connection(self):
        yield self.p4


class _StreamP4:
    """In-memory client that rejects every hidden write or preparation step."""

    def __init__(self, operation, failure=None):
        self.operation = operation
        self.failure = failure
        self.calls = []

    def save_client(self, spec):
        raise AssertionError("copy/merge must not rewrite the client spec")

    def run(self, *args):
        self.calls.append(args)
        if args == ("client", "-o"):
            return [{"Stream": "//streams/target"}]
        if args[0] == "streams":
            return [{"Stream": args[-1].removeprefix("Stream=")}]
        if args[0] == self.operation:
            if self.failure is not None:
                raise self.failure
            return [{"depotFile": "//streams/target/a.txt"}]
        raise AssertionError(f"unexpected preparation command: {args}")


@pytest.mark.parametrize("operation", ["copy", "merge"])
@pytest.mark.parametrize("preview", [True, False])
def test_stream_propagation_does_not_rewrite_client_or_fabricate_have(operation, preview):
    p4 = _StreamP4(operation)
    service = StreamServices(_Connection(p4))

    result = asyncio.run(getattr(service, f"{operation}_stream")(
        stream="//streams/source", parent_stream="//streams/parent",
        changelist="123", file_paths=["//streams/target/a.txt"],
        reverse=True, preview=preview,
    ))

    assert result["status"] == "success"
    propagation = [args for args in p4.calls if args[0] == operation]
    assert len(propagation) == 1
    command = propagation[0]
    assert ("-n" in command) == preview
    assert command[command.index("-S") + 1] == "//streams/source"
    assert command[command.index("-P") + 1] == "//streams/parent"
    assert command[command.index("-c") + 1] == "123"
    assert "-r" in command
    assert command[-1] == "//streams/target/a.txt"


@pytest.mark.parametrize("operation", ["copy", "merge"])
def test_stream_view_error_is_returned_without_mutating_or_retrying(operation):
    p4 = _StreamP4(operation, P4Exception("no target file in client and branch view"))
    service = StreamServices(_Connection(p4))

    result = asyncio.run(getattr(service, f"{operation}_stream")(
        stream="//streams/source", preview=True,
    ))

    assert result["status"] == "error"
    assert "no target file" in result["message"]
    assert "hint" in result
    assert len([args for args in p4.calls if args[0] == operation]) == 1


class _FileP4:
    def __init__(self, *, tagged=True, exception_level=1, failure=None, errors=None):
        self.tagged = tagged
        self.exception_level = exception_level
        self.failure = failure
        self.errors = errors or []

    def run(self, *args):
        if args[0] in {"diff", "diff2"}:
            assert self.tagged is False
        elif args[0] == "grep":
            assert self.exception_level == 0
        else:
            raise AssertionError(f"unexpected P4 command: {args}")
        if self.failure is not None:
            raise self.failure
        return [{"depotFile": "//depot/a.txt", "data": "match"}]


@pytest.mark.parametrize("diff2", [True, False])
@pytest.mark.parametrize("tagged", [True, False])
@pytest.mark.parametrize("failure", [None, P4Exception("permission denied"), RuntimeError("decoder failed")])
def test_diff_restores_original_tagged_mode_on_every_exit(diff2, tagged, failure):
    p4 = _FileP4(tagged=tagged, failure=failure)
    service = FileServices(_Connection(p4))

    if isinstance(failure, RuntimeError):
        with pytest.raises(RuntimeError, match="decoder failed"):
            asyncio.run(service.diff_files("//depot/a.txt#1", "//depot/a.txt#2", diff2))
    else:
        result = asyncio.run(service.diff_files("//depot/a.txt#1", "//depot/a.txt#2", diff2))
        assert result["status"] == ("error" if failure is not None else "success")
    assert p4.tagged is tagged


@pytest.mark.parametrize("exception_level", [1, 2])
@pytest.mark.parametrize("failure", [None, P4Exception("permission denied"), RuntimeError("decoder failed")])
def test_grep_restores_original_exception_level_on_every_exit(exception_level, failure):
    p4 = _FileP4(exception_level=exception_level, failure=failure)
    service = FileServices(_Connection(p4))

    if isinstance(failure, RuntimeError):
        with pytest.raises(RuntimeError, match="decoder failed"):
            asyncio.run(service.grep_files("//depot/...", "match", False, 10))
    else:
        result = asyncio.run(service.grep_files("//depot/...", "match", False, 10))
        assert result["status"] == ("error" if failure is not None else "success")
    assert p4.exception_level == exception_level


def test_grep_keeps_real_errors_and_benign_line_length_warning_distinct():
    p4 = _FileP4(errors=["maximum line length exceeded"])
    service = FileServices(_Connection(p4))
    result = asyncio.run(service.grep_files("//depot/...", "match", False, 10))
    assert result["status"] == "success"
    assert result["warnings"]

    p4.errors.append("permission denied")
    result = asyncio.run(service.grep_files("//depot/...", "match", False, 10))
    assert result["status"] == "error"
    assert "permission denied" in result["message"]
    assert p4.exception_level == 1
