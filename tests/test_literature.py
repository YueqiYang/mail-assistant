import base64
import copy
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Engine
from literature import analyze, article_keys, clean_link, feed, newsletter, process_digest, public_https, subscription_journal, resolve_journal
from schedule import due_plan, parse
from storage import read_json, write_json
from test_behavior import CONFIG, FakeGoogle, FakeModel, initial

NOW = parse("2026-10-08T09:00:05+08:00")
TITLE = "Neurosteroid dynamics in stress-responsive neural circuits"
URL = "https://www.nature.com/articles/s41593-test"


def mail(ident="n1", sender="alerts@nature.com", title=TITLE, url=URL, html=False, text=None):
    body = text if text is not None else (f"Nature Neuroscience newsletter\n{title}\n"
        "A research alert about brain neurosteroid dynamics.\n" + (url or "") + "\nUnsubscribe")
    if html:
        body = f'<h2>Nature Neuroscience</h2><h3><a href="{url}">{title}</a></h3><p>Research abstract here.</p><a href="https://example.com/unsubscribe">Unsubscribe</a>'
    return {"id": ident, "threadId": "thread" + ident, "internalDate": str(int((NOW.timestamp() - 600) * 1000)),
            "labelIds": ["INBOX"], "payload": {"mimeType": "text/html" if html else "text/plain", "headers": [
                {"name": "From", "value": sender}, {"name": "Subject", "value": "New research alerts"},
                {"name": "To", "value": CONFIG["account_email"]}],
                "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()}}}


def configured(tmp_path):
    state = initial()
    state["daily_scan"]["last_full_successful_scan_at"] = "2026-10-07T09:00:00+08:00"
    state["star_check"]["successful_scan_through"] = "2026-10-07T20:00:00+08:00"
    state["background_program"] = {"last_handled_slot": "2026-10-07T20:00:00+08:00"}
    state["literature"] = {"enabled_at": "2026-10-07T16:30:00+08:00", "first_due_at": "2026-10-08T09:00:00+08:00"}
    value = {**CONFIG, "state_file": str(tmp_path / "state.json")}
    write_json(value["state_file"], state)
    return value, state


class ResearchModel(FakeModel):
    def __init__(self, fail=False):
        super().__init__()
        self.fail = fail
        self.literature_calls = 0
    def classify_many(self, items, daily):
        self.calls.append(items)
        return {item["source"]["id"]: {"needs_reply": False, "reason": "Newsletter", "actions": []} for item in items}
    def ask(self, instruction, data, schema, purpose):
        assert purpose == "literature"
        self.literature_calls += 1
        if self.fail:
            raise RuntimeError("Test model temporarily unavailable")
        link = next((link for link in data["links"] if link["id"] != "mail_only"), data["links"][-1])
        return {"articles": [{"link_id": link["id"], "title": TITLE, "journal": "Nature Neuroscience",
            "summary": "仅据邮件标题：讨论应激相关神经环路中的神经类固醇动态。", "relevance": "与你关注的神经类固醇及应激机制直接相关。",
            "topics": ["类固醇激素与神经系统", "应激神经生物学"], "priority": 3, "basis": "邮件标题"}]}


@pytest.mark.parametrize("sender,family", [("alerts@nature.com", "Nature 系列"),
    ("newsletter@science.org", "Science 系列"), ("new@cell.com", "Cell 系列"),
    ("scholaralerts-noreply@google.com", "Google Scholar Alert")])
def test_supported_sender_families_are_recognized(sender, family):
    assert newsletter(mail(sender=sender))["family"] == family


def test_random_mail_using_science_word_is_not_a_subscription():
    assert newsletter(mail(sender="person@example.com", text="Science improves our stress research. Please reply.")) is None


def test_elsevier_other_journal_is_not_assumed_to_be_cell():
    other = mail(sender="alerts@elsevier.com", text="Brain Research newsletter\nNew findings\nhttps://www.sciencedirect.com/science/article/pii/test\nUnsubscribe")
    assert newsletter(other) is None


def test_forwarded_newsletter_recognizes_original_from():
    value = mail(sender="forwarder@university.edu", text=f"Forwarded message\nFrom: Nature Alerts <alerts@nature.com>\n{TITLE}\n{URL}")
    assert newsletter(value)["family"] == "Nature 系列"


def test_html_article_links_titles_and_unsubscribe_are_handled():
    result = newsletter(mail(html=True))
    actual = [link for link in result["links"] if link["id"] != "mail_only"]
    assert actual[0]["anchor"] == TITLE and actual[0]["url"] == URL
    assert all("unsubscribe" not in link["url"] for link in result["links"])


def test_plaintext_title_only_alert_keeps_mail_source_without_fabricated_url():
    result = newsletter(mail(url=""))
    item = analyze(ResearchModel(), result)[0]
    assert item["article_url"] == "" and item["basis"] == "邮件标题"
    assert article_keys(TITLE, "") != article_keys("Another completely different paper title", "")


def test_tracking_removal_and_scholar_redirect_use_literal_destination_only():
    assert clean_link("https://www.nature.com/articles/a?utm_source=email&article=1#ref") == "https://www.nature.com/articles/a?article=1"
    assert clean_link("https://scholar.google.com/scholar_url?url=https%3A%2F%2Fdoi.org%2F10.1000%2Ftest&utm_source=x") == "https://doi.org/10.1000/test"


@pytest.mark.parametrize("url", ["https://127.0.0.1/paper", "https://localhost/paper", "https://host.internal/paper",
                                "https://user:secret@example.com/", "javascript:alert(1)", "http://example.com/"])
def test_local_or_unsafe_links_are_not_openable(url):
    assert not public_https(url)


@pytest.mark.parametrize("override", [{"title": "A fabricated title not present in the source"}, {"link_id": "unknown"}])
def test_fabricated_title_or_link_is_rejected(override):
    model = ResearchModel()
    original = model.ask
    def ask(*args, **kwargs):
        output = original(*args, **kwargs)
        output["articles"][0].update(override)
        return output
    model.ask = ask
    with pytest.raises(ValueError):
        analyze(model, newsletter(mail()))


@pytest.mark.parametrize("journal", ["An invented journal", ""])
def test_unverified_or_missing_journal_is_not_replaced_by_source_family(journal):
    model = ResearchModel()
    original = model.ask
    def ask(*args, **kwargs):
        output = original(*args, **kwargs)
        output["articles"][0]["journal"] = journal
        return output
    model.ask = ask
    result = analyze(model, newsletter(mail()))[0]
    assert result["journal"] == ""
    assert result["title"] == TITLE and result["article_url"] == URL


@pytest.mark.parametrize("subject,family,expected", [
    ("Cell Metabolism: October 2026 (Volume 38, Issue 10)", "Cell 系列", "Cell Metabolism"),
    ("Fwd: Re: Cell Metabolism: October 2026 (Volume 38, Issue 10)", "Cell 系列", "Cell Metabolism"),
    ("Neuron Online Now E-mail Alert - October 7", "Cell 系列", "Neuron"),
    ("Nature Communications Contents: 7 October 2026", "Nature 系列", "Nature Communications"),
    ("Science Table of Contents - Issue 3", "Science 系列", "Science"),
    ("Cell Press: October 2026 (Volume 38)", "Cell 系列", ""),
    ("Nature Neuroscience Contents: October 7", "Google Scholar Alert", ""),
    ("Your research alert", "Cell 系列", ""),
])
def test_literal_single_journal_subject_without_body_label(subject, family, expected):
    source = {"subject": subject, "family": family, "body": TITLE}
    assert subscription_journal(source) == expected
    assert resolve_journal(source, "invented journal") == expected


def test_cached_source_only_card_is_enriched_without_new_model_call_or_notification(tmp_path):
    value, state = configured(tmp_path)
    source = mail(sender="alert@cell.com", text=f"{TITLE}\nhttps://www.cell.com/cell-metabolism/fulltext/test\nUnsubscribe")
    source["payload"]["headers"][1]["value"] = "Cell Metabolism: October 2026 (Volume 38, Issue 10)"
    model = ResearchModel()
    engine = Engine(value, lambda: FakeGoogle([source]), model, tmp_path / "runtime")
    assert engine.run(now=NOW, literature_manual=True)["status"] == "complete"
    saved = read_json(value["state_file"])
    paper = next(iter(saved["literature"]["articles"].values()))
    assert paper["journal"] == "Cell Metabolism"
    paper["journal"] = "Cell 系列"  # A verified old card from before the label fix.
    original_digests = copy.deepcopy(saved["literature"]["digests"])
    original_notified = paper["notified_at"]
    write_json(value["state_file"], saved)
    result = engine.run(now=NOW, literature_manual=True)
    updated = read_json(value["state_file"])
    paper = next(iter(updated["literature"]["articles"].values()))
    assert paper["journal"] == "Cell Metabolism" and paper["journal_basis"] == "订阅邮件主题"
    assert paper["notified_at"] == original_notified
    assert updated["literature"]["digests"] == original_digests
    assert model.literature_calls == 1 and not result["notices"]


def test_duplicate_paper_across_newsletters_and_repeated_scans_is_not_pushed_again(tmp_path):
    value, state = configured(tmp_path)
    model = ResearchModel()
    api = FakeGoogle([mail(), mail("n2", sender="scholaralerts-noreply@google.com", url=URL + "?utm_campaign=again")])
    engine = Engine(value, lambda: api, model, tmp_path / "runtime")
    assert engine.run(now=NOW, literature_manual=True)["status"] == "complete"
    saved = read_json(value["state_file"])
    assert len(saved["literature"]["articles"]) == 1
    assert len(saved["literature"]["digests"]) == 1
    assert saved["literature"]["digests"][0]["count"] == 1
    result = engine.run(now=NOW, literature_manual=True)
    assert not result["notices"]
    assert model.literature_calls == 2
    assert not api.stars and not api.events_written and not api.task_writes
    assert TITLE in feed(saved)["digests"][0]["papers"][0]["title"]


def test_different_dois_with_same_title_remain_distinct(tmp_path):
    value, state = configured(tmp_path)
    api = FakeGoogle([mail(url="https://doi.org/10.1000/a"), mail("n2", url="https://doi.org/10.1000/b")])
    engine = Engine(value, lambda: api, ResearchModel(), tmp_path / "runtime")
    assert engine.run(now=NOW, literature_manual=True)["status"] == "complete"
    assert len(read_json(value["state_file"])["literature"]["articles"]) == 2


def test_full_newsletter_body_is_not_saved_in_state(tmp_path):
    value, state = configured(tmp_path)
    api = FakeGoogle([mail(text=f"Nature Neuroscience newsletter\n{TITLE}\n{URL}\nPRIVATE_FULL_BODY_SENTINEL_987654\nUnsubscribe")])
    engine = Engine(value, lambda: api, ResearchModel(), tmp_path / "runtime")
    engine.run(now=NOW, literature_manual=True)
    assert "PRIVATE_FULL_BODY_SENTINEL_987654" not in Path(value["state_file"]).read_text(encoding="utf-8")


def test_no_related_papers_moves_literature_cursor_silently(tmp_path):
    value, state = configured(tmp_path)
    model = ResearchModel()
    model.ask = lambda *args, **kwargs: {"articles": []}
    api = FakeGoogle([mail()])
    engine = Engine(value, lambda: api, model, tmp_path / "runtime")
    result = engine.run(now=NOW, literature_manual=True)
    assert result["status"] == "complete" and not result["notices"]
    assert read_json(value["state_file"])["literature"]["successful_scan_through"] == NOW.isoformat()


def test_first_literature_run_is_next_morning_and_normal_2pm_does_not_run_it(tmp_path):
    value, state = configured(tmp_path)
    state["background_program"]["last_handled_slot"] = "2026-10-07T09:00:00+08:00"
    plan = due_plan(value, state, parse("2026-10-07T14:00:05+08:00"))
    assert plan["branches"] == ["star_check"]
    state["background_program"]["last_handled_slot"] = "2026-10-07T20:00:00+08:00"
    plan = due_plan(value, state, NOW)
    assert plan["branches"] == ["star_check", "daily_scan", "literature"]
    assert not plan["catchup"]


def test_missed_literature_does_not_read_mail_before_confirmation(tmp_path):
    value, state = configured(tmp_path)
    api = FakeGoogle([mail()])
    engine = Engine(value, lambda: api, ResearchModel(), tmp_path / "runtime")
    assert engine.run(now=parse("2026-10-08T09:05:00+08:00"))["status"] == "needs_confirmation"
    assert api.reads == 0
    pending = read_json(value["state_file"])["pending_catchup"]
    assert "literature" in pending["branches"]
    assert engine.run(now=NOW, literature_manual=True)["status"] == "needs_confirmation"
    assert api.reads == 0


def test_literature_model_failure_does_not_roll_back_other_branches(tmp_path):
    value, state = configured(tmp_path)
    api = FakeGoogle([mail()])
    engine = Engine(value, lambda: api, ResearchModel(fail=True), tmp_path / "runtime")
    assert engine.run(now=NOW)["status"] == "partial"
    saved = read_json(value["state_file"])
    assert saved["daily_scan"]["last_full_successful_scan_at"] == NOW.isoformat()
    assert saved["star_check"]["successful_scan_through"] == NOW.isoformat()
    assert not saved["literature"].get("successful_scan_through")
    assert saved["pending_catchup"]["branches"] == ["literature"]


def test_success_after_failure_pushes_each_paper_once(tmp_path):
    value, state = configured(tmp_path)
    model = ResearchModel(fail=True)
    api = FakeGoogle([mail()])
    engine = Engine(value, lambda: api, model, tmp_path / "runtime")
    engine.run(now=NOW, literature_manual=True)
    model.fail = False
    assert engine.run(now=NOW, approve=True)["status"] == "complete"
    saved = read_json(value["state_file"])
    assert len(saved["literature"]["digests"]) == 1
    assert saved["pending_catchup"] is None


def test_first_and_repeated_checks_cover_24_hours_even_before_feature_enable(tmp_path):
    value, state = configured(tmp_path)
    engine = Engine(value, lambda: FakeGoogle(), ResearchModel(), tmp_path / "runtime")
    engine.state = state
    now = parse("2026-10-07T17:05:00+08:00")
    assert parse(engine.ranges(["literature"], now)["literature"]["from"]) == now - timedelta(hours=24)
    state["literature"]["successful_scan_through"] = now.isoformat()
    later = now + timedelta(minutes=20)
    assert parse(engine.ranges(["literature"], later)["literature"]["from"]) == later - timedelta(hours=24)


def test_offline_gap_and_incomplete_range_are_covered_beyond_24_hours(tmp_path):
    value, state = configured(tmp_path)
    state["literature"]["successful_scan_through"] = (NOW - timedelta(days=3)).isoformat()
    engine = Engine(value, lambda: FakeGoogle(), ResearchModel(), tmp_path / "runtime")
    engine.state = state
    assert engine.ranges(["literature"], NOW)["literature"]["from"] == state["literature"]["successful_scan_through"]
    state["literature"]["unfinished_range"] = {"from": (NOW - timedelta(days=5)).isoformat(), "to": NOW.isoformat()}
    assert engine.ranges(["literature"], NOW)["literature"]["from"] == state["literature"]["unfinished_range"]["from"]


def test_scan_counts_distinguish_received_subscriptions_matches_and_new_digest(tmp_path):
    value, state = configured(tmp_path)
    api = FakeGoogle([mail(), mail("n2", sender="scholaralerts-noreply@google.com"),
        mail("other", sender="person@example.com", text="Ordinary message")])
    engine = Engine(value, lambda: api, ResearchModel(), tmp_path / "runtime")
    assert engine.run(now=NOW, literature_manual=True)["status"] == "complete"
    result = feed(read_json(value["state_file"]))
    assert (result["last_mail_count"], result["last_subscription_count"], result["last_matched_count"], result["last_new_count"]) == (3, 2, 1, 1)
    assert engine.run(now=NOW, literature_manual=True)["status"] == "complete"
    result = feed(read_json(value["state_file"]))
    assert result["last_matched_count"] == 1 and result["last_new_count"] == 0 and result["last_cached_count"] == 2


def test_history_7_days_is_explicit_and_does_not_touch_other_branches(tmp_path):
    value, state = configured(tmp_path)
    calls = []
    api = FakeGoogle([mail()])
    def received(start, end):
        calls.append((start, end)); return api.messages
    api.received = received
    engine = Engine(value, lambda: api, ResearchModel(), tmp_path / "runtime")
    assert engine.run(now=NOW, literature_manual=True, literature_lookback_days=7)["status"] == "complete"
    saved = read_json(value["state_file"])
    assert calls == [(NOW - timedelta(days=7), NOW)]
    assert saved["star_check"] == state["star_check"] and saved["daily_scan"] == state["daily_scan"]
    assert saved["literature"]["enabled_at"] == state["literature"]["enabled_at"]
    assert saved["literature"]["last_range"]["mode"] == "manual_history"
    assert not api.stars and not api.events_written and not api.task_writes


def test_history_does_not_bypass_existing_pending_catchup(tmp_path):
    value, state = configured(tmp_path)
    state["pending_catchup"] = {"status": "awaiting_confirmation", "branches": ["literature"]}
    write_json(value["state_file"], state)
    api = FakeGoogle([mail()])
    engine = Engine(value, lambda: api, ResearchModel(), tmp_path / "runtime")
    assert engine.run(now=NOW, literature_manual=True, literature_lookback_days=7)["status"] == "needs_confirmation"
    assert api.reads == 0


@pytest.mark.parametrize("days", [True, 0, 1, 30, "7"])
def test_history_range_rejects_unsupported_or_non_integer_values(tmp_path, days):
    value, state = configured(tmp_path)
    api = FakeGoogle()
    engine = Engine(value, lambda: api, ResearchModel(), tmp_path / "runtime")
    with pytest.raises(RuntimeError, match="最近 7 天"):
        engine.run(now=NOW, literature_manual=True, literature_lookback_days=days)
    assert not api.reads
