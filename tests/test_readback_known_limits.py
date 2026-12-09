"""Open read-back limits recorded in docs/FAILURES.md, kept visible as expected failures.

The numeric gate compares amounts, dates, terms and identifiers. It does not compare the action
or the merchant. Each test states the behaviour a fix should produce. If a later change makes
one pass, unittest reports an unexpected success: remove the decorator and update the failure table.
"""

import unittest

from tx_voice.readback_gate import compare_readback_numbers


class OpenReadbackLimits(unittest.TestCase):
    @unittest.expectedFailure
    def test_spoken_action_polarity_must_match_the_bank_terms(self):
        verdict = compare_readback_numbers("I will block the credit card ending 9032. Do you confirm?",
                                           "I will unblock the credit card ending 9032. Do you confirm?")
        self.assertFalse(verdict["verified"], "an unblock read-back verified against block terms")

    @unittest.expectedFailure
    def test_spoken_merchant_must_match_the_bank_terms(self):
        expected = "I will open a dispute for the 13 November Skyloom Appliances purchase of INR 14485.24. Do you confirm?"
        heard = ("I will open a dispute for the 13 November Maple Electronics purchase of "
                 "14,485 rupees and 24 paise. Do you confirm?")
        self.assertFalse(compare_readback_numbers(expected, heard)["verified"],
                         "a different merchant verified against the bank terms")

    def test_the_numeric_terms_in_the_same_sentences_are_still_checked(self):
        expected = "I will open a dispute for the 13 November Skyloom Appliances purchase of INR 14485.24. Do you confirm?"
        faithful = ("I will open a dispute for the 13 November Skyloom Appliances purchase of "
                    "14,485 rupees and 24 paise. Do you confirm?")
        self.assertTrue(compare_readback_numbers(expected, faithful)["verified"])
        dropped = faithful.replace("14,485", "4,485")
        self.assertFalse(compare_readback_numbers(expected, dropped)["verified"])
        card = compare_readback_numbers("I will block the credit card ending 9032. Do you confirm?",
                                        "I will block the credit card ending 9023. Do you confirm?")
        self.assertFalse(card["verified"])


if __name__ == "__main__":
    unittest.main()
