import json
import os
import urllib.request

OUTPUT_JSON = "dist/adblock-merged.json"
WHITELIST_PATH = "adblock_whitelist.txt"
MIN_TOTAL_RULES = 1000  # 低于此阈值视为拉取异常，保留上一版缓存

SOURCES = [
    {
        "name": "AWAvenue",
        "format": "json",
        "urls": [
            "https://raw.githubusercontent.com/TG-Twilight/AWAvenue-Ads-Rule/main/Filters/AWAvenue-Ads-Rule-Singbox.json",
        ],
    },
    {
        "name": "anti-AD",
        "format": "domains_txt",
        "urls": [
            "https://anti-ad.net/domains.txt",
            "https://raw.githubusercontent.com/privacy-protection-tools/anti-AD/master/anti-ad-domains.txt",
        ],
    },
    {
        "name": "xiaobaogao",
        "format": "json",
        "urls": [
            "https://bufanche.com/xiaobaogao/rules/sing-box.json",
        ],
    },
]

DOMAIN_KEYS = ("domain", "domain_suffix", "domain_keyword", "domain_regex")


def download_bytes(urls, timeout=30):
    last_err = None
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "sing-box-subscribe/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if data:
                    return data, url
        except Exception as e:
            last_err = e
            print(f"[adblock] 下载失败 ({url}): {e}")
    raise RuntimeError(f"所有备选地址均下载失败: {last_err}")


def load_whitelist(path):
    wl = set()
    if not os.path.exists(path):
        return wl
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            item = line.strip().lower()
            if item and not item.startswith("#"):
                clean = item.lstrip(".")
                wl.add(clean)
                wl.add("." + clean)
    print(f"[adblock] 已加载白名单条目: {len(wl) // 2 if wl else 0}")
    return wl


def collect_domain_rules(rules, buckets):
    """递归提取纯域名字段，跳过 ip_cidr 以确保可安全用于 dns.rules"""
    if not isinstance(rules, list):
        return
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if "rules" in rule and isinstance(rule["rules"], list):
            collect_domain_rules(rule["rules"], buckets)
        for key in DOMAIN_KEYS:
            val = rule.get(key)
            if isinstance(val, str):
                v = val.strip()
                if v:
                    buckets[key].add(v.lower() if key != "domain_regex" else v)
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        v = item.strip()
                        if v:
                            buckets[key].add(v.lower() if key != "domain_regex" else v)


def collect_domains_txt(text, buckets):
    """解析纯域名列表（如 anti-ad domains.txt），写入 domain_suffix"""
    for line in text.splitlines():
        s = line.strip().lower()
        if not s or s.startswith("#") or s.startswith("!"):
            continue
        if " " in s or "\t" in s:
            s = s.split()[-1]
        s = s.lstrip("*.")
        if s and "." in s and "/" not in s:
            buckets["domain_suffix"].add(s)


def prune_redundant_subdomains(suffix_set, domain_set):
    """移除已被父级 domain_suffix 覆盖的子域名，大幅减小内联配置体积"""
    cleaned_suffixes = {s.lstrip(".") for s in suffix_set if s.lstrip(".")}
    pruned_suffix = set()
    for d in sorted(cleaned_suffixes, key=lambda x: x.count(".")):
        parts = d.split(".")
        covered = False
        for i in range(1, len(parts)):
            if ".".join(parts[i:]) in pruned_suffix:
                covered = True
                break
        if not covered:
            pruned_suffix.add(d)

    pruned_domain = set()
    for d in domain_set:
        clean = d.lstrip(".")
        if not clean:
            continue
        parts = clean.split(".")
        covered = False
        for i in range(len(parts)):
            if ".".join(parts[i:]) in pruned_suffix:
                covered = True
                break
        if not covered:
            pruned_domain.add(clean)

    return pruned_suffix, pruned_domain


def main():
    buckets = {k: set() for k in DOMAIN_KEYS}
    succeeded = 0

    for src in SOURCES:
        name = src["name"]
        fmt = src["format"]
        try:
            raw, used_url = download_bytes(src["urls"])
            before = sum(len(v) for v in buckets.values())
            if fmt == "domains_txt":
                collect_domains_txt(raw.decode("utf-8", errors="ignore"), buckets)
            else:
                data = json.loads(raw.decode("utf-8"))
                collect_domain_rules(data.get("rules", []), buckets)
            after = sum(len(v) for v in buckets.values())
            succeeded += 1
            print(f"[adblock] {name} 拉取成功 ({used_url})，新增规则: {after - before}")
        except Exception as e:
            print(f"[adblock] 警告: {name} 处理失败，跳过该源: {e}")

    # 应用白名单剔除（在父域裁剪前执行，避免白名单被误判）
    whitelist = load_whitelist(WHITELIST_PATH)
    if whitelist:
        removed = 0
        for key in ("domain", "domain_suffix"):
            before_len = len(buckets[key])
            buckets[key] -= whitelist
            removed += before_len - len(buckets[key])
        print(f"[adblock] 白名单共剔除 {removed} 条规则")

    # 裁剪冗余子域名，缩小内联体积
    raw_count = len(buckets["domain_suffix"]) + len(buckets["domain"])
    buckets["domain_suffix"], buckets["domain"] = prune_redundant_subdomains(
        buckets["domain_suffix"], buckets["domain"]
    )
    pruned_count = len(buckets["domain_suffix"]) + len(buckets["domain"])
    print(f"[adblock] 子域去重压缩: {raw_count} -> {pruned_count} 条")

    total = sum(len(v) for v in buckets.values())
    print(
        "[adblock] 合并汇总: "
        + ", ".join(f"{k}={len(buckets[k])}" for k in DOMAIN_KEYS)
        + f", 总计={total} (成功源 {succeeded}/{len(SOURCES)})"
    )

    if total < MIN_TOTAL_RULES:
        if os.path.exists(OUTPUT_JSON):
            print(f"[adblock] 规则总数 {total} 低于阈值 {MIN_TOTAL_RULES}，保留原有 {OUTPUT_JSON}")
            return
        raise RuntimeError(f"规则总数 {total} 异常偏低且无旧缓存可用")

    rule_obj = {k: sorted(buckets[k]) for k in DOMAIN_KEYS if buckets[k]}
    merged_source = {
        "version": 3,
        "rules": [rule_obj],
    }

    os.makedirs(os.path.dirname(OUTPUT_JSON), exist_ok=True)
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(merged_source, f, ensure_ascii=False, separators=(",", ":"))

    size_kb = os.path.getsize(OUTPUT_JSON) / 1024
    print(f"[adblock] 内联规则生成成功: {OUTPUT_JSON} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
