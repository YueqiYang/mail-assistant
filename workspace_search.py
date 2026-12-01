"""Read-only search over saved literature and explicit chat-requested Google data."""
from difflib import SequenceMatcher
import json
import unicodedata

from classifier import message_data
from maintenance import mail_gate
from schedule import parse, utc_now
from storage import read_json
from fast_reads import parallel_map


def bounded_search_result(result, budget=24000):
    """Bound model context by whole search hits; explicitly report omitted hits."""
    used, selected = 0, []
    for item in result['items']:
        size = len(json.dumps(item, ensure_ascii=False))
        if used + size > budget:
            result['truncated'] = True
            break
        selected.append(item)
        used += size
    result['items'] = selected
    result['returned_count'] = len(selected)
    return result


def normalized(value):
    value = unicodedata.normalize('NFKD', str(value or '')).casefold()
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in value
                            if not unicodedata.combining(c)).split())


def ranked_items(items, query):
    terms = set(normalized(query).split())
    def score(item):
        fields = [(item.get('title') or item.get('summary'), 6), (item.get('journal'), 5),
                  (' '.join(item.get('authors') or []), 5), (item.get('feed_name'), 4),
                  (item.get('notes') or item.get('description'), 2), (item.get('source'), 3),
                  (' '.join(item.get('topics') or []), 3), (item.get('relevance'), 2),
                  (item.get('summary'), 2), (item.get('doi'), 4), (item.get('abstract'), 1)]
        fields = [(normalized(text), weight) for text, weight in fields]
        total = 0
        for term in terms:
            best = 0
            for text, weight in fields:
                if term in text:
                    best = max(best, weight * 10)
                elif 4 <= len(term) <= 64 and any(abs(len(word)-len(term)) <= 2 and
                        SequenceMatcher(None, term, word).ratio() >= .8 for word in text.split()):
                    best = max(best, weight * 4)
            if not best:
                return -1
            total += best
        return total
    ranked = [(score(item), index, item) for index, item in enumerate(items)]
    return [item for points, _, item in sorted(ranked, key=lambda x: (-x[0], x[1])) if points >= 0]


def bounds(request):
    start, end = parse(request.get('start', '')), parse(request.get('end', ''))
    if any(stamp is not None and stamp.utcoffset() is None for stamp in (start, end)) or (
            start and end and end <= start):
        raise RuntimeError('搜索日期范围无效，请使用带时区的开始和结束时间。')
    if any(request.get(key) and stamp is None for key, stamp in [('start', start), ('end', end)]):
        raise RuntimeError('搜索日期格式无效。')
    return start, end


def search_saved_literature(value, request):
    start, end = bounds(request)
    state = read_json(value['state_file'])
    if state.get('account_email') and state['account_email'].casefold() != value['account_email'].casefold():
        raise RuntimeError('本地文献记录账号不匹配。')
    candidates = []
    unknown_dates = 0
    for key, paper in state.get('literature', {}).get('articles', {}).items():
        stamp = parse(paper.get('first_seen_at', ''))
        if (start or end) and not stamp:
            unknown_dates += 1
            continue
        if stamp and (start and stamp < start or end and stamp >= end):
            continue
        candidates.append({**paper, 'id': key})
    matches = ranked_items(candidates, request.get('query', ''))
    fields = ('id', 'title', 'authors', 'journal', 'summary', 'relevance', 'topics', 'article_url',
              'gmail_url', 'feed_name', 'source_family', 'first_seen_at', 'doi')
    return bounded_search_result({'kind': 'literature', 'query': request.get('query', ''), 'start': request.get('start', ''),
            'end': request.get('end', ''), 'scope': '全部已保存文献推送，按首次推送时间筛选；并非新检索订阅或论文全文',
            'matched_count': len(matches), 'searched_count': len(candidates), 'unknown_dates': unknown_dates,
            'truncated': len(matches) > 30, 'read_at': utc_now().isoformat(),
            'items': [{key: paper[key] for key in fields if key in paper} for paper in matches[:30]]})


def search_mail(value, api, request):
    mail_gate(value)
    start, end = bounds(request)
    query = request.get('query', '').strip()
    parts = ['(' + query + ')' if query else '', '-in:spam -in:trash -in:drafts']
    if start:
        parts.append('after:' + str(int(start.timestamp()) - 1))
    if end:
        parts.append('before:' + str(int(end.timestamp()) + 1))
    page = api.call('gmail', '/messages', params={'q': ' '.join(parts), 'maxResults': 20})
    items = []
    messages = parallel_map(lambda ref: api.call('gmail', '/messages/' + ref['id'], params={'format': 'full'}),
                            page.get('messages', []))
    for message in messages:
        if any(label in message.get('labelIds', []) for label in ['SPAM', 'TRASH', 'DRAFT']):
            continue
        stamp = int(message['internalDate']) / 1000
        if start and stamp < start.timestamp() or end and stamp >= end.timestamp():
            continue
        data = message_data(message)
        body = data.get('body', '')
        items.append({'id': message['id'], 'thread_id': message['threadId'],
            'title': data['headers']['subject'], 'from': data['headers']['from'], 'received_at': data['received_at'],
            'body_excerpt': body[:4000], 'body_excerpt_truncated': len(body) > 4000,
            'url': f"https://mail.google.com/mail/u/?authuser={value['account_email']}#all/{message['id']}"})
    return bounded_search_result({'kind': 'mail', 'query': query, 'start': request.get('start', ''), 'end': request.get('end', ''),
            'scope': 'Gmail 搜索匹配邮件，排除垃圾邮件、回收站和草稿；正文最多4000字符，不含附件',
            'read_at': utc_now().isoformat(), 'returned_count': len(items), 'truncated': bool(page.get('nextPageToken')),
            'items': items})
