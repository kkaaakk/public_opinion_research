"""Business rules for assigning evidence gaps within the research limit."""
from test_python_workflow import config, gap, initial

from open_deep_research.configuration import Configuration
from open_deep_research.state import ResearchReview
from open_deep_research.workflow.research import effective_followup_tasks


def test_unresolved_gap_is_redispatched_until_completed_or_round_limit():
    state = initial()
    task = gap("timeline")
    review = ResearchReview(research_complete=False, next_tasks=[task, task])
    options = Configuration.from_runnable_config(config(max_research_rounds=3))
    state["workflow"]["round"] = 2
    assert effective_followup_tasks(state, review, options) == [task]
    state["workflow"]["completed_tasks"] = [task]
    assert effective_followup_tasks(state, review, options) == []
    state["workflow"]["completed_tasks"] = []
    state["workflow"]["round"] = 3
    assert effective_followup_tasks(state, review, options) == []
