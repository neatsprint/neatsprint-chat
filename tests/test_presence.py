from __future__ import annotations

import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from neatsprint_chat.api.schemas import TicketCreate
from neatsprint_chat.api.ws import presence_payload, user_connection_count


def _connection(user_id: str, client: str) -> str:
    return json.dumps({"user_id": user_id, "client": client})


def test_one_user_on_several_clients_is_reported_once() -> None:
    user = str(uuid4())

    state = presence_payload(
        [_connection(user, "WEB"), _connection(user, "DESKTOP"), _connection(user, "WEB")]
    )

    assert state["user_ids"] == [user]
    assert state["users"] == [{"user_id": user, "clients": ["DESKTOP", "WEB"]}]


def test_users_are_sorted_and_legacy_values_read_as_web() -> None:
    first = str(uuid4())
    second = str(uuid4())

    state = presence_payload([_connection(first, "MOBILE"), second])

    assert state["user_ids"] == sorted([first, second])
    assert {row["user_id"]: row["clients"] for row in state["users"]} == {
        first: ["MOBILE"],
        second: ["WEB"],
    }


def test_unknown_client_falls_back_to_web() -> None:
    user = str(uuid4())

    state = presence_payload([_connection(user, "TOASTER")])

    assert state["users"] == [{"user_id": user, "clients": ["WEB"]}]


def test_malformed_values_do_not_drop_the_connection() -> None:
    state = presence_payload(["{not-json"])

    assert state["users"] == [{"user_id": "{not-json", "clients": ["WEB"]}]


def test_ticket_client_defaults_to_web_and_rejects_unknown() -> None:
    assert TicketCreate().client == "WEB"
    assert TicketCreate(client="MOBILE").client == "MOBILE"
    with pytest.raises(ValidationError):
        TicketCreate(client="TOASTER")


def test_connection_count_targets_one_user() -> None:
    user = str(uuid4())
    other = str(uuid4())

    values = [
        _connection(user, "WEB"),
        _connection(user, "DESKTOP"),
        _connection(other, "MOBILE"),
        user,
    ]

    assert user_connection_count(values, user) == 3
    assert user_connection_count(values, other) == 1
    assert user_connection_count(values, uuid4()) == 0
