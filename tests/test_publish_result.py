"""paho doesn't raise when it can't send: the command reported success while the message was dropped (upstream #1316)."""
import unittest
from unittest.mock import MagicMock, patch

import paho.mqtt.client as mqtt

from psa_car_controller.psa.RemoteClient import RemoteClient
from psa_car_controller.psa.remote_commands import FAILED, SENT
from tests.utils import get_rc

VIN = "VR3UHZKXZLT000000"
PROGRAMS = {"program1": {"day": [0, 0, 0, 0, 0, 0, 0], "hour": 0, "minute": 0, "on": 0}}


def message_info(rc):
    info = MagicMock(spec=mqtt.MQTTMessageInfo)
    info.rc = rc
    return info


class PublishResultTest(unittest.TestCase):
    def setUp(self):
        self.remote: RemoteClient = get_rc()
        self.remote.account_info.get_mqtt_customer_id.return_value = "customer"
        self.remote.remoteCredentials = MagicMock(access_token="token")
        self.remote.mqtt_client = MagicMock()
        patcher = patch.object(self.remote, "_refresh_remote_token", return_value=True)
        self.refresh = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(self.remote, "_known_precond_programs", return_value=PROGRAMS)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(self.remote, "get_charge_hour", return_value=(22, 0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def published(self, rc):
        self.remote.mqtt_client.publish.return_value = message_info(rc)

    def commands(self):
        return [(command["status"], command.get("error")) for command in self.remote.commands.to_list(VIN)]

    def test_sent(self):
        self.published(mqtt.MQTT_ERR_SUCCESS)
        self.assertTrue(self.remote.lock_door(VIN, True))
        self.assertEqual(SENT, self.commands()[0][0])

    def test_not_connected(self):
        self.published(mqtt.MQTT_ERR_NO_CONN)
        self.assertFalse(self.remote.lock_door(VIN, True))
        status, error = self.commands()[0]
        self.assertEqual(FAILED, status)
        self.assertIn("not sent", error)

    def test_every_command_tells(self):
        self.published(mqtt.MQTT_ERR_QUEUE_SIZE)
        for name, command in (("preconditioning", lambda: self.remote.preconditioning(VIN, True)),
                              ("lock_door", lambda: self.remote.lock_door(VIN, False)),
                              ("charge_now", lambda: self.remote.charge_now(VIN, True)),
                              ("change_charge_hour", lambda: self.remote.change_charge_hour(VIN, 22, 0)),
                              ("horn", lambda: self.remote.horn(VIN, 1)),
                              ("veh_charge_request", lambda: self.remote.veh_charge_request(VIN, 22, 0, "delayed"))):
            with self.subTest(name):
                self.assertFalse(command())

    def test_refresh_failure_is_reported_by_the_commands(self):
        self.refresh.return_value = False
        self.assertFalse(self.remote.preconditioning(VIN, True))
        self.assertFalse(self.remote.lock_door(VIN, True))
        self.assertFalse(self.remote.charge_now(VIN, True))
        self.remote.mqtt_client.publish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
