import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from paho.mqtt.client import MQTTMessage

from psa_car_controller.psa.RemoteClient import MQTT_EVENT_TOPIC, MQTT_RESP_TOPIC, RemoteException
from psa_car_controller.psacc.model.car import Car, Cars
from tests.test_refresh_remote_token import get_remote_client

VIN = "VR3UHZKXZLT000000"
CUSTOMER_ID = "AP-ACNT200000000000"


def get_command_remote_client():
    remote_client = get_remote_client()
    remote_client.account_info.get_mqtt_customer_id.return_value = "AP-ACNT200000000000"
    return remote_client


def get_ready_remote_client(car=None):
    remote_client = get_command_remote_client()
    remote_client.vehicles_list = Cars([car or Car(VIN, "vid", "Peugeot")])
    remote_client.vehicles_list.save_cars = MagicMock()
    remote_client.remoteCredentials.access_token = "access_token"
    remote_client.remoteCredentials.last_update = datetime.now()
    return remote_client


class TestRemoteCommands(unittest.TestCase):

    def test_horn_publishes_topic_and_message(self):
        # GIVEN a remote client with a valid remote token
        remote_client = get_ready_remote_client()

        # WHEN the horn is requested (regression #1199: the MQTTRequest object was passed as topic)
        res = remote_client.horn(VIN, 2)

        # THEN a str topic and a json message are published
        self.assertTrue(res)
        remote_client.mqtt_client.publish.assert_called_once()
        topic, message = remote_client.mqtt_client.publish.call_args.args
        self.assertIsInstance(topic, str)
        self.assertTrue(topic.endswith("/Horn"))
        self.assertEqual({"nb_horn": 2, "action": "activate"}, json.loads(message)["req_parameters"])

    def test_lights_publishes_topic_and_message(self):
        remote_client = get_ready_remote_client()

        res = remote_client.lights(VIN, 10)

        self.assertTrue(res)
        topic, message = remote_client.mqtt_client.publish.call_args.args
        self.assertTrue(topic.endswith("/Lights"))
        self.assertEqual({"action": "activate", "duration": 10}, json.loads(message)["req_parameters"])

    def test_horn_returns_false_when_remote_token_refresh_fails(self):
        # GIVEN a remote client whose token can't be refreshed
        remote_client = get_command_remote_client()
        remote_client.manager.refresh_token_now.return_value = False

        # WHEN the horn is requested
        res = remote_client.horn(VIN, 1)

        # THEN nothing is published and the failure is reported
        self.assertFalse(res)
        remote_client.mqtt_client.publish.assert_not_called()


PROGRAMS = {
    "program1": {"day": [1, 1, 1, 1, 1, 0, 0], "hour": 7, "minute": 15, "on": 1},
    "program2": {"day": [0, 0, 0, 0, 0, 0, 0], "hour": 34, "minute": 7, "on": 0},
    "program3": {"day": [0, 0, 0, 0, 0, 0, 0], "hour": 34, "minute": 7, "on": 0},
    "program4": {"day": [0, 0, 0, 0, 0, 0, 0], "hour": 34, "minute": 7, "on": 0},
}


def published(remote_client):
    """(topic suffix, req_parameters) of every published mqtt message."""
    return [(topic.rsplit("/", 1)[-1], json.loads(message)["req_parameters"])
            for topic, message in (call.args for call in remote_client.mqtt_client.publish.call_args_list)]


class TestPreconditioningPrograms(unittest.TestCase):

    def test_unknown_programs_are_never_overwritten(self):
        # GIVEN a car whose programs were never reported (fresh start, no mqtt event yet)
        remote_client = get_ready_remote_client()

        # WHEN preconditioning is requested (regression #1152: the default programs were sent)
        with self.assertRaises(RemoteException):
            remote_client.preconditioning(VIN, True)

        # THEN no ThermalPrecond command is sent, the car is only woken up to report its programs
        self.assertEqual([("state", {"action": "state"})], published(remote_client))

    def test_programs_from_mqtt_event_are_sent_and_saved(self):
        remote_client = get_ready_remote_client()
        msg = MQTTMessage(topic=(MQTT_EVENT_TOPIC + VIN).encode("utf-8"))
        msg.payload = json.dumps({"vin": VIN, "charging_state": {}, "precond_state": {"programs": PROGRAMS}})
        remote_client._on_mqtt_message(None, None, msg)

        remote_client.preconditioning(VIN, True)

        self.assertEqual([("ThermalPrecond", {"asap": "activate", "programs": PROGRAMS})], published(remote_client))
        self.assertEqual(PROGRAMS, remote_client.vehicles_list[0].precond_programs)
        remote_client.vehicles_list.save_cars.assert_called_once()

    def test_saved_programs_survive_restart(self):
        # GIVEN programs saved in cars.json by a previous run
        car = Car.from_json(Car(VIN, "vid", "Peugeot", precond_programs=PROGRAMS).to_dict())
        remote_client = get_ready_remote_client(car)

        remote_client.preconditioning(VIN, False)

        self.assertEqual([("ThermalPrecond", {"asap": "deactivate", "programs": PROGRAMS})],
                         published(remote_client))

    def test_programs_from_rest_status(self):
        # GIVEN no mqtt event yet, but the REST status lists the programs
        car = Car(VIN, "vid", "Peugeot")
        status_programs = [{"slot": 1, "enabled": True, "start": "PT7H15M",
                            "occurence": {"day": ["Mon", "Tue", "Wed", "Thu", "Fri"]}}]
        car._status = SimpleNamespace(preconditionning=SimpleNamespace(
            air_conditioning=SimpleNamespace(programs=status_programs)))
        remote_client = get_ready_remote_client(car)

        remote_client.preconditioning(VIN, True)

        self.assertEqual([("ThermalPrecond", {"asap": "activate", "programs": PROGRAMS})], published(remote_client))


NEW_PROGRAMS = {**PROGRAMS, "program2": {"day": [0, 0, 0, 0, 0, 1, 1], "hour": 9, "minute": 0, "on": 1}}


def car_answer(remote_client, return_code, correlation_id=None, reason=None):
    """The car's answer to the last published command, or to correlation_id."""
    if correlation_id is None:
        correlation_id = json.loads(remote_client.mqtt_client.publish.call_args.args[1])["correlation_id"]
    msg = MQTTMessage(topic=(MQTT_RESP_TOPIC + CUSTOMER_ID + "/ThermalPrecond").encode("utf-8"))
    data = {"vin": VIN, "correlation_id": correlation_id, "return_code": return_code}
    if reason is not None:
        data["reason"] = reason
    msg.payload = json.dumps(data).encode("utf-8")
    remote_client._on_mqtt_message(None, None, msg)


def car_with_preconditioning(status):
    car = Car(VIN, "vid", "Peugeot", precond_programs=PROGRAMS)
    car._status = SimpleNamespace(
        _updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc), energy=[], doors_state=None,
        preconditionning=SimpleNamespace(air_conditioning=SimpleNamespace(
            status=status, programs=None, created_at=None, updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc))))
    return car


class TestSetPreconditioningPrograms(unittest.TestCase):
    """#1312: the programs are taken over once the car accepted them, a running preconditioning goes on."""

    def setUp(self):
        self.rc = get_ready_remote_client(Car(VIN, "vid", "Peugeot", precond_programs=PROGRAMS))
        # a forced refresh before a retry must not be throttled away from the test
        self.rc.remote_token_last_update = datetime(2000, 1, 1)

    def test_programs_are_stored_once_the_car_accepts_them(self):
        self.assertTrue(self.rc.set_preconditioning_program(VIN, NEW_PROGRAMS))
        # sent, not answered yet: still the programs the car has
        self.assertEqual(PROGRAMS, self.rc.get_preconditioning_program(VIN))
        car_answer(self.rc, "0")
        self.assertEqual(NEW_PROGRAMS, self.rc.get_preconditioning_program(VIN))
        self.assertEqual(NEW_PROGRAMS, self.rc.vehicles_list[0].precond_programs)

    def test_programs_are_stored_after_a_wakeup(self):
        self.rc.set_preconditioning_program(VIN, NEW_PROGRAMS)
        car_answer(self.rc, "901")
        self.assertEqual(PROGRAMS, self.rc.get_preconditioning_program(VIN))
        car_answer(self.rc, "0")
        self.assertEqual(NEW_PROGRAMS, self.rc.get_preconditioning_program(VIN))

    def test_programs_are_dropped_when_the_car_does_not_take_them(self):
        for return_code in ("300", "113"):
            with self.subTest(return_code):
                self.rc.set_preconditioning_program(VIN, NEW_PROGRAMS)
                with self.assertLogs("psa_car_controller.psa.RemoteClient", "WARNING"):
                    car_answer(self.rc, return_code)
                self.assertEqual(PROGRAMS, self.rc.get_preconditioning_program(VIN))
                self.rc.vehicles_list.save_cars.assert_not_called()

    def test_answer_to_another_command_is_ignored(self):
        self.rc.set_preconditioning_program(VIN, NEW_PROGRAMS)
        car_answer(self.rc, "0", correlation_id="another")
        self.assertEqual(PROGRAMS, self.rc.get_preconditioning_program(VIN))

    def test_programs_are_stored_when_the_resent_command_is_accepted(self):
        self.rc.set_preconditioning_program(VIN, NEW_PROGRAMS)
        car_answer(self.rc, "400")  # expired remote token: sent again with a new correlation id
        self.assertEqual(PROGRAMS, self.rc.get_preconditioning_program(VIN))
        car_answer(self.rc, "0")
        self.assertEqual(NEW_PROGRAMS, self.rc.get_preconditioning_program(VIN))

    def test_failed_publish_keeps_the_programs(self):
        self.rc.manager.refresh_token_now.return_value = False
        self.rc.remoteCredentials.last_update = datetime(2000, 1, 1)
        self.assertFalse(self.rc.set_preconditioning_program(VIN, NEW_PROGRAMS))
        self.assertEqual(PROGRAMS, self.rc.get_preconditioning_program(VIN))
        self.assertIsNone(self.rc._pending_precond_programs(VIN))

    def test_preconditioning_sent_before_the_answer_keeps_the_new_programs(self):
        # the old programs would undo the new ones once the car runs both commands
        self.rc.set_preconditioning_program(VIN, NEW_PROGRAMS)
        self.rc.mqtt_client.publish.reset_mock()
        self.rc.preconditioning(VIN, True)
        self.assertEqual([("ThermalPrecond", {"asap": "activate", "programs": NEW_PROGRAMS})], published(self.rc))

    def test_preconditioning_after_a_refused_save_sends_the_old_programs(self):
        self.rc.set_preconditioning_program(VIN, NEW_PROGRAMS)
        with self.assertLogs("psa_car_controller.psa.RemoteClient", "WARNING"):
            car_answer(self.rc, "300")
        self.rc.mqtt_client.publish.reset_mock()
        self.rc.preconditioning(VIN, True)
        self.assertEqual([("ThermalPrecond", {"asap": "activate", "programs": PROGRAMS})], published(self.rc))

    def test_running_preconditioning_is_not_stopped(self):
        for status, asap in (("Enabled", "activate"), ("Disabled", "deactivate"), ("Finished", "deactivate"),
                             (None, "deactivate")):
            with self.subTest(status):
                remote_client = get_ready_remote_client(car_with_preconditioning(status))
                remote_client.set_preconditioning_program(VIN, NEW_PROGRAMS)
                self.assertEqual([("ThermalPrecond", {"asap": asap, "programs": NEW_PROGRAMS})],
                                 published(remote_client))

    def test_mqtt_event_newer_than_the_api_decides_whether_preconditioning_runs(self):
        # GIVEN the api still reports no preconditioning, then events report one started
        remote_client = get_ready_remote_client(car_with_preconditioning("Disabled"))
        for counter, precond_status in ((1, 0), (2, 1)):
            msg = MQTTMessage(topic=(MQTT_EVENT_TOPIC + VIN).encode("utf-8"))
            msg.payload = json.dumps({"vin": VIN, "date": "2099-01-01T10:00:00Z", "obj_counter": counter,
                                      "charging_state": {}, "precond_state": {"status": precond_status}})
            remote_client._on_mqtt_message(None, None, msg)

        remote_client.set_preconditioning_program(VIN, NEW_PROGRAMS)

        self.assertEqual([("ThermalPrecond", {"asap": "activate", "programs": NEW_PROGRAMS})],
                         published(remote_client))


if __name__ == '__main__':
    unittest.main()
