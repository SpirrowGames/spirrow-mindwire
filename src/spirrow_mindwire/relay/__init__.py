"""Chatroom relay (thread T-role-sessions-cannot-post-to-related-threads, design v0.10, side W).

The relay lets a role session post a ``report`` into a thread its own turn's thread references.
This package holds the mindwire side only; the server side is Magickit ``chatroom_relay_post``
(spirrow-magickit T-chatroom-relay-authenticated-post) and Conclair.

Sending is **off by default**: the ``relay_report`` tool exists only when ``[turn.relay]
enabled = true`` and the persona is listed (tests/test_relay_server.py::
test_server_not_built_when_off_or_other_persona). Receive-side classification is
**unconditional**: the conductor drops stored relay messages (W-2) on every thread read,
whatever the relay setting (tests/test_relay_conductor.py::
test_conductor_head_ignores_stored_relay_while_sending_off).
"""
