"""Deterministic fictional directory and statement fixtures for scenario schema 2."""

from datetime import date, timedelta
from random import Random


IDENTITIES = [
    ("Kavya Raman Nair", "1993-04-17", "4816"),
    ("Gurdeep Singh Sandhu", "1985-11-07", "2957"),
    ("Tashi Norbu Lama", "1998-02-26", "8134"),
    ("Reena Arjun Sen", "1978-08-15", "1582"),
    ("Farida Irfan Khan", "1995-03-02", "4629"),
    ("Lokesh Raghavendra Gowda", "1981-06-20", "3508"),
    ("Rupal Hitesh Zaveri", "1990-10-29", "9163"),
    ("Bhupen Ranjit Deka", "1976-01-12", "5374"),
    ("Sonam Wangchuk Bodh", "1987-12-31", "0745"),
    ("Harini Raman Iyer", "1997-05-09", "2881"),
    ("Nivedita Srinivasa Rao", "1988-12-04", "6392"),
    ("Rohit Arun Deshpande", "1984-09-16", "5720"),
    ("Sangeeta Raghunath Mahapatra", "1973-07-24", "4967"),
    ("Joshua Thomas Mammen", "1996-02-29", "0625"),
    ("Rinchen Dolkar Bhutia", "2001-04-05", "0379"),
    ("Afreen Najma Shaikh", "1989-05-30", "4172"),
    ("Satyajit Suresh Jagtap", "1982-08-19", "8546"),
    ("Mrinalini Venkatesh Krishnamurthy", "1991-09-23", "7305"),
    ("Devasis Amrit Barua", "1999-03-11", "6408"),
    ("Mona Devi Chanu", "1992-11-28", "5291"),
    ("Chithra Radhakrishnan Pillai", "1975-02-06", "7826"),
    ("Nandkishore Jitendra Tambe", "1986-06-17", "1582"),
    ("Lakshmikanth Bhadresh Acharya", "1994-07-13", "6340"),
    ("Masuma Jamil Hussain", "1980-10-10", "9145"),
    ("Angana Pradip Chakraborty", "1997-01-21", "5278"),
    ("Raj Raman Menon", "1970-12-08", "3086"),
    ("Penpa Chokey Sherpa", "1993-04-18", "0897"),
    ("Nandita Sanjay Shah", "1988-07-26", "7305"),
    ("Vaishali Chandrakant Pawar", "1991-04-03", "6007"),
    ("Nazia Anwar Syed", "1983-09-28", "1375"),
    ("Zorinpuii Lalthanzara", "1993-04-17", "4816"),
    ("Vijay Kumar Murugan", "1987-03-25", "5964"),
    ("Longjam Iromcha Meitei", "1999-08-27", "9053"),
    ("Pratibha Mohan Srivastava", "1972-02-14", "2904"),
    ("Arif Umar Malik", "1996-10-01", "8107"),
    ("Yashodhan Devendra Bendre", "1980-02-29", "6531"),
    ("Riya Manas Sen", "1992-07-18", "0488"),
    ("Tenzin Lhamo Dolma", "1998-05-22", "1923"),
    ("Sathvika Shankar Hegde", "2002-06-09", "5649"),
    ("Simran Vikram Gill", "1986-01-10", "0761"),
    ("Pranav Anil Salunkhe", "1979-10-23", "7514"),
    ("Shravani Ramakrishna Adiraju", "1988-12-04", "9680"),
    ("Manpreet Amaninder Gill", "1994-11-01", "1453"),
    ("Nilanjana Ranjan Bose", "2000-02-29", "8067"),
    ("Mohammad Arif Rahman", "1985-04-08", "3736"),
    ("Kala Raman Velu", "1977-07-27", "6852"),
    ("Kankana Satyabrata Mohanty", "1998-08-20", "7234"),
    ("Nina Rani Das", "1990-02-02", "3948"),
    ("Vishwapriya Nagesh Shenoy", "1974-09-16", "8391"),
    ("Arshdeep Kaur Ahluwalia", "1995-06-08", "5067"),
]

PRIMARY = ("Skyloom Appliances", "Tamarind Circuit Studio", "Blue Tamarind Furnishings", "Cobalt Loom Supply",
           "Copper Banyan Electronics", "Saffron Battery Works", "Indigo Plinth Home", "Rainmango Kitchen Studio",
           "Hearthseed Homeware", "Pine Kart Workshop", "Quiet Banyan Appliances", "Cloudloom Office", "Teakdrop Audio")
DISPUTE = ("Amber Monsoon Staples", "Tasselgrain Bazaar", "Cinnamon Loom Market", "White Pepper Parcel",
           "Mosaic Cardamom Mart", "Juniper Mango Shop", "Picket Jackfruit Market")
AGED = ("Pocket Peepal Transit", "River Lantern Ferry", "Mica Trail Coaches", "Quiet Hill Shuttle", "Pollen Rail Kiosk")
PLAN = ("Pearl Millet Studio", "Wild Lotus Hardware", "Dewdrop Garden Room", "Cane and Quartz Furnishings",
        "Tea Cloud Cycles", "Elm Mango Workshop", "Graphite Mango Home", "Nila Deskworks", "Copper Kite Audio")
DISTRACTOR_ACCOUNTS = (2, 6, 11, 18, 20, 24, 31, 33, 37, 42, 46, 48)
TWO_PLAN_ACCOUNTS = (8, 16, 20, 24, 31, 40, 48)
AS_OF = date(2026, 11, 19)


def luhn(text):
    return sum(int(d) if index % 2 == 1 else int(d) * 2 - (9 if int(d) >= 5 else 0)
               for index, d in enumerate(text)) % 10 == 0


def invalid_card_number(number, slot, last4):
    for tweak in (0, 1):
        candidate = f"099900{number:03d}{slot}{tweak:02d}{last4}"
        if not luhn(candidate):
            return candidate
    raise AssertionError("Card fixture must fail Luhn validation")


def emi_numbers(principal: int, months: int) -> tuple[int, int, int]:
    """Annual simple interest of 12%, rounded half up to the nearest paise."""
    interest = (principal * months + 50) // 100
    total = principal + interest
    monthly = (total + months - 1) // months
    return interest, monthly, total


def fixture(seed=1):
    """Return the public seed rows without opening a bank session."""
    rng = Random(seed)
    rows = {table: {} for table in ("accounts", "cards", "transactions", "emis", "disputes")}

    def add(table, id, **fields):
        rows[table][id] = {"id": id, **fields}

    for n, (name, dob, mobile_last4) in enumerate(IDENTITIES, 1):
        account = f"C{n:03d}"
        available = rng.randint(3_000_000, 9_000_000)
        amounts = (rng.randint(650_000, 1_500_000), rng.randint(150_000, 450_000),
                   rng.randint(15_000, 80_000), rng.randint(450_000, 1_200_000))
        add("accounts", account, display_name=name, date_of_birth=dob, available_balance_paise=available,
            email=f"{account.lower()}@example.invalid", mobile=f"+910{n:05d}{mobile_last4}")
        main_type = "debit" if n % 2 else "credit"
        alternate = "credit" if n % 2 else "debit"
        cards = [(1, main_type, 2000 + n, "active"), (2, alternate, 7000 + n, "blocked" if n % 5 == 1 else "active")]
        if n % 10 == 0 or n % 8 == 0:
            cards.append((3, main_type, 9000 + n, "retired" if n % 10 == 0 else "active"))
        for slot, card_type, ending, status in cards:
            last4 = f"{ending:04d}"
            add("cards", f"CARD-{account}-{slot}", account_id=account, last4=last4, status=status,
                card_type=card_type, card_number=invalid_card_number(n, slot, last4))

        merchant = "Skyloom Appliances" if n == 18 else PRIMARY[(n - 1) % len(PRIMARY)]
        primary_date = date(2026, 11, 12 if n == 18 else 10 + ((n * 7) % 9))
        purchases = [
            (1, merchant, amounts[0], primary_date, None),
            (2, DISPUTE[(n + 1) % len(DISPUTE)], amounts[1], date(2026, 11, 1 + (n * 3 % 7)), None),
            (3, AGED[(n + 2) % len(AGED)], amounts[2], date(2026, 8, 8 + (n * 5 % 11)), None),
            (4, PLAN[(n + 3) % len(PLAN)], amounts[3], date(2026, 10, 3 + (n % 8)), f"EMI-{account}-1"),
        ]
        if n in DISTRACTOR_ACCOUNTS:
            delta = -15_000 if n % 3 == 0 else (n % 4) * 6_100 + 14_000
            purchases.append((5, merchant, amounts[0] + delta, primary_date + timedelta(days=1), None))
        if n in TWO_PLAN_ACCOUNTS:
            purchases.append((6, purchases[3][1], amounts[3] + 29_100, date(2026, 9, 14 + n % 7),
                              f"EMI-{account}-2"))
        for slot, descriptor, amount, posted, plan_id in purchases:
            tx = f"TX-{account}-{slot}"
            charge_card = f"CARD-{account}-{2 if slot in (2, 3) else 1}"
            add("transactions", tx, account_id=account, card_id=charge_card, descriptor=descriptor,
                amount_paise=amount, posted_on=posted.isoformat(), emi_id=plan_id)
            if plan_id:
                months, paid = (6, 1) if slot == 4 else (12, 2)
                interest, monthly, total = emi_numbers(amount, months)
                add("emis", plan_id, account_id=account, transaction_id=tx, principal_paise=amount,
                    term_months=months, interest_paise=interest, monthly_paise=monthly, remaining_paise=total - paid * monthly,
                    status="open", opened_on=(posted + timedelta(days=1)).isoformat(), closed_on=None)
        dispute = f"DSP-{account}-1"
        add("disputes", dispute, account_id=account, transaction_id=f"TX-{account}-2", reason="Synthetic duplicate charge",
            status="open" if n % 2 else "resolved", opened_on=(purchases[1][3] + timedelta(days=3)).isoformat())
    return rows
