import unittest

from pagination import page


class PaginationAcceptance(unittest.TestCase):
    def test_empty_range(self):
        self.assertEqual(page([], 1, 2), ([], False))

    def test_full_final_page(self):
        self.assertEqual(page(["a", "b", "c", "d"], 2, 2), (["c", "d"], False))

    def test_another_item_remains(self):
        self.assertEqual(page(["a", "b", "c"], 1, 2), (["a", "b"], True))

    def test_partial_and_past_end(self):
        self.assertEqual(page(["a", "b", "c"], 2, 2), (["c"], False))
        self.assertEqual(page(["a"], 3, 2), ([], False))

    def test_invalid_arguments(self):
        for number, size in [(0, 1), (1, 0)]:
            with self.subTest(number=number, size=size), self.assertRaises(ValueError):
                page([], number, size)


if __name__ == "__main__":
    unittest.main()
