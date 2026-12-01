"""Validate chat uploads and keep model image files temporary."""
import base64
from pathlib import Path
from classifier import attachment_text


def prepare(items, folder):
    if not isinstance(items, list) or len(items) > 5:
        raise ValueError("每次最多添加 5 个附件。")
    documents, images = [], []
    total = 0
    for index, item in enumerate(items):
        name = Path(str(item.get("name", "附件"))).name[:160]
        try:
            raw = base64.b64decode(item.get("data", ""), validate=True)
        except Exception:
            raise ValueError("附件内容无效，请重新选择。") from None
        total += len(raw)
        if total > 15 * 1024 * 1024:
            raise ValueError("附件总大小不能超过 15 MB。")
        suffix = Path(name).suffix.lower()
        if suffix in (".png", ".jpg", ".jpeg", ".webp"):
            from PIL import Image
            import io
            with Image.open(io.BytesIO(raw)) as picture:
                if picture.width * picture.height > 25000000:
                    raise ValueError("图片尺寸过大。")
                picture.verify()
            path = Path(folder) / (str(index) + suffix)
            path.write_bytes(raw)
            images.append(str(path))
            documents.append({"name": name, "type": "image"})
        else:
            text = attachment_text(raw, name)
            if not text.strip():
                raise ValueError(name + " 未提取到文字；扫描版文档请改传图片。")
            if len(text) > 100000:
                raise ValueError(name + " 内容过长，请拆分后上传。")
            documents.append({"name": name, "text": text})
    return documents, images
