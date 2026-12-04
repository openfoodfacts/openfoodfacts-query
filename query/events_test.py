import asyncio
import logging
import math
import time
from contextlib import suppress
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest
from redis.asyncio import Redis, ResponseError, from_url
from testcontainers.redis import RedisContainer

from query import events
from query.database import get_transaction
from query.events import (
    STREAM_NAME,
    get_message_timestamp,
    get_retry_interval,
    messages_received,
    redis_client,
    redis_listener,
)
from query.services import event, ingestion
from query.test_helper import (
    mock_cursor,
    patch_context_manager,
    random_code,
    wait_for_postgres_running_pgsleep,
)

logger = logging.getLogger(__name__)


async def test_redis_connection():
    async with redis_client() as redis:
        message_id = await add_test_message(redis, random_code())
        await redis.ping()
        last_id = await get_last_message_id(redis, STREAM_NAME)
        assert last_id == message_id

        assert (await get_last_message_id(redis, random_code())) == "0"


async def add_test_message(redis: Redis, product_code, is_bulk=False):
    return await redis.xadd(
        STREAM_NAME + (":bulk" if is_bulk else ""),
        {
            "timestamp": math.floor(time.time()),
            "code": product_code,
            "rev": 1,
            "flavor": "off",
            "product_type": "food",
            "user_id": "test_user",
            "action": "updated",
            "comment": "Test",
            "diffs": '{"fields":{"change":["categories"],"delete":["product_name"]}}',
        },
    )


async def get_last_message_id(redis: Redis, stream):
    try:
        info = await redis.xinfo_stream(stream)
        return info["last-generated-id"]
    except ResponseError:
        return "0"


async def cancel_task(task: asyncio.Task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def messages_processed(messages_received_mock: Mock, call_count=1):
    # Have tried a number of ways to wait for messages to be received,
    # such as using a Future, but the sleep seems essential for it to work
    for i in range(10):
        await asyncio.sleep(0.2)
        if messages_received_mock.call_count >= call_count:
            break


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
async def test_listener_calls_subscriber_function(
    messages_received: Mock, set_id: Mock, get_id: Mock
):
    async with redis_client() as redis:
        # Get the most recent message id so we don't pick up old messages
        get_id.return_value = await get_last_message_id(redis, STREAM_NAME)

        # Add some messages
        product_code = random_code()
        message_id1 = await add_test_message(redis, product_code)
        message_id2 = await add_test_message(redis, random_code())

        # Start the redis listener
        redis_listener_task = asyncio.create_task(redis_listener())

        await messages_processed(messages_received)

        # Settings should be updated with the last message id
        assert set_id.call_args[0][1] == message_id2

        streams = messages_received.call_args[0][1]
        assert len(streams) == 1
        assert streams[0][0] == STREAM_NAME

        messages = streams[0][1]
        assert len(messages) == 2

        # Messages should be in order
        assert messages[0][0] == message_id1
        assert messages[0][1]["code"] == product_code

        await cancel_task(redis_listener_task)


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
async def test_listener_keeps_track_of_last_message_id(
    messages_received: Mock, set_id: Mock, get_id: Mock
):
    async with redis_client() as redis:
        # Get the most recent message id so we don't pick up old messages
        get_id.return_value = await get_last_message_id(redis, STREAM_NAME)

        # Add a messages
        product_code = random_code()
        await add_test_message(redis, product_code)

        # Start the redis listener
        redis_listener_task = asyncio.create_task(redis_listener())

        # Simulate some previous retries
        get_retry_interval()
        get_retry_interval()

        await messages_processed(messages_received)
        await cancel_task(redis_listener_task)

        # Settings should only have been called once
        assert set_id.call_count == 1
        # messages_received should only have been called once
        assert messages_received.call_count == 1

        assert get_retry_interval() == 1


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
@patch('query.events.BATCH_SIZE', {False: 2, True: 2}) 
async def test_messages_processed_in_batches(
    messages_received: Mock, set_id: Mock, get_id: Mock
):
    async with redis_client() as redis:
        # Get the most recent message id so we don't pick up old messages
        get_id.return_value = await get_last_message_id(redis, STREAM_NAME)

        # Add some messages
        await add_test_message(redis, random_code())
        message_id2 = await add_test_message(redis, random_code())
        message_id3 = await add_test_message(redis, random_code())

        # Start the redis listener
        redis_listener_task = asyncio.create_task(redis_listener())

        await messages_processed(messages_received, 2)

        # Settings should be updated with the second and last message ids
        assert set_id.call_args_list[0][0][1] == message_id2
        assert set_id.call_args_list[1][0][1] == message_id3

        assert len(messages_received.call_args_list[0][0][1][0][1]) == 2
        assert len(messages_received.call_args_list[1][0][1][0][1]) == 1

        await cancel_task(redis_listener_task)


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
@patch('query.events.BLOCKING_TIMEOUT', {False: 200, True: 100})
async def test_bulk_messages_processed(
    messages_received: Mock, set_id: Mock, get_id: Mock
):
    async with redis_client() as redis:
        # Get the most recent message ids so we don't pick up old messages
        get_id.side_effect = [await get_last_message_id(redis, STREAM_NAME), await get_last_message_id(redis, STREAM_NAME + ":bulk")]

        # Add some messages
        product_code = random_code()
        message_id = await add_test_message(redis, product_code, True)

        # Start the redis listener
        redis_listener_task = asyncio.create_task(redis_listener())

        await messages_processed(messages_received)

        # Settings for bulk messages should be updated
        assert set_id.call_args_list[0][0][1] == message_id
        assert set_id.call_args_list[0][0][2] == True

        assert len(messages_received.call_args_list[0][0][1][0][1]) == 1

        await cancel_task(redis_listener_task)


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
@patch('query.events.BATCH_SIZE', {False: 2, True: 2}) 
@patch('query.events.BLOCKING_TIMEOUT', {False: 200, True: 100})
async def test_bulk_messages_processed_after_all_others(
    messages_received: Mock, set_id: Mock, get_id: Mock
):
    async with redis_client() as redis:
        # Get the most recent message ids so we don't pick up old messages
        get_id.side_effect = [await get_last_message_id(redis, STREAM_NAME), await get_last_message_id(redis, STREAM_NAME + ":bulk")]

        # Add a bulk message
        bulk_message_id = await add_test_message(redis, random_code(), True)

        # Add some normal messages
        message_id1 = await add_test_message(redis, random_code())
        message_id2 = await add_test_message(redis, random_code())
        message_id3 = await add_test_message(redis, random_code())

        # Start the redis listener
        redis_listener_task = asyncio.create_task(redis_listener())

        await messages_processed(messages_received, 3)

        # All messages should be processed in order, with the bulk message last
        assert messages_received.call_args_list[0][0][1][0][1][0][0] == message_id1
        assert messages_received.call_args_list[0][0][1][0][1][1][0] == message_id2

        assert messages_received.call_args_list[1][0][1][0][1][0][0] == message_id3

        assert messages_received.call_args_list[2][0][1][0][1][0][0] == bulk_message_id

        await cancel_task(redis_listener_task)


def test_retry_interval():
    interval1 = get_retry_interval()
    interval2 = get_retry_interval()
    assert interval2 == interval1 * 2


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
async def test_retry_reset_on_success(
    messages_received: Mock, set_id: Mock, get_id: Mock
):
    async with redis_client() as redis:
        # Get the most recent message id so we don't pick up old messages
        get_id.return_value = await get_last_message_id(redis, STREAM_NAME)

        # Add a message
        product_code = random_code()
        await add_test_message(redis, product_code)

        # Start the redis listener
        redis_listener_task = asyncio.create_task(redis_listener())

        await messages_processed(messages_received)

        # Simulate some previous retries
        get_retry_interval()
        get_retry_interval()

        # Add another message
        product_code = random_code()
        await add_test_message(redis, product_code)

        await messages_processed(messages_received)

        await cancel_task(redis_listener_task)

        assert get_retry_interval() == 1


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
@patch.object(events, "redis_client")
@patch.object(events.logger, "error")
@patch.object(events, "get_retry_interval")
async def test_listener_retrys_on_error(
    get_retry_interval: Mock,
    error_log: Mock,
    redis_mock: Mock,
    messages_received: Mock,
    set_id: Mock,
    get_id: Mock,
):
    # Create a separate redis container for this test
    redis_container = RedisContainer()

    redis_container.start()
    redis_port = redis_container.get_exposed_port(6379)
    redis_url = f"redis://{redis_container.get_container_host_ip()}:{redis_port}"
    try:
        redis = from_url(redis_url, decode_responses=True)

        # Start from message id 0
        get_id.return_value = "0"

        # Stop our redis instance
        redis_container.stop()

        # Make the redis listener use our stopped instance
        redis_mock.return_value = redis
        try:
            # Set fast retry for test
            get_retry_interval.return_value = 0.1

            # Start the redis listener
            redis_listener_task = asyncio.create_task(redis_listener())

            await messages_processed(messages_received, 0)

            # Error should be logged
            assert not messages_received.called
            assert error_log.called
        finally:
            # Re-start the redis container on the same port
            redis_container.with_bind_ports(6379, redis_port).start()

        # Add a message
        product_code = random_code()
        message_id = await add_test_message(redis, product_code)

        # Wait for retry
        await messages_processed(messages_received, 1)

        assert messages_received.called
        assert set_id.call_args[0][1] == message_id

    finally:
        await cancel_task(redis_listener_task)

        redis_container.stop()


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
async def test_listener_waits_for_lock_on_settings_before_proceeding(
    messages_received: Mock, set_id: Mock, get_id: Mock
):
    async with redis_client() as redis:
        # Get the most recent message id so we don't pick up old messages
        get_id.return_value = await get_last_message_id(redis, STREAM_NAME)

        # Add a message
        product_code = random_code()
        message_id1 = await add_test_message(redis, product_code)

        async with get_transaction() as lock_transaction:
            # Lock the settings table as if we were doing an import
            await lock_transaction.fetchval(
                "SELECT pre_migration_message_id FROM settings FOR UPDATE"
            )

            # Start the redis listener
            redis_listener_task = asyncio.create_task(redis_listener())
            message_processed_task = asyncio.create_task(
                messages_processed(messages_received)
            )
            await asyncio.sleep(
                0.3
            )  # Sleep needs to allow messages_processed to run at least once
            assert not message_processed_task.done()

        assert (await message_processed_task) is None

        # Settings should be updated with the last message id
        assert set_id.call_args[0][1] == message_id1

        await cancel_task(redis_listener_task)


@patch.object(events, "get_last_message_id")
@patch.object(events, "set_last_message_id")
@patch.object(events, "messages_received")
@patch.object(events, "logger")
async def test_listener_quits_if_migration_has_just_heppened(
    logger_mock: Mock, messages_received: Mock, set_id: Mock, get_id: Mock
):
    async with redis_client() as redis:
        # Get the most recent message id so we don't pick up old messages
        get_id.return_value = await get_last_message_id(redis, STREAM_NAME)

        # Add a message
        await add_test_message(redis, random_code())

        try:
            async with get_transaction() as migration_transaction:
                # Lock the settings table as if we were doing a migration
                await migration_transaction.execute(
                    "UPDATE settings SET pre_migration_message_id = 1"
                )

                # Start the redis listener
                redis_listener_task = asyncio.create_task(redis_listener())
                await asyncio.sleep(0.2)
                # Should wait for the lock to finish
                assert not messages_received.called
                assert not redis_listener_task.done()

            # Transaction completes, redis listener should finish and log a warning
            await asyncio.sleep(0.1)
            assert redis_listener_task.done()
            assert not messages_received.called
            assert not set_id.called
            assert logger_mock.warning.called
        finally:
            async with get_transaction() as migration_transaction:
                await migration_transaction.execute(
                    "UPDATE settings SET pre_migration_message_id = NULL"
                )


@patch.object(event, "import_with_filter")
async def test_messages_received_strips_nulls(import_with_filter: Mock):
    async with get_transaction() as transaction:
        timestamp = math.floor(time.time())
        code = random_code()
        test_message = {
            "timestamp": timestamp,
            "code": code,
            "rev": 1,
            "flavor": "off",
            "product_type": "food",
            "user_id": "test_user",
            "action": "updated",
            "comment": "Test \0 after null",
            "diffs": '{"fields":{"change":["categories\0 after null"],"delete":["product_name"]}}',
        }

        message_id = f"{timestamp}-{code}"
        await messages_received(
            transaction, [["test-stream", [[message_id, test_message]]]]
        )

        assert import_with_filter.called
        event = await transaction.fetchrow(
            "select * from product_update_event where message_id = $1",
            message_id,
        )

        assert event["message"]["comment"] == "Test  after null"
        assert (
            event["message"]["diffs"]["fields"]["change"][0] == "categories after null"
        )
        assert event["updated_at"] == datetime.fromtimestamp(
            test_message["timestamp"], timezone.utc
        )


@patch.object(event, "import_with_filter")
async def test_messages_copes_with_invalid_revision(import_with_filter: Mock):
    async with get_transaction() as transaction:
        timestamp = math.floor(time.time())
        code = random_code()
        test_message = {
            "timestamp": timestamp,
            "code": code,
            "rev": "",
            "flavor": "off",
            "product_type": "food",
            "user_id": "test_user",
            "action": "updated",
        }

        message_id = f"{timestamp}-{code}"
        await messages_received(
            transaction, [["test-stream", [[message_id, test_message]]]]
        )

        assert import_with_filter.called
        event = await transaction.fetchrow(
            "select * from product_update_event where message_id = $1",
            message_id,
        )
        assert event
        product_update = await transaction.fetchrow(
            "select * from product_update where event_id = $1",
            event["id"],
        )
        assert product_update


@patch.object(events, "process_events")
async def test_copes_with_missing_fields(process_events: Mock):
    async with get_transaction() as transaction:
        test_message = {}

        await messages_received(
            transaction, [["test-stream", [[f"1692032161-0", test_message]]]]
        )

        assert process_events.called
        assert process_events.call_args[0][1]
        event = process_events.call_args[0][1][0]
        assert event.id == "1692032161-0"
        assert event.timestamp == datetime.fromtimestamp(1692032161, timezone.utc)


@patch.object(events, "process_events")
async def test_ip_removal(process_events: Mock):
    async with get_transaction() as transaction:
        test_message = {"ip": "123.123.123.123"}
        timestamp = math.floor(time.time())

        await messages_received(
            transaction, [["test-stream", [[f"{timestamp}-0", test_message]]]]
        )

        assert process_events.called
        assert process_events.call_args[0][1]
        event = process_events.call_args[0][1][0]
        assert "ip" not in event.payload


def test_message_timestamp_returns_a_date_from_a_message_id():
    time_number = math.floor(time.time())
    test_timestamp = get_message_timestamp(f"{time_number}-0", None)
    assert test_timestamp == datetime.fromtimestamp(time_number, timezone.utc)


def test_message_timestamp_returns_the_current_date_for_an_invalid_message_id():
    timestamp = datetime.now(timezone.utc)
    test_timestamp = get_message_timestamp("invalid", None)
    assert test_timestamp >= timestamp


def test_message_timestamp_copes_with_a_null_id():
    timestamp = datetime.now(timezone.utc)
    test_timestamp = get_message_timestamp(None, None)
    assert test_timestamp >= timestamp


def test_message_timestamp_uses_timestamp_if_provided():
    time_number = math.floor(time.time())
    test_timestamp = get_message_timestamp("100-0", {"timestamp": time_number})
    assert test_timestamp == datetime.fromtimestamp(time_number, timezone.utc)


@patch.object(events, "get_last_message_id")
@patch.object(ingestion, "find_products")
async def test_listener_stops_when_import_query_is_cancelled(
    find_products_mock, get_id_mock, monkeypatch, caplog
):
    product_code = random_code()
    patch_context_manager(find_products_mock, mock_cursor([{"code": product_code}]))
    query_started = asyncio.Event()
    query_pid = None

    async def slow_product_lookup(transaction, code):
        nonlocal query_pid
        query_pid = transaction.get_server_pid()
        query_started.set()
        await transaction.execute("SELECT pg_sleep(30)")

    monkeypatch.setattr(ingestion, "get_minimal_product", slow_product_lookup)
    monkeypatch.setattr(events, "redis_listener_task", None)
    async with redis_client() as redis:
        get_id_mock.return_value = await get_last_message_id(redis, STREAM_NAME)
        await add_test_message(redis, product_code)

    events.start_redis_listener()
    stop_task = None
    try:
        await asyncio.wait_for(query_started.wait(), 5)
        assert query_pid is not None
        await wait_for_postgres_running_pgsleep(query_pid)
        stop_task = asyncio.create_task(events.stop_redis_listener())
        # Do not use wait_for here: its second cancellation could hide a hang.
        done, _ = await asyncio.wait({stop_task}, timeout=2)
        assert stop_task in done
        await stop_task
        # Shutdown should cancel the listener without logging a retryable error.
        assert events.redis_listener_task.cancelled()
        assert "Error processing messages. Retrying" not in caplog.text
    finally:
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
            with suppress(asyncio.CancelledError):
                await stop_task
        if not events.redis_listener_task.done():
            events.redis_listener_task.cancel()
            with suppress(asyncio.CancelledError):
                await events.redis_listener_task
