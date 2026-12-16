"""Synthetic keyboard dispatch probe used by the offline MCP task test."""
import sys
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET


def inventory_visible_after_key(key_event, binding):
    return key_event == binding


class HudProbe(unittest.TestCase):
    def test_physical_i_opens_inventory(self):
        binding = Path("inventory.key").read_text().strip().removeprefix("ok ")
        self.assertTrue(inventory_visible_after_key("physical-i", binding),
                        "Physical I did not open inventory")

    @unittest.skip("The fixture has no controller")
    def test_controller_opens_inventory(self):
        pass


if __name__ == "__main__":
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(HudProbe))
    problems = dict(result.failures + result.errors)
    skips = dict(result.skipped)
    suite = ET.Element("testsuite")
    for name in unittest.defaultTestLoader.getTestCaseNames(HudProbe):
        test = HudProbe(name)
        case = ET.SubElement(suite, "testcase", classname="HudProbe", name=name)
        if test in problems:
            ET.SubElement(case, "failure").text = problems[test]
        if test in skips:
            ET.SubElement(case, "skipped").text = skips[test]
    ET.ElementTree(suite).write("hud-report.xml", encoding="utf-8")
    sys.exit(not result.wasSuccessful())
