import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from literature import validate_articles, SCHEMA, TOPICS
from test_literature import mail, newsletter, ResearchModel, TITLE, URL


def article_for(source):
    return ResearchModel().ask("", {"links": source["links"]}, SCHEMA, "literature")


def test_authors_are_kept_in_source_order_and_unverified_names_are_removed():
    source = newsletter(mail(text=f"{TITLE}\nAuthors: Alice Yang; Bo Li; Carla Wu; Dan Xu; Eva Chen\nCorresponding author: Eva Chen\n{URL}"))
    output = article_for(source)
    output["articles"][0].update(authors=["Alice Yang", "Bo Li", "Carla Wu", "Dan Xu", "Eva Chen", "Invented Name"], corresponding_authors=["Eva Chen", "Other Person"])
    paper = validate_articles(output, source)[0]
    assert paper["authors"] == ["Alice Yang", "Bo Li", "Carla Wu", "Dan Xu", "Eva Chen"]
    assert paper["corresponding_authors"] == ["Eva Chen"]


def test_legacy_card_without_author_metadata_remains_valid():
    source = newsletter(mail())
    paper = validate_articles(article_for(source), source)[0]
    assert paper["authors"] == []
    assert paper["corresponding_authors"] == []


def test_other_article_author_outside_source_context_is_not_used():
    source = newsletter(mail())
    source["body"] += "\nOther article author: Someone Else"
    output = article_for(source)
    output["articles"][0].update(authors=["Someone Else"], corresponding_authors=[])
    assert validate_articles(output, source)[0]["authors"] == []


def test_scholar_byline_is_parsed_without_journal_and_with_ellipsis():
    from literature import email_author_metadata
    source = newsletter(mail(sender="scholaralerts-noreply@google.com", text=f"{TITLE}\nS Dixit, C Czernecki, I Riezman, S Innocenti... - Journal of Neuroscience, 2026\n{URL}"))
    result = email_author_metadata({"title": TITLE}, source)
    assert result["authors"] == ["S Dixit", "C Czernecki", "I Riezman", "S Innocenti"]
    assert result["authors_incomplete"]
    assert result["corresponding_authors"] == []


def test_cell_byline_and_nature_omitted_middle():
    from literature import email_author_metadata
    for line, expected, partial in [
        ("Isabella N. Grabski, Junsuk Lee, John D. Blair, Carol Dalgarno, Isabella Mascio", ["Isabella N. Grabski", "Junsuk Lee", "John D. Blair", "Carol Dalgarno", "Isabella Mascio"], False),
        ("Pangmiaomiao Zhang, Mo Guo [...] Yi-Chih Lin", ["Pangmiaomiao Zhang", "Mo Guo", "Yi-Chih Lin"], True),
    ]:
        source = newsletter(mail(text=f"{TITLE}\n{line}\n{URL}"))
        result = email_author_metadata({"title": TITLE}, source)
        assert result["authors"] == expected
        assert result["authors_incomplete"] is partial
        assert result["corresponding_authors"] == []
