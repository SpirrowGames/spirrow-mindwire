"""ledger_drift — detect and report where the Magickit task ledger lags reality. Read only.

T-ledger-writeback-on-merge-and-thread-close-on-task-done, design v0.3 (Bohr msg-9524 /
msg-9526, accepted by Einstein's go after msg-9526). Nothing here writes to the ledger or to a
chatroom thread: status changes and note appends were cut from this thread (msg-9524 Obj-1-3 /
Obj-1-4) and moved to ``spirrow-mindwire/T-ledger-writeback-after-conditional-update``.

That thread (design v0.3 / v0.3.1) kept it read-only by a human ruling (B): what Slice 2 would
have written is reported as the ``planned_writes`` section and never sent, and (b) release
inclusion is the report-only ``released`` section. The magickit allowlist stays the four reads
(``tests/test_ledger_drift_reader.py::test_read_tools_stay_read_only``).
"""
