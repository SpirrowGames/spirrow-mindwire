"""Chatroom relay (thread T-role-sessions-cannot-post-to-related-threads, design v0.10, side W).

The relay lets a role session post a ``report`` into a thread its own turn's thread references.
This package holds the mindwire side only; the server side is Magickit ``chatroom_relay_post``
(spirrow-magickit T-chatroom-relay-authenticated-post) and Conclair.

The whole side is **off by default**: :mod:`.core` is pure logic with no transport and no
credential, and nothing in the daemon calls it until the enablement HUMAN-TASK of the thread
(msg-13658 "有効化") is done.
"""
