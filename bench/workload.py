"""The benchmark workload: 200 short prompts with checkable answers, built deterministically.

Four categories of 50: classification, extraction, short factual, format. No prompt contains
PII, so redaction never changes a prompt or an expected answer.
"""

import random
import re
from dataclasses import dataclass

CATEGORIES = ("classification", "extraction", "factual", "format")


@dataclass(frozen=True)
class Task:
    id: str
    category: str
    prompt: str
    expected: str


_POSITIVE = ["works perfectly and arrived early", "is the best purchase I made this year",
             "exceeded every expectation", "is fantastic value for the money",
             "made my mornings so much easier"]
_NEGATIVE = ["broke after two days", "is a complete waste of money",
             "stopped working and support never replied", "arrived scratched and late",
             "is the worst product I have owned"]
_NEUTRAL = ["arrived on Tuesday", "comes in a blue box", "is the same size as the old one",
            "was delivered by the usual courier", "has a two year warranty"]
_PRODUCTS = ["kettle", "desk lamp", "backpack", "keyboard", "water bottle",
             "phone case", "toaster", "monitor stand", "notebook", "umbrella"]

_CAPITALS = {
    "France": "Paris", "Japan": "Tokyo", "Italy": "Rome", "Spain": "Madrid",
    "Germany": "Berlin", "Canada": "Ottawa", "Egypt": "Cairo", "Kenya": "Nairobi",
    "Peru": "Lima", "Norway": "Oslo", "Sweden": "Stockholm", "Greece": "Athens",
    "Portugal": "Lisbon", "Austria": "Vienna", "Ireland": "Dublin", "Poland": "Warsaw",
    "Chile": "Santiago", "Thailand": "Bangkok", "Vietnam": "Hanoi", "Argentina": "Buenos Aires",
    "Finland": "Helsinki", "Denmark": "Copenhagen", "Hungary": "Budapest", "Cuba": "Havana",
    "Mexico": "Mexico City",
}
_CITIES = ["Leeds", "Porto", "Lyon", "Graz", "Bergen", "Turin", "Ghent", "Malmo", "Cork", "Bonn"]
_WORDS = ["gateway", "budget", "router", "replay", "trace", "policy", "signal", "harbor",
          "pencil", "garden", "window", "rocket", "planet", "silver", "forest", "candle",
          "marble", "violet", "copper", "lantern", "meadow", "falcon", "anchor", "ribbon",
          "summit"]


def _classification(rng: random.Random) -> list[Task]:
    tasks = []
    labelled = [(p, "positive") for p in _POSITIVE] + [(p, "negative") for p in _NEGATIVE] + [
        (p, "neutral") for p in _NEUTRAL]
    for i in range(50):
        phrase, label = labelled[i % len(labelled)]
        product = _PRODUCTS[(i * 7 + rng.randrange(10)) % len(_PRODUCTS)]
        prompt = ("Classify the sentiment of this review as positive, negative or neutral. "
                  f"Reply with one word.\nReview: The {product} {phrase}.")
        tasks.append(Task(f"cls-{i:03d}", "classification", prompt, label))
    return tasks


def _extraction(rng: random.Random) -> list[Task]:
    tasks = []
    for i in range(50):
        order = f"AG-{rng.randrange(10_000, 99_999)}"
        city = _CITIES[i % len(_CITIES)]
        if i % 2:
            prompt = ("Extract the order number from this message. Reply with the order "
                      f"number only.\nMessage: Hello, order {order} to {city} has not arrived.")
            tasks.append(Task(f"ext-{i:03d}", "extraction", prompt, order))
        else:
            prompt = ("Extract the destination city from this message. Reply with the city "
                      f"only.\nMessage: Please reroute order {order} to {city} by Friday.")
            tasks.append(Task(f"ext-{i:03d}", "extraction", prompt, city))
    return tasks


def _factual(rng: random.Random) -> list[Task]:
    tasks = [Task(f"fac-{i:03d}", "factual",
                  f"What is the capital of {country}? Reply with the city name only.", city)
             for i, (country, city) in enumerate(_CAPITALS.items())]
    for i in range(25, 50):
        a, b = rng.randrange(12, 99), rng.randrange(3, 19)
        tasks.append(Task(f"fac-{i:03d}", "factual",
                          f"Calculate {a} times {b}. Reply with the number only.", str(a * b)))
    return tasks


def _format(rng: random.Random) -> list[Task]:
    tasks = [Task(f"fmt-{i:03d}", "format",
                  f"Write the word '{word}' in uppercase. Reply with that word only.",
                  word.upper())
             for i, word in enumerate(_WORDS)]
    shuffled = _WORDS[:]
    rng.shuffle(shuffled)
    tasks += [Task(f"fmt-{i + 25:03d}", "format",
                   f"Reverse the letters of the word '{word}'. Reply with the result only.",
                   word[::-1])
              for i, word in enumerate(shuffled)]
    return tasks


def build_workload(seed: int = 7) -> list[Task]:
    rng = random.Random(seed)  # noqa: S311  reproducible test data, not security
    return _classification(rng) + _extraction(rng) + _factual(rng) + _format(rng)


def normalize(text: str) -> str:
    text = text.strip().lower()
    text = re.sub(r"\s+", " ", text)
    return text.strip(" .!?\"'`*")


def is_correct(answer: str, expected: str) -> bool:
    """Exact after normalization, or the answer's first line equals the expected value."""
    want = normalize(expected)
    lines = answer.strip().splitlines()
    return normalize(answer) == want or bool(lines) and normalize(lines[0]) == want
