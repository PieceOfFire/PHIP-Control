"""Verify the authored SVG's critical net endpoints; no hardware access."""
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET


class WiringDiagramTests(unittest.TestCase):
    def setUp(self):
        self.root = ET.parse(Path(__file__).resolve().parent / "docs" / "wiring_diagram.svg").getroot()
        self.wires = {node.attrib["data-from"]: node for node in self.root.iter()
                      if "data-from" in node.attrib}

    def test_logic_power_and_coil_power_are_not_swapped(self):
        self.assertEqual(self.wires["ARDUINO_5V"].get("data-to"), "RELAY_VCC")
        self.assertEqual(self.wires["BUCK_OUT_PLUS"].get("data-to"), "RELAY_JD_VCC")
        self.assertTrue(self.wires["ARDUINO_5V"].get("d").endswith("H1040"))
        self.assertIn("V395", self.wires["ARDUINO_5V"].get("d"))
        self.assertIn("V580", self.wires["BUCK_OUT_PLUS"].get("d"))

    def test_ttl_and_relay_pins_match_firmware(self):
        for source, destination in (("ARDUINO_D8", "BNC_START_CENTER"), ("ARDUINO_D2", "D2_NODE"),
                                    ("ARDUINO_D4", "RELAY_IN1"), ("ARDUINO_D5", "RELAY_IN2"),
                                    ("BNC_DONE_CENTER", "R1_INPUT"), ("R1_OUTPUT", "D2_NODE"),
                                    ("D2_NODE", "R2_INPUT"), ("R2_OUTPUT", "TTL_GND")):
            with self.subTest(source=source):
                self.assertEqual(self.wires[source].get("data-to"), destination)
        self.assertTrue(self.wires["ARDUINO_D8"].get("d").startswith("M730 380"))
        self.assertTrue(self.wires["ARDUINO_D2"].get("d").startswith("M730 430"))

    def test_separate_returns_and_normally_open_contacts(self):
        self.assertEqual(self.wires["ARDUINO_GND"].get("data-to"), "TTL_GND")
        self.assertEqual(self.wires["BUCK_OUT_MINUS"].get("data-to"), "RELAY_GND")
        self.assertEqual(self.wires["NO1"].get("data-to"), "VALVE1_PLUS")
        self.assertEqual(self.wires["NO2"].get("data-to"), "VALVE2_PLUS")
        self.assertNotIn("NC1", self.wires)
        self.assertNotIn("NC2", self.wires)


if __name__ == "__main__":
    unittest.main()
