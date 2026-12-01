import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import base64
import io
import pytest
from PIL import Image
from chat_attachments import prepare


def upload(name, raw):
    return {"name": name, "data": base64.b64encode(raw).decode()}


def test_document_and_image_are_available_to_model(tmp_path):
    buf = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buf, format="PNG")
    docs, images = prepare([upload("note.txt", b"Meeting on Monday"), upload("photo.png", buf.getvalue())], tmp_path)
    assert docs[0]["text"] == "Meeting on Monday"
    assert docs[1]["type"] == "image"
    assert len(images) == 1
    assert Image.open(images[0]).size == (10, 10)


@pytest.mark.parametrize("files", [[upload("bad.png", b"invalid")], [{"name":"x.txt","data":"!!!"}], [upload("empty.txt", b"")]])
def test_invalid_files_are_not_silently_ignored(tmp_path, files):
    with pytest.raises(Exception):
        prepare(files, tmp_path)


def test_attachment_count_is_bounded(tmp_path):
    with pytest.raises(ValueError):
        prepare([upload("x.txt", b"x")]*6, tmp_path)
