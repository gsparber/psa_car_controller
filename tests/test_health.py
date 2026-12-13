import unittest
from unittest.mock import MagicMock, call, patch

from paho.mqtt.client import ConnectFlags, DisconnectFlags, MQTTErrorCode, MQTTv311
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from psa_car_controller.psa.RemoteClient import MAX_REFRESH_DELAY, MQTT_REBUILD_AFTER_REFUSALS, \
    MQTT_REBUILD_MIN_INTERVAL, RemoteClient
from psa_car_controller.psa.mqtt_client import MqttClient
from psa_car_controller.psacc.application.health import get_health
from psa_car_controller.psacc.model.car import Cars

from tests.utils import get_rc

MAX_FAILURES = 5
CONNECTED = ReasonCode(PacketTypes.CONNACK, "Success")
BAD_CREDENTIALS = ReasonCode(PacketTypes.CONNACK, "Bad user name or password")
CONNECTION_LOST = ReasonCode(PacketTypes.DISCONNECT, "Unspecified error")


def get_remote_client() -> RemoteClient:
    remote_client = get_rc()
    remote_client.vehicles_list = Cars()
    remote_client.mqtt_client = MagicMock()
    remote_client.mqtt_client.is_connected.return_value = False
    return remote_client


def on_connect(remote_client: RemoteClient, reason_code: ReasonCode):
    remote_client._RemoteClient__on_mqtt_connect(MagicMock(), None, ConnectFlags(False), reason_code, None)


def on_disconnect(remote_client: RemoteClient, reason_code: ReasonCode):
    remote_client._on_mqtt_disconnect(None, None, DisconnectFlags(False), reason_code, None)


def refuse(remote_client: RemoteClient, times: int):
    # paho calls on_connect with the refused CONNACK, then on_disconnect with a generic reason code;
    # the recovery is tested in TestRefusedRecovery
    with patch.object(remote_client, "_recover_refused_connect"):
        for _ in range(times):
            on_connect(remote_client, BAD_CREDENTIALS)
            on_disconnect(remote_client, CONNECTION_LOST)


def connect(remote_client: RemoteClient):
    remote_client.mqtt_client.is_connected.return_value = True
    on_connect(remote_client, CONNECTED)


class TestMqttAuthFailureCounter(unittest.TestCase):

    def test_refused_disconnects_are_counted(self):
        remote_client = get_remote_client()
        refuse(remote_client, 3)
        self.assertEqual(3, remote_client.mqtt_auth_failures)

    def test_paho_calls_the_callbacks(self):
        # the real client converts its error codes before calling on_connect/on_disconnect
        remote_client = get_remote_client()
        client = MqttClient(clean_session=True, protocol=MQTTv311)
        client.on_disconnect = remote_client._on_mqtt_disconnect
        with patch.object(remote_client, "_refresh_remote_token") as refresh:
            client._do_on_disconnect(packet_from_broker=False, v1_rc=MQTTErrorCode.MQTT_ERR_CONN_LOST)
        refresh.assert_called_once_with(force=True)

    def test_other_disconnects_are_not_counted(self):
        remote_client = get_remote_client()
        with patch.object(remote_client, "_refresh_remote_token") as refresh:
            on_disconnect(remote_client, CONNECTION_LOST)
        self.assertEqual(0, remote_client.mqtt_auth_failures)
        # the broker closes the socket without CONNACK when the token is expired
        refresh.assert_called_once_with(force=True)

    def test_refused_connection_is_recovered(self):
        remote_client = get_remote_client()
        with patch.object(remote_client, "_recover_refused_connect") as recover:
            on_connect(remote_client, BAD_CREDENTIALS)
            on_disconnect(remote_client, CONNECTION_LOST)
        recover.assert_called_once_with()

    def test_keepalive_timeout_does_not_refresh_the_token(self):
        remote_client = get_remote_client()
        with patch.object(remote_client, "_refresh_remote_token") as refresh:
            on_disconnect(remote_client, ReasonCode(PacketTypes.DISCONNECT, "Keep alive timeout"))
        refresh.assert_not_called()

    def test_successful_connect_resets_the_counter(self):
        remote_client = get_remote_client()
        refuse(remote_client, 3)
        connect(remote_client)
        self.assertEqual(0, remote_client.mqtt_auth_failures)
        self.assertIsNotNone(remote_client.mqtt_last_connect)

    def test_refused_connack_does_not_reset_the_counter(self):
        remote_client = get_remote_client()
        refuse(remote_client, 3)
        on_connect(remote_client, BAD_CREDENTIALS)
        self.assertEqual(4, remote_client.mqtt_auth_failures)
        self.assertIsNone(remote_client.mqtt_last_connect)

    def test_stop_resets_the_counter(self):
        remote_client = get_remote_client()
        refuse(remote_client, 3)
        remote_client.stop()
        self.assertEqual(0, remote_client.mqtt_auth_failures)

    def test_start_resets_the_counter(self):
        remote_client = get_remote_client()
        refuse(remote_client, 3)
        with patch.object(remote_client, "load_otp", return_value=False):
            remote_client.start()
        self.assertEqual(0, remote_client.mqtt_auth_failures)


class TestRefusedRecovery(unittest.TestCase):
    """The broker can refuse a client for hours while a new one gets in at once (upstream #1314, #1317)."""

    def setUp(self):
        self.remote_client = get_remote_client()
        self.old_client = self.remote_client.mqtt_client
        patcher = patch.object(self.remote_client, "_refresh_remote_token", return_value=True)
        self.refresh = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("psa_car_controller.psa.RemoteClient.threading.Thread")
        self.thread = patcher.start()
        self.addCleanup(patcher.stop)

    def refused(self, times):
        for _ in range(times):
            on_connect(self.remote_client, BAD_CREDENTIALS)
            on_disconnect(self.remote_client, CONNECTION_LOST)

    def test_first_refusals_refresh_the_token(self):
        self.refused(MQTT_REBUILD_AFTER_REFUSALS - 1)
        self.assertEqual([call(force=True)] * (MQTT_REBUILD_AFTER_REFUSALS - 1), self.refresh.call_args_list)
        self.thread.assert_not_called()

    def test_new_client_after_more_refusals(self):
        self.refused(MQTT_REBUILD_AFTER_REFUSALS)
        self.thread.assert_called_once_with(target=self.remote_client._rebuild_mqtt_client, name="mqtt-rebuild",
                                            daemon=True)
        self.thread.return_value.start.assert_called_once_with()

    def test_one_new_client_per_interval(self):
        with patch("psa_car_controller.psa.RemoteClient.time.monotonic", return_value=1000.0) as clock:
            self.refused(MQTT_REBUILD_AFTER_REFUSALS + 5)
            self.assertEqual(1, self.thread.call_count)
            clock.return_value += MQTT_REBUILD_MIN_INTERVAL
            self.refused(1)
        self.assertEqual(2, self.thread.call_count)

    def test_rebuild_replaces_the_client_and_keeps_the_count(self):
        self.refused(MQTT_REBUILD_AFTER_REFUSALS)
        with patch.object(self.remote_client, "_connect_mqtt") as connect_mqtt:
            self.remote_client._rebuild_mqtt_client()
        self.old_client.disconnect.assert_called_once_with()
        self.old_client.loop_stop.assert_called_once_with()
        self.assertIsNone(self.old_client.on_disconnect)
        connect_mqtt.assert_called_once_with(force_refresh=True)
        # /health keeps telling until a connect succeeds
        self.assertEqual(MQTT_REBUILD_AFTER_REFUSALS, self.remote_client.mqtt_auth_failures)

    def test_no_rebuild_after_stop(self):
        self.remote_client.stop()
        with patch.object(self.remote_client, "_connect_mqtt") as connect_mqtt:
            self.remote_client._rebuild_mqtt_client()
        connect_mqtt.assert_not_called()

    def test_failed_rebuild_is_tried_again(self):
        with patch.object(self.remote_client, "_connect_mqtt", side_effect=OSError("no network")), \
                patch("psa_car_controller.psa.RemoteClient.threading.Timer") as timer:
            self.remote_client._rebuild_mqtt_client()
        timer.assert_called_once_with(MAX_REFRESH_DELAY, self.remote_client._rebuild_mqtt_client)
        timer.return_value.start.assert_called_once_with()

    def test_success_ends_the_recovery(self):
        self.refused(MQTT_REBUILD_AFTER_REFUSALS)
        connect(self.remote_client)
        self.refresh.reset_mock()
        self.refused(1)
        self.refresh.assert_called_once_with(force=True)
        self.assertEqual(1, self.thread.call_count)

    def test_new_client_signs_in_with_a_fresh_token(self):
        self.remote_client.remoteCredentials = MagicMock(access_token="new")
        with patch.object(self.remote_client, "load_otp", return_value=True), \
                patch("psa_car_controller.psa.RemoteClient.MqttClient"), \
                patch.object(self.remote_client, "_RemoteClient__schedule_keep_mqtt"):
            self.remote_client._connect_mqtt(force_refresh=True)
        self.refresh.assert_called_once_with(force=True)
        self.remote_client.mqtt_client.username_pw_set.assert_called_once_with("IMA_OAUTH_ACCESS_TOKEN", "new")


class TestHealth(unittest.TestCase):

    def test_healthy_while_connected(self):
        remote_client = get_remote_client()
        connect(remote_client)
        body, status = get_health(remote_client, True, MAX_FAILURES)
        self.assertEqual(200, status)
        self.assertTrue(body["mqtt_connected"])
        self.assertEqual(0, body["consecutive_auth_failures"])
        self.assertIsNotNone(body["last_connect"])

    def test_healthy_below_the_threshold(self):
        remote_client = get_remote_client()
        refuse(remote_client, MAX_FAILURES - 1)
        _, status = get_health(remote_client, True, MAX_FAILURES)
        self.assertEqual(200, status)

    def test_unhealthy_after_max_refusals(self):
        remote_client = get_remote_client()
        refuse(remote_client, MAX_FAILURES)
        body, status = get_health(remote_client, True, MAX_FAILURES)
        self.assertEqual(503, status)
        self.assertFalse(body["mqtt_connected"])
        self.assertEqual(MAX_FAILURES, body["consecutive_auth_failures"])
        self.assertIsNone(body["last_connect"])

    def test_one_connect_makes_it_healthy_again(self):
        remote_client = get_remote_client()
        refuse(remote_client, MAX_FAILURES)
        connect(remote_client)
        _, status = get_health(remote_client, True, MAX_FAILURES)
        self.assertEqual(200, status)

    def test_healthy_when_remote_control_is_disabled(self):
        remote_client = get_remote_client()
        refuse(remote_client, MAX_FAILURES)
        body, status = get_health(remote_client, False, MAX_FAILURES)
        self.assertEqual(200, status)
        self.assertEqual({"api_authenticated": True, "remote_control": False}, body)

    def test_rejected_api_login_is_reported_but_stays_healthy(self):
        # a restart can't renew a rejected refresh token, only a new login can
        remote_client = get_remote_client()
        connect(remote_client)
        body, status = get_health(remote_client, True, MAX_FAILURES, api_authenticated=False)
        self.assertEqual(200, status)
        self.assertFalse(body["api_authenticated"])

    def test_healthy_without_client(self):
        _, status = get_health(None, True, MAX_FAILURES)
        self.assertEqual(200, status)


if __name__ == '__main__':
    unittest.main()
