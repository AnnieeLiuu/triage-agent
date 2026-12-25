"""Unit tests for Progressive SkillLoader."""

from pathlib import Path

import pytest
from src.skills_loader import SkillLoader


def test_list_and_load_skills():
    loader = SkillLoader(Path("skills"))
    skills = loader.list_skills()
    names = [s.name for s in skills]

    assert "triage-langfuse-trace" in names
    assert "triage-db-neon" in names
    assert "triage-eval-capture" in names

    content = loader.load_skill("triage-langfuse-trace")
    assert "PickForMe" in content
    assert "fetch_failed_traces" in content


def test_langfuse_sop_requires_card_content_check():
    """#10: a completed run can still ship a wrong card, so the SOP must compare the card with state_3 data."""
    content = SkillLoader(Path("skills")).load_skill("triage-langfuse-trace")
    assert "卡片內容核對" in content
    assert "aligned_stores" in content and "card_content" in content
    assert "get_agent_step_detail" in content
    # Payment falls back to Google acceptsCreditCards when Tabelog credit_cards is empty: not an error by itself.
    assert "acceptsCreditCards" in content
    assert "不可判為「產出正常」" in content


def test_langfuse_sop_requires_citing_measured_values():
    """#9: the conclusion step must cite tool-returned numbers and not present unshown mechanisms as facts."""
    content = SkillLoader(Path("skills")).load_skill("triage-langfuse-trace")
    assert "agent_llm_calls.latency_ms" in content
    assert "不可寫成事實" in content


def test_load_missing_skill_raises():
    loader = SkillLoader(Path("skills"))
    with pytest.raises(FileNotFoundError, match="Available skills"):
        loader.load_skill("non-existent-skill")


def test_format_index_for_prompt_is_compact():
    loader = SkillLoader(Path("skills"))
    index = loader.format_index_for_prompt()
    assert "triage-langfuse-trace" in index
    # Progressive disclosure: index should NOT dump the full SOP steps
    assert "Stage 1" not in index
