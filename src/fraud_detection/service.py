import logging
from collections.abc import Sequence
from dataclasses import dataclass
from time import perf_counter

from fraud_detection.decision import DecisionEngine
from fraud_detection.domain import Prediction, Transaction
from fraud_detection.features import HISTORY_DAYS, HistoryProvider, calculate_features
from fraud_detection.model import ProbabilityModel

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScoringResult:
    prediction: Prediction
    feature_snapshot: dict[str, float]


class ScoringService:
    def __init__(
        self,
        history: HistoryProvider,
        model: ProbabilityModel,
        decision_engine: DecisionEngine,
    ) -> None:
        self.history = history
        self.model = model
        self.decision_engine = decision_engine

    def score(self, transaction: Transaction) -> Prediction:
        return self.score_with_features(transaction).prediction

    def score_with_features(self, transaction: Transaction) -> ScoringResult:
        started = perf_counter()
        history = self.history.prior_transactions(transaction, days=HISTORY_DAYS)
        features = self.features(transaction, history)
        probability = self.model.predict_probability(features)
        return self.finish(transaction, features, probability, started)

    @staticmethod
    def features(transaction: Transaction, history: Sequence[Transaction]) -> dict[str, float]:
        features = calculate_features(transaction, history).values
        logger.info(
            "features_generated",
            extra={
                "transaction_id": transaction.transaction_id,
                "request_id": str(transaction.request_id),
                "feature_count": len(features),
                "history_count": len(history),
            },
        )
        return features

    def finish(
        self,
        transaction: Transaction,
        features: dict[str, float],
        probability: float,
        started: float,
    ) -> ScoringResult:
        decision = self.decision_engine.decide(probability, features)
        return ScoringResult(
            prediction=Prediction(
                transaction_id=transaction.transaction_id,
                fraud_probability=probability,
                risk_score=decision.risk_score,
                decision=decision.decision,
                model_version=self.model.version,
                processing_time_ms=(perf_counter() - started) * 1000,
                rule_reasons=decision.rule_reasons,
            ),
            feature_snapshot=features,
        )
