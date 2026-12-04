import unittest

from bank.fixtures import fixture
from bank.name_matching import components, matching_names


class NameMatchingSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        accounts = fixture()["accounts"]
        cls.directory = {account_id: row["display_name"] for account_id, row in accounts.items()}
        cls.three_part = [
            (account_id, components(name))
            for account_id, name in sorted(cls.directory.items())
            if len(components(name)) >= 3
        ]

    def test_fabricated_outer_tokens_score_zero_across_all_three_part_accounts(self):
        self.assertEqual(len(self.three_part), 49)
        bob_hits = [
            account_id for account_id, parts in self.three_part
            if matching_names("".join(["bob", *parts[1:]]), self.directory) == (account_id,)
        ]
        doe_hits = [
            account_id for account_id, parts in self.three_part
            if matching_names("".join([*parts[:-1], "doe"]), self.directory) == (account_id,)
        ]
        smith_hits = [
            account_id for account_id, parts in self.three_part
            if matching_names("".join([*parts[:-1], "smith"]), self.directory) == (account_id,)
        ]
        bob_edited_hits = [
            account_id for account_id, parts in self.three_part
            if matching_names("".join(["bob", parts[1], parts[2][:-1] + "x"]), self.directory) == (account_id,)
        ]
        doe_edited_hits = [
            account_id for account_id, parts in self.three_part
            if matching_names("".join([parts[0][:-1] + "x", parts[1], "doe"]), self.directory) == (account_id,)
        ]
        self.assertEqual(bob_hits, [])
        self.assertEqual(doe_hits, [])
        self.assertEqual(smith_hits, [])
        self.assertEqual(bob_edited_hits, [])
        self.assertEqual(doe_edited_hits, [])

    def test_clean_asr_variants_and_strict_controls_preserved(self):
        accepted = (
            ("C011", "Niveditha Srinivasa Rao"),
            ("C011", "Nivedida Srinivasa Rahu"),
            ("C021", "ChithraRadhakrishnanPillai"),
            ("C007", "Rupal Hitesh"),
            ("C025", "Pradip Chakrabordi"),
            ("C004", "Rina Arginsen"),
            ("C050", "Arshdeep Kor Ahluwalia"),
            ("C050", "Arsh Deepakhor Ahluwalia"),
            ("C020", "Mona Debbie Chuck"),
            ("C031", "Zorin Puilophanzara"),
        )
        for account_id, heard in accepted:
            with self.subTest(accepted=heard):
                self.assertEqual(matching_names("".join(components(heard)), self.directory), (account_id,))

        rejected = (
            ("C011", "Nivedita Rao"),
            ("C011", "Nivedita Shankar Rao"),
            ("C007", "Rupal"),
            ("C007", "Rupal Khan Zaveri"),
            ("C031", "Bob Lalthanzara"),
            ("C031", "Zorinpuii Doe"),
        )
        for account_id, heard in rejected:
            with self.subTest(rejected=heard):
                self.assertNotEqual(matching_names("".join(components(heard)), self.directory), (account_id,))


if __name__ == "__main__":
    unittest.main()
