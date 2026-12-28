import uuid

from messaging_kit.codec import UndecodableFact, encode
from schema_check.messages import (
    assert_arbitrary_bytes_decode_safely,
    assert_facts_round_trip,
    assert_message_types_covered,
    assert_unknown_field_and_version_rejected,
    fact_specs_from_union,
)

from mor.ids import ProbeId
from mor.messaging.facts import (
    Aggregate,
    AggregateType,
    Fact,
    MessageType,
    ProbeEchoedV1,
    ProbeStartedV1,
    aggregate_of,
    decode,
)


SPECS = fact_specs_from_union(Fact)


def test_every_fact_decodes_back_to_itself_by_its_own_type_and_version() -> None:
    # Each by itself: drawn from all of them, one could go without an example.
    for spec in SPECS:
        assert_facts_round_trip(
            (spec,),
            encode=encode,
            decode=decode,
            to_message_type=MessageType,
        )


def test_every_message_type_is_named_by_one_record() -> None:
    assert_message_types_covered(SPECS, MessageType)


def test_any_bytes_decode_to_a_fact_or_undecodable() -> None:
    assert_arbitrary_bytes_decode_safely(
        SPECS,
        message_types=list(MessageType),
        decode=decode,
        undecodable_type=UndecodableFact,
    )


def test_unknown_field_or_version_is_undecodable() -> None:
    assert_unknown_field_and_version_rejected(
        ProbeStartedV1(probe_id=ProbeId(uuid.UUID(int=1))),
        message_type=MessageType.PROBE_STARTED,
        schema_version=1,
        unused_version=2,
        encode=encode,
        decode=decode,
        undecodable_type=UndecodableFact,
    )


def test_probe_facts_belong_to_their_probe() -> None:
    probe_id = ProbeId(uuid.UUID(int=2))
    assert aggregate_of(ProbeEchoedV1(probe_id=probe_id)) == Aggregate(
        AggregateType.PROBE, probe_id
    )
