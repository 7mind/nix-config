import sys
import tempfile
import unittest
from pathlib import Path

from flurry.clean import SymlinkedParents


class SymlinkedParentsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="flurry-clean-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_a_path_lies_below_a_symlink_when_a_directory_above_it_is_one(self):
        (self.root / "real/inner/leaf").mkdir(parents=True)
        (self.root / "alias").symlink_to("real", target_is_directory=True)
        (self.root / "real/shortcut").symlink_to("inner", target_is_directory=True)
        (self.root / "real/inner/leaf/link-to-file").symlink_to("file")
        parents = SymlinkedParents(self.root)
        for name, below in (("file", False), ("real/inner/leaf/file", False), ("alias", False), ("alias/inner/leaf/file", True),
                            ("real/shortcut/leaf/file", True), ("real/shortcut", False), ("real/inner/leaf/link-to-file", False),
                            ("absent/directory/file", False), ("real/inner/leaf/file", False)):
            with self.subTest(name=name):
                self.assertEqual(parents.above(name), below)

    def test_a_tree_deeper_than_the_recursion_limit(self):
        name = "/".join(["d"] * (sys.getrecursionlimit() + 100)) + "/file"
        self.assertFalse(SymlinkedParents(self.root).above(name))
        (self.root / "d").symlink_to(self.root, target_is_directory=True)
        self.assertTrue(SymlinkedParents(self.root).above(name))
