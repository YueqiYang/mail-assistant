"""Google's per-calendar event labels; legacy colours remain a compatible fallback."""
import re

METADATA_SCOPES = ('https://www.googleapis.com/auth/calendar.calendars.readonly',
                   'https://www.googleapis.com/auth/calendar.calendarlist.readonly')
LEGACY = [
    ('1', '#7986cb', '淡紫'), ('2', '#33b679', '鼠尾草绿'), ('3', '#8e24aa', '紫色'),
    ('4', '#e67c73', '粉色'), ('5', '#f6bf26', '黄色'), ('6', '#f4511e', '橙色'),
    ('7', '#039be5', '青色'), ('8', '#616161', '灰色'), ('9', '#3f51b5', '蓝色'),
    ('10', '#0b8043', '绿色'), ('11', '#d50000', '红色')]


def valid_hex(value):
    return isinstance(value, str) and bool(re.fullmatch(r'#[0-9a-fA-F]{6}', value))


def legacy_palette(notice=''):
    return {'mode': 'legacy', 'colors': [{'id': ident, 'color': color, 'name': name} for ident, color, name in LEGACY],
            'default_color': '#039be5', 'notice': notice}


def read_palette(api, fresh=False):
    from google_api import ApiError
    scopes = set(api.token.get('scope', '').split())
    if scopes and not (set(METADATA_SCOPES) <= scopes or 'https://www.googleapis.com/auth/calendar' in scopes or 'https://www.googleapis.com/auth/calendar.readonly' in scopes):
        return legacy_palette('完整 Google 色板需要补充日历配置读取权限，请在设置中重新连接 Google。')
    try:
        def resource(path, fields):
            cached = None if fresh else api.cached_item('calendar', path, max_age=300)
            return cached or api.call('calendar', path, params={'fields': fields})
        calendar = resource('/calendars/primary', 'id,labelProperties')
        entry = resource('/users/me/calendarList/primary', 'id,backgroundColor')
        labels = calendar.get('labelProperties', {}).get('eventLabels', [])
        colors = [{'id': item['id'], 'color': item['backgroundColor'].lower(), 'name': str(item.get('name') or 'Google 颜色')[:50]}
                  for item in labels if isinstance(item, dict) and isinstance(item.get('id'), str)
                  and re.fullmatch(r'[a-fA-F0-9-]{36}', item['id']) and valid_hex(item.get('backgroundColor'))]
        if not colors:
            return legacy_palette('Google 尚未返回颜色标签，暂用兼容色板。')
        default = entry.get('backgroundColor')
        return {'mode': 'labels', 'colors': colors[:200], 'default_color': default.lower() if valid_hex(default) else '#039be5', 'notice': ''}
    except ApiError as exc:
        return legacy_palette('完整 Google 色板需要补充日历配置读取权限，请在设置中重新连接 Google。' if exc.status == 403
                              else 'Google 色板暂未同步，保留已有颜色；请稍后刷新颜色。')


def item_color(record, palette):
    label = record.get('eventLabelId', '')
    color = next((item['color'] for item in palette['colors'] if palette['mode'] == 'labels' and item['id'] == label), None)
    if color is None:
        color = next((hex_value for ident, hex_value, _ in LEGACY if ident == record.get('colorId')), palette['default_color'])
    return {'event_label_id': label, 'color_id': record.get('colorId', ''), 'color_hex': color}
