"""Источник и первый канал сохраняются одним запросом."""

import json

import pytest
from conftest import act_as
from sqlalchemy import select

from app.api.sources import KIND_CHECK
from app.models import Job


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["digest", "commenter"])
async def test_source_creation_includes_initial_channel(anon_client, db, user, kind):
    await act_as(anon_client, db, user)
    response = await anon_client.post(
        "/api/sources/with-channel",
        json={
            "title": "Источник",
            "action_kind": kind,
            "initial_channel": {"chat_target": "@example_channel"},
        },
    )
    assert response.status_code == 201, response.text
    card = response.json()
    assert len(card["channels"]) == 1
    channel = card["channels"][0]
    assert channel["chat_target"] == "@example_channel"
    assert channel["is_active"] is (kind == "digest")
    sources = (await anon_client.get("/api/sources")).json()["sources"]
    assert sources[0]["channels"][0]["channel_id"] == channel["channel_id"]
    jobs = list(await db.scalars(select(Job).where(Job.kind == KIND_CHECK)))
    if kind == "commenter":
        assert len(jobs) == 1
        assert jobs[0].user_id == user.id
        assert (
            json.loads(jobs[0].payload_json)["monitor_public_id"] == card["public_id"]
        )
    else:
        assert jobs == []


@pytest.mark.asyncio
async def test_invalid_initial_channel_leaves_no_source(anon_client, db, user):
    await act_as(anon_client, db, user)
    response = await anon_client.post(
        "/api/sources/with-channel",
        json={"title": "Источник", "initial_channel": {"chat_target": " "}},
    )
    assert response.status_code == 400
    assert (await anon_client.get("/api/sources")).json()["sources"] == []
