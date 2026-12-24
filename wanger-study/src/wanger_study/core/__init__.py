"""The part that is not about studying abroad: HTTP, feeds, Telegram, text, URLs, fingerprints,
keyword matching, the database base, logging, the heartbeat.

It is a copy (ADR-S01) of the reference bots' core and is kept apart on purpose: nothing in here
imports the rest of the bot (``tests/test_architecture.py`` checks it), so the shared core of the
Wanger bots can replace this folder later.
"""
