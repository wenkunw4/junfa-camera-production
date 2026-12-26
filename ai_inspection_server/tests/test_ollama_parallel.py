from copy import deepcopy
import pytest
from deploy import ollama_parallel as op


def test_only_parallel_changes_and_storage_guard():
    old = dict(Id="abc", Image="sha256:example",
               Config=dict(Env=["OLLAMA_CONTEXT_LENGTH=8192"], Labels={}),
               HostConfig=dict(NetworkMode="host", Binds=["models:/root/.ollama:rw"]),
               Mounts=[dict(Destination="/root/.ollama")])
    original = deepcopy(old)
    cfg = op.prepare(old)
    assert old == original
    assert cfg["HostConfig"] == old["HostConfig"]
    assert cfg["Env"] == ["OLLAMA_CONTEXT_LENGTH=8192", "OLLAMA_NUM_PARALLEL=2"]
    old["Mounts"] = []
    with pytest.raises(RuntimeError):
        op.prepare(old)


def test_restore_disables_candidate_and_preserves_original_policy(monkeypatch):
    commands = []
    monkeypatch.setattr(op, "docker", lambda *args: commands.append(args))
    monkeypatch.setattr(op, "inspect", lambda _: dict(Name="/backup"))
    old = dict(Id="a")
    candidate = dict(Id="b", Config=dict(Labels={op.MARK:"a"}), State=dict(Running=True),
                     HostConfig=dict(RestartPolicy=dict(Name="always")), Name="/ollama")
    op.restore(old,candidate)
    assert ("update","--restart=no","b") in commands
    assert ("update","--restart=always","a") in commands
    assert commands[-1] == ("start","a")
