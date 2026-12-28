"""HTTP status to error code mapping, shared by reads and writes. No browser, no network."""

import asyncio

import pytest

from taxdome_tool import portal
from taxdome_tool.errors import ToolError


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def json(self):
        if isinstance(self._body, (dict, list)):
            return self._body
        raise ValueError("not json")

    async def text(self):
        return str(self._body or "")


def check(status, body=None, headers=None, method="POST"):
    with pytest.raises(ToolError) as e:
        asyncio.run(portal._check(None, FakeResponse(status, body, headers), method, "/api/v1/x"))
    return e.value


def test_409_is_session_ended():
    e = check(409, method="GET")
    assert e.code == "session_ended"
    assert "taxdome_login" in e.message and "browser" in e.message


@pytest.mark.parametrize("status", [401, 419])
def test_401_and_419_are_signed_out(status):
    assert check(status).code == "signed_out"


def test_redirect_to_login_is_signed_out():
    assert check(302, headers={"location": "https://portal.example.com/login"}).code == "signed_out"


def test_404_is_not_found():
    assert check(404).code == "not_found"


def test_422_is_rejected_with_taxdomes_messages():
    e = check(422, {"errors": {"value": ["is not a number"], "base": ["Proposal is locked"]}})
    assert e.code == "rejected"
    assert e.details["errors"] == ["value: is not a number", "Proposal is locked"]


def test_500_is_taxdome_error():
    assert check(500).code == "taxdome_error"


def test_2xx_passes():
    for status in (200, 201, 204):
        asyncio.run(portal._check(None, FakeResponse(status), "POST", "/api/v1/x"))


@pytest.mark.parametrize("body,expected", [
    ({"error": "Not allowed"}, ["Not allowed"]),
    ({"errors": ["a", {"message": "b"}]}, ["a", "b"]),
    ({"message": "Locked"}, ["Locked"]),
    ({}, []),
    ("plain text", ["plain text"]),
])
def test_rejection_messages_shapes(body, expected):
    assert portal.rejection_messages(body) == expected
