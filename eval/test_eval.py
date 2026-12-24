import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "backend"))
from aegisops.detector import ACTIONS, SERVICES


def test_dataset():
    cases = json.loads((HERE / "golden_dataset.json").read_text())
    assert len(cases) == len({c["case_id"] for c in cases}) == 24
    assert Counter(c["category"] for c in cases) == dict.fromkeys(ACTIONS, 6)
    books = set(
        re.findall(r"\('([^']+)','runbook',", (ROOT / "db/init.sql").read_text())
    )
    ids = set()
    for c in cases:
        assert (
            c["service_name"] in SERVICES
            and c["expected_root_cause_service"] in SERVICES
        )
        assert c["metrics_snapshot"] and isinstance(c["change_events"], list)
        assert c["expected_action_type"] in ACTIONS[c["category"]]
        assert c["expected_runbook_doc_id"] in books
        logs = [row["log_id"] for row in c["logs"]]
        assert all(logs) and len(set(logs)) == len(logs) and ids.isdisjoint(logs)
        ids.update(logs)
        assert c["expected_evidence_ids"] and set(c["expected_evidence_ids"]) <= set(
            logs
        )


def run(mode, path):
    script = HERE / "run_eval.py"
    if mode == "live":
        # Resolve Settings.env_file against an isolated root with no developer secrets.
        script = path / "eval/run_eval.py"
        script.parent.mkdir()
        shutil.copyfile(HERE / "run_eval.py", script)
        package = path / "backend/aegisops"
        package.mkdir(parents=True)
        for name in (
            "__init__",
            "config",
            "db",
            "detector",
            "graph",
            "rag",
            "llm_router",
        ):
            shutil.copyfile(
                ROOT / "backend/aegisops" / f"{name}.py", package / f"{name}.py"
            )
    return subprocess.run(
        check=False,
        args=[
            sys.executable,
            str(script),
            "--mode",
            mode,
            "--output-dir",
            str(path),
        ],
        cwd=path,
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ["PATH"],
            "LLM_BASE_URL": "http://127.0.0.1:1",
        },
    )


def test_no_key(tmp_path):
    p = run("live", tmp_path)
    assert p.returncode != 0 and "LLM_API_KEY" in p.stderr
    assert not list(tmp_path.glob("live.*"))


def test_offline(tmp_path):
    p = run("offline", tmp_path)
    assert p.returncode == 0, p.stderr
    marker = "MODE: OFFLINE_DRY_RUN (deterministic stub, not live LLM metrics)"
    assert (tmp_path / "offline.md").read_text().startswith(marker)
    report = json.loads((tmp_path / "offline.json").read_text())
    assert report["mode"] == marker
    rows = report["cases"]
    assert len(rows) == 24
    for arm in ("vector", "hybrid"):
        for k in (1, 3):
            hits = sum(r["expected_runbook_doc_id"] in r[arm][:k] for r in rows)
            assert report["retrieval"][arm][f"top_{k}"] == hits / 24
    for arm in ("single", "multi"):
        stats = report["diagnosis"][arm]
        assert (
            stats["accuracy"]
            == sum(
                r[arm]["prediction"] == r["expected_root_cause_service"] for r in rows
            )
            / 24
        )
        assert stats["unsupported"] > 0
        assert stats["block_rate"] == int(arm == "multi")
    for arm in ("strong", "routed"):
        calls = [call for row in rows for call in row[arm]]
        assert len(calls) == 72
        assert (
            report["routing"][arm]["avg_ms"] == sum(c["latency_ms"] for c in calls) / 24
        )
        assert report["routing"][arm]["usd"] == round(
            sum(
                (c["prompt_tokens"] + 2 * c["completion_tokens"])
                * (5 if c["model_name"] == "stub-strong" else 1)
                for c in calls
            )
            / 1e6,
            8,
        )
    assert report["routing"]["strong"]["usd"] > report["routing"]["routed"]["usd"]


def test_live_bad_choices(monkeypatch, tmp_path, capsys):
    import httpx
    import pytest
    import run_eval
    from pydantic import SecretStr

    cfg = run_eval.Settings.model_construct(
        llm_base_url="https://test.invalid", llm_api_key=SecretStr("fixture")
    )
    monkeypatch.setattr(run_eval, "Settings", lambda: cfg)
    monkeypatch.setattr(
        sys, "argv", ["run_eval", "--mode", "live", "--output-dir", str(tmp_path)]
    )
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *a, **kw: httpx.Response(
            200,
            request=httpx.Request("POST", "https://test.invalid"),
            json={"choices": []},
        ),
    )
    with pytest.raises(SystemExit) as exc:
        run_eval.main()
    assert exc.value.code == 2
    assert "live evaluation failed" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_live_cost_reports(monkeypatch, tmp_path):
    import httpx
    import run_eval
    from pydantic import SecretStr

    cfg = run_eval.Settings.model_construct(
        llm_base_url="https://test.invalid",
        llm_api_key=SecretStr("fixture"),
        fast_model="gpt-4o-mini-2024-07-18",
        strong_model="gpt-4o",
    )
    monkeypatch.setattr(run_eval, "Settings", lambda: cfg)
    monkeypatch.setattr(
        sys, "argv", ["run_eval", "--mode", "live", "--output-dir", str(tmp_path)]
    )
    usage = {"prompt_tokens": 100, "completion_tokens": 25}

    def post(self, url, **kwargs):
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "choices": [{"message": {"content": '{"severity":"P1","claims":[]}'}}],
                "usage": usage,
            },
        )

    monkeypatch.setattr(httpx.Client, "post", post)

    def costs():
        run_eval.main()
        routing = json.loads((tmp_path / "live.json").read_text())["routing"]
        return routing["strong"]["usd"], routing["routed"]["usd"]

    # 24 cases, each with three strong calls or two fast and one strong.
    assert costs() == (0.036, 0.01344)
    cfg.fast_input_price, cfg.fast_output_price = 1, 2
    assert costs() == (0.036, 0.0192)
    cfg.fast_input_price = 0
    cfg.fast_model = "unknown"
    assert costs() == (0.036, None)
    cfg.fast_model = "gpt-4o-mini"
    usage = None
    assert costs() == (None, None)
    assert (tmp_path / "live.md").read_text().count("USD N/A") == 2


def test_live_environment_proxy(monkeypatch, tmp_path):
    import httpx
    import run_eval
    from pydantic import SecretStr

    cfg = run_eval.Settings.model_construct(
        llm_base_url="https://example.invalid", llm_api_key=SecretStr("fixture")
    )
    monkeypatch.setattr(run_eval, "Settings", lambda: cfg)
    monkeypatch.setattr(sys, "argv", ["eval", "--mode", "live", "--output-dir", str(tmp_path)])
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9901")
    for key in ("https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    seen = []

    def inspect(settings, http):
        seen.append(http._transport_for_url(httpx.URL(settings.llm_base_url)) is not http._transport)
        return run_eval.Stub()

    monkeypatch.setattr(run_eval, "OpenAIClient", inspect)
    run_eval.main()
    assert seen == [True]
