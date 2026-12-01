"""Efficiency changes must preserve source verification and resumable writes."""
import copy
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from classifier import Classifier
from engine import Engine
from literature import PROFILE, TOPICS, analyze, compact_payload, fingerprint, newsletter, newsletter_parts, validate_articles
from storage import read_json
from test_behavior import FakeGoogle
from test_literature import TITLE, NOW, URL, ResearchModel, configured, mail
from test_workspace import model as cached_model


def article(link_id, title=TITLE):
    return {"link_id": link_id, "title": title, "journal": "Nature Neuroscience", "summary": "仅据邮件标题整理。",
            "relevance": "激素动态与神经系统相关。", "topics": [TOPICS[0]], "priority": 3, "basis": "邮件标题"}


def test_opaque_urls_stay_local_and_context_offsets_preserve_paper_text():
    opaque = "https://delivery.example.com/" + "abc123" * 10000
    source = newsletter(mail(html=True, url=opaque))
    before = copy.deepcopy(source)
    old_payload, _ = newsletter_parts(source, compact=False)[0]
    payload, validation = newsletter_parts(source)[0]
    assert len(json.dumps(payload)) < len(json.dumps(old_payload)) / 20
    assert opaque not in json.dumps(payload)
    link = next(link for link in payload["links"] if link["id"] != "mail_only")
    left, right = link["context_range"]
    assert TITLE in payload["body"][left:right]
    assert validate_articles({"articles": [article(link["id"])]}, validation)[0]["article_url"] == opaque
    assert source == before


def test_plaintext_urls_are_shortened_without_losing_abstract_or_punctuation():
    tracking = URL + "?opaque=" + "xyz987" * 7000
    source = newsletter(mail(url=tracking, text=f"{TITLE}\n{tracking}\nAbstract: estrogen controls neural circuits.\nTAIL_SENTINEL"))
    payload, validation = newsletter_parts(source)[0]
    assert tracking not in json.dumps(payload)
    assert TITLE in payload["body"] and "Abstract: estrogen controls neural circuits." in payload["body"]
    assert "TAIL_SENTINEL" in payload["body"]
    links = [link for link in payload["links"] if link["id"] != "mail_only"]
    assert "[链接 " + links[0]["id"] + "]" in payload["body"]
    assert validate_articles({"articles": [article(links[0]["id"])]}, validation)[0]["article_url"] == tracking
    # References whose boundary falls inside a URL expand to the whole replacement, not a broken offset.
    packed = compact_payload({"body": "a " + tracking + " b", "links": [
        {"id": "x", "url": tracking, "anchor": TITLE, "context_range": [4, 10]}]})
    start, end = packed["links"][0]["context_range"]
    assert packed["body"][start:end] == "[链接 x]"


def test_direct_paper_routing_hints_remain_distinct_from_share_and_tracking_links():
    payload = compact_payload({"body": TITLE, "links": [
        {"id": "paper", "url": URL + "?opaque=" + "x" * 3000, "anchor": TITLE},
        {"id": "share", "url": "https://share.example.com/share?url=" + URL, "anchor": "Share"},
        {"id": "tracking", "url": "https://delivery.example.com/click/" + "x" * 3000, "anchor": TITLE}]})
    assert payload["links"][0]["host"] == "www.nature.com"
    assert payload["links"][0]["path_hint"].startswith("/articles/")
    assert payload["links"][1]["path_hint"] == "/share"
    assert payload["links"][2]["path_hint"] == "/click/[编号]"
    assert "x" * 100 not in json.dumps(payload)


def test_upgrade_reuses_verified_legacy_segment_and_compacts_only_pending_segments():
    source = newsletter(mail(text=TITLE + "\n" + URL + "\n" + "x" * 550000))
    legacy = newsletter_parts(source, compact=False)
    stamp = fingerprint({"version": 1, "profile": PROFILE, "payload": legacy[0][0]})
    cache = {stamp: validate_articles({"articles": [article("mail_only")]}, legacy[0][1])}
    calls = []
    class Judge:
        def ask(self, instruction, data, schema, purpose):
            calls.append(data["segment"]["from"])
            assert all("url" not in link for link in data["links"])
            return {"articles": []}
    result = analyze(Judge(), source, cache)
    assert calls == [part[0]["segment"]["from"] for part in legacy[1:]]
    assert result[0]["title"] == TITLE and result[0]["article_url"] == ""


def test_two_mail_workers_commit_only_on_main_thread_and_deduplicate_papers(tmp_path):
    value, _ = configured(tmp_path)
    barrier = threading.Barrier(2)
    main_thread = threading.get_ident()
    class Judge(ResearchModel):
        def ask(self, *args, **kwargs):
            assert threading.get_ident() != main_thread
            barrier.wait(timeout=3)
            return super().ask(*args, **kwargs)
    judge = Judge()
    obj = Engine(value, lambda: FakeGoogle([mail(), mail("n2")]), judge, tmp_path / "runtime")
    original_save = obj.save
    writes = []
    def save():
        writes.append(threading.get_ident())
        assert threading.get_ident() == main_thread
        original_save()
    obj.save = save
    assert obj.run(now=NOW, literature_manual=True)["status"] == "complete"
    saved = read_json(value["state_file"])["literature"]
    assert writes and len(saved["decisions"]) == 2 and len(saved["articles"]) == 1
    assert len(saved["digests"]) == 1
    assert all(record["analysis_seconds"] >= 0 for record in saved["decisions"].values())


def test_failed_parallel_job_preserves_other_result_stops_new_work_and_resumes(tmp_path):
    value, _ = configured(tmp_path)
    barrier, failure_handled = threading.Barrier(4), threading.Event()
    calls = []
    class Judge(ResearchModel):
        fail = True
        def ask(self, instruction, data, schema, purpose):
            calls.append(data["message_id"])
            if self.fail:
                barrier.wait(timeout=3)
                if data["message_id"] == "bad":
                    raise RuntimeError("Test parallel interruption")
                assert failure_handled.wait(timeout=3)
            link = next(link for link in data["links"] if link["id"] != "mail_only")
            return {"articles": [article(link["id"])]}
    judge = Judge()
    judge.fail = True
    obj = Engine(value, lambda: FakeGoogle([mail("bad"), mail("good"), mail("good2"), mail("good3"), mail("later")]), judge, tmp_path / "runtime")
    obj.progress = lambda text: failure_handled.set() if "遇到问题" in text else None
    assert obj.run(now=NOW, literature_manual=True)["status"] == "partial"
    state = read_json(value["state_file"])
    assert set(state["literature"]["decisions"]) == {"good", "good2", "good3"}
    assert state["literature"]["failure"]["message_id"] == "bad"
    assert not state["literature"].get("successful_scan_through") and "later" not in calls
    assert state["pending_catchup"]["branches"] == ["literature"]
    judge.fail = False
    assert obj.run(now=NOW, approve=True)["status"] == "complete"
    assert calls.count("good") == 1
    assert len(read_json(value["state_file"])["literature"]["digests"]) == 1


def test_repeated_source_id_is_not_submitted_twice_in_parallel(tmp_path):
    value, _ = configured(tmp_path)
    judge = ResearchModel()
    obj = Engine(value, lambda: FakeGoogle([mail(), mail()]), judge, tmp_path / "runtime")
    assert obj.run(now=NOW, literature_manual=True)["status"] == "complete"
    assert judge.literature_calls == 1


def test_model_login_check_is_shared_and_failure_invalidates_it(tmp_path, monkeypatch):
    import classifier
    obj = cached_model(tmp_path)
    obj.config = {**obj.config, "codex_executable": "test-cli.exe"}
    obj.logged_in = lambda: checks.append(True) or True
    checks, outcomes = [], iter([0, 0, 1, 0])
    def run(args, **kwargs):
        status = next(outcomes)
        Path(args[args.index("--output-last-message") + 1]).write_text('{"articles":[]}')
        return SimpleNamespace(returncode=status, stdout=b'')
    monkeypatch.setattr(classifier.subprocess, "run", run)
    for _ in range(2):
        Classifier.ask(obj, "Test", {}, {"type": "object"}, "literature")
    assert len(checks) == 1
    with pytest.raises(RuntimeError):
        Classifier.ask(obj, "Test", {}, {"type": "object"}, "literature")
    Classifier.ask(obj, "Test", {}, {"type": "object"}, "literature")
    assert len(checks) == 2
    entries = [json.loads(line) for line in (obj.runtime / 'usage.jsonl').read_text().splitlines()]
    assert all(entry["model_seconds"] >= 0 and entry["input_chars"] > 0 for entry in entries)
    assert all("prompt" not in entry for entry in entries)
