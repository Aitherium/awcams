"""Home Assistant discovery against a fake HA: REST states, snapshot, websocket stream."""
import pytest

from awcams.config import redact_url
from awcams.ha import HAClient, HAError, cameras_from_states, motion_active

from conftest import STREAM_TOKEN, TOKEN, state


STATES = [
    state("camera.front_door", "streaming", friendly_name="Front door"),
    state("camera.yard", "idle", friendly_name="Yard"),
    state("binary_sensor.front_door_motion", "off", device_class="motion"),
    state("binary_sensor.front_door_contact", "off", device_class="door"),
    state("binary_sensor.hallway_occupancy", "on", device_class="occupancy"),
    state("light.kitchen", "on"),
]


def test_cameras_pair_with_their_motion_sensors_by_name():
    cams = {c.entity_id: c for c in cameras_from_states(STATES, {})}
    assert set(cams) == {"camera.front_door", "camera.yard"}
    assert cams["camera.front_door"].name == "Front door"
    # the door CONTACT sensor is not motion; the hallway sensor belongs to no camera
    assert cams["camera.front_door"].motion_entities == ["binary_sensor.front_door_motion"]
    assert cams["camera.yard"].motion_entities == []


def test_operator_override_wins_over_the_name_heuristic():
    cams = {c.entity_id: c for c in cameras_from_states(
        STATES, {"camera.yard": ["binary_sensor.hallway_occupancy"]})}
    assert cams["camera.yard"].motion_entities == ["binary_sensor.hallway_occupancy"]
    assert motion_active(STATES, cams["camera.yard"].motion_entities) is True
    assert motion_active(STATES, cams["camera.front_door"].motion_entities) is False


def test_rest_discovery_through_a_fake_home_assistant(fake_ha):
    fake_ha.set_states(STATES)
    cams = HAClient(fake_ha.url, TOKEN).cameras()
    assert [c.entity_id for c in cams] == ["camera.front_door", "camera.yard"]


def test_a_wrong_token_is_a_named_error_not_an_empty_list(fake_ha):
    fake_ha.set_states(STATES)
    with pytest.raises(HAError, match="HTTP 401"):
        HAClient(fake_ha.url, "wrong").states()
    with pytest.raises(HAError, match="no Home Assistant token"):
        HAClient(fake_ha.url, "").states()


def test_stream_url_comes_from_the_websocket_and_never_prints_its_token(fake_ha):
    url = HAClient(fake_ha.url, TOKEN).stream_url("camera.yard")
    assert url == f"{fake_ha.url}/api/hls/{STREAM_TOKEN}/master_playlist.m3u8"
    assert fake_ha.ws_messages[-1] == {"id": 1, "type": "camera/stream",
                                       "entity_id": "camera.yard", "format": "hls"}
    assert STREAM_TOKEN not in redact_url(url)


def test_websocket_refusals_are_errors(fake_ha):
    with pytest.raises(HAError, match="auth refused"):
        HAClient(fake_ha.url, "wrong").stream_url("camera.yard")
    with pytest.raises(HAError, match="nope"):
        HAClient(fake_ha.url, TOKEN).stream_url("light.kitchen")


def test_a_sensor_pairs_with_one_camera_the_longest_name_match():
    states = [state("camera.front", "idle"), state("camera.front_door", "idle"),
              state("camera.frontier", "idle"),
              state("binary_sensor.front_door_motion", "on", device_class="motion"),
              state("binary_sensor.front_motion", "off", device_class="motion"),
              state("binary_sensor.front", "off", device_class="occupancy"),
              state("binary_sensor.frontdesk_motion", "on", device_class="motion")]
    cams = {c.entity_id: c for c in cameras_from_states(states, {})}
    assert cams["camera.front_door"].motion_entities == ["binary_sensor.front_door_motion"]
    assert cams["camera.front"].motion_entities == ["binary_sensor.front",
                                                    "binary_sensor.front_motion"]
    # no "_" boundary, no claim: frontdesk is not front's, frontier has no sensor
    assert cams["camera.frontier"].motion_entities == []
