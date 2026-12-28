"""Decode GTFS Realtime with TfNSW's predictive carriage extension."""

from __future__ import annotations

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

TRIP_CANCELED = 3
STOP_SKIPPED = 1


def _standard_realtime_descriptor() -> bytes:
    """Get the schema without importing another generated module globally."""
    default_pool = descriptor_pool.Default()
    try:
        descriptor = default_pool.FindMessageTypeByName("transit_realtime.FeedMessage")
    except KeyError:
        # Generated gtfs_realtime_pb2 modules write to Protobuf's global pool.
        from google.transit import gtfs_realtime_pb2

        return gtfs_realtime_pb2.DESCRIPTOR.serialized_pb
    return descriptor.file.serialized_pb


def _enum(enum: descriptor_pb2.EnumDescriptorProto, name: str, number: int) -> None:
    """Add an enum value to a protobuf descriptor."""
    enum.value.add(name=name, number=number)


def _add_occupancy_enum(
    enum: descriptor_pb2.EnumDescriptorProto,
) -> None:
    """Add the TfNSW occupancy values used by standard and extended feeds."""
    for name, number in (
        ("EMPTY", 0),
        ("MANY_SEATS_AVAILABLE", 1),
        ("FEW_SEATS_AVAILABLE", 2),
        ("STANDING_ROOM_ONLY", 3),
        ("CRUSHED_STANDING_ROOM_ONLY", 4),
        ("FULL", 5),
        ("NOT_ACCEPTING_PASSENGERS", 6),
    ):
        _enum(enum, name, number)


def _build_feed_type() -> tuple[type, object, type, type]:
    """Build a private-pool parser with the TfNSW carriage extension."""
    pool = descriptor_pool.DescriptorPool()
    file_proto = descriptor_pb2.FileDescriptorProto.FromString(
        _standard_realtime_descriptor()
    )
    trip_update = next(
        message for message in file_proto.message_type if message.name == "TripUpdate"
    )
    stop_update = next(
        message
        for message in trip_update.nested_type
        if message.name == "StopTimeUpdate"
    )

    if not any(
        field.name == "departure_occupancy_status" for field in stop_update.field
    ):
        occupancy_enum = stop_update.enum_type.add(name="TfnswOccupancyStatus")
        _add_occupancy_enum(occupancy_enum)
        stop_update.field.add(
            name="departure_occupancy_status",
            number=6,
            label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
            type=descriptor_pb2.FieldDescriptorProto.TYPE_ENUM,
            type_name=(
                ".transit_realtime.TripUpdate.StopTimeUpdate.TfnswOccupancyStatus"
            ),
        )

    if not any(
        message.name == "CarriageDescriptor" for message in file_proto.message_type
    ):
        carriage = file_proto.message_type.add(name="CarriageDescriptor")
        carriage_enum = carriage.enum_type.add(name="OccupancyStatus")
        _add_occupancy_enum(carriage_enum)
        carriage.field.add(
            name="name",
            number=1,
            label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
            type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        )
        carriage.field.add(
            name="position_in_consist",
            number=2,
            label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
            type=descriptor_pb2.FieldDescriptorProto.TYPE_INT32,
        )
        for field_name, number in (
            ("occupancy_status", 3),
            ("departure_occupancy_status", 7),
        ):
            carriage.field.add(
                name=field_name,
                number=number,
                label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
                type=descriptor_pb2.FieldDescriptorProto.TYPE_ENUM,
                type_name=".transit_realtime.CarriageDescriptor.OccupancyStatus",
            )

    if not stop_update.extension_range:
        stop_update.extension_range.add(start=1000, end=2000)

    if not any(
        extension.name == "carriage_seq_predictive_occupancy"
        for extension in file_proto.extension
    ):
        extension = file_proto.extension.add()
        extension.name = "carriage_seq_predictive_occupancy"
        extension.number = 1007
        extension.label = descriptor_pb2.FieldDescriptorProto.LABEL_REPEATED
        extension.type = descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE
        extension.type_name = ".transit_realtime.CarriageDescriptor"
        extension.extendee = ".transit_realtime.TripUpdate.StopTimeUpdate"

    pool.AddSerializedFile(file_proto.SerializeToString())
    feed_type = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("transit_realtime.FeedMessage")
    )
    trip_descriptor_type = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("transit_realtime.TripDescriptor")
    )
    stop_update_type = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("transit_realtime.TripUpdate.StopTimeUpdate")
    )
    carriage_extension = pool.FindExtensionByName(
        "transit_realtime.carriage_seq_predictive_occupancy"
    )
    return feed_type, carriage_extension, trip_descriptor_type, stop_update_type


(
    FeedMessage,
    CARRIAGE_PREDICTIVE_OCCUPANCY,
    TripDescriptor,
    StopTimeUpdate,
) = _build_feed_type()
