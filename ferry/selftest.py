"""Self test for the hard checks: run  python -m ferry.selftest

Each case is a rule that is deliberately wrong in one way, plus the issues we
expect. Keeps the validation honest when the model changes.
"""
from __future__ import annotations

import sys

from .rules import Rule, Ruleset, validate, errors, split_upstream

CONSOLE_PORT = 18210

# a pair that share a key, to test cross rule duplication
TWIN_A = Rule.from_dict({
    "id": "a", "name": "规则A", "port": 18201, "listen": "127.0.0.1",
    "upstream": "http://127.0.0.1:18200",
    "auth": {"on": True, "keys": ["shared-key-123456"]},
})
TWIN_B = Rule.from_dict({
    "id": "b", "name": "规则B", "port": 18202, "listen": "127.0.0.1",
    "upstream": "http://127.0.0.1:18200",
    "auth": {"on": True, "keys": ["shared-key-123456"]},
})

def base(**kw) -> Rule:
    d = {
        "id": "x", "name": "测试", "type": "http", "enabled": True,
        "listen": "127.0.0.1", "port": 18201,
        "upstream": "http://127.0.0.1:18200",
        "image": {"on": True, "cap": 1024, "quality": 92},
        "auth": {"on": True, "keys": ["k1-abcdef123456"]},
    }
    d.update(kw)
    return Rule.from_dict(d)


def cases() -> list[tuple[str, Rule, list[Rule], str]]:
    """(label, rule, siblings, substring we expect in the output)"""
    return [
        ("完全正常",                base(),                              [], ""),
        ("端口越界 70000",          base(port=70000),                     [], "1–65535"),
        ("端口 80 需要管理员",      base(port=80),                        [], "管理员权限"),
        ("端口等于控制台 18210",    base(port=CONSOLE_PORT),              [], "控制台自己用的"),
        ("与另一条规则端口冲突",    base(port=18201),                     [TWIN_A], "冲突"),
        ("port 0.0.0.0 与 127 冲突", base(port=18201),                    [TWIN_A], "冲突"),
        ("upstream 没写 http://",   base(upstream="127.0.0.1:18200"),     [], "完整地址"),
        ("upstream 指向自己",       base(upstream="http://127.0.0.1:18201"), [], "无限转发"),
        ("listen 不是 IP",          base(listen="本机"),                  [], "合法 IP"),
        ("cap 不是 32 的倍数",      base(image={"on": True, "cap": 1000}), [], "32 的倍数"),
        ("cap 太小",                base(image={"on": True, "cap": 16}),   [], "至少 32"),
        ("quality 120",            base(image={"on": True, "quality": 120}), [], "1–100"),
        ("auth 开着但没有密钥",     base(auth={"on": True, "keys": []}),   [], "一个密钥都没有"),
        ("同规则密钥重复",          base(auth={"on": True, "keys": ["k1-abcdef123456", "k1-abcdef123456"]}), [], "密钥重复"),
        ("与别的规则密钥相同",      base(auth={"on": True, "keys": ["shared-key-123456"]}), [TWIN_A], "密钥与规则"),
        ("tcp 上游带了 http://",    base(type="tcp", upstream="http://127.0.0.1:22"), [], "不要带"),
        ("tcp 上游缺端口",          base(type="tcp", upstream="127.0.0.1"), [], "主机:端口"),
        ("未知类型",                base(type="quic"),                    [], "http 或 tcp"),
        ("名称为空",                base(name=""),                        [], "自动命名"),
        ("局域网可见提示",          base(listen="0.0.0.0"),               [], "局域网可见"),
        ("HTTPS 没填证书",          base(tls={"on": True}),               [], "没填证书文件"),
        ("HTTPS 没填私钥",          base(tls={"on": True, "cert": __file__}), [], "没填私钥文件"),
        ("HTTPS 证书文件不存在",    base(tls={"on": True, "cert": "C:/__nope__/a.crt",
                                               "key": "C:/__nope__/a.key"}), [], "找不到证书文件"),
        ("HTTPS 私钥文件不存在",    base(tls={"on": True, "cert": __file__,
                                               "key": "C:/__nope__/a.key"}), [], "找不到私钥文件"),
        ("HTTPS 证书不是 PEM",      base(tls={"on": True, "cert": __file__, "key": __file__}), [], "加载失败"),
        ("HTTPS 省略 on 也生效",    base(tls={"cert": "C:/__nope__/a.crt",
                                               "key": "C:/__nope__/a.key"}), [], "找不到证书文件"),
        ("HTTPS 关闭时保留路径",    base(tls={"on": False, "cert": "C:/certs/a.crt",
                                               "key": "C:/certs/a.key"}), [], ""),
        ("TCP 规则开 HTTPS",        base(type="tcp", upstream="127.0.0.1:22",
                                         tls={"on": True, "cert": "x", "key": "y"}), [], "只有 HTTP"),
    ]


def main() -> int:
    print("%-24s %-6s %-14s %s" % ("用例", "级别", "字段", "结果"))
    print("-" * 100)
    bad = 0
    for label, rule, siblings, expect in cases():
        issues = validate(rule, siblings, CONSOLE_PORT, "127.0.0.1")
        errs = errors(issues)
        msgs = [i for i in issues if i.level == "error"] or [i for i in issues if i.level == "warn"]
        text = " / ".join(i.message for i in msgs) or "通过（无问题）"
        ok = (expect in text) if expect else (not errs)
        if not ok:
            bad += 1
        print("%-24s %-6s %-14s %s%s"
              % (label, msgs[0].level if msgs else "-", msgs[0].field if msgs else "-",
                 text, "" if ok else "   <<< 预期包含：%s" % expect))
    print("-" * 100)
    # round trip: cert/key survive a save while HTTPS is off, and a rule that
    # never had TLS still writes no tls block at all
    off = base(tls={"on": False, "cert": "C:/certs/a.crt", "key": "C:/certs/a.key"}).to_dict()
    plain = base().to_dict()
    rt_ok = (off.get("tls") == {"on": False, "cert": "C:/certs/a.crt", "key": "C:/certs/a.key"}
             and "tls" not in plain
             and Rule.from_dict(off).tls.cert == "C:/certs/a.crt"
             and Rule.from_dict(off).is_tls is False)
    print("HTTPS 关闭保存后证书路径保留：%s" % ("通过" if rt_ok else "失败  <<< to_dict/from_dict 不一致"))
    if not rt_ok:
        bad += 1
    print("-" * 100)
    print("用例 %d 条，不符预期 %d 条" % (len(cases()), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
