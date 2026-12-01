"""Shared desktop interface catalog; never translate mail or model output."""
import json
import re
from pathlib import Path

CATALOG = json.loads((Path(__file__).resolve().parent / 'web/i18n-en.json').read_text(encoding='utf-8'))
PATTERN = re.compile('|'.join(re.escape(k) for k in sorted(CATALOG, key=len, reverse=True) if len(k) > 1))

def text(value, language='zh'):
    if language != 'en':
        return value
    if value in CATALOG:
        return CATALOG[value]
    result = PATTERN.sub(lambda match: CATALOG[match.group()], value)
    result = re.sub(r'(\d+)\s*([封条次篇分秒天年月])', lambda match: match[1] + CATALOG.get(match[2], match[2]), result)
    return re.sub(r'[ \t]+', ' ', result.translate(str.maketrans({'。': '.', '，': ',', '：': ':', '；': ';'})))
