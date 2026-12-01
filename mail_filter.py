"""Local, explainable filtering before model calls. Never changes Gmail."""
from email.utils import parseaddr
import re
from preferences import DEFAULT_FILTERS


def sender_skip_reason(message, config):
    headers = {h.get("name", "").casefold(): h.get("value", "") for h in message.get("payload", {}).get("headers", [])}
    address = parseaddr(headers.get("from", ""))[1].casefold()
    local, _, domain = address.rpartition("@")
    rules = config.get("preferences", {}).get("scan_filtered_senders", DEFAULT_FILTERS)
    for rule in rules:
        rule = rule.strip().casefold()
        domain_match = rule.startswith("@") and (domain == rule[1:] or domain.endswith("." + rule[1:]))
        if domain_match or ("@" in rule and rule == address) or ("@" not in rule and rule == local):
            return "发件人过滤"
    return ""


def skip_reason(message, config):
    filtered = sender_skip_reason(message, config)
    if filtered:
        return filtered
    headers = {h.get("name", "").casefold(): h.get("value", "") for h in message.get("payload", {}).get("headers", [])}
    # Recognized automatic journal digests go to the research branch, not personal-action analysis.
    from literature import source_family
    family = source_family(headers, headers, "", [])
    subscription = headers.get("list-unsubscribe") or re.search(r"\b(?:alert|newsletter|digest|contents|toc|new issue|briefing)\b|目录|订阅|期刊速递", headers.get("subject", ""), re.I)
    if family and (family == "Google Scholar Alert" or subscription):
        return "期刊订阅交由文献推送"
    if headers.get("list-unsubscribe") and ("CATEGORY_PROMOTIONS" in message.get("labelIds", []) or
            any(word in headers.get("subject", "").casefold() for word in ("sale", "offer", "discount", "优惠", "促销", "折扣"))):
        return "广告订阅"
    if headers.get("list-unsubscribe") and re.search(r"\b(?:table of contents|journal alert|new issue|toc)\b|期刊目录|期刊订阅", headers.get("subject", ""), re.I):
        return "普通期刊目录"
    return ""
