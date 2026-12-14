import asyncio
import pydantic
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, AsyncMock

from gundi_core.events import LogLevel
from gundi_core.schemas.v2 import Integration

from app.actions.configurations import AfricamActionConfiguration
from app.actions.handlers import action_process_new_events


def async_return(result):
    f = asyncio.Future()
    f.set_result(result)
    return f


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

INTEGRATION_ID = "779ff3ab-5589-4f4c-9e0a-ae8d6c9edff0"

ER_API_URL = "https://test-er-site.pamdas.org"
ER_TOKEN = "er-test-token"
AFRICAM_API_URL = "https://ranger-media.africam.com"
AFRICAM_TOKEN = "africam-test-token"


@pytest.fixture
def africam_config():
    return AfricamActionConfiguration(
        africam_api_url=AFRICAM_API_URL,
        africam_token=AFRICAM_TOKEN,
        event_types=["wildlife_sighting"],
        lookback_hours=1,
    )


WILDLIFE_SIGHTING_ID = "uuid-wildlife-sighting"
AFRICAM_WILDLIFE_ID = "uuid-africam-wildlife"


@pytest.fixture
def mock_get_er_credentials(mocker):
    return mocker.patch(
        "app.actions.handlers.get_er_credentials_from_destinations",
        new=AsyncMock(return_value=[(ER_API_URL, ER_TOKEN)]),
    )


@pytest.fixture(autouse=True)
def mock_resolve_event_types(mocker):
    """By default all configured event types resolve cleanly with none missing."""
    return mocker.patch(
        "app.actions.handlers.resolve_event_type_ids",
        new=AsyncMock(return_value=({"wildlife_sighting": WILDLIFE_SIGHTING_ID}, [])),
    )


@pytest.fixture
def mock_integration():
    integration = MagicMock()
    integration.id = INTEGRATION_ID
    return integration


@pytest.fixture
def er_events():
    return [
        {
            "id": "er-event-aaa",
            "event_type": "wildlife_sighting",
            "title": "White rhino sighting",
            "location": {"latitude": -1.4061, "longitude": 35.1425},
            "event_details": {"species": "white rhino", "count": 3},
        },
        {
            "id": "er-event-bbb",
            "event_type": "wildlife_sighting",
            "title": "Elephant sighting",
            "location": {"latitude": -1.500, "longitude": 35.200},
            "event_details": {"species": "elephant", "count": 5},
        },
    ]


@pytest.fixture
def er_events_mixed(er_events):
    """ER event list that includes an event type NOT in the configured filter."""
    return er_events + [
        {
            "id": "er-event-ccc",
            "event_type": "fence_breach",
            "title": "Fence breach at north boundary",
            "location": {"latitude": -1.600, "longitude": 35.300},
            "event_details": {},
        }
    ]


@pytest.fixture
def africam_response():
    return {"status": "updated", "eventId": "e0577b3a-0542-4af4-b1df-b23a9f1583ea"}


@pytest.fixture
def mock_state_manager(mocker):
    manager = mocker.MagicMock()
    manager.get_state = AsyncMock(return_value={})
    manager.set_state = AsyncMock(return_value=None)
    return manager


@pytest.fixture
def mock_state_manager_with_last_execution(mocker):
    last_run = "2024-06-01T12:00:00+00:00"
    manager = mocker.MagicMock()
    manager.get_state = AsyncMock(return_value={"last_execution": last_run})
    manager.set_state = AsyncMock(return_value=None)
    return manager, last_run


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pull_events_forwards_matching_events(
    mocker, mock_integration, africam_config, er_events, africam_response,
    mock_state_manager, mock_get_er_credentials
):
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mock_get_events = mocker.patch(
        "app.actions.handlers.get_events", new=AsyncMock(return_value=er_events)
    )
    mock_post = mocker.patch(
        "app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response)
    )
    mock_patch = mocker.patch(
        "app.actions.handlers.patch_event", new=AsyncMock(return_value={})
    )
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    assert result["events_fetched"] == 2
    assert result["events_forwarded"] == 2
    assert result["errors"] == 0

    assert mock_post.call_count == 2
    assert mock_patch.call_count == 2

    # Verify the payload sent to AfricAm for the first event
    first_call = mock_post.call_args_list[0]
    assert first_call.kwargs["api_url"] == AFRICAM_API_URL
    assert first_call.kwargs["event_data"]["id"] == "er-event-aaa"
    assert first_call.kwargs["event_data"]["event_type"] == "wildlife_sighting"

    # Verify the ER patch stores a URL (not the bare ID) merged with existing details
    first_patch = mock_patch.call_args_list[0]
    assert first_patch.kwargs["event_id"] == "er-event-aaa"
    patched_details = first_patch.kwargs["patch_data"]["event_details"]
    assert patched_details["africam_event_url"] == (
        "https://ranger-media.africam.com/gallery/e0577b3a-0542-4af4-b1df-b23a9f1583ea"
    )
    assert patched_details["species"] == "white rhino"


@pytest.mark.asyncio
async def test_pull_events_skips_non_matching_event_types(
    mocker, mock_integration, africam_config, er_events_mixed, africam_response,
    mock_state_manager, mock_get_er_credentials
):
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=er_events_mixed))
    mock_post = mocker.patch(
        "app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response)
    )
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    # 3 fetched, only 2 match wildlife_sighting
    assert result["events_fetched"] == 3
    assert result["events_forwarded"] == 2
    assert result["errors"] == 0
    assert mock_post.call_count == 2


@pytest.mark.asyncio
async def test_pull_events_continues_after_africam_error(
    mocker, mock_integration, africam_config, er_events, mock_state_manager, mock_get_er_credentials
):
    """A failure on one event should not abort the rest of the batch."""
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=er_events))

    call_count = 0

    async def flaky_post(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise Exception("AfricAm is down")
        return {"status": "updated", "eventId": "africam-002"}

    mocker.patch("app.actions.handlers.post_event_to_africam", new=flaky_post)
    mock_patch = mocker.patch(
        "app.actions.handlers.patch_event", new=AsyncMock(return_value={})
    )
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    assert result["events_fetched"] == 2
    assert result["events_forwarded"] == 1
    assert result["errors"] == 1
    assert mock_patch.call_count == 1


@pytest.mark.asyncio
async def test_pull_events_uses_state_for_updated_since(
    mocker, mock_integration, africam_config, africam_response, mock_state_manager, mock_get_er_credentials
):
    """When state has a recent last_execution, it should be used as the updated_since window."""
    last_run = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={"last_execution": last_run})
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)

    mock_get_events = mocker.patch(
        "app.actions.handlers.get_events", new=AsyncMock(return_value=[])
    )
    mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response))
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    await action_process_new_events(integration=mock_integration, action_config=africam_config)

    call_kwargs = mock_get_events.call_args.kwargs
    assert call_kwargs["updated_since"] == datetime.fromisoformat(last_run)


@pytest.mark.asyncio
async def test_pull_events_caps_updated_since_at_lookback_hours(
    mocker, mock_integration, africam_config, africam_response, mock_state_manager, mock_get_er_credentials
):
    """A stale last_execution must not widen the window beyond lookback_hours."""
    stale_run = "2024-06-01T12:00:00+00:00"
    mock_state_manager.get_state = AsyncMock(return_value={"last_execution": stale_run})
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)

    mock_get_events = mocker.patch(
        "app.actions.handlers.get_events", new=AsyncMock(return_value=[])
    )
    mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response))
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    before = datetime.now(timezone.utc)
    await action_process_new_events(integration=mock_integration, action_config=africam_config)
    after = datetime.now(timezone.utc)

    updated_since = mock_get_events.call_args.kwargs["updated_since"]
    lookback = timedelta(hours=africam_config.lookback_hours)
    assert before - lookback <= updated_since <= after - lookback


def _cap_warnings(mock_log):
    return [
        c for c in mock_log.call_args_list
        if c.kwargs.get("level") == LogLevel.WARNING and "capped" in c.kwargs["title"]
    ]


def _patch_pipeline(mocker, mock_state_manager, africam_response):
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mock_get_events = mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=[]))
    mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response))
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())
    mock_log = mocker.patch("app.actions.handlers.log_action_activity", new=AsyncMock())
    return mock_get_events, mock_log


@pytest.mark.asyncio
async def test_pull_events_warns_when_lookback_cap_engages(
    mocker, mock_integration, africam_config, africam_response, mock_state_manager, mock_get_er_credentials
):
    """Skipping events because last_execution is older than lookback_hours must be
    visible to operators as a WARNING in the Activity Log."""
    stale_run = "2024-06-01T12:00:00+00:00"
    mock_state_manager.get_state = AsyncMock(return_value={"last_execution": stale_run})
    _, mock_log = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=africam_config)

    warnings = _cap_warnings(mock_log)
    assert len(warnings) == 1
    assert warnings[0].kwargs["data"]["capped_event_types"] == {"wildlife_sighting": stale_run}
    assert warnings[0].kwargs["data"]["er_base_url"] == ER_API_URL


@pytest.mark.asyncio
async def test_pull_events_no_cap_warning_for_recent_last_execution(
    mocker, mock_integration, africam_config, africam_response, mock_state_manager, mock_get_er_credentials
):
    recent_run = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={"last_execution": recent_run})
    _, mock_log = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=africam_config)

    assert _cap_warnings(mock_log) == []


@pytest.mark.asyncio
async def test_pull_events_no_cap_warning_when_no_event_types_resolve(
    mocker, mock_integration, africam_config, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_event_types
):
    """A destination stuck in the no-types-resolved branch keeps its stale
    last_execution forever; it must not emit the cap warning every minute."""
    mock_resolve_event_types.return_value = ({}, ["transgressions_africam"])
    mock_state_manager.get_state = AsyncMock(return_value={"last_execution": "2024-06-01T12:00:00+00:00"})
    mock_get_events, mock_log = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=africam_config)

    mock_get_events.assert_not_called()
    assert _cap_warnings(mock_log) == []


@pytest.mark.asyncio
async def test_pull_events_accepts_naive_last_execution(
    mocker, mock_integration, africam_config, africam_response, mock_state_manager, mock_get_er_credentials
):
    """A tz-naive last_execution (hand-seeded state) is treated as UTC rather than
    aborting the run with a naive/aware comparison error."""
    mock_state_manager.get_state = AsyncMock(return_value={"last_execution": "2024-06-01T12:00:00"})
    mock_get_events, _ = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=africam_config)

    updated_since = mock_get_events.call_args.kwargs["updated_since"]
    assert updated_since.tzinfo is not None


# ---------------------------------------------------------------------------
# Per-event-type watermarks
# ---------------------------------------------------------------------------

@pytest.fixture
def two_type_config():
    return AfricamActionConfiguration(
        africam_api_url=AFRICAM_API_URL,
        africam_token=AFRICAM_TOKEN,
        event_types=["wildlife_sighting", "africam_wildlife"],
        lookback_hours=1,
    )


@pytest.fixture
def mock_resolve_two_types(mock_resolve_event_types):
    mock_resolve_event_types.return_value = (
        {"wildlife_sighting": WILDLIFE_SIGHTING_ID, "africam_wildlife": AFRICAM_WILDLIFE_ID},
        [],
    )
    return mock_resolve_event_types


def _fetches(mock_get_events):
    """(event_type_ids, updated_since) for each get_events call, in order."""
    return [
        (c.kwargs["event_type_ids"], c.kwargs["updated_since"])
        for c in mock_get_events.call_args_list
    ]


@pytest.mark.asyncio
async def test_pull_events_fetches_each_type_from_its_own_watermark(
    mocker, mock_integration, two_type_config, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    """A type that was missing for a while (no watermark, or an older one) must be
    fetched from its own window, not from the newest type's watermark."""
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={
        "last_execution": recent,
        "last_execution_by_type": {"wildlife_sighting": recent},
    })
    mock_get_events, _ = _patch_pipeline(mocker, mock_state_manager, africam_response)

    before = datetime.now(timezone.utc)
    await action_process_new_events(integration=mock_integration, action_config=two_type_config)
    after = datetime.now(timezone.utc)

    fetches = _fetches(mock_get_events)
    assert len(fetches) == 2
    assert ([WILDLIFE_SIGHTING_ID], datetime.fromisoformat(recent)) in fetches
    (africam_ids, africam_since), = [f for f in fetches if f[0] == [AFRICAM_WILDLIFE_ID]]
    lookback = timedelta(hours=two_type_config.lookback_hours)
    assert before - lookback <= africam_since <= after - lookback


@pytest.mark.asyncio
async def test_pull_events_groups_types_that_share_a_watermark(
    mocker, mock_integration, two_type_config, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    """Steady state: both types were fetched in the same run, so one ER call covers both."""
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={
        "last_execution_by_type": {"wildlife_sighting": recent, "africam_wildlife": recent},
    })
    mock_get_events, _ = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=two_type_config)

    assert _fetches(mock_get_events) == [
        ([WILDLIFE_SIGHTING_ID, AFRICAM_WILDLIFE_ID], datetime.fromisoformat(recent))
    ]


@pytest.mark.asyncio
async def test_pull_events_advances_only_resolved_type_watermarks(
    mocker, mock_integration, two_type_config, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_event_types
):
    """A missing type keeps its old watermark so its events are picked up once the
    slug resolves again; the resolved type's watermark moves to now."""
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_resolve_event_types.return_value = (
        {"wildlife_sighting": WILDLIFE_SIGHTING_ID}, ["africam_wildlife"]
    )
    mock_state_manager.get_state = AsyncMock(return_value={
        "last_execution_by_type": {"wildlife_sighting": recent, "africam_wildlife": recent},
    })
    _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=two_type_config)

    saved = mock_state_manager.set_state.call_args.kwargs["state"]["last_execution_by_type"]
    assert saved["africam_wildlife"] == recent
    assert datetime.fromisoformat(saved["wildlife_sighting"]) > datetime.fromisoformat(recent)


@pytest.mark.asyncio
async def test_pull_events_seeds_type_watermarks_from_legacy_last_execution(
    mocker, mock_integration, two_type_config, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    """First run after upgrading from the single-watermark state: every resolved
    type starts from the old last_execution, not from a full lookback window."""
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={"last_execution": recent})
    mock_get_events, _ = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=two_type_config)

    assert _fetches(mock_get_events) == [
        ([WILDLIFE_SIGHTING_ID, AFRICAM_WILDLIFE_ID], datetime.fromisoformat(recent))
    ]
    saved = mock_state_manager.set_state.call_args.kwargs["state"]
    assert set(saved["last_execution_by_type"]) == {"wildlife_sighting", "africam_wildlife"}
    assert "last_execution" in saved


@pytest.mark.asyncio
async def test_pull_events_cap_warning_names_only_the_capped_types(
    mocker, mock_integration, two_type_config, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    stale = "2024-06-01T12:00:00+00:00"
    mock_state_manager.get_state = AsyncMock(return_value={
        "last_execution_by_type": {"wildlife_sighting": recent, "africam_wildlife": stale},
    })
    _, mock_log = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=two_type_config)

    warnings = _cap_warnings(mock_log)
    assert len(warnings) == 1
    assert warnings[0].kwargs["data"]["capped_event_types"] == {"africam_wildlife": stale}
    assert "africam_wildlife" in warnings[0].kwargs["title"]
    assert "wildlife_sighting" not in warnings[0].kwargs["title"]


@pytest.mark.asyncio
async def test_pull_events_processes_multiple_destinations(
    mocker, mock_integration, africam_config, africam_response, mock_state_manager
):
    """All destinations in the connection should be processed independently."""
    ER_API_URL_2 = "https://test-er-site-2.pamdas.org"
    ER_TOKEN_2 = "er-test-token-2"
    mocker.patch(
        "app.actions.handlers.get_er_credentials_from_destinations",
        new=AsyncMock(return_value=[(ER_API_URL, ER_TOKEN), (ER_API_URL_2, ER_TOKEN_2)]),
    )
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mock_get_events = mocker.patch(
        "app.actions.handlers.get_events", new=AsyncMock(return_value=[
            {
                "id": "er-event-aaa",
                "event_type": "wildlife_sighting",
                "title": "Rhino",
                "location": {"latitude": -1.4, "longitude": 35.1},
                "event_details": {},
            }
        ])
    )
    mock_post = mocker.patch(
        "app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response)
    )
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    # get_events called once per destination
    assert mock_get_events.call_count == 2
    # one event from each destination forwarded
    assert result["events_fetched"] == 2
    assert result["events_forwarded"] == 2
    assert result["errors"] == 0
    # state saved once per destination
    assert mock_state_manager.set_state.call_count == 2
    calls = {c.kwargs["source_id"] for c in mock_state_manager.set_state.call_args_list}
    assert calls == {ER_API_URL, ER_API_URL_2}


@pytest.mark.asyncio
async def test_pull_events_saves_state_after_run(
    mocker, mock_integration, africam_config, er_events, africam_response,
    mock_state_manager, mock_get_er_credentials
):
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=er_events))
    mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response))
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    await action_process_new_events(integration=mock_integration, action_config=africam_config)

    mock_state_manager.set_state.assert_called_once()
    call_kwargs = mock_state_manager.set_state.call_args.kwargs
    assert call_kwargs["integration_id"] == INTEGRATION_ID
    assert call_kwargs["action_id"] == "process_new_events"
    assert call_kwargs["source_id"] == ER_API_URL
    saved = call_kwargs["state"]
    assert set(saved["last_execution_by_type"]) == {"wildlife_sighting"}
    assert saved["last_execution_by_type"]["wildlife_sighting"] == saved["last_execution"]


@pytest.mark.asyncio
async def test_pull_events_no_id_in_africam_response_skips_patch(
    mocker, mock_integration, africam_config, er_events, mock_state_manager, mock_get_er_credentials
):
    """If AfricAm returns no event ID, we should still count the event as forwarded but skip the patch."""
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=er_events[:1]))
    mocker.patch(
        "app.actions.handlers.post_event_to_africam",
        new=AsyncMock(return_value={"status": "ok"}),  # no eventId
    )
    mock_patch = mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    assert result["events_forwarded"] == 1
    assert result["errors"] == 0
    mock_patch.assert_not_called()


@pytest.mark.asyncio
async def test_pull_events_uses_er_credentials_from_destination(
    mocker, mock_integration, africam_config, er_events, africam_response,
    mock_state_manager, mock_get_er_credentials
):
    """ER URL and token are read from the connection destination, not from the action config."""
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mock_get_events = mocker.patch(
        "app.actions.handlers.get_events", new=AsyncMock(return_value=er_events)
    )
    mock_patch = mocker.patch(
        "app.actions.handlers.patch_event", new=AsyncMock(return_value={})
    )
    mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    await action_process_new_events(integration=mock_integration, action_config=africam_config)

    mock_get_er_credentials.assert_called_once_with(INTEGRATION_ID)

    get_events_kwargs = mock_get_events.call_args.kwargs
    assert get_events_kwargs["api_url"] == ER_API_URL
    assert get_events_kwargs["token"] == ER_TOKEN

    patch_kwargs = mock_patch.call_args.kwargs
    assert patch_kwargs["api_url"] == ER_API_URL
    assert patch_kwargs["token"] == ER_TOKEN


@pytest.mark.asyncio
async def test_pull_events_warns_on_missing_event_type_and_continues(
    mocker, mock_integration, africam_config, er_events, africam_response,
    mock_state_manager, mock_get_er_credentials, mock_resolve_event_types
):
    """A configured event type missing on the ER site is logged as a WARNING (not an
    error), and the event types that do resolve are still processed."""
    mock_resolve_event_types.return_value = ({"wildlife_sighting": WILDLIFE_SIGHTING_ID}, ["transgressions_africam"])
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mock_get_events = mocker.patch(
        "app.actions.handlers.get_events", new=AsyncMock(return_value=er_events)
    )
    mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response))
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())
    mock_log = mocker.patch("app.actions.handlers.log_action_activity", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    # Processing of the resolved type continued normally, no errors recorded.
    assert result["events_forwarded"] == 2
    assert result["errors"] == 0
    # get_events was still called, filtering by the resolved id only.
    assert mock_get_events.call_args.kwargs["event_type_ids"] == [WILDLIFE_SIGHTING_ID]

    # A WARNING activity-log entry naming the missing type was emitted.
    warning_calls = [
        c for c in mock_log.call_args_list if c.kwargs.get("level") == LogLevel.WARNING
    ]
    assert any("transgressions_africam" in c.kwargs["title"] for c in warning_calls)


@pytest.mark.asyncio
async def test_pull_events_throttles_missing_event_type_warning(
    mocker, mock_integration, africam_config, er_events, africam_response,
    mock_state_manager, mock_get_er_credentials, mock_resolve_event_types
):
    """A missing event type warning is suppressed if one was already logged within the
    last hour, but the resolved types are still processed."""
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={"last_missing_warning": recent})
    mock_resolve_event_types.return_value = ({"wildlife_sighting": WILDLIFE_SIGHTING_ID}, ["transgressions_africam"])
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=er_events))
    mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response))
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())
    mock_log = mocker.patch("app.actions.handlers.log_action_activity", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    assert result["events_forwarded"] == 2
    # No WARNING this run — throttled by the recent timestamp.
    missing_warnings = [
        c for c in mock_log.call_args_list
        if c.kwargs.get("level") == LogLevel.WARNING and "transgressions_africam" in c.kwargs["title"]
    ]
    assert missing_warnings == []


@pytest.mark.asyncio
async def test_pull_events_warns_again_after_throttle_interval(
    mocker, mock_integration, africam_config, er_events, africam_response,
    mock_state_manager, mock_get_er_credentials, mock_resolve_event_types
):
    """Once more than an hour has passed since the last warning, it is logged again
    and the new timestamp is persisted to state."""
    stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={"last_missing_warning": stale})
    mock_resolve_event_types.return_value = ({"wildlife_sighting": WILDLIFE_SIGHTING_ID}, ["transgressions_africam"])
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=er_events))
    mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock(return_value=africam_response))
    mocker.patch("app.actions.handlers.patch_event", new=AsyncMock(return_value={}))
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())
    mock_log = mocker.patch("app.actions.handlers.log_action_activity", new=AsyncMock())

    await action_process_new_events(integration=mock_integration, action_config=africam_config)

    missing_warnings = [
        c for c in mock_log.call_args_list
        if c.kwargs.get("level") == LogLevel.WARNING and "transgressions_africam" in c.kwargs["title"]
    ]
    assert len(missing_warnings) == 1
    # The refreshed warning timestamp is persisted alongside last_execution.
    saved_state = mock_state_manager.set_state.call_args.kwargs["state"]
    assert "last_missing_warning" in saved_state
    assert saved_state["last_missing_warning"] != stale


@pytest.mark.asyncio
async def test_pull_events_skips_destination_when_no_event_types_resolve(
    mocker, mock_integration, africam_config, mock_state_manager,
    mock_get_er_credentials, mock_resolve_event_types
):
    """When none of the configured event types exist on the ER site, the fetch is
    skipped entirely (so we don't pull every event), with a WARNING logged."""
    mock_resolve_event_types.return_value = ({}, ["transgressions_africam"])
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mock_get_events = mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=[]))
    mock_post = mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock())
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())
    mock_log = mocker.patch("app.actions.handlers.log_action_activity", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    mock_get_events.assert_not_called()
    mock_post.assert_not_called()
    assert result["events_fetched"] == 0
    assert result["events_forwarded"] == 0
    assert result["errors"] == 0

    warning_calls = [
        c for c in mock_log.call_args_list if c.kwargs.get("level") == LogLevel.WARNING
    ]
    assert any("transgressions_africam" in c.kwargs["title"] for c in warning_calls)


# ---------------------------------------------------------------------------
# AfricamActionConfiguration validator tests
# ---------------------------------------------------------------------------

BASE_CONFIG = dict(
    africam_api_url="https://ranger-media.africam.com",
    africam_token="token",
    event_types=["wildlife_sighting"],
)


@pytest.mark.asyncio
async def test_pull_events_skips_already_processed_events(
    mocker, mock_integration, africam_config, mock_state_manager, mock_get_er_credentials
):
    """Events that already have africam_event_url in their details should be skipped."""
    already_processed = {
        "id": "er-event-already",
        "event_type": "wildlife_sighting",
        "title": "Already sent",
        "location": {"latitude": -1.0, "longitude": 35.0},
        "event_details": {"africam_event_url": "https://ranger-media.africam.com/gallery/existing-id"},
    }
    mocker.patch("app.actions.handlers.state_manager", mock_state_manager)
    mocker.patch("app.actions.handlers.get_events", new=AsyncMock(return_value=[already_processed]))
    mock_post = mocker.patch("app.actions.handlers.post_event_to_africam", new=AsyncMock())
    mocker.patch("app.services.activity_logger.publish_event", new=AsyncMock())

    result = await action_process_new_events(integration=mock_integration, action_config=africam_config)

    assert result["events_fetched"] == 1
    assert result["events_forwarded"] == 0
    mock_post.assert_not_called()


def test_url_template_default_is_valid():
    config = AfricamActionConfiguration(**BASE_CONFIG)
    url = config.africam_event_url_template.format(africam_event_id="abc-123")
    assert url == "https://ranger-media.africam.com/gallery/abc-123"


def test_url_template_custom_valid():
    config = AfricamActionConfiguration(
        **BASE_CONFIG,
        africam_event_url_template="https://example.com/events/{africam_event_id}/view",
    )
    assert config.africam_event_url_template.format(africam_event_id="x") == (
        "https://example.com/events/x/view"
    )


def test_url_template_missing_placeholder_raises():
    with pytest.raises(pydantic.ValidationError, match="africam_event_id"):
        AfricamActionConfiguration(
            **BASE_CONFIG,
            africam_event_url_template="https://example.com/events/no-placeholder",
        )


def test_url_template_unknown_placeholder_raises():
    with pytest.raises(pydantic.ValidationError, match="Invalid format string"):
        AfricamActionConfiguration(
            **BASE_CONFIG,
            africam_event_url_template="https://example.com/{africam_event_id}/{unknown}",
        )


def test_url_template_non_https_raises():
    with pytest.raises(pydantic.ValidationError):
        AfricamActionConfiguration(
            **BASE_CONFIG,
            africam_event_url_template="http://example.com/{africam_event_id}",
        )


def test_url_template_pattern_in_schema():
    schema = AfricamActionConfiguration.schema()
    pattern = schema["properties"]["africam_event_url_template"]["pattern"]
    assert "africam_event_id" in pattern
    assert pattern.startswith("^https://")


# ---------------------------------------------------------------------------
# Reference-data annotation on event_types
# ---------------------------------------------------------------------------

def test_event_types_items_reference_destination_list_event_types():
    """The portal renders each event_types item as a dropdown fed by the
    EarthRanger destination's list_event_types reference action."""
    ui_schema = AfricamActionConfiguration.ui_schema()

    assert ui_schema["event_types"]["items"]["gundi:reference"] == {
        "action": "list_event_types",
        "target": "destination",
        "params": {},
        "allow_free_text": True,
    }
    # No ui:widget: portals without reference support keep a plain text input.
    assert "ui:widget" not in ui_schema["event_types"]["items"]


def test_ui_schema_keeps_field_widgets_and_order_alongside_the_annotation():
    ui_schema = AfricamActionConfiguration.ui_schema()

    assert ui_schema["africam_token"]["ui:widget"] == "password"
    assert ui_schema["ui:order"][0] == "africam_api_url"


def test_ui_order_covers_every_schema_property():
    """rjsf refuses to render a form whose ui:order omits a property (unless it
    lists "*"), so a field added to the PullActionConfiguration base class must
    also appear in our explicit order. Regression: run_on_schedule, 2026-10-08."""
    properties = set(AfricamActionConfiguration.schema()["properties"])
    order = AfricamActionConfiguration.ui_schema()["ui:order"]

    assert properties - set(order) == set()
    assert order[-1] == "run_on_schedule"


# ---------------------------------------------------------------------------
# Operator watermark reset: start_datetime + force_run_since_start
# ---------------------------------------------------------------------------

START = datetime(2024, 6, 1, 12, 0, tzinfo=timezone.utc)


def _forced_config(force=True, start=START, **overrides):
    return AfricamActionConfiguration(
        africam_api_url=AFRICAM_API_URL,
        africam_token=AFRICAM_TOKEN,
        event_types=["wildlife_sighting", "africam_wildlife"],
        lookback_hours=1,
        start_datetime=start,
        force_run_since_start=force,
        **overrides,
    )


def _force_warnings(mock_log):
    return [
        c for c in mock_log.call_args_list
        if c.kwargs.get("level") == LogLevel.WARNING and "Force Run" in c.kwargs["title"]
    ]


def test_force_run_without_start_datetime_is_rejected():
    with pytest.raises(pydantic.ValidationError, match="start_datetime"):
        _forced_config(force=True, start=None)


def test_force_run_fields_are_off_by_default_and_render_a_date_time_picker():
    config = AfricamActionConfiguration(**BASE_CONFIG)
    assert config.start_datetime is None
    assert config.force_run_since_start is False

    ui_schema = AfricamActionConfiguration.ui_schema()
    assert ui_schema["start_datetime"]["ui:widget"] == "date-time"
    order = ui_schema["ui:order"]
    assert order.index("start_datetime") < order.index("force_run_since_start") < order.index("run_on_schedule")


@pytest.mark.asyncio
async def test_pull_events_force_run_fetches_every_type_from_start_datetime(
    mocker, mock_integration, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    """With the toggle on, saved watermarks are ignored: every resolved type is
    fetched from start_datetime (one grouped call), the lookback cap does not
    apply, and the watermarks then advance to the run's start time."""
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={
        "last_execution": recent,
        "last_execution_by_type": {"wildlife_sighting": recent, "africam_wildlife": recent},
    })
    mock_get_events, mock_log = _patch_pipeline(mocker, mock_state_manager, africam_response)

    before = datetime.now(timezone.utc)
    await action_process_new_events(integration=mock_integration, action_config=_forced_config())
    after = datetime.now(timezone.utc)

    assert _fetches(mock_get_events) == [([WILDLIFE_SIGHTING_ID, AFRICAM_WILDLIFE_ID], START)]
    assert _cap_warnings(mock_log) == []
    saved = mock_state_manager.set_state.call_args.kwargs["state"]
    for slug in ("wildlife_sighting", "africam_wildlife"):
        assert before <= datetime.fromisoformat(saved["last_execution_by_type"][slug]) <= after


@pytest.mark.asyncio
async def test_pull_events_force_run_happens_once_per_toggle_on(
    mocker, mock_integration, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    """The forced fetch is one-shot: the run that applies it warns the operator and
    records the applied start in state; while the toggle stays on, later runs use
    the (advanced) watermarks and stay quiet."""
    mock_get_events, mock_log = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=_forced_config())

    warnings = _force_warnings(mock_log)
    assert len(warnings) == 1
    assert warnings[0].kwargs["data"] == {"er_base_url": ER_API_URL, "start_datetime": START.isoformat()}
    saved = mock_state_manager.set_state.call_args.kwargs["state"]
    assert saved["forced_run_applied"] == START.isoformat()

    # Second run, toggle still on: watermarks win, no second warning.
    mock_state_manager.get_state = AsyncMock(return_value=saved)
    mock_get_events.reset_mock(); mock_log.reset_mock()
    await action_process_new_events(integration=mock_integration, action_config=_forced_config())

    (ids, since), = _fetches(mock_get_events)
    assert since == datetime.fromisoformat(saved["last_execution_by_type"]["wildlife_sighting"])
    assert _force_warnings(mock_log) == []


@pytest.mark.asyncio
async def test_pull_events_changed_start_datetime_forces_again(
    mocker, mock_integration, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={
        "last_execution_by_type": {"wildlife_sighting": recent, "africam_wildlife": recent},
        "forced_run_applied": START.isoformat(),
    })
    mock_get_events, _ = _patch_pipeline(mocker, mock_state_manager, africam_response)
    later = START + timedelta(days=1)

    await action_process_new_events(integration=mock_integration, action_config=_forced_config(start=later))

    assert _fetches(mock_get_events) == [([WILDLIFE_SIGHTING_ID, AFRICAM_WILDLIFE_ID], later)]
    assert mock_state_manager.set_state.call_args.kwargs["state"]["forced_run_applied"] == later.isoformat()


@pytest.mark.asyncio
async def test_pull_events_toggle_off_clears_the_applied_marker(
    mocker, mock_integration, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    """Turning the toggle off re-arms it: the next toggle-on forces again."""
    mock_state_manager.get_state = AsyncMock(return_value={"forced_run_applied": START.isoformat()})
    _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=_forced_config(force=False))

    assert "forced_run_applied" not in mock_state_manager.set_state.call_args.kwargs["state"]


def test_start_datetime_in_the_future_is_rejected():
    with pytest.raises(pydantic.ValidationError, match="future"):
        _forced_config(start=datetime.now(timezone.utc) + timedelta(days=1))


@pytest.mark.asyncio
async def test_pull_events_start_datetime_is_ignored_unless_forced(
    mocker, mock_integration, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    """start_datetime alone changes nothing: the saved watermark still wins."""
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_state_manager.get_state = AsyncMock(return_value={
        "last_execution_by_type": {"wildlife_sighting": recent, "africam_wildlife": recent},
    })
    mock_get_events, mock_log = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=_forced_config(force=False))

    assert _fetches(mock_get_events) == [([WILDLIFE_SIGHTING_ID, AFRICAM_WILDLIFE_ID], datetime.fromisoformat(recent))]
    assert _force_warnings(mock_log) == []


@pytest.mark.asyncio
async def test_pull_events_force_run_accepts_naive_start_datetime_as_utc(
    mocker, mock_integration, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_two_types
):
    mock_get_events, _ = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(
        integration=mock_integration, action_config=_forced_config(start=datetime(2024, 6, 1, 12, 0))
    )

    assert mock_get_events.call_args.kwargs["updated_since"] == START


def test_cleared_start_datetime_is_treated_as_unset():
    """A cleared date-time picker can submit "" rather than omitting the field."""
    config = _forced_config(force=False, start="")
    assert config.start_datetime is None
    with pytest.raises(pydantic.ValidationError, match="start_datetime"):
        _forced_config(force=True, start="")


@pytest.mark.asyncio
async def test_pull_events_force_run_with_a_missing_slug_forces_only_resolved_types(
    mocker, mock_integration, africam_response, mock_state_manager,
    mock_get_er_credentials, mock_resolve_event_types
):
    """A slug that doesn't resolve keeps its watermark through a forced run; the
    marker is still recorded, so the operator re-arms the toggle once the slug
    is fixed if that type needs the backfill too."""
    mock_resolve_event_types.return_value = ({"wildlife_sighting": WILDLIFE_SIGHTING_ID}, ["africam_wildlife"])
    old = "2024-01-01T00:00:00+00:00"
    mock_state_manager.get_state = AsyncMock(return_value={"last_execution_by_type": {"africam_wildlife": old}})
    mock_get_events, _ = _patch_pipeline(mocker, mock_state_manager, africam_response)

    await action_process_new_events(integration=mock_integration, action_config=_forced_config())

    assert _fetches(mock_get_events) == [([WILDLIFE_SIGHTING_ID], START)]
    saved = mock_state_manager.set_state.call_args.kwargs["state"]
    assert saved["last_execution_by_type"]["africam_wildlife"] == old
    assert saved["forced_run_applied"] == START.isoformat()


def test_type_description_defaults_to_the_portal_text():
    from app import settings

    assert settings.INTEGRATION_TYPE_DESCRIPTION == "Share selected wildlife sightings to AfriCam photo and video galleries."
