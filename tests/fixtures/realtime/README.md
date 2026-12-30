# GTFS Realtime wire fixtures

The `.pb` files here are small hand-serialized GTFS Realtime v2 wire messages.
They are intentionally not generated with the integration's `FeedMessage`
descriptor, so decoder tests verify the bytes independently from the private
protobuf pool. `eight_carriages.pb` includes TfNSW extension field 1007 for the
predictive carriage records.
