"""The escalated and agentic capability block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

Deep Research, Council, agent tasks, skills and study groups (§12–§16.5). Its runs are the longest
work in the product, served by their own pool of the long-running worker (§24.1), and the one
model-visible tool the product declares is its research search.
"""

from __future__ import annotations

from typing import Final

from eulen.accounts.metering import Action
from eulen.accounts.pricing.vendors import Vendor
from eulen.agent.jobs import run_council, run_deep_research
from eulen.agent.recovery import ensure_agent_schedules, sweep_agent_runs
from eulen.agent.research_tools import SEARCH_TOOL_DEFINITION
from eulen.agent.router import internal_router, router
from eulen.agent.tasks import run_scheduled_task
from eulen.blocks import BlockManifest, JobQueue, QueuedJob

MANIFEST: Final = BlockManifest(
    name="agent",
    routes=(router,),
    internal_routes=(internal_router,),
    jobs=(
        QueuedJob(run_deep_research, JobQueue.LONG_RUNNING_AGENT),
        QueuedJob(run_council, JobQueue.LONG_RUNNING_AGENT),
        QueuedJob(run_scheduled_task, JobQueue.SCHEDULED),
        QueuedJob(sweep_agent_runs, JobQueue.SCHEDULED),
    ),
    # The agent-run recovery sweep, due immediately: a restart after an incident finds the Deep
    # Research runs and Council sessions the incident orphaned before their students notice them.
    schedules=(ensure_agent_schedules,),
    settings=frozenset(
        {
            "agent_context_max_messages",
            "agent_run_heartbeat_seconds",
            "agent_run_lease_seconds",
            "agent_run_redispatch_seconds",
            "agent_tasks_max_per_user",
            "council_panelist_count",
            "deep_research_batch_ceiling",
            "deep_research_plus_run_cap_per_5d",
            "deep_research_pro_run_cap_per_5d",
            "deep_research_output_character_budget",
            "deep_research_query_budget",
            "deep_research_search_result_budget",
            "deep_research_stop_min_batches",
            "deep_research_stop_min_sources",
            "deep_research_stop_min_sources_ar",
            "deep_research_stop_semantic",
            "deep_research_stop_threshold",
            "deep_research_stop_threshold_ar",
            "deep_research_stop_weight_consistency",
            "deep_research_stop_weight_coverage",
            "deep_research_stop_weight_saturation",
            "deep_research_tool_call_ceiling",
            "monitoring_max_consecutive_failures",
            "scheduled_task_dormant_recheck_minutes",
            "skill_body_max_characters",
            "skill_list_max_entries",
            # The skill-review surface's own operator secret, read by `agent.router`'s
            # signed-request dependency (§15.4, §4.3 B9).
            "skill_review_api_secret",
            "study_group_invite_ttl_hours",
            "study_group_max_members",
            "study_group_max_owned",
            "tool_call_timeout_seconds",
        }
    ),
    tools=(SEARCH_TOOL_DEFINITION,),
    prompts=(
        "eulen/agent/council.py",
        "eulen/agent/deep_research.py",
        "eulen/agent/research_tools.py",
        "eulen/agent/skills.py",
        "eulen/agent/tasks.py",
        "eulen/agent/toolloop.py",
    ),
    actions=frozenset({Action.COUNCIL_DELIBERATION, Action.DEEP_RESEARCH, Action.AGENT_TASK}),
    # An agent task's monitoring check reads its pages through Firecrawl (§14).
    vendors=frozenset({Vendor.FIRECRAWL}),
    # Imported: the turn machinery and its streams, retrieval and fetching. Handed in:
    # workspace's card sets, which an agent task builds (D3).
    needs=frozenset({"chat", "knowledge", "workspace"}),
)
