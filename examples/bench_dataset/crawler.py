"""Benchmark crawler: a generated corpus of any size, the same on every run.

Set ``BENCH_COMPANIES`` to the number of companies (default 10,000). Each one
comes with a few officers and owners drawn from a shared pool of people, and some
with a contract award, which is about 34 statements a company: 300,000
companies is about 10M statements. Names are built from a small set of
syllables, so they share words the way real names do, which matters to the
search view's full-text and trigram indexes. A seeded random generator makes
every run emit the same statements, so ``first_seen`` carries over and runs can
be compared.
"""

import os
import random
from datetime import date, timedelta

from muckrake.dataset import Dataset

SYLLABLES = [
    "al", "an", "ar", "ba", "be", "bo", "ca", "co", "da", "de", "do", "el", "en", "er",
    "fa", "fi", "ga", "go", "ha", "in", "ka", "la", "le", "li", "lo", "ma", "me", "mi",
    "mo", "na", "ne", "no", "or", "pa", "pe", "ra", "re", "ri", "ro", "sa", "se", "so",
    "ta", "te", "ti", "to", "ul", "va", "ve", "vi",
]  # fmt: skip
SUFFIXES = ["SRL", "SA", "Ltd", "Group", "Holding", "Trading", "Construct", "Invest"]
FORMS = ["Limited liability company", "Joint-stock company", "Cooperative", "Sole trader"]
STATUSES = ["active", "active", "active", "in liquidation", "dissolved"]
ROLES = ["director", "administrator", "board member", "secretary"]
STREETS = ["Main", "Church", "Station", "Mill", "Market", "Bridge", "Park", "Hill"]
CITIES = ["Northbury", "Eastfield", "Westmoor", "Southvale", "Riverton", "Lakeside"]
WORDS = SYLLABLES + ["works", "supply", "service", "repair", "road", "school", "water"]
START = date(1995, 1, 1)


def word(rng: random.Random, low: int = 2, high: int = 4) -> str:
    return "".join(rng.choice(SYLLABLES) for _ in range(rng.randint(low, high))).title()


def some_date(rng: random.Random) -> str:
    return (START + timedelta(days=rng.randrange(11_000))).isoformat()


def text(rng: random.Random, words: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(words)).capitalize() + "."


def make_person(dataset: Dataset, index: int) -> None:
    rng = random.Random(f"person-{index}")
    first, last = word(rng, 2, 3), word(rng)
    person = dataset.make("Person")
    person.id = dataset.make_id("person", index)
    person.add("name", f"{first} {last}")
    person.add("firstName", first)
    person.add("lastName", last)
    person.add("birthDate", some_date(rng)[:4])
    person.add("nationality", rng.choice(["md", "ro", "ua", "gb"]))
    dataset.emit(person)


def crawl_company(dataset: Dataset, index: int, people: int) -> None:
    rng = random.Random(f"company-{index}")
    company = dataset.make("Company")
    company.id = dataset.make_id("company", index)
    company.add("name", f"{word(rng)} {word(rng)} {rng.choice(SUFFIXES)}")
    if rng.random() < 0.2:
        company.add("previousName", f"{word(rng)} {rng.choice(SUFFIXES)}")
    company.add("registrationNumber", f"{index:013d}")
    company.add("incorporationDate", some_date(rng))
    company.add("legalForm", rng.choice(FORMS))
    company.add("status", rng.choice(STATUSES))
    company.add(
        "address",
        f"{rng.randint(1, 200)} {rng.choice(STREETS)} Street, {rng.choice(CITIES)}",
    )
    company.add("jurisdiction", "md")
    company.add("sector", text(rng, 3))
    dataset.emit(company)

    for _ in range(rng.randint(1, 3)):
        person_id = dataset.make_id("person", rng.randrange(people))
        directorship = dataset.make("Directorship")
        directorship.id = dataset.make_id("directorship", company.id, person_id)
        directorship.add("director", person_id)
        directorship.add("organization", company.id)
        directorship.add("role", rng.choice(ROLES))
        directorship.add("startDate", some_date(rng))
        dataset.emit(directorship)

    for _ in range(rng.randint(1, 2)):
        person_id = dataset.make_id("person", rng.randrange(people))
        ownership = dataset.make("Ownership")
        ownership.id = dataset.make_id("ownership", company.id, person_id)
        ownership.add("owner", person_id)
        ownership.add("asset", company.id)
        ownership.add("percentage", str(rng.randint(1, 100)))
        ownership.add("startDate", some_date(rng))
        dataset.emit(ownership)

    if rng.random() < 0.3:
        buyer_id = dataset.make_id("company", rng.randrange(index + 1))
        contract = dataset.make("Contract")
        contract.id = dataset.make_id("contract", index)
        contract.add("title", text(rng, 6))
        # Long descriptions, as procurement records have, spread value sizes.
        contract.add("description", text(rng, rng.randint(20, 400)))
        contract.add("authority", buyer_id)
        contract.add("amount", str(rng.randint(1_000, 5_000_000)))
        contract.add("currency", "MDL")
        contract.add("contractDate", some_date(rng))
        dataset.emit(contract)

        award = dataset.make("ContractAward")
        award.id = dataset.make_id("award", index)
        award.add("contract", contract.id)
        award.add("supplier", company.id)
        award.add("amount", str(rng.randint(1_000, 5_000_000)))
        award.add("date", some_date(rng))
        dataset.emit(award)


def crawl(dataset: Dataset) -> None:
    companies = int(os.environ.get("BENCH_COMPANIES", "10000"))
    people = max(1, companies // 2)
    # One unit per thousand people and one per company, so the crawl writes a
    # unit ledger of realistic size too.
    for start in range(0, people, 1000):
        dataset.run_unit(f"people-{start}", make_people, dataset, start, min(people, start + 1000))
    for index in range(companies):
        dataset.run_unit(f"company-{index}", crawl_company, dataset, index, people)


def make_people(dataset: Dataset, start: int, end: int) -> None:
    for index in range(start, end):
        make_person(dataset, index)
