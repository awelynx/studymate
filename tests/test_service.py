import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import sqlite3

import httpx
import pytest

from studymate.agent.http_service import create_app, subscribe
from studymate.agent.model import Call, CodexCliProvider, DialogueOutput, FakeProvider, ModelError, select_model
from studymate.agent.service import StudyService
from studymate.agent.service_store import ServiceStore
from studymate.agent.service_types import MemoryText, ServiceSettings, StartInput
from studymate.agent.simulate import START_MS
from studymate.agent.sources import Simulator


@dataclass
class Clock:
    now: int = START_MS

    def __call__(self):
        return self.now


def settings(**kwargs):
    return ServiceSettings(**({"personal_source": "http", "environment_source": "http", "timezone": "UTC"} | kwargs))


def step_call(tool="get_state", arguments="{}"):
    return {"action": "tool", "tool_name": tool, "arguments_json": arguments, "reply": None}


def reply(text="这是一句。还有一句！"):
    return {"action": "reply", "tool_name": None, "arguments_json": None, "reply": text}


def person(at, label, *, origin="real", source="test_person"):
    return {
        "type": "PersonSignal", "source": source, "event_id": f"{source}:{at}", "ts_ms": at,
        "data_origin": origin, "label": label, "quality": 1.0,
    }


def env(at, co2=700, *, origin="real"):
    return {
        "type": "EnvReading", "source": "test_env", "event_id": f"test_env:{at}", "ts_ms": at,
        "data_origin": origin, "status": "valid", "co2_ppm": co2, "temperature_c": 22, "humidity_pct": 42,
    }


def proposal(ref, **kwargs):
    return {
        "action": "add", "text": "我用纸笔复习", "category": "preference",
        "evidence": [ref], "sample_count": 1, **kwargs,
    }


def wire_event(frame):
    return json.loads(frame.split("data: ", 1)[1])


def test_http_endpoints_and_chat_sse_history(tmp_path):
    async def run():
        clock = Clock()
        path = tmp_path / "sm.db"
        app = create_app(path, settings=settings(), clock=clock, force_fake=True)
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with sqlite3.connect(path) as db:
                assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            started = (await client.post("/sessions/start", json={"note": "读两页"})).json()
            assert started["record_id"] == started["session_id"]
            assert (await client.get("/state")).json()["state"]["goal_ms"] == 45 * 60_000
            events = [person(clock.now, "paper_study"), person(clock.now, "paper_study"), {"source": "bad"}]
            result = (await client.post("/events/batch", json={"events": events})).json()["results"]
            assert [row["status"] for row in result] == ["accepted", "duplicate", "invalid"]
            assert (await client.post("/events", json=env(clock.now))).json()["status"] == "accepted"
            health = (await client.get("/health")).json()
            assert health["model_backend"] == "fake" and health["model_fallback_reason"] == "forced"
            assert health["sources"]["bad"] == {
                "last_received_ms": clock.now, "invalid_count": 1, "slot": None,
                "source_type": "http", "data_origin": None,
            }
            assert health["slots"]["personal"] == {"source": "http", "data_origin": "real"}
            chat = await client.post("/chat", json={"message": "现在什么状态？"})
            assert chat.status_code == 200
            turn = int(chat.headers["X-StudyMate-Turn-ID"])
            history = (await client.get("/chat/history", params={"turn_id": turn})).json()
            assert [item["kind"] for item in history] == [
                "chat_start", "chat_tool_call", "chat_tool_result", "chat_text", "chat_text", "chat_end",
            ]
            assert history[1]["data"]["name"] == "get_state"
            after = history[1]["seq"]
            resumed = await client.get(f"/chat/turns/{turn}/events", headers={"Last-Event-ID": str(after)})
            assert [wire_event(frame) for frame in resumed.text.strip().split("\n\n")] == history[2:]
            assert (await client.get("/chat/history", params={"after": history[-1]["seq"]})).json() == []
            for action in ("pause", "resume", "break", "break", "stop"):
                assert (await client.post(f"/sessions/{action}")).status_code == 200

    asyncio.run(run())


def test_general_sse_resumes_across_restart_without_reusing_ids(tmp_path):
    path = tmp_path / "sse.db"
    clock = Clock()

    async def run():
        with ServiceStore(path, clock=clock) as store:
            service = StudyService(store, settings(), FakeProvider())
            service.step(clock.now)
            first = store.events_after(0)[0]
            service.session("start", StartInput(goal_minutes=1.0))
        with ServiceStore(path, clock=clock) as store:
            service = StudyService(store, settings(), FakeProvider())
            clock.now += 61_000
            service.step(clock.now)
            subscription = subscribe(service, first.seq)
            second = wire_event(await anext(subscription))
            decision = wire_event(await anext(subscription))
            assert second["seq"] > first.seq and second["kind"] == "state"
            assert decision["seq"] > second["seq"] and decision["kind"] == "decision"
            await subscription.aclose()

    asyncio.run(run())


def test_cancel_discards_late_result_and_allows_new_turn():
    class Late(FakeProvider):
        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.first = True

        async def dialogue(self, prompt):
            if self.first:
                self.first = False
                self.entered.set()
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    await self.release.wait()
                yield Call(DialogueOutput.model_validate(step_call("start_study")), 0)
            else:
                yield Call(DialogueOutput.model_validate(reply("继续。")), 0)

    async def run():
        with ServiceStore(":memory:", clock=Clock()) as store:
            model = Late()
            service = StudyService(store, settings(), model)
            first = service.chat.start("会取消")
            job = service.chat.active_job
            await model.entered.wait()
            assert service.chat.cancel(first)
            second = service.chat.start("新消息")
            await service.chat.active_job
            model.release.set()
            await job
            assert service.session_id is None
            assert [event.kind for event in store.events_after(0, first)] == ["chat_start", "chat_cancel"]
            assert store.events_after(0, second)[-1].data["reply"] == "继续。"

    asyncio.run(run())


def test_tool_arguments_error_is_returned_and_loop_is_bounded():
    async def run():
        model = FakeProvider(dialogue=[step_call(arguments='{"unexpected":1}'), step_call()])
        with ServiceStore(":memory:", clock=Clock()) as store:
            service = StudyService(store, settings(max_tool_rounds=1), model)
            turn = service.chat.start("状态")
            await service.chat.active_job
            events = store.events_after(0, turn)
            assert events[-2].data["result"]["error"] == "invalid_tool_arguments"
            assert events[-1].data["code"] == "tool_loop_limit"
            assert sum(item.kind == "chat_tool_call" for item in events) == 1

    asyncio.run(run())


def test_compaction_retains_recent_original_turns_and_logs_replay():
    async def run():
        fake = FakeProvider(dialogue=[reply(str(i)) for i in range(4)], structured=[{"text": "早期摘要"}, {"text": "合并摘要"}])
        with ServiceStore(":memory:", clock=Clock()) as store:
            service = StudyService(store, settings(retained_turns=2), fake)
            for i in range(4):
                service.chat.start(f"消息 {i}")
                await service.chat.active_job
            cursor, summary, history = service.chat.history()
            assert cursor == 2 and summary == "合并摘要"
            assert [row["user_message"] for row in history] == ["消息 2", "消息 3"]
            assert "消息 0" not in service.chat.context(5, "假设", [])
            assert store.events_after(0, 1)[0].data["message"] == "消息 0"

    asyncio.run(run())


def test_profile_validation_audit_activation_and_context_limit():
    clock = Clock()
    with ServiceStore(":memory:", clock=clock) as store:
        service = StudyService(store, settings(max_profile_entries=2, max_profile_context_chars=400), FakeProvider())
        real = person(clock.now, "paper_study")
        simulated = env(clock.now, origin="simulated")
        service.ingest([real, simulated])
        ref = real["event_id"]
        cases = [
            ({}, None, "invalid_structure"),
            (proposal(ref, text="x" * 201), None, "text_limit"),
            (proposal(ref, evidence=[ref, ref]), None, "duplicate_evidence"),
            (proposal("missing"), None, "missing_evidence"),
            (proposal(ref), {"other"}, "unrelated_evidence"),
            (proposal(simulated["event_id"]), None, "simulated_evidence"),
            (proposal(ref, action="update", entry_id="missing"), None, "entry_unavailable"),
        ]
        profile = service.profile
        for raw, allowed, expected in cases:
            assert profile.propose(raw, "chat", allowed_evidence=allowed).reason == expected
        watching = profile.propose(proposal(ref), "chat")
        assert profile.get(watching.entry_id).status == "watching"
        active = profile.propose(proposal(ref, text="明确记住"), "user")
        assert profile.get(active.entry_id).status == "active"
        assert profile.propose(proposal(ref), "user").reason == "entry_limit"
        assert len(profile.context(None)[1]) <= 400
        assert profile.user_edit(watching.entry_id, None).status == "accepted"
        replacement = profile.propose(proposal(ref, sample_count=3), "consolidation")
        assert profile.get(replacement.entry_id).status == "active"
        rejections = [row[0] for row in store.db.execute("SELECT rejection FROM profile_proposals WHERE rejection IS NOT NULL ORDER BY seq")]
        assert rejections == [*map(lambda item: item[2], cases), "entry_limit"]


def test_frozen_version_controls_chat_and_decision_until_stop():
    clock = Clock()
    with ServiceStore(":memory:", clock=clock) as store:
        service = StudyService(store, settings(), FakeProvider())
        first = person(clock.now, "paper_study")
        service.ingest([first])
        service.step(clock.now)
        entry = service.profile.propose(proposal(first["event_id"], text="旧版本"), "user")
        started = service.session("start", StartInput(goal_minutes=0.1))
        version = service.snapshot().profile_version
        assert service.profile.user_edit(entry.entry_id, "新版本").status == "accepted"
        context = service.chat.context(1, "当前画像？", [])
        assert "旧版本" in context and "新版本" not in context
        clock.now += 7000
        service.step(clock.now)
        decision = service.decisions(started.session_id)[0]
        assert decision.snapshot["profile_version"] == version
        assert decision.snapshot["profile_entry_ids"] == [entry.entry_id]
        service.session("stop")
        assert "新版本" in service.profile.context(None)[1]
        assert service.profile.version(version=version).entries[0].text == "旧版本"


def test_delete_session_invalidates_evidence_and_rebuild_is_repeatable():
    clock = Clock()
    with ServiceStore(":memory:", clock=clock) as store:
        service = StudyService(store, settings(), FakeProvider())
        first = person(clock.now, "paper_study")
        service.ingest([first])
        service.step(clock.now)
        surviving = service.profile.propose(proposal(first["event_id"]), "user")
        started = service.session("start", StartInput(goal_minutes=10.0))
        dependent = service.profile.propose(proposal(started.session_id), "user")
        clock.now += 10_000
        service.session("stop")
        service.recalculate(started.session_id)
        service.remove_session(started.session_id)
        assert service.record(started.session_id) is None
        assert not store.evidence_exists(started.session_id)
        assert service.profile.get(dependent.entry_id).status == "retired"
        for _ in range(2):
            result = service.profile.rebuild()
            assert result.entries == 1 and result.skipped_proposals == 1
            assert service.profile.get(dependent.entry_id) is None
            assert service.profile.get(surviving.entry_id).status == "active"


@pytest.mark.parametrize("path", ["proposal", "empty", "failure", "fake", "short", "simulated"])
def test_consolidation_and_record_recomputation(path):
    async def run():
        clock = Clock()
        with ServiceStore(":memory:", clock=clock) as store:
            provider = FakeProvider()
            service = StudyService(store, settings(), provider)
            service.step(clock.now)
            origin = "simulated" if path == "simulated" else "real"
            session_id = service.session("start", StartInput(goal_minutes=0.5, data_origin=origin)).session_id
            reading = env(clock.now + 1, 860, origin=origin)
            assert service.ingest([reading])[0].status == "accepted"
            clock.now += 5000
            service.session("break")
            clock.now += 10_000
            service.session("resume")
            clock.now += 10_000 if path == "short" else 305_000
            if path in {"proposal", "empty", "simulated"}:
                items = [proposal(session_id, entry_id=None)] if path != "empty" else []
                provider.responses.append({"summary": "完成学习。", "proposals": items})
            elif path == "failure":
                provider.responses.append(ModelError("fixture_failure", elapsed_ms=23))
            service.session("stop")
            summary = await service.consolidate(session_id)
            expected = {"proposal": "model", "empty": "model", "simulated": "model", "short": "skipped"}.get(path, "template")
            assert summary.method == expected
            record = service.record(session_id)
            assert record.summary == summary
            assert record.environment.co2_mean_ppm == 860
            assert record.time.break_count == 1 and record.time.break_ms == 10_000
            assert sum(record.time.state_proportions.values()) == pytest.approx(1)
            assert record.contains_simulated_data == (path == "simulated")
            assert record.summary.contains_simulated_data == record.contains_simulated_data
            assert service.recalculate(session_id) == record
            assert service.records(date(2027, 1, 15)) == [record]
            if path == "proposal":
                assert record.profile_proposals[0].status == "accepted"
            elif path == "simulated":
                assert record.profile_proposals[0].reason == "simulated_evidence"
            else:
                assert not record.profile_proposals
            if path == "failure":
                assert summary.error == "fixture_failure" and summary.model_elapsed_ms == 23
            if path == "fake":
                assert summary.error == "fake_model"
            assert await service.consolidate(session_id) is None

    asyncio.run(run())


def test_consolidation_prompts_label_only_this_sessions_probe_answers():
    class CapturePrompt(FakeProvider):
        prompts = []

        async def structured(self, prompt, schema):
            self.prompts.append(prompt)
            return await super().structured(prompt, schema)

    async def run():
        clock = Clock()
        provider = CapturePrompt(structured=[{"summary": "完成学习。", "proposals": []}] * 3)
        with ServiceStore(":memory:", clock=clock) as store:
            service = StudyService(store, settings(), provider)

            async def complete(answers):
                session = service.session("start", StartInput(goal_minutes=.05)).session_id
                scheduled = store.db.execute(
                    "SELECT MIN(scheduled_ms) FROM probes WHERE session_id=?", (session,),
                ).fetchone()[0]
                clock.now = scheduled
                service.step(clock.now)
                row = store.db.execute(
                    "SELECT probe_id FROM probes WHERE session_id=? AND status='prompted'", (session,),
                ).fetchone()
                assert row is not None
                if answers is not None:
                    store.answer_probe(row[0], clock.now, **answers)
                clock.now += 305_000
                service.session("stop")
                await service.consolidate(session)
                return row[0]

            first = await complete(dict(activity="studying", energy="good", suitability="yes"))
            second = await complete(dict(suitability="no"))
            await complete(None)
            records = [json.loads(prompt.split("会话记录：", 1)[1].splitlines()[0]) for prompt in provider.prompts]
            assert records[0]["probes"][0]["probe_id"] == first
            assert records[0]["probes"][0]["answers"] == [
                {"question": "刚才在做或想什么？", "answer": "在学习（含纸笔或思考）"},
                {"question": "精力怎么样？", "answer": "足"},
                {"question": "刚才适合被提醒吗？", "answer": "适合"},
            ]
            assert records[1]["probes"][0]["probe_id"] == second
            assert records[1]["probes"][0]["answers"] == [{"question": "刚才适合被提醒吗？", "answer": "不适合"}]
            assert records[2]["probes"] == []
            assert first not in provider.prompts[1] and second not in provider.prompts[2]
            assert "recent_energy" not in provider.prompts[2]
            assert "自评只引用本段记录里的探针回答，按问题原文转述，不要改写它的含义；本段没有回答就写没有自评。" in provider.prompts[2]

    asyncio.run(run())


def test_service_reuses_http_and_simulated_runtime_path():
    expected = []
    for source in ("simulated", "http"):
        clock = Clock()
        samples = [
            person(START_MS, "paper_study"), person(START_MS + 10_000, "paper_study"),
            person(START_MS + 20_000, "natural_pause"), person(START_MS + 30_000, "natural_pause"),
            person(START_MS + 36_000, "natural_pause"),
        ]
        selected = settings(personal_source=source, environment_source=source)
        producer = Simulator(clock.now, samples)
        with ServiceStore(":memory:", clock=clock) as store:
            service = StudyService(store, selected, FakeProvider(), mode="live", simulator=producer)
            session_id = service.session("start", StartInput(goal_minutes=0.5)).session_id
            for elapsed in (0, 10_000, 20_000, 30_000, 36_000, 60_000):
                clock.now = START_MS + elapsed
                if source == "http":
                    events = list(producer.due(clock.now, personal=True, environment=True))
                    assert all(i.status == "accepted" for i in service.ingest(events))
                service.step(clock.now)
            rows = service.decisions(session_id)
            assert rows and any(row.actions for row in rows)
            assert not any(row.emitted for row in rows)
            assert all(row.contains_simulated_data for row in rows)
            assert all(slot.data_origin == "simulated" for slot in service.snapshot().slots.values())
            values = [(d.ts_ms, d.candidate, d.action, d.variant, d.score, d.emitted) for d in rows]
            if not expected:
                expected = values
            else:
                assert values == expected
            service.session("stop")
            assert service.recalculate(session_id).data_origin == "mixed"


def test_file_source_reads_snapshot_and_disables_person_simulator(tmp_path):
    clock = Clock()
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps({
        "source": "studymate_perception", "timestamp": datetime.fromtimestamp(clock.now / 1000, timezone.utc).isoformat(),
        "activity": "screen_study", "schema_version": 1, "online": True, "decision_ready": True,
        "transition_pending": False,
    }))
    with ServiceStore(":memory:", clock=clock) as store:
        service = StudyService(store, settings(personal_source="file", perception_file=str(path)), FakeProvider())
        service.step(clock.now)
        assert service.snapshot().state["state"] == "engaged"
        assert service.health().slots["personal"].data_origin == "real"
        assert service.ingest([person(clock.now, "paper_study")])[0].status == "invalid"
        assert store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_missing_cli_or_login_uses_offline_model(monkeypatch):
    monkeypatch.setattr("studymate.agent.model.shutil.which", lambda _: None)
    model = asyncio.run(select_model(settings()))
    assert model.backend == "fake" and model.fallback_reason == "codex_unavailable"

    async def not_logged_in(*args):
        return type("Process", (), {"returncode": 1})(), b""

    monkeypatch.setattr("studymate.agent.model.shutil.which", lambda _: "/test/codex")
    monkeypatch.setattr("studymate.agent.model.run_process", not_logged_in)
    model = asyncio.run(select_model(settings()))
    assert model.backend == "fake" and model.fallback_reason == "codex_not_logged_in"


def test_codex_adapter_isolated_workspace_output_validation_and_stderr_redaction(tmp_path, monkeypatch, caplog):
    from pathlib import Path
    from types import SimpleNamespace

    call_dirs = []

    async def run_stub(argv, cwd, data, timeout):
        call_dirs.append(cwd.parent)
        assert not list(cwd.iterdir())
        assert argv[argv.index("-C") + 1] == str(cwd)
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        assert {"--ephemeral", "--skip-git-repo-check", "--model", 'model_reasoning_effort="low"'} <= set(argv)
        assert argv[argv.index("--model") + 1] == "test-model"
        assert argv[-1] == "-" and "不要联网" in data.decode()
        schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
        assert schema["additionalProperties"] is False
        output = Path(argv[argv.index("-o") + 1])
        if b"invalid" in data:
            output.write_text('{"text":5}')
            return SimpleNamespace(returncode=0), b"unexpected output"
        if b"private-input" in data:
            return SimpleNamespace(returncode=41), b"transient failure\nprivate-input\nAuthorization: Bearer-test"
        output.write_text('{"text":"OK"}')
        return SimpleNamespace(returncode=0), b"ignored output"

    monkeypatch.setattr("studymate.agent.model.run_process", run_stub)
    provider = CodexCliProvider(str(tmp_path / "codex"), settings(model="test-model"))
    assert asyncio.run(provider.structured("test", MemoryText)).value.text == "OK"
    with pytest.raises(ModelError, match="codex_invalid_output"):
        asyncio.run(provider.structured("invalid", MemoryText))
    with pytest.raises(ModelError, match="codex_exit"):
        asyncio.run(provider.structured("private-input", MemoryText))
    assert "exit=41" in caplog.text and "transient failure" in caplog.text
    assert "private-input" not in caplog.text and "Bearer-test" not in caplog.text
    assert len(set(call_dirs)) == 3 and not any(path.exists() for path in call_dirs)


def test_codex_subprocess_timeout_and_cancellation_kill_the_process_group(tmp_path):
    import sys

    from studymate.agent.model import ProcessTimeout, run_process

    async def run():
        child = (
            "import time, pathlib, sys; time.sleep(0.65); pathlib.Path(sys.argv[1]).touch()"
        )
        parent = (
            "import pathlib, subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]); "
            "pathlib.Path(sys.argv[3]).touch(); print('started', file=sys.stderr, flush=True); "
            "subprocess.run([sys.executable, '-c', 'import time; time.sleep(10)'])"
        )
        for cancel in (False, True):
            ready = tmp_path / f"ready-{cancel}"
            leaked = tmp_path / f"leaked-{cancel}"
            job = asyncio.create_task(run_process(
                [sys.executable, "-c", parent, child, str(leaked), str(ready)],
                tmp_path, None, 2 if cancel else 0.4,
            ))
            if cancel:
                async with asyncio.timeout(1):
                    while not ready.is_file():
                        await asyncio.sleep(0.01)
                job.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await job
            else:
                with pytest.raises(ProcessTimeout) as error:
                    await job
                assert error.value.exit_code < 0 and b"started" in error.value.stderr
            await asyncio.sleep(0.7)
            assert ready.is_file() and not leaked.exists()

    asyncio.run(run())
