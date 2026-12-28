"""TypeSafe AI SystemOne adapter."""

from .classification import HttpClassifier, Scores


class Jev(HttpClassifier):
    provider = "jev"
    service = "Jev"
    key_env = "TYPESAFE_API_KEY"
    endpoint = "https://api.typesafe.ai/v1/systemone"

    @staticmethod
    def request_body(model: str, state: dict, questions: dict) -> dict:
        # Older snapshots already contain the Jev types. Keep their saved instructions.
        return {
            "model": model,
            "state": state,
            "questions": {
                "category": dict(questions["category"], type="choice"),
                "sufficient_evidence": dict(questions["sufficient_evidence"], type="noul"),
            },
        }

    @staticmethod
    def scores(answers) -> Scores:
        category = answers["category"]
        evidence = answers["sufficient_evidence"]
        if category["type"] != "choice" or evidence["type"] != "noul":
            raise ValueError("Wrong answer type")
        return Scores(
            category["choice"], category["probabilities"], category["confidence"], evidence["noul"]
        )
