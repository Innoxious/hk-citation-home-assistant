"""Source and playback controls must confirm the actual hardware state."""

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.harman_kardon_citation.api import (
    CitationApiClient,
    CitationApiError,
    CitationDevice,
    CitationGroupMembership,
    CitationGroupRole,
    CitationInvalidResponseError,
    CitationMultizoneState,
    CitationSnapshot,
)
from custom_components.harman_kardon_citation.const import (
    DOMAIN,
    PATH_LOCAL_SOURCE,
    PATH_PLAYER_DATA,
)
from custom_components.harman_kardon_citation.coordinator import CitationCoordinator
from custom_components.harman_kardon_citation.media_player import CitationMediaPlayer
from custom_components.harman_kardon_citation.sources import (
    CitationSourceController,
    async_verify_player,
    player_source,
)


def player(source="aux", state="playing"):
    return {
        "state": state,
        "mediaRoles": {"mediaData": {"metaData": {"serviceID": source}}},
    }


def connected(name, value, default=False):
    return {
        "path": f"settings:/sound/connected/{name}",
        "value": {"type": "bool_", "bool_": value},
        "defaultValue": {"type": "bool_", "bool_": default},
    }


@pytest.fixture
def client():
    value = MagicMock(spec=CitationApiClient)
    value.host = "192.0.2.20"
    value.async_get_node = AsyncMock(return_value={"type": "action"})
    value.async_get_rows = AsyncMock(
        return_value=[connected("aux", True), connected("dab", True)]
    )
    value.async_get_value = AsyncMock(return_value=player())
    value.async_activate = AsyncMock(return_value=None)
    value.async_player_control = AsyncMock()
    value.async_next_source = AsyncMock()
    return value


@pytest.fixture
def no_wait():
    with patch(
        "custom_components.harman_kardon_citation.sources.asyncio.sleep", AsyncMock()
    ):
        yield


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        1,
        {},
        {"mediaRoles": []},
        {"mediaRoles": {"mediaData": []}},
        {"mediaRoles": {"mediaData": {"metaData": []}}},
        {"mediaRoles": {"mediaData": {"metaData": {"serviceID": 2}}}},
    ],
)
def test_malformed_source_metadata_is_unknown(value):
    assert player_source(value) is None


def test_source_metadata_normalizes_service_id():
    assert player_source(player("DAB")) == "dab"
    assert player_source({"mediaRoles": {"mediaData": {"serviceId": "AUX"}}}) == "aux"


async def test_oasis_discovery_excludes_amp_ports_defaults_and_wrong_bluetooth(client):
    client.async_get_rows.return_value = [
        connected("aux", True),
        connected("dab", False, True),
        connected("hdmi1", True),
        connected("bluetooth", True),
    ]
    source = CitationSourceController(client)
    assert await source.async_discover("HK Citation Oasis")
    assert source.options == {"Aux": "aux"}
    assert source.discovered


async def test_shared_non_oasis_nodes_do_not_add_untested_inputs(client):
    source = CitationSourceController(client)
    assert not await source.async_discover("HK Citation Amp")
    assert source.options == {}
    client.async_get_node.assert_not_awaited()
    client.async_get_rows.assert_not_awaited()


async def test_transient_discovery_failure_can_recover(client):
    source = CitationSourceController(client)
    client.async_get_node.side_effect = CitationApiError("offline")
    await source.async_discover("HK Citation Oasis")
    assert not source.discovered
    assert source.options == {}
    client.async_get_node.side_effect = None
    await source.async_discover("HK Citation Oasis")
    assert source.discovered
    assert source.options == {"Aux": "aux", "DAB": "dab"}


async def test_transient_discovery_preserves_known_input_options(client):
    source = CitationSourceController(client)
    await source.async_discover("HK Citation Oasis")
    client.async_get_node.side_effect = CitationApiError("temporary outage")
    assert not await source.async_discover("HK Citation Oasis")
    assert source.options == {"Aux": "aux", "DAB": "dab"}
    assert not source.discovered


async def test_source_selection_waits_for_actual_and_delayed_metadata(client, no_wait):
    source = CitationSourceController(client)
    await source.async_discover("HK Citation Oasis")
    client.async_get_value.side_effect = [
        player(None, "stopped"),
        player("dab"),
        player("dab"),
    ]
    await source.async_select_source("DAB")
    client.async_activate.assert_awaited_once_with(PATH_LOCAL_SOURCE, {"source": "dab"})
    assert client.async_get_value.await_count == 3
    assert all(
        call.args == (PATH_PLAYER_DATA,)
        for call in client.async_get_value.await_args_list
    )


async def test_source_acknowledgement_without_result_fails_without_replay(
    client, no_wait
):
    source = CitationSourceController(client)
    await source.async_discover("HK Citation Oasis")
    client.async_get_value.return_value = player("aux")
    with pytest.raises(CitationInvalidResponseError, match="did not confirm"):
        await source.async_select_source("DAB")
    client.async_activate.assert_awaited_once()


async def test_lost_source_acknowledgement_still_reconciles_actual_result(
    client, no_wait
):
    source = CitationSourceController(client)
    await source.async_discover("HK Citation Oasis")
    client.async_activate.side_effect = CitationApiError("acknowledgement timed out")
    client.async_get_value.return_value = player("dab")
    await source.async_select_source("DAB")
    client.async_activate.assert_awaited_once()
    assert client.async_get_value.await_count == 2


async def test_unrecognized_source_never_activates(client):
    source = CitationSourceController(client)
    await source.async_discover("HK Citation Oasis")
    with pytest.raises(CitationInvalidResponseError, match="Unsupported"):
        await source.async_select_source("Bluetooth")
    client.async_activate.assert_not_awaited()


async def test_readback_requires_delayed_stability(client, no_wait):
    client.async_get_value.side_effect = [
        player("dab"),
        player("aux"),
        player("dab"),
        player("dab"),
    ]
    result = await async_verify_player(
        client, lambda value: player_source(value) == "dab", "DAB"
    )
    assert player_source(result) == "dab"
    assert client.async_get_value.await_count == 4


@pytest.fixture
def coordinator(hass, client):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": client.host},
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    entry.add_to_hass(hass)
    value = CitationCoordinator(hass, entry, client)
    value.device = CitationDevice(
        "Test",
        "HK Citation Oasis",
        "test-serial",
        "00:11:22:33:44:55",
        "1.0",
        "Pacific/Auckland",
    )
    value.data = CitationSnapshot(
        volume=1,
        muted=True,
        player=player(),
        settings={},
        bluetooth=None,
        next_alarm=None,
        night_mode=None,
        multizone=CitationMultizoneState(available=False, memberships=()),
    )
    value.source_controller.options = {"Aux": "aux", "DAB": "dab"}
    value.source_controller.discovered = True
    value.async_refresh = AsyncMock()
    value.async_request_refresh = AsyncMock()
    entry.runtime_data = value
    return value


async def test_media_player_advertises_and_selects_discovered_inputs(
    coordinator, client, no_wait
):
    entity = CitationMediaPlayer(coordinator)
    assert entity.supported_features & MediaPlayerEntityFeature.SELECT_SOURCE
    assert entity.source_list == ["Aux", "DAB"]
    client.async_get_value.return_value = player("dab")
    await entity.async_select_source("DAB")
    client.async_activate.assert_awaited_once_with(PATH_LOCAL_SOURCE, {"source": "dab"})
    coordinator.async_refresh.assert_awaited_once()
    coordinator.source_controller.options = {}
    assert not entity.supported_features & MediaPlayerEntityFeature.SELECT_SOURCE
    assert entity.source_list is None
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("control", "state"),
    [("pause", "paused"), ("stop", "stopped")],
)
async def test_player_commands_verify_immediate_and_delayed_state(
    coordinator, client, no_wait, control, state
):
    client.async_get_value.return_value = player("aux", state)
    await coordinator.async_player_control(control)
    client.async_player_control.assert_awaited_once_with(control)
    assert client.async_get_value.await_count == 2
    coordinator.async_refresh.assert_awaited_once()
    await coordinator.async_shutdown()


async def test_source_commands_stay_local_when_group_has_remote_leader(
    coordinator, client, no_wait
):
    coordinator.data = replace(
        coordinator.data,
        player=player("googlecast"),
        multizone=CitationMultizoneState(
            available=True,
            memberships=(
                CitationGroupMembership(
                    "Test group",
                    "group-uuid",
                    "192.0.2.30",
                    CitationGroupRole.FOLLOWER,
                    False,
                    None,
                    False,
                ),
            ),
        ),
    )
    client.async_get_value.return_value = player("dab")
    await coordinator.async_select_source("DAB")
    client.clone_for_host.assert_not_called()
    client.async_activate.assert_awaited_once_with(PATH_LOCAL_SOURCE, {"source": "dab"})
    await coordinator.async_shutdown()


async def test_group_playback_verifies_actual_leader(coordinator, client, no_wait):
    coordinator.data = replace(
        coordinator.data,
        player=player("googlecast"),
        multizone=CitationMultizoneState(
            available=True,
            memberships=(
                CitationGroupMembership(
                    "Test group",
                    "group-uuid",
                    "192.0.2.30",
                    CitationGroupRole.FOLLOWER,
                    False,
                    None,
                    False,
                ),
            ),
        ),
    )
    leader = MagicMock(spec=CitationApiClient)
    leader.async_player_control = AsyncMock()
    leader.async_get_value = AsyncMock(return_value=player("googlecast", "paused"))
    client.clone_for_host.return_value = leader
    await coordinator.async_player_control("pause")
    client.async_player_control.assert_not_awaited()
    leader.async_player_control.assert_awaited_once_with("pause")
    assert leader.async_get_value.await_count == 2
    await coordinator.async_shutdown()


async def test_next_source_requires_independent_changed_source(
    coordinator, client, no_wait
):
    client.async_get_value.side_effect = [player("aux"), player("dab"), player("dab")]
    await coordinator.async_next_source()
    client.async_next_source.assert_not_awaited()
    client.async_activate.assert_awaited_once_with(PATH_LOCAL_SOURCE, {"source": "dab"})
    coordinator.async_refresh.assert_awaited_once()
    await coordinator.async_shutdown()


async def test_identity_unavailable_source_never_writes(coordinator, client):
    coordinator.last_update_success = False
    with pytest.raises(CitationApiError, match="unavailable"):
        await coordinator.async_select_source("Aux")
    with pytest.raises(CitationApiError, match="unavailable"):
        await coordinator.async_next_source()
    client.async_activate.assert_not_awaited()
    client.async_next_source.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_lost_playback_acknowledgement_reconciles_without_replay(
    coordinator, client, no_wait
):
    client.async_player_control.side_effect = CitationApiError(
        "acknowledgement timed out"
    )
    client.async_get_value.return_value = player("aux", "paused")
    await coordinator.async_player_control("pause")
    client.async_player_control.assert_awaited_once_with("pause")
    assert client.async_get_value.await_count == 2
    await coordinator.async_shutdown()


async def test_lost_next_source_acknowledgement_reconciles_without_replay(
    coordinator, client, no_wait
):
    client.async_activate.side_effect = CitationApiError("acknowledgement timed out")
    client.async_get_value.side_effect = [player("aux"), player("dab"), player("dab")]
    await coordinator.async_next_source()
    client.async_next_source.assert_not_awaited()
    client.async_activate.assert_awaited_once_with(PATH_LOCAL_SOURCE, {"source": "dab"})
    assert client.async_get_value.await_count == 3
    await coordinator.async_shutdown()


async def test_play_resumes_retained_local_input_by_reselection(
    coordinator, client, no_wait
):
    coordinator.data = replace(coordinator.data, player=player("aux", "paused"))
    client.async_get_value.return_value = player("aux", "playing")
    await coordinator.async_player_control("play")
    client.async_player_control.assert_not_awaited()
    client.async_activate.assert_awaited_once_with(PATH_LOCAL_SOURCE, {"source": "aux"})
    assert client.async_get_value.await_count == 2
    await coordinator.async_shutdown()


async def test_play_has_no_unverified_cast_or_empty_source_route(coordinator, client):
    for current in [
        player(None, "stopped"),
        player("googlecast", "paused"),
        player("airplay", "paused"),
    ]:
        coordinator.data = replace(coordinator.data, player=current)
        entity = CitationMediaPlayer(coordinator)
        assert not entity.supported_features & MediaPlayerEntityFeature.PLAY
        with pytest.raises(CitationInvalidResponseError, match="no verified resumable"):
            await coordinator.async_player_control("play")
    client.async_player_control.assert_not_awaited()
    client.async_activate.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_cached_group_does_not_redirect_actual_local_input_pause(
    coordinator, client, no_wait
):
    coordinator.data = replace(
        coordinator.data,
        multizone=CitationMultizoneState(
            available=True,
            memberships=(
                CitationGroupMembership(
                    "Test group",
                    "group-uuid",
                    "192.0.2.30",
                    CitationGroupRole.FOLLOWER,
                    False,
                    None,
                    False,
                ),
            ),
        ),
    )
    client.async_get_value.return_value = player("aux", "paused")
    await coordinator.async_player_control("pause")
    client.clone_for_host.assert_not_called()
    client.async_player_control.assert_awaited_once_with("pause")
    await coordinator.async_shutdown()
