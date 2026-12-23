import random
import uuid
from datetime import datetime

import messaging_kit.postgresql
from messaging_kit.codec import encode
from messaging_kit.postgresql_sql import OutboxEntry

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import new_uuid7
from mor.messaging.facts import Fact, aggregate_of
from mor.messaging.routing import consumers_for


async def append_fact(
    conn: Connection,
    fact: Fact,
    actor: Actor,
    now: datetime,
    rng: random.Random,
    deliver_at: datetime | None = None,
) -> uuid.UUID:
    """Write a fact and a delivery for each of its consumers, in the caller's
    transaction next to the state change it records. Never commits.
    `deliver_at` schedules the deliveries for later (a poll's next turn):
    time only starts the consumer, which decides under its locks."""
    message_id = new_uuid7(now, rng)
    aggregate = aggregate_of(fact)
    consumers: list[str] = []
    for consumer in consumers_for(fact.message_type):
        consumers.append(consumer.value)
    entry = OutboxEntry(
        message_id=message_id,
        aggregate_type=aggregate.type.value,
        aggregate_id=aggregate.id,
        message_type=fact.message_type,
        schema_version=fact.schema_version,
        payload=encode(fact),
        consumers=consumers,
        created_at=now,
        not_before=deliver_at,
        actor_kind=actor.kind.value,
        actor_ref=str(actor.id),
    )
    await messaging_kit.postgresql.append_fact(conn, entry)
    return message_id
