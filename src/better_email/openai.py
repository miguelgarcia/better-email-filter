"""OpenAI Decisions API adapter."""

import httpx

from .classification import HttpClassifier, Scores
from .domain import CATEGORIES, RemoteError


class OpenAI(HttpClassifier):
    provider = "openai"
    service = "OpenAI"
    key_env = "OPENAI_API_KEY"
    endpoint = "https://api.openai.com/v1/decisions"

    @staticmethod
    def request_body(model: str, state: dict, questions: dict) -> dict:
        category = questions["category"]
        return {
            "model": model,
            "input": [{"role": "user", "content": [{"type": "input_json", "data": state}]}],
            "questions": [
                {
                    "name": "category",
                    "type": "choice",
                    "instructions": category["instructions"],
                    "choices": [
                        {"value": name, "description": category["criteria"][name]}
                        for name in CATEGORIES
                    ],
                },
                {
                    "name": "sufficient_evidence",
                    "type": "predicate",
                    "instructions": questions["sufficient_evidence"]["instructions"],
                },
            ],
        }

    @staticmethod
    def scores(answers) -> Scores:
        if not isinstance(answers, list) or len(answers) != 2:
            raise ValueError("Expected two answers")
        by_name = {answer["name"]: answer for answer in answers}
        category = by_name["category"]
        evidence = by_name["sufficient_evidence"]
        if category["type"] != "choice" or evidence["type"] != "predicate":
            raise ValueError("Wrong answer type or refusal")
        values = category["probabilities"]
        if not isinstance(values, list) or len(values) != len(CATEGORIES):
            raise ValueError("Expected one probability per category")
        return Scores(
            category["choice"],
            {item["value"]: item["probability"] for item in values},
            category["confidence"],
            evidence["probability"],
        )

    def response_error(self, response: httpx.Response) -> RemoteError:
        # A depleted balance also returns 429. Retrying every email cannot fix it.
        if response.status_code == 429:
            try:
                code = response.json()["error"]["code"]
            except (ValueError, KeyError, TypeError):
                code = None
            if code in ("credit_balance_exhausted", "insufficient_quota"):
                return RemoteError(self.service, code, fatal=True)
        return super().response_error(response)
