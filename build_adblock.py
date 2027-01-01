import json
import os
import shutil
import subprocess
import tempfile
import urllib.request

OUTPUT_SRS = "dist/adblock-merged.srs"
WHITELIST_PATH = "adblock_whitelist.txt"
MIN_TOTAL_RULES = 1000  # 低于此阈值视为拉取异常，保留上一版 .srs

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
    """解析纯域名列表（如 anti-ad-domains.txt），写入 domain_suffix"""
    for line in text.splitlines():
        s = line.strip().lower()
        if not s or s.startswith("#") or s.startswith("!"):
            continue
        if " " in s or "	" in s:
            s = s.split()[-1]
        s = s.lstrip("*.")
        if s and "." in s and "/" not in s:
            buckets["domain_suffix"].add(s)


def main():
    sing_box_bin = shutil.which("sing-box")
    if not sing_box_bin:
        raise RuntimeError("未找到 sing-box 可执行文件，请先在 GitHub Actions 中安装 sing-box")

    buckets = {k: set() for k in DOMAIN_KEYS}
    succeeded = 0

    with tempfile.TemporaryDirectory() as tmpdir:
        for src in SOURCES:
            name = src["name"]
            fmt = src["format"]
            try:
                raw, used_url = download_bytes(src["urls"])
                before = sum(len(v) for v in buckets.values())

                if fmt == "domains_txt":
                    collect_domains_txt(raw.decode("utf-8", errors="ignore"), buckets)
                elif fmt == "srs":
                    srs_in = os.path.join(tmpdir, f"{name}.srs")
                    json_out = os.path.join(tmpdir, f"{name}.json")
                    with open(srs_in, "wb") as f:
                        f.write(raw)
                    subprocess.run(
                        [sing_box_bin, "rule-set", "decompile", "--output", json_out, srs_in],
                        check=True,
                    )
                    with open(json_out, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    collect_domain_rules(data.get("rules", []), buckets)
                else:
                    data = json.loads(raw.decode("utf-8"))
                    collect_domain_rules(data.get("rules", []), buckets)

                after = sum(len(v) for v in buckets.values())
                succeeded += 1
                print(f"[adblock] {name} 拉取成功 ({used_url})，新增规则: {after - before}")
            except Exception as e:
                print(f"[adblock] 警告: {name} 处理失败，跳过该源: {e}")

        # 规范化 domain_suffix 并去除 domain 中的重复项
        normalized_suffix = set()
        for item in buckets["domain_suffix"]:
            clean = item.lstrip(".")
            if clean:
                normalized_suffix.add(clean)
        buckets["domain_suffix"] = normalized_suffix
        buckets["domain"] = {d for d in buckets["domain"] if d not in normalized_suffix}

        # 应用白名单剔除
        whitelist = load_whitelist(WHITELIST_PATH)
        if whitelist:
            removed = 0
            for key in ("domain", "domain_suffix"):
                before_len = len(buckets[key])
                buckets[key] -= whitelist
                removed += before_len - len(buckets[key])
            print(f"[adblock] 白名单共剔除 {removed} 条规则")

        total = sum(len(v) for v in buckets.values())
        print(
            "[adblock] 合并汇总: "
            + ", ".join(f"{k}={len(buckets[k])}" for k in DOMAIN_KEYS)
            + f", 总计={total} (成功源 {succeeded}/{len(SOURCES)})"
        )

        if total < MIN_TOTAL_RULES:
            if os.path.exists(OUTPUT_SRS):
                print(f"[adblock] 规则总数 {total} 低于阈值 {MIN_TOTAL_RULES}，保留原有 {OUTPUT_SRS}")
                return
            raise RuntimeError(f"规则总数 {total} 异常偏低且无旧缓存可用")

        # 构造 sing-box v3 源规则并编译为二进制 .srs
        rule_obj = {k: sorted(buckets[k]) for k in DOMAIN_KEYS if buckets[k]}
        merged_source = {
            "version": 3,
            "rules": [rule_obj],
        }

        merged_json_path = os.path.join(tmpdir, "adblock-merged.json")
        compiled_srs_path = os.path.join(tmpdir, "adblock-merged.srs")
        with open(merged_json_path, "w", encoding="utf-8") as f:
            json.dump(merged_source, f, ensure_ascii=False)

        subprocess.run(
            [sing_box_bin, "rule-set", "compile", "--output", compiled_srs_path, merged_json_path],
            check=True,
        )

        if not os.path.exists(compiled_srs_path) or os.path.getsize(compiled_srs_path) == 0:
            raise RuntimeError("编译产物为空")

        os.makedirs(os.path.dirname(OUTPUT_SRS), exist_ok=True)
        shutil.copyfile(compiled_srs_path, OUTPUT_SRS)
        size_kb = os.path.getsize(OUTPUT_SRS) / 1024
        print(f"[adblock] 编译成功: {OUTPUT_SRS} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
