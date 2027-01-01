"""The bytes of a `HandoffArchive`, never held whole while a move is being received.

A snapshot is up to 24 MB and arrives in about 1.5 MB parts. Reading the row to append a part
copies everything received so far through this process several times over (the driver sends and
reads bytea as hex, twice its size), for every part, and a machine being replaced moves many
chats at once: that alone filled the web task's memory. So the database does the appending,
and every read is by the piece.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator

from django.db.models import BinaryField, F, Func, Value
from django.db.models.functions import Length, Substr

from .models import HandoffArchive

#: One read of a stored snapshot.
PIECE_BYTES = 1024 * 1024


class _Append(Func):
    """`data || part`, in the database."""

    template = "(%(expressions)s)"
    arg_joiner = " || "
    output_field = BinaryField()

    def as_sqlite(self, compiler, connection, **extra):
        # SQLite's || answers text, whatever it was given.
        return self.as_sql(compiler, connection, template="CAST(%(expressions)s AS BLOB)", **extra)


def _row(handoff_id):
    return HandoffArchive.objects.filter(handoff_id=handoff_id)


def size(handoff_id) -> int:
    """How many bytes are stored; 0 when there is no row."""
    return _row(handoff_id).values_list(Length("data"), flat=True).first() or 0


def start(handoff_id) -> None:
    """An empty archive, locked until the transaction ends."""
    # `defer`: the row may already hold megabytes from an upload that is starting over.
    HandoffArchive.objects.defer("data").select_for_update().get_or_create(handoff_id=handoff_id)
    _row(handoff_id).update(data=b"")


def append(handoff_id, part: bytes) -> None:
    _row(handoff_id).update(data=_Append(F("data"), Value(part, output_field=BinaryField())))


def pieces(handoff_id) -> Iterator[bytes]:
    """The stored bytes in order, one piece in memory at a time."""
    at = 1
    while True:
        piece = (_row(handoff_id)
                 .values_list(Substr("data", at, PIECE_BYTES, output_field=BinaryField()), flat=True).first())
        if not piece:
            return
        yield bytes(piece)
        at += PIECE_BYTES


def sha256(handoff_id) -> str:
    """The stored bytes' checksum; "" when nothing is stored."""
    digest, any_ = hashlib.sha256(), False
    for piece in pieces(handoff_id):
        digest.update(piece)
        any_ = True
    return digest.hexdigest() if any_ else ""
