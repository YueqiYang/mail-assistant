import copy
import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from preferences import preferences, validate, save_preferences, branch_stamps, next_scheduled
from schedule import due_plan, parse
from storage import write_json, read_json
from test_behavior import CONFIG, initial, engine, FakeModel, message, NOW
from literature import research, DEFAULT_KEYWORDS, PROFILE, analyze
from test_literature import newsletter, mail, ResearchModel


def personalized():
    cfg = copy.deepcopy(CONFIG)
    cfg["preferences"] = preferences(cfg)
    return cfg


def test_independent_slots_do_not_repeat_other_branches():
    cfg = personalized()
    cfg["preferences"]["schedules"]["daily_scan"]["times"] = ["10:00"]
    cfg["preferences"]["schedules"]["literature"]["times"] = ["11:00"]
    state = initial()
    state["literature"] = {"first_due_at": "2026-10-07T09:00:00+08:00"}
    at9 = due_plan(cfg, state, NOW)
    assert at9["branches"] == ["star_check"] and not at9["catchup"]
    state["background_program"] = {"branch_last_handled_slots": {"star_check": at9["slot"]}}
    at10 = due_plan(cfg, state, parse("2026-10-07T10:00:05+08:00"))
    assert at10["branches"] == ["daily_scan"] and not at10["catchup"]
    state["background_program"]["branch_last_handled_slots"]["daily_scan"] = at10["slot"]
    at11 = due_plan(cfg, state, parse("2026-10-07T11:00:05+08:00"))
    assert at11["branches"] == ["literature"] and not at11["catchup"]


def test_several_todo_slots_and_missing_literature_are_merged():
    cfg = personalized()
    cfg["preferences"]["schedules"]["star_check"]["enabled"] = False
    cfg["preferences"]["schedules"]["daily_scan"]["times"] = ["09:00", "12:00"]
    state = initial();state["literature"] = {"first_due_at": "2026-10-07T09:00:00+08:00"}
    plan = due_plan(cfg, state, parse("2026-10-07T12:05:00+08:00"))
    assert plan["catchup"] and set(plan["branches"]) == {"daily_scan", "literature"}


@pytest.mark.parametrize("frequency,days,interval,expected", [("weekdays",[0],1,[9,12]),("weekly",[4,6],1,[9,11]),("interval",[0],2,[10,12])])
def test_weekday_weekly_and_interval_days(frequency, days, interval, expected):
    cfg = personalized();s = cfg["preferences"]["schedules"]["star_check"]
    s.update(frequency=frequency, weekdays=days, interval_days=interval,times=["09:00"],effective_at="2026-10-08T15:00:00+08:00")
    slots = list(branch_stamps(cfg,"star_check",parse("2026-10-08T15:00:00+08:00"),parse("2026-10-12T12:00:00+08:00")))
    assert [t.day for t in slots] == expected


def test_reconfigured_schedule_does_not_create_past_missed_slots():
    cfg = personalized()
    for s in cfg["preferences"]["schedules"].values():s["effective_at"] = NOW.isoformat()
    assert due_plan(cfg,initial(),NOW) is None
    assert next_scheduled(cfg,NOW)=="2026-10-07T14:00:00+08:00"


def test_disabled_manual_scan_reads_no_email(tmp_path):
    obj,api = engine(tmp_path)
    obj.config["preferences"] = preferences(obj.config)
    for s in obj.config["preferences"]["schedules"].values():s["enabled"] = False
    assert obj.run(manual=True,now=NOW)["status"] == "disabled"
    assert api.reads == 0


def test_disabled_stars_do_not_add_stars_during_todo_scan(tmp_path):
    obj,api = engine(tmp_path,api=__import__("test_behavior").FakeGoogle([message()]))
    obj.config["preferences"] = preferences(obj.config)
    obj.config["preferences"]["schedules"]["star_check"]["enabled"] = False
    assert obj.run(manual=True,now=NOW)["status"] == "complete"
    assert not api.stars


def test_pending_gate_survives_schedule_change(tmp_path):
    cfg=personalized();cfg["state_file"]=str(tmp_path/'state.json');path=tmp_path/'config.json'
    state=initial();state["pending_catchup"]={"branches":["daily_scan"],"ranges":{"daily_scan":{"from":"old","to":"new"}},"status":"awaiting_confirmation"}
    write_json(cfg["state_file"],state);write_json(path,cfg)
    p=preferences(cfg);p["schedules"]["star_check"]["times"]=["08:00"]
    called=[];save_preferences(path,p,lambda new,old:called.append(new),NOW)
    assert len(called)==1
    assert read_json(cfg["state_file"])["pending_catchup"] == state["pending_catchup"]
    assert due_plan(read_json(path),state,NOW)["pending"]


def test_invalid_schedule_or_registration_failure_preserves_config(tmp_path):
    cfg=personalized();cfg["state_file"]=str(tmp_path/'state.json');path=tmp_path/'config.json'
    write_json(cfg["state_file"],initial());write_json(path,cfg)
    p=preferences(cfg);p["schedules"]["star_check"]["times"]=["25:00"]
    with pytest.raises(ValueError):save_preferences(path,p,now=NOW)
    p["schedules"]["star_check"]["times"]=["08:00"]
    def fail(*args):raise RuntimeError('registration failed')
    with pytest.raises(RuntimeError):save_preferences(path,p,fail,NOW)
    assert read_json(path)==cfg


def test_theme_only_save_does_not_register_or_reset_schedule(tmp_path):
    cfg=personalized();cfg["state_file"]=str(tmp_path/'state.json');path=tmp_path/'config.json'
    write_json(cfg["state_file"],initial());write_json(path,cfg)
    p=preferences(cfg);p["theme"]='dark'
    def fail(*args):raise AssertionError('unnecessary scheduler change')
    save_preferences(path,p,fail,NOW)
    saved=read_json(path)
    assert saved["preferences"]["theme"]=='dark'
    assert saved["preferences"]["schedules"]==cfg["preferences"]["schedules"]


def test_custom_keywords_reach_model_schema_and_invalidate_segment_cache():
    model=ResearchModel();model.config=personalized()
    data=newsletter(mail());cache={}
    analyze(model,data,cache)
    first=model.literature_calls
    model.config["preferences"]["research_keywords"]=["HPA axis"]
    original=model.ask
    def ask(instruction,payload,schema,**kwargs):
        assert 'HPA axis' in instruction
        assert schema['properties']['articles']['items']['properties']['topics']['items']['enum']==['HPA axis']
        result=original(instruction,payload,schema,**kwargs)
        for article in result['articles']:article['topics']=['HPA axis']
        return result
    model.ask=ask
    articles=analyze(model,data,cache)
    assert model.literature_calls>first and articles[0]['topics']==['HPA axis']
    assert research({})==(PROFILE,DEFAULT_KEYWORDS)


def test_disabling_pending_branch_preserves_others_and_success_cursors(tmp_path):
    cfg=personalized();cfg["state_file"]=str(tmp_path/'state.json');path=tmp_path/'config.json'
    state=initial();state["pending_catchup"]={"branches":["star_check","daily_scan"],"ranges":{"star_check":{"from":"a","to":"b"},"daily_scan":{"from":"a","to":"b"}},"status":"awaiting_confirmation"}
    write_json(cfg["state_file"],state);write_json(path,cfg)
    p=preferences(cfg);p["schedules"]["star_check"]["enabled"]=False
    save_preferences(path,p,lambda *args:None,NOW)
    result=read_json(cfg["state_file"])
    assert result["pending_catchup"]["branches"]==["daily_scan"]
    assert result["star_check"]==state["star_check"]
    assert result["catchup_decisions"][-1]["status"]=='feature_disabled'


def test_windows_install_failure_rolls_back_using_previous_config(tmp_path,monkeypatch):
    import main
    from types import SimpleNamespace
    monkeypatch.setattr(main,'RUNTIME',tmp_path)
    seen=[]
    def fake_run(command,**kwargs):
        candidate_path=Path(command[command.index('-ConfigurationFile')+1]);seen.append(read_json(candidate_path))
        return SimpleNamespace(returncode=1 if len(seen)==1 else 0)
    monkeypatch.setattr(main.subprocess,'run',fake_run)
    with pytest.raises(RuntimeError,match='已恢复原计划'):
        main.install_personal_schedule({'new':True},{'old':True})
    assert seen==[{'new':True},{'old':True}]
    assert not list(tmp_path.glob('schedule-config-*.json'))
