"""Prime Intellect `verifiers v1` environment package for Mario Eval v6.0."""
from .mario_eval_env import (
    CURRICULUM_TIERS,
    MarioEvalTaskSpec,
    extract_monitor_rubric,
    load_environment,
    score_rubric,
)

mario_eval_reward_fn = score_rubric

__all__ = [
    "CURRICULUM_TIERS",
    "MarioEvalTaskSpec",
    "score_rubric",
    "mario_eval_reward_fn",
    "extract_monitor_rubric",
    "load_environment",
]
