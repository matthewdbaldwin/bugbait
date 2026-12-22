import unittest
from calc import clamp, total


class Clamp(unittest.TestCase):
    def test_inside(self):
        self.assertEqual(clamp(5, 1, 9), 5)

    def test_below(self):
        self.assertEqual(clamp(-3, 1, 9), 1)

    def test_above(self):
        self.assertEqual(clamp(30, 1, 9), 9)


class Total(unittest.TestCase):
    def test_small(self):
        self.assertEqual(total(5, 2), 10)

    def test_bulk(self):
        self.assertEqual(total(5, 20), 90)
