import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from update_readme import END, START, update

IMAGE = """### Xcode
| Version | Build | Path | Symlinks |
| 26.6 | 17F113 | /Applications/Xcode_26.6.app | |
| 27.2 (default) | 27B52 | /Applications/Xcode_27.2.app | |
| 27.10 | 27K5000a | /Applications/Xcode_27.10_beta_2.app | |
| 27.3 | 27C47 | /Applications/Xcode_27.3_Release_Candidate.app | |
#### Installed SDKs
| iOS 27.2 | iphoneos27.2 | 27.2, 27.2.1 |
| iOS 27.3 | iphoneos27.3 | 27.3 |
| iOS 27.10 | iphoneos27.10 | 27.10 |
#### Installed Simulators
| iOS 27.9 | 27.2 | Example |
"""
README = f"Intro\n{START}\nold\n{END}\nGuide"


class InventoryTests(unittest.TestCase):
    def test_update_is_stable(self):
        result = update(README, IMAGE)
        self.assertTrue(result.startswith("Intro\n" + START))
        self.assertTrue(result.endswith(END + "\nGuide"))
        self.assertNotIn("26.6", result)
        self.assertIn("27.3 RC", result)
        self.assertLess(result.index("27.10 Beta 2"), result.index("27.2"))
        self.assertIn("27.2 | 27B52 | 27.2 | `27.2 (27B52)`", result)
        self.assertEqual(update(result, IMAGE), result)

    def test_invalid_inventory_or_markers(self):
        for source in ("", IMAGE.replace("27B52", "<tag>"), IMAGE.split("####")[0]):
            with self.assertRaises(ValueError):
                update(README, source)
        with self.assertRaises(ValueError):
            update(README + START, IMAGE)
