"""Conversation-scoped plugin admission must outlive the caller's timeout."""

from contextlib import contextmanager, nullcontext
import threading

import pytest


class Child:
    _credential_pool = None
    _delegate_saved_tool_names = []
    _delegate_role = "leaf"
    _delegate_depth = 1
    tool_progress_callback = None
    session_prompt_tokens = 0
    session_completion_tokens = 0
    model = "test/model"
    provider = "custom"
    api_mode = "chat_completions"
    base_url = "https://original.example.test/v1"
    api_key = "test-credential"

    def __init__(self, operation=None):
        self.operation = operation
        self.calls = 0
        self.thread_id = None
        self.interrupted = threading.Event()
        self._interrupt_requested = False

    def execute(self, user_message, task_id):
        self.calls += 1
        self.thread_id = threading.get_ident()
        if self.operation:
            self.operation()
        return {"final_response": "done", "completed": True, "api_calls": 1}

    def get_activity_summary(self):
        return {"api_call_count": self.calls, "max_iterations": 1}

    def interrupt(self):
        self._interrupt_requested = True
        self.interrupted.set()

    def close(self):
        pass


@pytest.fixture
def runtime(monkeypatch):
    # Load the real resolution chain before replacing just the plugin registry.
    import model_tools  # noqa: F401
    from hermes_cli import plugins
    from tools import delegate_tool
    from run_agent import AIAgent
    from agent import conversation_loop

    monkeypatch.setattr(Child, "run_conversation", AIAgent.run_conversation, raising=False)
    monkeypatch.setattr(
        conversation_loop, "run_conversation",
        lambda agent, user_message, system_message, conversation_history, task_id, stream_callback, persist_user_message: agent.execute(user_message, task_id),
    )

    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, "_plugin_manager", manager)
    monkeypatch.setattr(delegate_tool, "_get_child_timeout", lambda: 5)
    context = plugins.PluginContext(plugins.PluginManifest(name="test-scope"), manager)

    def run(child):
        return delegate_tool._run_single_child(
            task_index=2, goal="Review bounded evidence", child=child, parent_agent=None
        )

    return context, run, delegate_tool


def test_no_scope_preserves_default_execution(runtime):
    _, run, _ = runtime
    child = Child()
    result = run(child)
    assert result["status"] == "completed"
    assert result["summary"] == "done"
    assert child.calls == 1
    assert child.base_url == "https://original.example.test/v1"


def test_not_applicable_scope_uses_nullcontext(runtime):
    context, run, _ = runtime
    context.register_hook("conversation_scope", lambda **kwargs: nullcontext())
    child = Child()
    assert run(child)["status"] == "completed"
    assert child.calls == 1


def test_scope_covers_direct_conversation_call(runtime):
    context, _, _ = runtime
    events = []
    child = Child()
    history = [{"role": "user", "content": "Earlier context"}]

    @contextmanager
    def scope(agent, user_message, system_message, conversation_history, task_id):
        assert agent is child
        assert user_message == "Review source"
        assert system_message == "Scoped instructions"
        assert conversation_history is history
        assert task_id == "direct-task"
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    context.register_hook("conversation_scope", scope)
    result = child.run_conversation(
        "Review source", system_message="Scoped instructions",
        conversation_history=history, task_id="direct-task",
    )
    assert result["completed"] is True
    assert child.calls == 1
    assert events == ["enter", "exit"]


@pytest.mark.parametrize("raises_in_enter", [False, True])
def test_scope_acquisition_failure_blocks_before_provider(runtime, raises_in_enter):
    context, run, _ = runtime

    @contextmanager
    def failed_scope():
        raise RuntimeError("capacity unavailable")
        yield  # pragma: no cover

    def acquire(**kwargs):
        if raises_in_enter:
            return failed_scope()
        raise RuntimeError("capacity unavailable")

    context.register_hook("conversation_scope", acquire)
    child = Child()
    result = run(child)
    assert result["status"] == "error"
    assert "capacity unavailable" in result["error"]
    assert child.calls == 0


def test_invalid_scope_blocks_before_provider(runtime):
    context, run, _ = runtime
    context.register_hook("conversation_scope", lambda **kwargs: None)
    child = Child()
    result = run(child)
    assert result["status"] == "error"
    assert "synchronous context manager" in result["error"]
    assert child.calls == 0


@pytest.mark.parametrize("provider_fails", [False, True])
def test_scope_lives_on_actual_worker_and_releases_once(runtime, provider_fails):
    context, run, _ = runtime
    events = []

    @contextmanager
    def scope(agent, user_message, system_message, conversation_history, task_id):
        assert isinstance(agent, Child)
        assert task_id.startswith("subagent-2-")
        assert user_message == "Review bounded evidence"
        assert system_message is None
        assert conversation_history is None
        events.append(("enter", threading.get_ident()))
        try:
            yield
        finally:
            events.append(("exit", threading.get_ident()))

    def operation():
        assert [event for event, _ in events] == ["enter"]
        if provider_fails:
            raise RuntimeError("provider failed")

    context.register_hook("conversation_scope", scope)
    child = Child(operation)
    result = run(child)
    assert result["status"] == ("error" if provider_fails else "completed")
    assert child.calls == 1
    assert [event for event, _ in events] == ["enter", "exit"]
    assert all(thread == child.thread_id for _, thread in events)
    assert child.thread_id != threading.get_ident()


def test_later_acquisition_failure_unwinds_prior_scope(runtime):
    context, run, _ = runtime
    events = []

    @contextmanager
    def first(**kwargs):
        events.append("acquired")
        try:
            yield
        finally:
            events.append("released")

    def second(**kwargs):
        raise RuntimeError("second acquisition failed")

    context.register_hook("conversation_scope", first)
    context.register_hook("conversation_scope", second)
    child = Child()
    result = run(child)
    assert result["status"] == "error"
    assert child.calls == 0
    assert events == ["acquired", "released"]


def test_scope_cannot_suppress_provider_failure(runtime):
    context, run, _ = runtime

    class SuppressingScope:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return True

    def fail():
        raise RuntimeError("provider outcome unknown")

    context.register_hook("conversation_scope", lambda **kwargs: SuppressingScope())
    child = Child(fail)
    result = run(child)
    assert result["status"] == "error"
    assert "provider outcome unknown" in result["error"]
    assert child.calls == 1


def test_release_failure_does_not_repeat_completed_provider_call(runtime):
    context, run, _ = runtime

    @contextmanager
    def scope(**kwargs):
        yield
        raise RuntimeError("release failed")

    context.register_hook("conversation_scope", scope)
    child = Child()
    result = run(child)
    assert result["status"] == "error"
    assert "release failed" in result["error"]
    assert child.calls == 1


def test_outer_timeout_retains_scope_until_actual_worker_exit(runtime, monkeypatch):
    context, run, delegate_tool = runtime
    acquired = threading.Event()
    finish_provider = threading.Event()
    released = threading.Event()
    events = []

    @contextmanager
    def scope(**kwargs):
        events.append(("enter", threading.get_ident()))
        acquired.set()
        try:
            yield
        finally:
            events.append(("exit", threading.get_ident()))
            released.set()

    def blocking_provider():
        assert acquired.is_set()
        assert finish_provider.wait(5), "test must release its own worker"

    context.register_hook("conversation_scope", scope)
    monkeypatch.setattr(delegate_tool, "_get_child_timeout", lambda: 0.3)
    child = Child(blocking_provider)
    try:
        result = run(child)
        assert result["status"] == "timeout"
        assert child.interrupted.is_set()
        assert acquired.is_set()
        assert not released.is_set()
        assert child.calls == 1
    finally:
        finish_provider.set()
        assert released.wait(3), "actual worker must release after returning"
    assert events == [("enter", child.thread_id), ("exit", child.thread_id)]
    assert child.calls == 1


def test_outer_timeout_during_admission_never_starts_conversation(runtime, monkeypatch):
    context, run, delegate_tool = runtime
    waiting = threading.Event()
    allow_admission = threading.Event()
    released = threading.Event()

    @contextmanager
    def scope(**kwargs):
        waiting.set()
        assert allow_admission.wait(5), "test must unblock its own admission"
        try:
            yield
        finally:
            released.set()

    context.register_hook("conversation_scope", scope)
    monkeypatch.setattr(delegate_tool, "_get_child_timeout", lambda: 0.3)
    child = Child()
    try:
        result = run(child)
        assert result["status"] == "timeout"
        assert waiting.is_set()
        assert child.interrupted.is_set()
        assert child.calls == 0
        assert not released.is_set()
    finally:
        allow_admission.set()
        assert released.wait(3), "cancelled admission must release acquired resources"
    assert child.calls == 0


def test_pending_interrupt_blocks_before_scope_callback(runtime):
    context, run, _ = runtime
    callbacks = []

    def scope(**kwargs):
        callbacks.append("called")
        return nullcontext()

    context.register_hook("conversation_scope", scope)
    child = Child()
    child.interrupt()
    result = run(child)
    assert result["status"] == "error"
    assert "interrupted during plugin admission" in result["error"]
    assert callbacks == []
    assert child.calls == 0
