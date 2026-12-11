"""手动发布一篇成稿：python publish_manual.py manual/xxx.json —— 写入站点并推送 Telegram（超长自动分条）。"""
import json, sys, re
import site_builder
from main import send_telegram, _sanitize_once

post = json.load(open(sys.argv[1], encoding="utf-8"))
site_builder.publish(post)
paras, chunks, cur = post["html"].split("\n\n"), [], ""
for p in paras:
    if cur and len(cur) + len(p) + 2 > 3900:
        chunks.append(cur); cur = p
    else:
        cur = f"{cur}\n\n{p}" if cur else p
if cur: chunks.append(cur)
for c in chunks:
    send_telegram(_sanitize_once(c))
print(f"published {post.get('slug')} in {len(chunks)} telegram message(s)")
